package com.personal.farmbot5;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;

/**
 * Android 15-compliant periodic background poller via JobScheduler.
 * Runs safely after BOOT_COMPLETED and takes over if AlertService hits Android 15's 6-hour dataSync limit.
 */
public class AlertPollJobService extends JobService {
    public static final int JOB_ID = 5441;

    public static void schedule(Context context) {
        try {
            JobScheduler js = (JobScheduler) context.getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js == null) return;
            ComponentName cn = new ComponentName(context, AlertPollJobService.class);
            JobInfo info = new JobInfo.Builder(JOB_ID, cn)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15L * 60L * 1000L)
                .setPersisted(true)
                .build();
            js.schedule(info);
        } catch (Exception ignored) {
        }
    }

    public static void cancel(Context context) {
        try {
            JobScheduler js = (JobScheduler) context.getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js != null) {
                js.cancel(JOB_ID);
            }
        } catch (Exception ignored) {
        }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        new Thread(() -> {
            try {
                AlertService.ensureChannels(this);
                AlertService.pollAlertsOnce(this);
                FarmBotApi.fetchStatus(this);
                FarmBotWidget.updateAll(this);
            } catch (Exception ignored) {
            } finally {
                jobFinished(params, false);
            }
        }, "FarmBot5-JobPoller").start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return true;
    }
}
