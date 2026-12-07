package com.harness.ocs.tv;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

/**
 * 开机 / 升级后自动拉起前台保活服务。
 *
 * BOOT_COMPLETED 是 Android 8+ 后台启动前台服务白名单里的场景，所以这里可以直接
 * startForegroundService，不需要用户先点开 App。
 * QUICKBOOT_POWERON 是国内电视/盒子常见的「快速开机」广播（小米、海信、HTC 等），
 * 有些 ROM 只发这个不发标准 BOOT_COMPLETED，所以两个都收。
 */
public final class BootReceiver extends BroadcastReceiver {

    private static final String TAG = "ocs-tv-boot";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (context == null || intent == null) {
            return;
        }
        String action = intent.getAction();
        if (action == null) {
            return;
        }
        boolean trigger = Intent.ACTION_BOOT_COMPLETED.equals(action)
                || "android.intent.action.QUICKBOOT_POWERON".equals(action)
                || "com.htc.intent.action.QUICKBOOT_POWERON".equals(action)
                || Intent.ACTION_MY_PACKAGE_REPLACED.equals(action);
        if (!trigger) {
            return;
        }
        Log.i(TAG, "收到 " + action + "，拉起保活服务");
        KeepAliveService.start(context);
    }
}
