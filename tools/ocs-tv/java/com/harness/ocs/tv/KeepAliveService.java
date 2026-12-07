package com.harness.ocs.tv;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.util.Log;

/**
 * 常驻前台服务：电视开机 / App 被系统杀掉后，由 BootReceiver 或 START_STICKY 拉起，
 * 在这里持有 18099 HTTP 接收端、公网心跳、投屏长轮询和 WebSocket 四条通道。
 *
 * 为什么必须是前台服务：Android 8+ 不允许后台直接 startService，更不允许后台启动 Activity；
 * 只有带常驻通知的前台服务能在「用户没打开 App」的情况下长期存活。
 *
 * 生命周期：
 *   - onCreate 里 startForeground + 启动四条通道 + 启动看门狗线程
 *   - onStartCommand 返回 START_STICKY，进程被 LMK 杀掉后系统会重建服务
 *   - onTaskRemoved 不清通道：用户在最近任务里划掉界面，投屏服务照旧
 *   - 另注册一个 15 分钟的 JobScheduler 兜底（进程被厂商清理后至少能周期复活）
 */
public final class KeepAliveService extends Service {

    private static final String TAG = "ocs-tv-keepalive";
    private static final String CHANNEL_ID = "ocs_tv_keepalive";
    private static final int NOTIF_ID = 18099;
    private static final int JOB_ID = 18099;
    private static final long WATCHDOG_MS = 45 * 1000L;

    static final String ACTION_START = "com.harness.ocs.tv.KEEPALIVE_START";

    private volatile boolean watchdogRunning;
    private Thread watchdog;

    /** 从 Activity / Receiver / JobService 统一入口；任何异常都不让它冒到调用方。 */
    static void start(Context ctx) {
        if (ctx == null) {
            return;
        }
        Context app = ctx.getApplicationContext();
        Intent i = new Intent(app, KeepAliveService.class);
        i.setAction(ACTION_START);
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                app.startForegroundService(i);
            } else {
                app.startService(i);
            }
        } catch (Exception e) {
            // Android 12+ 后台启动前台服务可能被拒（非 BOOT_COMPLETED 场景）。
            // 退一步用普通 startService：进程在前台时仍能起来，失败就等下一次闹钟/开机。
            Log.w(TAG, "startForegroundService 被拒: " + e);
            try {
                app.startService(i);
            } catch (Exception ignored) {
                Log.w(TAG, "startService 也失败，等待下次拉起");
            }
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        createChannel();
        startForegroundCompat();
        startChannels();
        startWatchdog();
        scheduleWatchdogJob();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        // 系统重建（intent 为 null）或重复拉起：全部操作幂等
        startForegroundCompat();
        startChannels();
        startWatchdog();
        return START_STICKY;
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        // 划掉最近任务不等于要停投屏：服务继续跑，必要时再把通道补起来
        Log.i(TAG, "任务被划掉，保活服务继续");
        startChannels();
        super.onTaskRemoved(rootIntent);
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        watchdogRunning = false;
        Log.w(TAG, "保活服务被销毁，等待系统 START_STICKY 重建");
        super.onDestroy();
    }

    private void startChannels() {
        try {
            TvHttpServer.start(this);
            Announcer.start(this);
            CastPoller.start(this, Announcer.PUBLIC_OCS_BASE);
            TvWsClient.start(Announcer.PUBLIC_OCS_BASE);
        } catch (Throwable t) {
            Log.w(TAG, "启动通道失败: " + t);
        }
    }

    /**
     * 看门狗：任何一条通道线程意外死掉（OOM、异常退出）都补起来。
     * 同时每 45 秒确认一次线程状态，代价可以忽略。
     */
    private void startWatchdog() {
        if (watchdogRunning) {
            return;
        }
        watchdogRunning = true;
        watchdog = new Thread(new Runnable() {
            @Override
            public void run() {
                while (watchdogRunning) {
                    try {
                        if (!TvHttpServer.isRunning()) {
                            Log.w(TAG, "18099 线程不在了，重启");
                            TvHttpServer.start(KeepAliveService.this);
                        }
                        if (!Announcer.isStarted()) {
                            Announcer.start(KeepAliveService.this);
                        }
                        if (!TvWsClient.isRunning()) {
                            TvWsClient.start(Announcer.PUBLIC_OCS_BASE);
                        }
                        if (!CastPoller.running() && !TvWsClient.connected()) {
                            CastPoller.start(KeepAliveService.this, Announcer.PUBLIC_OCS_BASE);
                        }
                    } catch (Throwable t) {
                        Log.w(TAG, "看门狗检查失败: " + t);
                    }
                    try {
                        Thread.sleep(WATCHDOG_MS);
                    } catch (InterruptedException e) {
                        return;
                    }
                }
            }
        }, "ocs-tv-watchdog");
        watchdog.setDaemon(true);
        watchdog.start();
    }

    private void scheduleWatchdogJob() {
        try {
            android.app.job.JobScheduler js =
                    (android.app.job.JobScheduler) getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js == null) {
                return;
            }
            android.app.job.JobInfo job = new android.app.job.JobInfo.Builder(
                    JOB_ID, new android.content.ComponentName(this, KeepAliveJobService.class))
                    .setPersisted(true)
                    .setPeriodic(15 * 60 * 1000L)
                    .setRequiredNetworkType(android.app.job.JobInfo.NETWORK_TYPE_ANY)
                    .build();
            // 同 ID 再 schedule 会覆盖旧任务，不需要先查 getPendingJob（那是 API 24 才有的）
            js.schedule(job);
        } catch (Throwable t) {
            Log.w(TAG, "注册兜底 Job 失败: " + t);
        }
    }

    private void createChannel() {
        if (Build.VERSION.SDK_INT < 26) {
            return;
        }
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) {
            return;
        }
        NotificationChannel ch = new NotificationChannel(
                CHANNEL_ID, "OCS TV 投屏服务", NotificationManager.IMPORTANCE_LOW);
        ch.setDescription("保持 18099 接收端和公网心跳，电视待机时不打扰");
        ch.setShowBadge(false);
        ch.setLockscreenVisibility(Notification.VISIBILITY_SECRET);
        nm.createNotificationChannel(ch);
    }

    private void startForegroundCompat() {
        Notification n = buildNotification();
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(NOTIF_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
            } else {
                startForeground(NOTIF_ID, n);
            }
        } catch (Throwable t) {
            // 少数 ROM 不认 connectedDevice 类型 / 没给通知权限：退回无类型前台服务
            Log.w(TAG, "startForeground(type) 失败，退回普通前台服务: " + t);
            try {
                startForeground(NOTIF_ID, n);
            } catch (Throwable t2) {
                Log.w(TAG, "startForeground 失败: " + t2);
            }
        }
    }

    private Notification buildNotification() {
        Intent open = new Intent(this, TvActivity.class);
        open.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= 23) {
            flags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent pi = PendingIntent.getActivity(this, 0, open, flags);

        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        b.setContentTitle("ocs TV")
                .setContentText("投屏接收端运行中 · 18099")
                .setSmallIcon(R.drawable.ic_stat_ocs)
                .setOngoing(true)
                .setShowWhen(false)
                .setContentIntent(pi);
        if (Build.VERSION.SDK_INT >= 21) {
            b.setCategory(Notification.CATEGORY_SERVICE);
        }
        return b.build();
    }
}
