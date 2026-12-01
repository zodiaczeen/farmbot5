package com.personal.farmbot5;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || intent.getAction() == null) return;
        String base = FarmBotApi.getCleanBaseUrl(context);
        String cookie = FarmBotApi.getCookie(context);
        if (base.isEmpty() || !cookie.contains("fb_session=")) return;

        // Always schedule the Android 15-safe JobScheduler poller so alerts & widget work reliably after boot.
        AlertPollJobService.schedule(context);

        // Android 15 (API 35+) forbids starting a dataSync foreground service directly from BOOT_COMPLETED.
        if (Build.VERSION.SDK_INT < 35) {
            try {
                Intent svc = new Intent(context, AlertService.class);
                if (Build.VERSION.SDK_INT >= 26) {
                    context.startForegroundService(svc);
                } else {
                    context.startService(svc);
                }
            } catch (Exception ignored) {
            }
        }
    }
}
