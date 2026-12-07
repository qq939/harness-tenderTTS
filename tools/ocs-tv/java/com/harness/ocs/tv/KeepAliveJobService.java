package com.harness.ocs.tv;

import android.app.job.JobParameters;
import android.app.job.JobService;
import android.util.Log;

/**
 * 15 分钟一次的兜底 Job（setPersisted，重启后仍在）。
 *
 * 前台服务被某些电视 ROM 的「内存清理」干掉后，START_STICKY 不一定能被系统重建；
 * 这个 Job 会把进程再拉起来，至少把 18099 和心跳通道重新启动，并再尝试一次前台服务。
 * 失败不重试：下一个周期（15 分钟）会再来。
 */
public final class KeepAliveJobService extends JobService {

    private static final String TAG = "ocs-tv-job";

    @Override
    public boolean onStartJob(JobParameters params) {
        Log.i(TAG, "兜底 Job 触发，检查通道");
        KeepAliveService.start(this);
        try {
            TvHttpServer.start(this);
            Announcer.start(this);
            TvWsClient.start(Announcer.PUBLIC_OCS_BASE);
            if (!CastPoller.running()) {
                CastPoller.start(this, Announcer.PUBLIC_OCS_BASE);
            }
        } catch (Throwable t) {
            Log.w(TAG, "兜底启动通道失败: " + t);
        }
        jobFinished(params, false);
        return false;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return false;
    }
}
