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
import java.text.SimpleDateFormat;
import java.util.Date;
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
    public static final String KEY_SUMMARY_UPDATED = "summary_updated";
    public static final String KEY_ANY_RUNNING = "summary_any_running";
    public static final String KEY_ALL_PAUSED = "summary_all_paused";
    public static final String KEY_WIDGET_ACCOUNTS = "widget_accounts_json";
    public static final String KEY_WOL_MAC = "wol_mac";
    public static final String KEY_WOL_BROADCAST = "wol_broadcast";
    public static final String KEY_WOL_WEBHOOK = "wol_webhook";
    public static final String KEY_SYNC_URL = "cf_sync_url";
    public static final String KEY_SYNC_SECRET = "cf_sync_secret";
    public static final String KEY_PC_ID = "pc_registry_id";
    public static final String KEY_HOST_ID = "pc_host_id";
    private static volatile String activeLanBase = "";

    public static void setActiveLanBase(String url) {
        String clean = (url == null) ? "" : url.trim();
        while (clean.endsWith("/")) clean = clean.substring(0, clean.length() - 1);
        activeLanBase = clean;
    }

    public static String getActiveLanBase() {
        return activeLanBase;
    }

    /**
     * Unauthenticated identity probe against GET <baseUrl>/api/health (sends ZERO cookies).
     */
    public static JSONObject fetchHealthIdentity(String baseUrl) {
        if (baseUrl == null || !baseUrl.startsWith("http")) return null;
        String clean = baseUrl.trim();
        while (clean.endsWith("/")) clean = clean.substring(0, clean.length() - 1);
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(clean + "/api/health").openConnection();
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(5000);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("User-Agent", "FarmBot6/6.0");
            if (conn.getResponseCode() != 200) return null;
            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
            }
            JSONObject j = new JSONObject(sb.toString());
            return j.optBoolean("ok", false) ? j : null;
        } catch (Exception ignored) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /**
     * Strictly verify that candidateUrl belongs to the SAME paired PC before copying session cookies.
     */
    public static boolean verifySamePcHost(Context ctx, String candidateUrl) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String expectedHostId = prefs.getString(KEY_HOST_ID, "").trim();
        String expectedPcId = prefs.getString(KEY_PC_ID, "").trim();
        if (expectedHostId.isEmpty() && expectedPcId.isEmpty()) {
            return false;
        }
        JSONObject health = fetchHealthIdentity(candidateUrl);
        if (health == null) return false;
        String gotHostId = health.optString("host_id", "").trim();
        String gotPcId = health.optString("pc_id", "").trim();
        if (!expectedHostId.isEmpty()) {
            return !gotHostId.isEmpty() && expectedHostId.equals(gotHostId);
        }
        return !gotPcId.isEmpty() && expectedPcId.equalsIgnoreCase(gotPcId);
    }

    /**
     * Fast (<350ms) zero-Cloudflare LAN/Hotspot discovery via UDP port 8766 broadcast + cached LAN fallback.
     * Finds the exact same paired PC (verified by host_id/pc_id) even when Android hotspot randomizes its 10.x.y.z
     * subnet or Cloudflare Quick Tunnel returns 530!
     */
    public static String discoverLanHost(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String expectedHostId = prefs.getString(KEY_HOST_ID, "").trim();
        String expectedPcId = prefs.getString(KEY_PC_ID, "").trim();
        if (expectedHostId.isEmpty() && expectedPcId.isEmpty()) {
            return null;
        }
        // 1. Try cached LAN URL first (takes ~5ms on same subnet)
        String cachedLan = prefs.getString("last_lan_url", "").trim();
        if (cachedLan.startsWith("http://") && verifySamePcHost(ctx, cachedLan)) {
            setActiveLanBase(cachedLan);
            return cachedLan;
        }
        // 2. UDP 8766 subnet + global broadcast (works across randomized Android hotspot subnets in ~5-50ms!)
        java.net.DatagramSocket sock = null;
        try {
            sock = new java.net.DatagramSocket();
            sock.setBroadcast(true);
            sock.setSoTimeout(320);
            byte[] probe = "FB_DISCOVER".getBytes("UTF-8");
            java.util.Set<String> bcasts = new java.util.LinkedHashSet<>();
            bcasts.add("255.255.255.255");
            try {
                java.util.Enumeration<java.net.NetworkInterface> nics = java.net.NetworkInterface.getNetworkInterfaces();
                while (nics != null && nics.hasMoreElements()) {
                    java.net.NetworkInterface nic = nics.nextElement();
                    if (!nic.isUp() || nic.isLoopback()) continue;
                    for (java.net.InterfaceAddress ia : nic.getInterfaceAddresses()) {
                        java.net.InetAddress bc = ia.getBroadcast();
                        if (bc instanceof java.net.Inet4Address) {
                            bcasts.add(bc.getHostAddress());
                        }
                    }
                }
            } catch (Exception ignored) {}
            for (String b : bcasts) {
                try {
                    java.net.InetAddress dst = java.net.InetAddress.getByName(b);
                    sock.send(new java.net.DatagramPacket(probe, probe.length, dst, 8766));
                } catch (Exception ignored) {}
            }
            byte[] buf = new byte[2048];
            long deadline = System.currentTimeMillis() + 450L;
            while (System.currentTimeMillis() < deadline) {
                java.net.DatagramPacket dp = new java.net.DatagramPacket(buf, buf.length);
                try {
                    sock.receive(dp);
                } catch (java.net.SocketTimeoutException te) {
                    break;
                }
                String txt = new String(dp.getData(), 0, dp.getLength(), "UTF-8").trim();
                if (!txt.startsWith("{")) continue;
                try {
                    JSONObject j = new JSONObject(txt);
                    if (!j.optBoolean("ok", false)) continue;
                    String gotHostId = j.optString("host_id", "").trim();
                    String gotPcId = j.optString("pc_id", "").trim();
                    boolean match = !expectedHostId.isEmpty()
                        ? expectedHostId.equals(gotHostId)
                        : (!expectedPcId.isEmpty() && expectedPcId.equalsIgnoreCase(gotPcId));
                    if (!match) continue;
                    int port = j.optInt("port", 8765);
                    String senderIp = dp.getAddress() != null ? dp.getAddress().getHostAddress() : "";
                    java.util.List<String> cands = new java.util.ArrayList<>();
                    if (!senderIp.isEmpty()) cands.add("http://" + senderIp + ":" + port);
                    org.json.JSONArray arr = j.optJSONArray("lan_urls");
                    if (arr != null) {
                        for (int i = 0; i < arr.length(); i++) {
                            String u = arr.optString(i, "").trim();
                            if (u.startsWith("http://") && !cands.contains(u)) cands.add(u);
                        }
                    }
                    for (String cand : cands) {
                        if (verifySamePcHost(ctx, cand)) {
                            setActiveLanBase(cand);
                            prefs.edit().putString("last_lan_url", cand).apply();
                            return cand;
                        }
                    }
                } catch (Exception ignored) {}
            }
        } catch (Exception ignored) {
        } finally {
            if (sock != null) {
                try { sock.close(); } catch (Exception ignored) {}
            }
        }
        return null;
    }

    /**
     * Queries the multi-PC Cloudflare Worker registry (/pcs) for the SAME paired PC's refreshed
     * trycloudflare.com URL and verifies its /api/health identity (host_id/pc_id) before updating KEY_URL.
     * Never selects another PC when multiple PCs are registered.
     */
    public static String resolveLatestUrl(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String expectedHostId = prefs.getString(KEY_HOST_ID, "").trim();
        String expectedPcId = prefs.getString(KEY_PC_ID, "").trim();
        if (expectedHostId.isEmpty() && expectedPcId.isEmpty()) {
            return null;
        }
        java.util.List<SystemPc> pcs = fetchSystemPcs(ctx);
        if (pcs == null || pcs.isEmpty()) return null;

        // Build prioritized deduplicated candidate list so a dead/stale legacy pc_id entry
        // (e.g. offline "desktop-qcuv1lt") NEVER shadows the live "desktop-qcuv1lt-<host8>" entry!
        java.util.List<SystemPc> ordered = new java.util.ArrayList<>();
        java.util.Set<String> seenUrls = new java.util.HashSet<>();
        String legacyPrefix = expectedPcId.isEmpty() ? "" : (expectedPcId.toLowerCase(Locale.US) + "-");

        // Pass 1: online + matching host_id in directory metadata
        if (!expectedHostId.isEmpty()) {
            for (SystemPc pc : pcs) {
                if (pc != null && pc.online && pc.url != null && expectedHostId.equals(pc.hostId) && seenUrls.add(pc.url)) {
                    ordered.add(pc);
                }
            }
        }
        // Pass 2: online + exact expectedPcId
        if (!expectedPcId.isEmpty()) {
            for (SystemPc pc : pcs) {
                if (pc != null && pc.online && pc.url != null && pc.id != null
                        && expectedPcId.equalsIgnoreCase(pc.id.trim()) && seenUrls.add(pc.url)) {
                    ordered.add(pc);
                }
            }
        }
        // Pass 3: online + legacy pc_id prefix migration (<old_slug>-<host8>)
        if (!legacyPrefix.isEmpty()) {
            for (SystemPc pc : pcs) {
                if (pc != null && pc.online && pc.url != null && pc.id != null
                        && pc.id.trim().toLowerCase(Locale.US).startsWith(legacyPrefix) && seenUrls.add(pc.url)) {
                    ordered.add(pc);
                }
            }
        }
        // Pass 4: any other online PC when we know cryptographic host_id (handles PC renames / ID changes)
        if (!expectedHostId.isEmpty()) {
            for (SystemPc pc : pcs) {
                if (pc != null && pc.online && pc.url != null && seenUrls.add(pc.url)) {
                    ordered.add(pc);
                }
            }
        }
        // Pass 5: offline fallback if directory TTL briefly expired while tunnel is actually alive
        for (SystemPc pc : pcs) {
            if (pc == null || pc.url == null || !seenUrls.add(pc.url)) continue;
            boolean idMatch = (!expectedHostId.isEmpty() && expectedHostId.equals(pc.hostId))
                || (!expectedPcId.isEmpty() && pc.id != null && (
                    expectedPcId.equalsIgnoreCase(pc.id.trim())
                    || pc.id.trim().toLowerCase(Locale.US).startsWith(legacyPrefix)));
            if (idMatch || !expectedHostId.isEmpty()) {
                ordered.add(pc);
            }
        }

        // Probe candidates UNAUTHENTICATED (/api/health only, ZERO cookies) until exact identity matches!
        for (SystemPc pc : ordered) {
            String fresh = pc.url.trim();
            while (fresh.endsWith("/")) fresh = fresh.substring(0, fresh.length() - 1);
            if (!fresh.startsWith("https://")) continue;
            JSONObject h = fetchHealthIdentity(fresh);
            if (h == null) continue;
            String gotHostId = h.optString("host_id", "").trim();
            String gotPcId = h.optString("pc_id", "").trim();
            boolean matched;
            if (!expectedHostId.isEmpty()) {
                matched = !gotHostId.isEmpty() && expectedHostId.equals(gotHostId);
            } else {
                matched = !gotPcId.isEmpty() && (
                    expectedPcId.equalsIgnoreCase(gotPcId)
                    || gotPcId.toLowerCase(Locale.US).startsWith(legacyPrefix)
                );
            }
            if (!matched) continue;

            SharedPreferences.Editor ed = prefs.edit();
            if (!gotHostId.isEmpty() && !gotHostId.equals(expectedHostId)) {
                ed.putString(KEY_HOST_ID, gotHostId);
            }
            if (!gotPcId.isEmpty() && !gotPcId.equalsIgnoreCase(expectedPcId)) {
                ed.putString(KEY_PC_ID, gotPcId);
            }
            String current = getCleanBaseUrl(ctx);
            if (!fresh.equalsIgnoreCase(current)) {
                ed.putString(KEY_URL, fresh);
            }
            ed.apply();
            return fresh;
        }
        return null;
    }

    public static class StatusSnapshot {
        public boolean online;
        public boolean anyRunning;
        public boolean allPaused;
        public int runningCount;
        public int pausedCount;
        public String badge;
        public String line1;
        public String line2;
        public String updatedTime;
        public String widgetAccountsJson;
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
            return String.format(Locale.US, "%.1fK", n / 1_000.0);
        }
        return String.valueOf(n);
    }

    private static String prettyState(String raw, boolean isRun, boolean isPaused, boolean isPending) {
        if (isPending) return "Verify";
        if (isPaused) return "Paused";
        if (raw == null || raw.isEmpty()) return isRun ? "Running" : "Idle";
        String s = raw.toLowerCase(Locale.US);
        if (s.equals("before_battle") || s.equals("deploy") || s.equals("search") || s.equals("battle_wait") || s.equals("return_home")) return "Farming";
        if (s.equals("standby_waiting_builder")) return "Standby";
        if (s.equals("waiting_attack_cooldown")) return "Cooldown";
        if (s.equals("stopped_full_no_builder")) return "Full";
        if (s.equals("quiet_hours_wait")) return "Quiet";
        if (s.equals("human_break_wait")) return "Break";
        if (s.contains("error") || s.contains("other_device")) return "Error";
        if (s.equals("home") || s.equals("starting") || s.equals("cycle_complete")) return isRun ? "Active" : "Idle";
        if (s.contains("wall")) return "Walls";
        String clean = raw.replace('_', ' ');
        return clean.length() > 12 ? clean.substring(0, 12) : clean;
    }

    private static String stateKind(String label, boolean isRun, boolean isPaused, boolean isPending, boolean hasErr) {
        if (isPending || hasErr || "Error".equals(label) || "Full".equals(label)) return "red";
        if (isPaused || "Standby".equals(label) || "Cooldown".equals(label) || "Quiet".equals(label) || "Break".equals(label)) return "amber";
        if (isRun) return "green";
        return "muted";
    }

    public static final String DEFAULT_SYSTEM_SYNC_URL = "https://farmbot6-sync.zodiaczeen.workers.dev";
    public static final String CLOUD_APK_META_URL = "https://github.com/zodiaczeen/farmbot5/releases/download/apk-latest/FarmBot5.apk.json";
    public static final String CLOUD_APK_DOWNLOAD_URL = "https://github.com/zodiaczeen/farmbot5/releases/download/apk-latest/FarmBot5.apk";
    public static final String CLOUD_APK_META_FALLBACK_URL = "https://raw.githubusercontent.com/zodiaczeen/farmbot5/v6-native/FarmBot5/FarmBot5.apk.json";

    public static class SystemPc {
        public String id;
        public String hostId;
        public String name;
        public String owner;
        public String url;
        public long updatedAt;
        public boolean online;
    }

    public static java.util.List<SystemPc> fetchSystemPcs(Context ctx) {
        java.util.List<SystemPc> out = new java.util.ArrayList<>();
        SharedPreferences p = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String su = p.getString(KEY_SYNC_URL, "").trim();
        String sk = p.getString(KEY_SYNC_SECRET, "").trim();
        if (su.isEmpty()) su = DEFAULT_SYSTEM_SYNC_URL;
        if (sk.isEmpty()) return out;
        while (su.endsWith("/")) su = su.substring(0, su.length() - 1);
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(su + "/pcs").openConnection();
            conn.setConnectTimeout(6000);
            conn.setReadTimeout(8000);
            conn.setRequestProperty("Authorization", "Bearer " + sk);
            conn.setRequestProperty("Accept", "application/json");
            if (conn.getResponseCode() == 200) {
                StringBuilder sb = new StringBuilder();
                try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                    String ln;
                    while ((ln = br.readLine()) != null) sb.append(ln);
                }
                String body = sb.toString();
                JSONObject j = new JSONObject(body);
                JSONArray arr = j.optJSONArray("pcs");
                if (arr != null) {
                    for (int i = 0; i < arr.length(); i++) {
                        JSONObject o = arr.optJSONObject(i);
                        if (o == null) continue;
                        String u = o.optString("url", "").trim();
                        if (!u.startsWith("https://")) continue;
                        SystemPc pc = new SystemPc();
                        pc.id = o.optString("id", "pc-" + i);
                        pc.hostId = o.optString("host_id", "").trim();
                        pc.name = o.optString("name", "FarmBot PC");
                        pc.owner = o.optString("owner", "");
                        pc.url = u;
                        pc.updatedAt = o.optLong("updated_at", 0L);
                        pc.online = o.optBoolean("online", false);
                        out.add(pc);
                    }
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (conn != null) conn.disconnect();
        }
        return out;
    }

    public static StatusSnapshot fetchStatus(Context ctx) {
        StatusSnapshot snap = new StatusSnapshot();
        snap.online = false;
        snap.badge = "Offline";
        snap.line1 = "PC unreachable · Check Cloudflare Tunnel";
        snap.line2 = "";
        snap.updatedTime = new SimpleDateFormat("HH:mm", Locale.US).format(new Date());
        snap.widgetAccountsJson = "[]";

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
            JSONObject wolObj = root.optJSONObject("wol");
            if (wolObj != null) {
                String wMac = wolObj.optString("mac", "");
                String wBc = wolObj.optString("broadcast", "");
                if (!wMac.isEmpty()) {
                    SharedPreferences.Editor wed = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit();
                    wed.putString(KEY_WOL_MAC, wMac);
                    if (!wBc.isEmpty()) wed.putString(KEY_WOL_BROADCAST, wBc);
                    wed.apply();
                }
            }
            JSONObject syncObj = root.optJSONObject("cf_sync");
            String rHostId = root.optString("host_id", "").trim();
            String rPcId = root.optString("pc_id", "").trim();
            SharedPreferences.Editor idEd = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit();
            boolean idDirty = false;
            if (!rHostId.isEmpty()) { idEd.putString(KEY_HOST_ID, rHostId); idDirty = true; }
            if (!rPcId.isEmpty()) { idEd.putString(KEY_PC_ID, rPcId); idDirty = true; }
            if (syncObj != null) {
                String sUrl = syncObj.optString("url", "");
                String sSec = syncObj.optString("secret", "");
                if (!sUrl.isEmpty() && !sSec.isEmpty()) {
                    idEd.putString(KEY_SYNC_URL, sUrl);
                    idEd.putString(KEY_SYNC_SECRET, sSec);
                    idDirty = true;
                }
            }
            if (idDirty) idEd.apply();
            JSONArray accounts = root.optJSONArray("accounts");
            snap.online = true;
            int running = 0;
            int paused = 0;
            String[] lines = new String[]{"No accounts", ""};
            JSONArray widgetArr = new JSONArray();

            if (accounts != null) {
                for (int i = 0; i < accounts.length(); i++) {
                    JSONObject a = accounts.optJSONObject(i);
                    if (a == null) continue;
                    boolean isRun = a.optBoolean("running", false);
                    boolean isPaused = a.optBoolean("paused", false) || a.optBoolean("pause_requested", false);
                    boolean isPending = a.optBoolean("pending", false);
                    if (isRun) running++;
                    if (isPaused) paused++;

                    String name = a.optString("name", a.optString("serial", "Acct"));
                    JSONObject stObj = a.optJSONObject("state");
                    String rawSt = stObj != null ? stObj.optString("state", isRun ? "running" : "idle") : "idle";
                    boolean hasErr = !a.optString("error", "").isEmpty() || (stObj != null && !stObj.optString("error", "").isEmpty());
                    String stLabel = prettyState(rawSt, isRun, isPaused, isPending);
                    String stKind = stateKind(stLabel, isRun, isPaused, isPending, hasErr);

                    JSONObject storage = stObj != null ? stObj.optJSONObject("storage") : null;
                    JSONObject curStats = a.optJSONObject("current");
                    if (curStats == null) curStats = a.optJSONObject("stats");

                    String goldText = "G —";
                    String elixirText = "E —";
                    String darkText = "DE —";
                    int goldPct = 0;
                    int elixirPct = 0;
                    StringBuilder meta = new StringBuilder();

                    if (storage != null && (storage.has("gold") || storage.has("elixir"))) {
                        long g = storage.optLong("gold", 0);
                        long gc = storage.optLong("gold_capacity", 0);
                        long e = storage.optLong("elixir", 0);
                        long ec = storage.optLong("elixir_capacity", 0);
                        int b = storage.optInt("free_builders", -1);
                        goldText = "G " + formatCompact(g);
                        elixirText = "E " + formatCompact(e);
                        if (gc > 0) goldPct = (int) Math.min(100, Math.max(0, Math.round(g * 100.0 / gc)));
                        if (ec > 0) elixirPct = (int) Math.min(100, Math.max(0, Math.round(e * 100.0 / ec)));
                        if (b >= 0) meta.append(b).append("B");
                    }

                    if (storage != null && storage.has("dark_elixir")) {
                        darkText = "DE " + formatCompact(storage.optLong("dark_elixir", 0));
                    } else if (curStats != null) {
                        long deLoot = curStats.optLong("loot_dark_elixir", 0) + curStats.optLong("bonus_dark_elixir", 0);
                        darkText = deLoot > 0 ? ("DE +" + formatCompact(deLoot)) : "DE 0";
                    }

                    int walls = curStats != null ? curStats.optInt("walls", 0) : 0;
                    if (walls > 0) {
                        if (meta.length() > 0) meta.append(" · ");
                        meta.append(walls).append("W");
                    }

                    String etaStr = "";
                    if (!a.isNull("eta_full_minutes")) {
                        int eta = a.optInt("eta_full_minutes", -1);
                        if (eta == 0) etaStr = "Full";
                        else if (eta > 0) etaStr = "~" + eta + "m";
                    }
                    if (!etaStr.isEmpty()) {
                        if (meta.length() > 0) meta.append(" · ");
                        meta.append(etaStr);
                    }

                    if (i < 2) {
                        String shortName = name.length() > 14 ? name.substring(0, 14) : name;
                        lines[i] = shortName + ": " + stLabel + " · " + goldText + " / " + elixirText + " / " + darkText
                            + (meta.length() > 0 ? " · " + meta : "");

                        JSONObject wc = new JSONObject();
                        wc.put("name", name);
                        wc.put("state", stLabel);
                        wc.put("kind", stKind);
                        wc.put("gold", goldText);
                        wc.put("elixir", elixirText);
                        wc.put("dark", darkText);
                        wc.put("gold_pct", goldPct);
                        wc.put("elixir_pct", elixirPct);
                        wc.put("meta", meta.toString());
                        widgetArr.put(wc);
                    }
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
            snap.widgetAccountsJson = widgetArr.toString();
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

    /**
     * Opens an HTTP(S) GET connection following cross-host redirects (required for GitHub Release CDN).
     * Never forwards cookies across a redirect to another host.
     */
    public static HttpURLConnection openGetFollowingRedirects(String urlStr, String cookie, int connectMs, int readMs) throws Exception {
        String cur = urlStr;
        String origHost = "";
        try { origHost = new URL(urlStr).getHost(); } catch (Exception ignored) {}
        for (int hop = 0; hop < 6; hop++) {
            URL u = new URL(cur);
            HttpURLConnection conn = (HttpURLConnection) u.openConnection();
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(connectMs);
            conn.setReadTimeout(readMs);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("User-Agent", "FarmBot5-Android");
            if (cookie != null && !cookie.isEmpty() && origHost.equalsIgnoreCase(u.getHost())) {
                conn.setRequestProperty("Cookie", cookie);
            }
            int code = conn.getResponseCode();
            if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                String loc = conn.getHeaderField("Location");
                conn.disconnect();
                if (loc == null || loc.isEmpty()) {
                    throw new java.io.IOException("Empty redirect from " + cur);
                }
                cur = new URL(u, loc).toString();
                continue;
            }
            return conn;
        }
        throw new java.io.IOException("Too many redirects");
    }

    private static JSONObject fetchCloudApkVersion() {
        String[] metaUrls = new String[]{CLOUD_APK_META_URL, CLOUD_APK_META_FALLBACK_URL};
        for (String mUrl : metaUrls) {
            HttpURLConnection conn = null;
            try {
                conn = openGetFollowingRedirects(mUrl, "", 3500, 4500);
                if (conn.getResponseCode() != 200) continue;
                StringBuilder sb = new StringBuilder();
                try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                    String line;
                    while ((line = br.readLine()) != null) sb.append(line);
                }
                JSONObject obj = new JSONObject(sb.toString());
                int vCode = obj.optInt("version_code", 0);
                if (vCode <= 0) continue;
                obj.put("available", true);
                obj.put("download_url", CLOUD_APK_DOWNLOAD_URL);
                obj.put("source", "cloud");
                return obj;
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        }
        return null;
    }

    private static JSONObject fetchApkVersionFromBase(String base, String cookie) {
        if (base == null || base.isEmpty()) return null;
        String clean = base.trim().replaceAll("/+$", "");
        HttpURLConnection conn = null;
        try {
            URL url = new URL(clean + "/api/apk/version");
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(3500);
            conn.setReadTimeout(3500);
            conn.setRequestMethod("GET");
            if (cookie != null && !cookie.isEmpty()) conn.setRequestProperty("Cookie", cookie);
            if (conn.getResponseCode() != 200) return null;
            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
            }
            JSONObject obj = new JSONObject(sb.toString());
            obj.put("download_base", clean);
            obj.put("download_url", clean + "/api/apk/download");
            obj.put("source", "pc");
            return obj;
        } catch (Exception ignored) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /**
     * Standalone app self-updater: queries Cloud CDN and paired PC in PARALLEL (fast on both offline-LAN and internet-only!)
     * and returns whichever verified build has the highest version_code.
     */
    public static JSONObject fetchApkVersion(Context ctx) {
        final String base = getCleanBaseUrl(ctx);
        final String cookie = getCookie(ctx);
        java.util.concurrent.ExecutorService pool = java.util.concurrent.Executors.newFixedThreadPool(2);
        java.util.concurrent.Future<JSONObject> cloudFut = pool.submit(FarmBotApi::fetchCloudApkVersion);
        java.util.concurrent.Future<JSONObject> pcFut = !base.isEmpty()
            ? pool.submit(() -> fetchApkVersionFromBase(base, cookie))
            : null;
        JSONObject best = null;
        int bestCode = -1;
        try {
            JSONObject cloud = cloudFut.get(5500, java.util.concurrent.TimeUnit.MILLISECONDS);
            if (cloud != null && cloud.optBoolean("available", false)) {
                best = cloud;
                bestCode = cloud.optInt("version_code", 0);
            }
        } catch (Exception ignored) {}
        if (pcFut != null) {
            try {
                JSONObject cur = pcFut.get(3500, java.util.concurrent.TimeUnit.MILLISECONDS);
                if (cur != null && cur.optBoolean("available", false)) {
                    int code = cur.optInt("version_code", 0);
                    if (code > bestCode) {
                        best = cur;
                        bestCode = code;
                    }
                }
            } catch (Exception ignored) {}
        }
        pool.shutdownNow();

        // Fallback to online PCs in Cloudflare directory ONLY if both Cloud CDN and active PC were unreachable
        if (best == null) {
            java.util.List<SystemPc> pcs = fetchSystemPcs(ctx);
            if (pcs != null) {
                for (SystemPc pc : pcs) {
                    if (pc == null || pc.url == null || !pc.url.startsWith("https://")) continue;
                    if (!base.isEmpty() && pc.url.equalsIgnoreCase(base)) continue;
                    JSONObject cand = fetchApkVersionFromBase(pc.url, "");
                    if (cand != null && cand.optBoolean("available", false)) {
                        int code = cand.optInt("version_code", 0);
                        if (code > bestCode) {
                            best = cand;
                            bestCode = code;
                        }
                    }
                }
            }
        }
        return best;
    }

    private static JSONObject getJsonOnBase(String base, String cookie, String path, int connectTimeoutMs) throws Exception {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(base + path);
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(connectTimeoutMs);
            conn.setReadTimeout(15000);
            conn.setRequestMethod("GET");
            conn.setRequestProperty("Cookie", cookie);
            int code = conn.getResponseCode();
            InputStream is = (code >= 200 && code < 300) ? conn.getInputStream() : conn.getErrorStream();
            StringBuilder sb = new StringBuilder();
            if (is != null) {
                try (BufferedReader br = new BufferedReader(new InputStreamReader(is, "UTF-8"))) {
                    String line;
                    while ((line = br.readLine()) != null) sb.append(line);
                }
            }
            if (code != 200) {
                throw new java.io.IOException("HTTP " + code + ": " + sb.toString());
            }
            return new JSONObject(sb.toString());
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static JSONObject getJson(Context ctx, String path) throws Exception {
        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) {
            throw new IllegalStateException("Not paired with PC");
        }
        String lan = activeLanBase;
        if (lan != null && !lan.isEmpty() && !lan.equals(base)) {
            try {
                return getJsonOnBase(lan, cookie, path, 2500);
            } catch (Exception ignored) {}
        }
        return getJsonOnBase(base, cookie, path, 8000);
    }

    private static JSONObject postJsonOnBase(String base, String cookie, String pathAndQuery, JSONObject body, int connectTimeoutMs) throws Exception {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(base + pathAndQuery).openConnection();
            conn.setConnectTimeout(connectTimeoutMs);
            conn.setReadTimeout(15000);
            conn.setRequestMethod("POST");
            conn.setDoOutput(true);
            conn.setRequestProperty("Cookie", cookie);
            conn.setRequestProperty("Origin", base);
            conn.setRequestProperty("Content-Type", "application/json");
            byte[] payload = (body != null ? body.toString() : "{}").getBytes("UTF-8");
            try (OutputStream os = conn.getOutputStream()) {
                os.write(payload);
            }
            int code = conn.getResponseCode();
            InputStream stream = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
            StringBuilder sb = new StringBuilder();
            if (stream != null) {
                try (BufferedReader br = new BufferedReader(new InputStreamReader(stream, "UTF-8"))) {
                    String ln;
                    while ((ln = br.readLine()) != null) sb.append(ln);
                }
            }
            if (code != 200) throw new java.io.IOException("HTTP " + code + ": " + sb.toString());
            return new JSONObject(sb.toString());
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static JSONObject postJson(Context ctx, String pathAndQuery, JSONObject body) throws Exception {
        String base = getCleanBaseUrl(ctx);
        String cookie = getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) {
            throw new IllegalStateException("Not paired with PC");
        }
        String lan = activeLanBase;
        if (lan != null && !lan.isEmpty() && !lan.equals(base)) {
            try {
                return postJsonOnBase(lan, cookie, pathAndQuery, body, 2500);
            } catch (Exception ignored) {}
        }
        return postJsonOnBase(base, cookie, pathAndQuery, body, 8000);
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
        SharedPreferences.Editor ed = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit();
        ed.putString(KEY_SUMMARY_STATUS, snap.badge);
        ed.putString(KEY_SUMMARY_LINE1, snap.line1);
        ed.putString(KEY_SUMMARY_LINE2, snap.line2);
        ed.putString(KEY_SUMMARY_UPDATED, snap.updatedTime);
        ed.putBoolean(KEY_ANY_RUNNING, snap.anyRunning);
        ed.putBoolean(KEY_ALL_PAUSED, snap.allPaused);
        if (snap.online && snap.widgetAccountsJson != null && !snap.widgetAccountsJson.equals("[]")) {
            ed.putString(KEY_WIDGET_ACCOUNTS, snap.widgetAccountsJson);
        }
        ed.apply();
    }
}
