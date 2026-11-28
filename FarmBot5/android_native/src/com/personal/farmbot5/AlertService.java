package com.personal.farmbot5;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;

public class AlertService extends Service {
    public static final String PREFS_NAME = "farmbot5_prefs";
    public static final String KEY_URL = "pc_url";
    public static final String KEY_COOKIE = "auth_cookie";
    public static final String KEY_LAST_ALERT_ID = "last_alert_id";

    private static final String CHANNEL_BG = "farmbot5_monitor";
    private static final String CHANNEL_ALERTS = "farmbot5_alerts";
    private static final int FG_ID = 1001;

    private volatile boolean running = false;
    private Thread pollThread;

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannels();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification fg = buildForegroundNotification();
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(FG_ID, fg, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(FG_ID, fg);
        }
        startPolling();
        return START_STICKY;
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

    private void ensureChannels() {
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;

            NotificationChannel bg = new NotificationChannel(
                CHANNEL_BG,
                "FarmBot 5 Background Monitor",
                NotificationManager.IMPORTANCE_MIN
            );
            bg.setDescription("Keeps FarmBot 5 alert monitoring active in the background");
            bg.setShowBadge(false);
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

    private Notification buildForegroundNotification() {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent pi = PendingIntent.getActivity(this, 0, openIntent, piFlags);

        Notification.Builder b = Build.VERSION.SDK_INT >= 26
            ? new Notification.Builder(this, CHANNEL_BG)
            : new Notification.Builder(this);
        b.setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle("FarmBot 5 Alerts Active")
            .setContentText("Monitoring your PC for storage, wall, and error alerts")
            .setOngoing(true)
            .setContentIntent(pi);
        return b.build();
    }

    private void startPolling() {
        if (running && pollThread != null && pollThread.isAlive()) return;
        running = true;
        pollThread = new Thread(() -> {
            while (running) {
                try {
                    pollOnce();
                } catch (Exception ignored) {
                }
                try {
                    Thread.sleep(10000);
                } catch (InterruptedException e) {
                    if (!running) break;
                }
            }
        }, "FarmBot5-AlertPoller");
        pollThread.setDaemon(true);
        pollThread.start();
    }

    private void pollOnce() throws Exception {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String baseUrl = prefs.getString(KEY_URL, "");
        String cookie = prefs.getString(KEY_COOKIE, "");
        if (baseUrl == null || baseUrl.trim().isEmpty() || cookie == null || !cookie.contains("fb_session=")) {
            return;
        }
        String cleanBase = baseUrl.trim();
        while (cleanBase.endsWith("/")) cleanBase = cleanBase.substring(0, cleanBase.length() - 1);

        int lastId = prefs.getInt(KEY_LAST_ALERT_ID, 0);
        URL url = new URL(cleanBase + "/api/alerts?since=" + lastId);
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
                while ((line = br.readLine()) != null) {
                    sb.append(line);
                }
            }
            JSONObject root = new JSONObject(sb.toString());
            int latestId = root.optInt("latest_id", lastId);
            // If host restarted and sequence reset to a smaller number, resync cleanly
            if (latestId < lastId) {
                prefs.edit().putInt(KEY_LAST_ALERT_ID, latestId).apply();
                return;
            }
            JSONArray alerts = root.optJSONArray("alerts");
            int maxSeen = lastId;
            if (alerts != null) {
                for (int i = 0; i < alerts.length(); i++) {
                    JSONObject item = alerts.optJSONObject(i);
                    if (item == null) continue;
                    int id = item.optInt("id", 0);
                    if (id > maxSeen) maxSeen = id;
                    String title = item.optString("title", "FarmBot 5 Alert");
                    String msg = item.optString("message", "");
                    postAlertNotification(id, title, msg);
                }
            }
            if (maxSeen > lastId) {
                prefs.edit().putInt(KEY_LAST_ALERT_ID, maxSeen).apply();
            }
        } finally {
            conn.disconnect();
        }
    }

    private void postAlertNotification(int alertId, String title, String message) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;

        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent pi = PendingIntent.getActivity(this, 2000 + (alertId % 500), openIntent, piFlags);

        Notification.Builder b = Build.VERSION.SDK_INT >= 26
            ? new Notification.Builder(this, CHANNEL_ALERTS)
            : new Notification.Builder(this);
        b.setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle(title)
            .setContentText(message)
            .setStyle(new Notification.BigTextStyle().bigText(message))
            .setAutoCancel(true)
            .setContentIntent(pi);
        if (Build.VERSION.SDK_INT < 26) {
            b.setDefaults(Notification.DEFAULT_ALL);
            b.setPriority(Notification.PRIORITY_HIGH);
        }
        nm.notify(2000 + (alertId % 500), b.build());
    }
}
