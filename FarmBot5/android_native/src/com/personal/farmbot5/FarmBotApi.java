package com.personal.farmbot5;

import android.content.Context;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.util.Locale;

public class FarmBotApi {
    public static final String PREFS_NAME = "farmbot5_prefs";
    public static final String KEY_URL = "pc_url";
    public static final String KEY_COOKIE = "auth_cookie";
    public static final String KEY_LAST_ALERT_ID = "last_alert_id";
    public static final String KEY_BIOMETRIC = "biometric_lock";
    public static final String KEY_SUMMARY_LINE1 = "summary_line1";
    public static final String KEY_SUMMARY_LINE2 = "summary_line2";
    public static final String KEY_SUMMARY_STATUS = "summary_status";
    public static final String KEY_ANY_RUNNING = "summary_any_running";
    public static final String KEY_ALL_PAUSED = "summary_all_paused";

    public static class StatusSnapshot {
        public boolean online;
        public boolean anyRunning;
        public boolean allPaused;
        public int runningCount;
        public int pausedCount;
        public String badge;
        public String line1;
        public String line2;
    }

    public static String getCleanBaseUrl(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String raw = prefs.getString(KEY_URL, "");
        if (raw == null) return "";
        String clean = raw.trim();
        while (clean.endsWith("/")) clean = clean.substring(0, clean.length() - 1);
        return clean;
    }

    public static String getCookie(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String c = prefs.getString(KEY_COOKIE, "");
        return c == null ? "" : c;
    }

    public static String formatCompact(long n) {
        if (n >= 1_000_000L) {
            return String.format(Locale.US, "%.1fM", n / 1_000_000.0);
        }
        if (n >= 1_000L) {
            return String.format(Locale.US, "%.0fK", n / 1_000.0);
        }
        return String.valueOf(n);
    }

    public static StatusSnapshot fetchStatus(Context ctx) {
        StatusSnapshot snap = new StatusSnapshot();
        snap.online = false;
        snap.badge = "Offline";
        snap.line1 = "PC unreachable · Check Tailscale VPN";
        snap.line2 = "";

        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) {
            snap.badge = "Not Paired";
            snap.line1 = "Open FarmBot 5 to pair with your PC";
            saveSnapshot(ctx, snap);
            return snap;
        }

        HttpURLConnection conn = null;
        try {
            URL url = new URL(base + "/api/status");
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(6500);
            conn.setReadTimeout(6500);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("Cookie", cookie);
            conn.setRequestProperty("Accept", "application/json");
            if (conn.getResponseCode() != 200) {
                saveSnapshot(ctx, snap);
                return snap;
            }
            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
            }
            JSONObject root = new JSONObject(sb.toString());
            JSONArray accounts = root.optJSONArray("accounts");
            snap.online = true;
            int running = 0;
            int paused = 0;
            String[] lines = new String[]{"No accounts", ""};
            if (accounts != null) {
                for (int i = 0; i < accounts.length(); i++) {
                    JSONObject a = accounts.optJSONObject(i);
                    if (a == null) continue;
                    boolean isRun = a.optBoolean("running", false);
                    boolean isPaused = a.optBoolean("paused", false) || a.optBoolean("pause_requested", false);
                    if (isRun) running++;
                    if (isPaused) paused++;

                    String name = a.optString("name", a.optString("serial", "Acct"));
                    if (name.length() > 14) name = name.substring(0, 14);
                    JSONObject stObj = a.optJSONObject("state");
                    String st = stObj != null ? stObj.optString("state", isRun ? "running" : "idle") : "idle";
                    if (isPaused) st = "paused";
                    else if ("standby_waiting_builder".equals(st)) st = "standby";
                    else if ("waiting_attack_cooldown".equals(st)) st = "cooldown";
                    else if ("stopped_full_no_builder".equals(st)) st = "full";
                    else if ("before_battle".equals(st) || "deploy".equals(st) || "search".equals(st)) st = "farming";

                    JSONObject storage = stObj != null ? stObj.optJSONObject("storage") : null;
                    String resStr = "";
                    if (storage != null && (storage.has("gold") || storage.has("elixir"))) {
                        long g = storage.optLong("gold", 0);
                        long e = storage.optLong("elixir", 0);
                        int b = storage.optInt("free_builders", -1);
                        resStr = " · " + formatCompact(g) + "G/" + formatCompact(e) + "E" + (b >= 0 ? " · " + b + "B" : "");
                    }
                    JSONObject stats = a.optJSONObject("stats");
                    int walls = stats != null ? stats.optInt("walls", 0) : 0;
                    String wallStr = walls > 0 ? " · " + walls + "W" : "";
                    String etaStr = "";
                    if (!a.isNull("eta_full_minutes")) {
                        int eta = a.optInt("eta_full_minutes", -1);
                        if (eta == 0) etaStr = " · Full";
                        else if (eta > 0) etaStr = " · ~" + eta + "m";
                    }
                    String formatted = name + ": " + st + resStr + wallStr + etaStr;
                    if (i < 2) lines[i] = formatted;
                }
            }
            snap.runningCount = running;
            snap.pausedCount = paused;
            snap.anyRunning = running > 0;
            snap.allPaused = running > 0 && paused >= running;
            if (running == 0) snap.badge = "Idle";
            else if (snap.allPaused) snap.badge = "Paused";
            else snap.badge = running + " Active";
            snap.line1 = lines[0];
            snap.line2 = lines[1];
            saveSnapshot(ctx, snap);
            return snap;
        } catch (Exception ignored) {
            saveSnapshot(ctx, snap);
            return snap;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static boolean sendActionAll(Context ctx, String action) {
        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) return false;

        HttpURLConnection conn = null;
        try {
            URL url = new URL(base + "/api/action");
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(6500);
            conn.setReadTimeout(6500);
            conn.setRequestMethod("POST");
            conn.setDoOutput(true);
            conn.setRequestProperty("Cookie", cookie);
            conn.setRequestProperty("Origin", base);
            conn.setRequestProperty("Content-Type", "application/json");
            byte[] body = ("{\"serial\":\"all\",\"action\":\"" + action + "\"}").getBytes("UTF-8");
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }
            int code = conn.getResponseCode();
            return code >= 200 && code < 300;
        } catch (Exception ignored) {
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static JSONObject fetchApkVersion(Context ctx) {
        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) return null;
        HttpURLConnection conn = null;
        try {
            URL url = new URL(base + "/api/apk/version");
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(5000);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("Cookie", cookie);
            if (conn.getResponseCode() != 200) return null;
            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
            }
            return new JSONObject(sb.toString());
        } catch (Exception ignored) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static Bitmap fetchCaptureBitmap(Context ctx, String serial, String file) {
        if (serial == null || serial.isEmpty() || file == null || file.isEmpty()) return null;
        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) return null;
        HttpURLConnection conn = null;
        try {
            String q = base + "/api/capture-file?serial=" + URLEncoder.encode(serial, "UTF-8")
                + "&file=" + URLEncoder.encode(file, "UTF-8");
            conn = (HttpURLConnection) new URL(q).openConnection();
            conn.setConnectTimeout(6000);
            conn.setReadTimeout(6000);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("Cookie", cookie);
            if (conn.getResponseCode() != 200) return null;
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inSampleSize = 2;
            try (InputStream is = conn.getInputStream()) {
                return BitmapFactory.decodeStream(is, null, opts);
            }
        } catch (Exception ignored) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private static void saveSnapshot(Context ctx, StatusSnapshot snap) {
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SUMMARY_STATUS, snap.badge)
            .putString(KEY_SUMMARY_LINE1, snap.line1)
            .putString(KEY_SUMMARY_LINE2, snap.line2)
            .putBoolean(KEY_ANY_RUNNING, snap.anyRunning)
            .putBoolean(KEY_ALL_PAUSED, snap.allPaused)
            .apply();
    }
}
