package com.personal.farmbot5;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;

public class AlertService extends Service {
    public static final String PREFS_NAME = FarmBotApi.PREFS_NAME;
    public static final String KEY_URL = FarmBotApi.KEY_URL;
    public static final String KEY_COOKIE = FarmBotApi.KEY_COOKIE;
    public static final String KEY_LAST_ALERT_ID = FarmBotApi.KEY_LAST_ALERT_ID;
    public static final String KEY_ALERT_EPOCH = "alert_epoch";

    public static final String ACTION_PAUSE_ALL = "com.personal.farmbot5.SVC_PAUSE_ALL";
    public static final String ACTION_RESUME_ALL = "com.personal.farmbot5.SVC_RESUME_ALL";
    public static final String ACTION_STOP_ALL = "com.personal.farmbot5.SVC_STOP_ALL";

    private static final String CHANNEL_BG = "farmbot5_live_status";
    private static final String CHANNEL_ALERTS = "farmbot5_alerts";
    private static final int FG_ID = 1001;

    private volatile boolean running = false;
    private Thread pollThread;

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannels(this);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification fg = buildLiveStatusNotification(null);
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(FG_ID, fg, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            } else {
                startForeground(FG_ID, fg);
            }
        } catch (Exception e) {
            AlertPollJobService.schedule(this);
            stopSelf();
            return START_NOT_STICKY;
        }

        if (intent != null && intent.getAction() != null) {
            final String act = intent.getAction();
            if (ACTION_PAUSE_ALL.equals(act) || ACTION_RESUME_ALL.equals(act) || ACTION_STOP_ALL.equals(act)) {
                new Thread(() -> {
                    if (ACTION_PAUSE_ALL.equals(act)) FarmBotApi.sendActionAll(this, "pause");
                    else if (ACTION_RESUME_ALL.equals(act)) FarmBotApi.sendActionAll(this, "resume");
                    else if (ACTION_STOP_ALL.equals(act)) FarmBotApi.sendActionAll(this, "stop");
                    FarmBotApi.StatusSnapshot snap = FarmBotApi.fetchStatus(this);
                    updateForegroundNotification(snap);
                    FarmBotWidget.updateAll(this);
                }).start();
            }
        }

        startPolling();
        return START_STICKY;
    }

    @Override
    public void onTimeout(int startId, int fgsType) {
        // Android 15 (API 35+) 6-hour dataSync FGS limit: hand off to JobScheduler and stop cleanly!
        running = false;
        if (pollThread != null) {
            pollThread.interrupt();
        }
        AlertPollJobService.schedule(this);
        stopSelf(startId);
    }

    @Override
    public void onDestroy() {
        running = false;
        if (pollThread != null) {
            pollThread.interrupt();
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    public static void ensureChannels(Context ctx) {
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;

            NotificationChannel bg = new NotificationChannel(
                CHANNEL_BG,
                "FarmBot 5 Live Status",
                NotificationManager.IMPORTANCE_LOW
            );
            bg.setDescription("Live account telemetry and 1-tap Pause/Resume/Stop controls");
            bg.setShowBadge(false);
            bg.setSound(null, null);
            bg.enableVibration(false);
            nm.createNotificationChannel(bg);

            NotificationChannel alerts = new NotificationChannel(
                CHANNEL_ALERTS,
                "FarmBot 5 Alerts",
                NotificationManager.IMPORTANCE_HIGH
            );
            alerts.setDescription("Instant alerts for full storages, wall upgrades, standby mode, and errors");
            alerts.enableVibration(true);
            nm.createNotificationChannel(alerts);
        }
    }

    private PendingIntent serviceActionPi(String action, int reqCode) {
        Intent i = new Intent(this, AlertService.class);
        i.setAction(action);
        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= 26) {
            return PendingIntent.getForegroundService(this, reqCode, i, piFlags);
        }
        return PendingIntent.getService(this, reqCode, i, piFlags);
    }

    private Notification buildLiveStatusNotification(FarmBotApi.StatusSnapshot snap) {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent openPi = PendingIntent.getActivity(this, 0, openIntent, piFlags);

        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String badge = snap != null ? snap.badge : prefs.getString(FarmBotApi.KEY_SUMMARY_STATUS, "Monitoring");
        String line1 = snap != null ? snap.line1 : prefs.getString(FarmBotApi.KEY_SUMMARY_LINE1, "Connected to PC");
        String line2 = snap != null ? snap.line2 : prefs.getString(FarmBotApi.KEY_SUMMARY_LINE2, "");

        Notification.Builder b = Build.VERSION.SDK_INT >= 26
            ? new Notification.Builder(this, CHANNEL_BG)
            : new Notification.Builder(this);
        b.setSmallIcon(R.drawable.ic_tile)
            .setContentTitle("FarmBot 5 · " + badge)
            .setContentText(line1)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(openPi);

        Notification.InboxStyle inbox = new Notification.InboxStyle();
        inbox.setBigContentTitle("FarmBot 5 · " + badge);
        if (line1 != null && !line1.isEmpty()) inbox.addLine(line1);
        if (line2 != null && !line2.isEmpty()) inbox.addLine(line2);
        b.setStyle(inbox);

        b.addAction(new Notification.Action.Builder(
            null, "Pause All", serviceActionPi(ACTION_PAUSE_ALL, 1101)).build());
        b.addAction(new Notification.Action.Builder(
            null, "Resume All", serviceActionPi(ACTION_RESUME_ALL, 1102)).build());
        b.addAction(new Notification.Action.Builder(
            null, "Stop All", serviceActionPi(ACTION_STOP_ALL, 1103)).build());

        return b.build();
    }

    private void updateForegroundNotification(FarmBotApi.StatusSnapshot snap) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.notify(FG_ID, buildLiveStatusNotification(snap));
        }
    }

    private void startPolling() {
        if (running && pollThread != null && pollThread.isAlive()) return;
        running = true;
        pollThread = new Thread(() -> {
            int tick = 0;
            while (running) {
                boolean active = false;
                try {
                    pollAlertsOnce(this);
                    // Refresh live status + widget every 2nd tick (or first tick)
                    if (tick % 2 == 0) {
                        FarmBotApi.StatusSnapshot snap = FarmBotApi.fetchStatus(this);
                        active = snap.online && snap.anyRunning;
                        updateForegroundNotification(snap);
                        FarmBotWidget.updateAll(this);
                    } else {
                        active = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                            .getBoolean(FarmBotApi.KEY_ANY_RUNNING, false);
                    }
                    tick++;
                } catch (Exception ignored) {
                }

                // Battery-smart adaptive polling: 10s active, 45s idle or Battery Saver
                long sleepMs = 10000L;
                try {
                    PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
                    boolean powerSave = pm != null && pm.isPowerSaveMode();
                    if (powerSave || !active) {
                        sleepMs = 45000L;
                    }
                } catch (Exception ignored) {
                }
                try {
                    Thread.sleep(sleepMs);
                } catch (InterruptedException e) {
                    if (!running) break;
                }
            }
        }, "FarmBot5-AlertPoller");
        pollThread.setDaemon(true);
        pollThread.start();
    }

    public static void pollAlertsOnce(Context ctx) throws Exception {
        String cleanBase = FarmBotApi.getCleanBaseUrl(ctx);
        String cookie = FarmBotApi.getCookie(ctx);
        if (cleanBase.isEmpty() || !cookie.contains("fb_session=")) {
            return;
        }
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        int lastId = prefs.getInt(KEY_LAST_ALERT_ID, 0);
        String savedEpoch = prefs.getString(KEY_ALERT_EPOCH, "");
        String epParam = savedEpoch != null && !savedEpoch.isEmpty()
            ? "&epoch=" + java.net.URLEncoder.encode(savedEpoch, "UTF-8")
            : "";
        URL url = new URL(cleanBase + "/api/alerts?since=" + lastId + epParam);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(7000);
        conn.setReadTimeout(7000);
        conn.setRequestMethod("GET");
        conn.setRequestProperty("Cookie", cookie);
        conn.setRequestProperty("Accept", "application/json");

        try {
            int code = conn.getResponseCode();
            if (code != 200) return;

            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
            }
            JSONObject root = new JSONObject(sb.toString());
            String remoteEpoch = root.optString("epoch", "");
            int latestId = root.optInt("latest_id", lastId);
            boolean epochChanged = !remoteEpoch.isEmpty() && !remoteEpoch.equals(savedEpoch);
            if (!epochChanged && latestId < lastId) {
                // Host restarted without epoch change; reset cursor to 0 and fetch immediately so alert #1 is never skipped!
                prefs.edit().putInt(KEY_LAST_ALERT_ID, 0).apply();
                return;
            }
            JSONArray alerts = root.optJSONArray("alerts");
            int maxSeen = epochChanged ? 0 : lastId;
            if (alerts != null) {
                for (int i = 0; i < alerts.length(); i++) {
                    JSONObject item = alerts.optJSONObject(i);
                    if (item == null) continue;
                    int id = item.optInt("id", 0);
                    if (id > maxSeen) maxSeen = id;
                    String title = item.optString("title", "FarmBot 5 Alert");
                    String msg = item.optString("message", "");
                    String serial = item.optString("serial", "");
                    String capture = item.optString("capture", "");
                    postAlertNotification(ctx, id, title, msg, serial, capture);
                }
            }
            SharedPreferences.Editor ed = prefs.edit();
            if (!remoteEpoch.isEmpty()) ed.putString(KEY_ALERT_EPOCH, remoteEpoch);
            if (epochChanged || maxSeen > lastId) ed.putInt(KEY_LAST_ALERT_ID, maxSeen);
            ed.apply();
        } finally {
            conn.disconnect();
        }
    }

    public static void postAlertNotification(Context ctx, int alertId, String title, String message, String serial, String capture) {
        NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;

        Intent openIntent = new Intent(ctx, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent pi = PendingIntent.getActivity(ctx, 2000 + (alertId % 500), openIntent, piFlags);

        android.graphics.Bitmap bmp = (capture != null && !capture.isEmpty())
            ? FarmBotApi.fetchCaptureBitmap(ctx, serial, capture)
            : null;

        Notification.Builder b = Build.VERSION.SDK_INT >= 26
            ? new Notification.Builder(ctx, CHANNEL_ALERTS)
            : new Notification.Builder(ctx);
        b.setSmallIcon(R.drawable.ic_tile)
            .setContentTitle(title)
            .setContentText(message)
            .setAutoCancel(true)
            .setContentIntent(pi);
        if (bmp != null) {
            b.setLargeIcon(bmp)
                .setStyle(new Notification.BigPictureStyle()
                    .bigPicture(bmp)
                    .setSummaryText(message));
        } else {
            b.setStyle(new Notification.BigTextStyle().bigText(message));
        }
        if (Build.VERSION.SDK_INT < 26) {
            b.setDefaults(Notification.DEFAULT_ALL);
            b.setPriority(Notification.PRIORITY_HIGH);
        }
        nm.notify(2000 + (alertId % 500), b.build());
    }
}
