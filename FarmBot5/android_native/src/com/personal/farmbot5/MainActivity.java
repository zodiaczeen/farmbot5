package com.personal.farmbot5;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.ActivityInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.JavascriptInterface;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.app.Dialog;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

public class MainActivity extends Activity {
    private static final String PREFS_NAME = "farmbot5_prefs";
    private static final String KEY_URL = "pc_url";
    private static final int FILE_CHOOSER_REQ = 1001;
    private static final String KEY_PROFILES_JSON = "pc_profiles_json";
    private static final String KEY_ACTIVE_PROFILE_ID = "active_pc_profile_id";
    private static final String KEY_PHONE_NAME = "my_phone_name";
    private static final String KEY_DEVICE_UUID = "my_device_uuid";
    private static final String ACTION_INSTALL_STATUS = "com.personal.farmbot5.APK_INSTALL_STATUS";

    private static final int BG_DARK = Color.parseColor("#080A10");
    private static final int PANEL_BG = Color.parseColor("#171E2C");
    private static final int PANEL_LINE = Color.parseColor("#2B3448");
    private static final int PURPLE_DEEP = Color.parseColor("#6E56CF");
    private static final int PURPLE_LIGHT = Color.parseColor("#B9A6FF");
    private static final int TEXT_WHITE = Color.parseColor("#F4F5FB");
    private static final int TEXT_MUTED = Color.parseColor("#ABB5CA");
    private static final int STATUS_GREEN = Color.parseColor("#69E0B6");
    private static final int STATUS_RED = Color.parseColor("#FF8895");

    private FrameLayout rootContainer;
    private LinearLayout mainColumn;
    private LinearLayout topBar;
    private LinearLayout updateBanner;
    private TextView updateBannerText;
    private TextView statusLabel;
    private Button pcSwitcherBtn;
    private WebView webView;
    private LinearLayout offlineOverlay;
    private ScrollView setupView;
    private EditText phoneNameInput;
    private LinearLayout setupPcList;
    private TextView setupPcStatusTv;
    private TextView setupReqStatusTv;
    private volatile int accessReqPollGen = 0;
    private volatile String apkDownloadBase = "";
    private volatile String apkDownloadUrl = "";
    private volatile String apkExpectedSha256 = "";
    private volatile String apkUpdateSource = "cloud";
    private EditText urlInput;
    private TextView setupError;
    private FrameLayout fullscreenContainer;
    private FrameLayout sidebarOverlay;
    private LinearLayout sidebarDrawer;
    private LinearLayout sidebarPcList;
    private TextView sidebarStatusTv;
    private long lastBackPressMs = 0L;
    private boolean updateChecked = false;
    private long pendingUpdateDownloadId = -1L;
    private BroadcastReceiver downloadCompleteReceiver;

    private View customView;
    private WebChromeClient.CustomViewCallback customViewCallback;
    private ValueCallback<Uri[]> filePathCallback;

    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;
    private String currentUrl = "";
    private boolean pageHadError = false;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        rootContainer = new FrameLayout(this);
        rootContainer.setBackgroundColor(BG_DARK);

        mainColumn = new LinearLayout(this);
        mainColumn.setOrientation(LinearLayout.VERTICAL);
        mainColumn.setBackgroundColor(BG_DARK);
        mainColumn.setOnApplyWindowInsetsListener((v, insets) -> {
            v.setPadding(
                insets.getSystemWindowInsetLeft(),
                insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(),
                insets.getSystemWindowInsetBottom()
            );
            return insets;
        });

        buildTopBar();
        buildUpdateBanner();
        buildWebView();
        buildOfflineOverlay();
        buildSetupView();
        buildPcSidebar();

        FrameLayout contentStack = new FrameLayout(this);
        contentStack.addView(webView, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        contentStack.addView(offlineOverlay, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        contentStack.addView(setupView, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        mainColumn.addView(topBar, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        mainColumn.addView(updateBanner, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        mainColumn.addView(contentStack, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        fullscreenContainer = new FrameLayout(this);
        fullscreenContainer.setBackgroundColor(Color.BLACK);
        fullscreenContainer.setVisibility(View.GONE);

        rootContainer.addView(mainColumn, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        rootContainer.addView(fullscreenContainer, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        rootContainer.addView(sidebarOverlay, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(rootContainer);

        registerNetworkAutoReconnect();
        requestNotificationPermissionIfNeeded();
        // Clear any legacy biometric_lock preference so upgraded installs open directly
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().remove(FarmBotApi.KEY_BIOMETRIC).apply();

        if (!handleIncomingIntent(getIntent())) {
            SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
            String saved = prefs.getString(KEY_URL, "");
            if (saved != null && !saved.trim().isEmpty()) {
                urlInput.setText(saved);
                openDashboard(saved);
            } else {
                showSetup(null);
            }
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIncomingIntent(intent);
    }

    private void saveServerUrl(String newBaseUrl) {
        String clean = newBaseUrl == null ? "" : newBaseUrl.trim();
        if (clean.contains("?pair=")) {
            try {
                Uri parsed = Uri.parse(clean);
                if (parsed.getScheme() != null && parsed.getAuthority() != null) {
                    clean = parsed.getScheme() + "://" + parsed.getAuthority();
                }
            } catch (Exception ignored) {}
        }
        while (clean.endsWith("/")) clean = clean.substring(0, clean.length() - 1);
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String prev = prefs.getString(KEY_URL, "");
        if (prev == null) prev = "";
        while (prev.endsWith("/")) prev = prev.substring(0, prev.length() - 1);
        SharedPreferences.Editor ed = prefs.edit().putString(KEY_URL, clean);
        if (!prev.isEmpty() && !prev.equalsIgnoreCase(clean)) {
            // Never carry pairing credentials or alert cursors over to a different server!
            ed.remove(AlertService.KEY_COOKIE)
              .remove(AlertService.KEY_LAST_ALERT_ID)
              .remove(AlertService.KEY_ALERT_EPOCH);
            try { stopService(new Intent(this, AlertService.class)); } catch (Exception ignored) {}
            AlertPollJobService.cancel(this);
        }
        ed.apply();
    }

    private class NativeBridge {
        @JavascriptInterface
        public boolean phoneSound() {
            return getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getBoolean("phone_sound", true);
        }

        @JavascriptInterface
        public void setPhoneSound(boolean enabled) {
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putBoolean("phone_sound", enabled).apply();
        }

        @JavascriptInterface
        public String routeMode() {
            String m = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("route_mode", "auto");
            return (m != null && !m.isEmpty()) ? m : "auto";
        }

        @JavascriptInterface
        public void setRouteMode(String mode) {
            String clean = (mode != null ? mode.trim().toLowerCase() : "auto");
            if (!"lan".equals(clean) && !"wan_direct".equals(clean) && !"azure".equals(clean) && !"cloudflare".equals(clean)) {
                clean = "auto";
            }
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString("route_mode", clean).apply();
        }

        @JavascriptInterface
        public void downloadAndOpenReport(String relPath, String filename) {
            runOnUiThread(() -> downloadAndOpenReportFile(relPath, filename));
        }

        @JavascriptInterface
        public void dashboardState(int state) {
            runOnUiThread(() -> {
                if (pageHadError || statusLabel == null) return;
                String text = state == 1 ? "Live" : state == 2 ? "Slow" :
                    state == 3 ? "Offline" : state == 4 ? "Pair" : "Linking";
                int color = state == 1 ? STATUS_GREEN : state == 3 ? STATUS_RED :
                    state == 2 ? Color.parseColor("#FFCA78") : PURPLE_LIGHT;
                statusLabel.setText("● " + text);
                statusLabel.setTextColor(color);
            });
        }

        @JavascriptInterface
        public void onPaired() {
            runOnUiThread(() -> {
                CookieManager.getInstance().flush();
                syncAlertServiceCookie(currentUrl);
                persistCurrentIntoActiveProfile();
            });
        }

        @JavascriptInterface
        public void openNativeConsole(String target, String quality, int fps) {
            runOnUiThread(() -> launchNativeConsole(target, quality, fps));
        }

        @JavascriptInterface
        public void openGamingConsole(String target, String quality, int fps, int seat) {
            runOnUiThread(() -> launchGamingConsole(target, quality, fps, seat));
        }

        @JavascriptInterface
        public String getDetectedGamepad() {
            try {
                for (int id : android.view.InputDevice.getDeviceIds()) {
                    android.view.InputDevice dev = android.view.InputDevice.getDevice(id);
                    if (dev == null) continue;
                    int src = dev.getSources();
                    boolean isGp = (src & android.view.InputDevice.SOURCE_GAMEPAD) == android.view.InputDevice.SOURCE_GAMEPAD
                        || (src & android.view.InputDevice.SOURCE_JOYSTICK) == android.view.InputDevice.SOURCE_JOYSTICK;
                    if (isGp) {
                        org.json.JSONObject o = new org.json.JSONObject();
                        o.put("type", "physical");
                        o.put("name", dev.getName() != null ? dev.getName() : "Bluetooth Gamepad");
                        return o.toString();
                    }
                }
            } catch (Exception ignored) {}
            return "{\"type\":\"touch_pad\",\"name\":\"On-Screen Xbox Pad\"}";
        }

        @JavascriptInterface
        public void wakePc() {
            runOnUiThread(() -> triggerWakePc());
        }

        @JavascriptInterface
        public void openPhoneVault(String tab) {
            runOnUiThread(() -> launchPhoneVault(tab));
        }

        @JavascriptInterface
        public void copyFromPc(String pcPath, String displayName) {
            runOnUiThread(() -> startQuickCopyFromPc(pcPath, displayName));
        }
    }

    private void launchPhoneVault(String tab) {
        Intent i = new Intent(this, PhoneVaultActivity.class);
        if (tab != null && !tab.isEmpty()) i.putExtra(PhoneVaultActivity.EXTRA_TAB, tab);
        startActivity(i);
    }

    // ==================== INSTAGRAM-STYLE MULTI-PC ACCOUNT SWITCHER ====================

    private org.json.JSONArray loadPcProfiles() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String raw = prefs.getString(KEY_PROFILES_JSON, "");
        try {
            if (raw != null && !raw.isEmpty()) return new org.json.JSONArray(raw);
        } catch (Exception ignored) {}
        org.json.JSONArray arr = new org.json.JSONArray();
        String existingUrl = FarmBotApi.getCleanBaseUrl(this);
        if (!existingUrl.isEmpty()) {
            try {
                org.json.JSONObject p = new org.json.JSONObject();
                p.put("id", "pc_default");
                p.put("name", "My PC");
                p.put("url", existingUrl);
                p.put("cookie", FarmBotApi.getCookie(this));
                p.put("sync_url", prefs.getString(FarmBotApi.KEY_SYNC_URL, ""));
                p.put("sync_secret", prefs.getString(FarmBotApi.KEY_SYNC_SECRET, ""));
                p.put("wol_mac", prefs.getString(FarmBotApi.KEY_WOL_MAC, ""));
                p.put("wol_broadcast", prefs.getString(FarmBotApi.KEY_WOL_BROADCAST, ""));
                p.put("pc_id", prefs.getString(FarmBotApi.KEY_PC_ID, ""));
                p.put("host_id", prefs.getString(FarmBotApi.KEY_HOST_ID, ""));
                arr.put(p);
                prefs.edit().putString(KEY_PROFILES_JSON, arr.toString()).putString(KEY_ACTIVE_PROFILE_ID, "pc_default").apply();
            } catch (Exception ignored) {}
        }
        return arr;
    }

    private void savePcProfiles(org.json.JSONArray arr) {
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_PROFILES_JSON, arr.toString()).apply();
    }

    private String getActivePcName() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String activeId = prefs.getString(KEY_ACTIVE_PROFILE_ID, "");
        org.json.JSONArray arr = loadPcProfiles();
        for (int i = 0; i < arr.length(); i++) {
            org.json.JSONObject p = arr.optJSONObject(i);
            if (p != null && p.optString("id", "").equals(activeId)) {
                return p.optString("name", "My PC");
            }
        }
        if (arr.length() > 0 && arr.optJSONObject(0) != null) {
            return arr.optJSONObject(0).optString("name", "My PC");
        }
        return "My PC";
    }

    private void persistCurrentIntoActiveProfile() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String url = FarmBotApi.getCleanBaseUrl(this);
        if (url.isEmpty()) return;
        String cookie = FarmBotApi.getCookie(this);
        if (cookie.isEmpty()) {
            String wc = CookieManager.getInstance().getCookie(url);
            if (wc != null && wc.contains("fb_session=")) cookie = wc;
        }
        String activeId = prefs.getString(KEY_ACTIVE_PROFILE_ID, "");
        org.json.JSONArray arr = loadPcProfiles();
        org.json.JSONObject target = null;
        for (int i = 0; i < arr.length(); i++) {
            org.json.JSONObject p = arr.optJSONObject(i);
            if (p != null && (p.optString("id", "").equals(activeId) || p.optString("url", "").equalsIgnoreCase(url))) {
                target = p;
                break;
            }
        }
        try {
            if (target == null) {
                target = new org.json.JSONObject();
                String newId = "pc_" + System.currentTimeMillis();
                target.put("id", newId);
                target.put("name", "PC " + (arr.length() + 1));
                arr.put(target);
                prefs.edit().putString(KEY_ACTIVE_PROFILE_ID, newId).apply();
            }
            target.put("url", url);
            target.put("cookie", cookie);
            target.put("sync_url", prefs.getString(FarmBotApi.KEY_SYNC_URL, ""));
            target.put("sync_secret", prefs.getString(FarmBotApi.KEY_SYNC_SECRET, ""));
            target.put("wol_mac", prefs.getString(FarmBotApi.KEY_WOL_MAC, ""));
            target.put("wol_broadcast", prefs.getString(FarmBotApi.KEY_WOL_BROADCAST, ""));
            target.put("pc_id", prefs.getString(FarmBotApi.KEY_PC_ID, target.optString("pc_id", "")));
            target.put("host_id", prefs.getString(FarmBotApi.KEY_HOST_ID, target.optString("host_id", "")));
            savePcProfiles(arr);
            if (pcSwitcherBtn != null) pcSwitcherBtn.setText(target.optString("name", "My PC") + " ▾");
        } catch (Exception ignored) {}
    }

    private void switchToPcProfile(org.json.JSONObject target) {
        if (target == null) return;
        persistCurrentIntoActiveProfile();
        String id = target.optString("id", "");
        String name = target.optString("name", "My PC");
        String url = target.optString("url", "");
        String cookie = target.optString("cookie", "");
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        prefs.edit()
            .putString(KEY_ACTIVE_PROFILE_ID, id)
            .putString(KEY_URL, url)
            .putString(AlertService.KEY_COOKIE, cookie)
            .putString(FarmBotApi.KEY_SYNC_URL, target.optString("sync_url", ""))
            .putString(FarmBotApi.KEY_SYNC_SECRET, target.optString("sync_secret", ""))
            .putString(FarmBotApi.KEY_WOL_MAC, target.optString("wol_mac", ""))
            .putString(FarmBotApi.KEY_WOL_BROADCAST, target.optString("wol_broadcast", ""))
            .putString(FarmBotApi.KEY_PC_ID, target.optString("pc_id", ""))
            .putString(FarmBotApi.KEY_HOST_ID, target.optString("host_id", ""))
            .remove(AlertService.KEY_LAST_ALERT_ID)
            .apply();

        CookieManager cm = CookieManager.getInstance();
        cm.removeAllCookies(null);
        if (!url.isEmpty() && !cookie.isEmpty()) {
            for (String part : cookie.split(";")) {
                String tr = part.trim();
                if (!tr.isEmpty()) cm.setCookie(url, tr + "; Path=/");
            }
        }
        cm.flush();
        if (pcSwitcherBtn != null) pcSwitcherBtn.setText(name + " ▾");
        urlInput.setText(url);
        Toast.makeText(this, "Switched to " + name, Toast.LENGTH_SHORT).show();
        openDashboard(url);
    }

    private void showPcSwitcherDialog() {
        persistCurrentIntoActiveProfile();
        org.json.JSONArray arr = loadPcProfiles();
        String activeId = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString(KEY_ACTIVE_PROFILE_ID, "");
        java.util.List<String> labels = new java.util.ArrayList<>();
        final java.util.List<org.json.JSONObject> profiles = new java.util.ArrayList<>();
        for (int i = 0; i < arr.length(); i++) {
            org.json.JSONObject p = arr.optJSONObject(i);
            if (p == null) continue;
            profiles.add(p);
            boolean act = p.optString("id", "").equals(activeId);
            labels.add((act ? "● " : "○ ") + p.optString("name", "My PC") + (act ? "  (Active)" : ""));
        }
        labels.add("＋ Add / Pair Another PC");
        labels.add("✎ Rename Current PC");
        if (profiles.size() > 1) labels.add("🗑 Remove Current PC");

        new android.app.AlertDialog.Builder(this)
            .setTitle("Switch PC Account")
            .setItems(labels.toArray(new String[0]), (d, which) -> {
                if (which < profiles.size()) {
                    switchToPcProfile(profiles.get(which));
                } else if (which == profiles.size()) {
                    promptAddAnotherPc();
                } else if (which == profiles.size() + 1) {
                    promptRenameCurrentPc();
                } else {
                    removeActivePcProfile();
                }
            })
            .show();
    }

    private void promptAddAnotherPc() {
        persistCurrentIntoActiveProfile();
        EditText nameEt = new EditText(this);
        nameEt.setHint("PC Name (e.g. Sakshi Laptop)");
        EditText urlEt = new EditText(this);
        urlEt.setHint("PC URL (https://....trycloudflare.com)");
        EditText keyEt = new EditText(this);
        keyEt.setHint("Pairing Key or Guest Invite Key (optional)");
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(dp(18), dp(10), dp(18), dp(4));
        box.addView(nameEt);
        box.addView(urlEt);
        box.addView(keyEt);

        new android.app.AlertDialog.Builder(this)
            .setTitle("Add Another PC")
            .setMessage("Tip: You can also scan a PC's QR code with your camera — it auto-adds as a new PC without erasing your existing PCs!")
            .setView(box)
            .setPositiveButton("Connect & Save", (dlg, w) -> {
                String nm = nameEt.getText().toString().trim();
                String rawU = urlEt.getText().toString().trim();
                String k = keyEt.getText().toString().trim();
                String u = rawU;
                // Auto-parse clickable WhatsApp invite link: https://.../?pair=<token>
                if (rawU.contains("?pair=")) {
                    try {
                        Uri parsed = Uri.parse(rawU);
                        String qp = parsed.getQueryParameter("pair");
                        if (qp != null && !qp.trim().isEmpty() && k.isEmpty()) k = qp.trim();
                        u = parsed.getScheme() + "://" + parsed.getAuthority();
                    } catch (Exception ignored) {}
                }
                while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
                if (u.isEmpty()) {
                    Toast.makeText(this, "Enter the PC URL", Toast.LENGTH_SHORT).show();
                    return;
                }
                if (nm.isEmpty()) nm = "PC " + (loadPcProfiles().length() + 1);
                try {
                    org.json.JSONArray arr = loadPcProfiles();
                    org.json.JSONObject p = new org.json.JSONObject();
                    p.put("id", "pc_" + System.currentTimeMillis());
                    p.put("name", nm);
                    p.put("url", u);
                    p.put("cookie", "");
                    p.put("sync_url", "");
                    p.put("sync_secret", "");
                    arr.put(p);
                    savePcProfiles(arr);
                    switchToPcProfile(p);
                    if (!k.isEmpty()) {
                        webView.loadUrl(u + "/?pair=" + Uri.encode(k));
                    }
                } catch (Exception ignored) {}
            })
            .setNegativeButton("Cancel", null)
            .show();
    }

    private void promptRenameCurrentPc() {
        EditText et = new EditText(this);
        et.setText(getActivePcName());
        new android.app.AlertDialog.Builder(this)
            .setTitle("Rename Current PC")
            .setView(et)
            .setPositiveButton("Save", (d, w) -> {
                String nm = et.getText().toString().trim();
                if (nm.isEmpty()) return;
                String activeId = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString(KEY_ACTIVE_PROFILE_ID, "");
                org.json.JSONArray arr = loadPcProfiles();
                for (int i = 0; i < arr.length(); i++) {
                    org.json.JSONObject p = arr.optJSONObject(i);
                    if (p != null && p.optString("id", "").equals(activeId)) {
                        try { p.put("name", nm); } catch (Exception ignored) {}
                        break;
                    }
                }
                savePcProfiles(arr);
                if (pcSwitcherBtn != null) pcSwitcherBtn.setText(nm + " ▾");
            })
            .setNegativeButton("Cancel", null)
            .show();
    }

    private void removeActivePcProfile() {
        String activeId = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString(KEY_ACTIVE_PROFILE_ID, "");
        org.json.JSONArray arr = loadPcProfiles();
        org.json.JSONArray next = new org.json.JSONArray();
        for (int i = 0; i < arr.length(); i++) {
            org.json.JSONObject p = arr.optJSONObject(i);
            if (p != null && !p.optString("id", "").equals(activeId)) next.put(p);
        }
        savePcProfiles(next);
        if (next.length() > 0) switchToPcProfile(next.optJSONObject(0));
    }

    private void startQuickCopyFromPc(String pcPath, String displayName) {
        Toast.makeText(this, "Copying " + displayName + " to Phone Vault...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                java.io.File saved = VaultManager.copyFromPc(MainActivity.this, pcPath, displayName, null);
                runOnUiThread(() -> Toast.makeText(MainActivity.this,
                    "Saved permanently to Phone Vault: " + saved.getName(), Toast.LENGTH_LONG).show());
            } catch (Exception e) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this,
                    "Copy failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
            }
        }, "FarmBot6-BridgeCopy").start();
    }

    private void launchNativeConsole(String target, String quality, int fps) {
        Intent i = new Intent(this, NativeConsoleActivity.class);
        if (target != null && !target.isEmpty()) i.putExtra(NativeConsoleActivity.EXTRA_TARGET, target);
        if (quality != null && !quality.isEmpty()) i.putExtra(NativeConsoleActivity.EXTRA_QUALITY, quality);
        i.putExtra(NativeConsoleActivity.EXTRA_FPS, fps > 0 ? fps : 60);
        startActivity(i);
    }

    private void launchGamingConsole(String target, String quality, int fps, int seat) {
        Intent i = new Intent(this, NativeConsoleActivity.class);
        if (target != null && !target.isEmpty()) i.putExtra(NativeConsoleActivity.EXTRA_TARGET, target);
        if (quality != null && !quality.isEmpty()) i.putExtra(NativeConsoleActivity.EXTRA_QUALITY, quality);
        i.putExtra(NativeConsoleActivity.EXTRA_FPS, fps > 0 ? fps : 60);
        i.putExtra(NativeConsoleActivity.EXTRA_GAMING_MODE, true);
        i.putExtra(NativeConsoleActivity.EXTRA_GAMING_SEAT, seat);
        startActivity(i);
    }

    private volatile boolean resolvingUrl = false;

    private void switchToVerifiedSamePcUrl(String fresh, String statusText) {
        String savedCookie = FarmBotApi.getCookie(MainActivity.this);
        if (!savedCookie.isEmpty()) {
            CookieManager cm = CookieManager.getInstance();
            for (String part : savedCookie.split(";")) {
                String trimmed = part.trim();
                if (!trimmed.isEmpty()) cm.setCookie(fresh, trimmed + "; Path=/");
            }
            cm.flush();
        }
        currentUrl = fresh;
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_URL, fresh).apply();
        urlInput.setText(fresh);
        persistCurrentIntoActiveProfile();
        pageHadError = false;
        offlineOverlay.setVisibility(View.GONE);
        statusLabel.setText("  •  " + statusText);
        statusLabel.setTextColor(fresh.startsWith("http://") ? STATUS_GREEN : PURPLE_LIGHT);
        webView.loadUrl(fresh);
    }

    private void tryResolveAndReconnect(WebView view) {
        if (resolvingUrl) return;
        resolvingUrl = true;
        new Thread(() -> {
            try {
                // 1. Try instant (<350ms) zero-Cloudflare LAN/Hotspot UDP discovery first (unless user forced Cloudflare WS)
                String rMode = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("route_mode", "auto");
                if (!"cloudflare".equals(rMode)) {
                    String lanUrl = FarmBotApi.discoverLanHost(MainActivity.this);
                    if (lanUrl != null && !lanUrl.isEmpty()) {
                        runOnUiThread(() -> switchToVerifiedSamePcUrl(lanUrl, "Direct LAN"));
                        return;
                    }
                }
                // 2. Resolve fresh Cloudflare Quick Tunnel URL from multi-PC Worker & verify same host_id
                String fresh = FarmBotApi.resolveLatestUrl(MainActivity.this);
                boolean verified = (fresh != null && !fresh.isEmpty() && !fresh.equalsIgnoreCase(currentUrl))
                    && FarmBotApi.verifySamePcHost(MainActivity.this, fresh);
                runOnUiThread(() -> {
                    if (verified) {
                        switchToVerifiedSamePcUrl(fresh, "Auto-reconnected");
                        return;
                    }
                    view.postDelayed(() -> {
                        if (pageHadError && !currentUrl.isEmpty() && setupView.getVisibility() != View.VISIBLE) {
                            // Re-run full LAN + Cloudflare resolution instead of hammering a dead URL forever!
                            tryResolveAndReconnect(view);
                        }
                    }, 4000);
                });
            } finally {
                resolvingUrl = false;
            }
        }, "FarmBot6-ResolveUrl").start();
    }

    private void triggerWakePc() {
        Toast.makeText(this, "Sending Wake-on-LAN packet...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            String msg = WakeOnLan.wakePc(this);
            runOnUiThread(() -> {
                Toast.makeText(MainActivity.this, msg, Toast.LENGTH_LONG).show();
                if (!currentUrl.isEmpty() && offlineOverlay.getVisibility() == View.VISIBLE) {
                    webView.postDelayed(() -> {
                        pageHadError = false;
                        offlineOverlay.setVisibility(View.GONE);
                        statusLabel.setText("  •  Waking PC...");
                        statusLabel.setTextColor(PURPLE_LIGHT);
                        webView.loadUrl(currentUrl);
                    }, 6000);
                }
            });
        }, "FarmBot6-WoL").start();
    }

    private void showWolConfigDialog() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(dp(20), dp(14), dp(20), dp(8));

        EditText macIn = new EditText(this);
        macIn.setHint("PC MAC (e.g. AA:BB:CC:DD:EE:FF)");
        macIn.setText(prefs.getString(FarmBotApi.KEY_WOL_MAC, ""));
        box.addView(macIn);

        EditText bcIn = new EditText(this);
        bcIn.setHint("Broadcast IP (default 255.255.255.255)");
        bcIn.setText(prefs.getString(FarmBotApi.KEY_WOL_BROADCAST, "255.255.255.255"));
        box.addView(bcIn);

        EditText hookIn = new EditText(this);
        hookIn.setHint("Optional 5G Remote Wake Webhook URL");
        hookIn.setText(prefs.getString(FarmBotApi.KEY_WOL_WEBHOOK, ""));
        box.addView(hookIn);

        new android.app.AlertDialog.Builder(this)
            .setTitle("Wake-on-LAN Settings")
            .setView(box)
            .setPositiveButton("Save", (d, w) -> {
                prefs.edit()
                    .putString(FarmBotApi.KEY_WOL_MAC, macIn.getText().toString().trim().toUpperCase())
                    .putString(FarmBotApi.KEY_WOL_BROADCAST, bcIn.getText().toString().trim())
                    .putString(FarmBotApi.KEY_WOL_WEBHOOK, hookIn.getText().toString().trim())
                    .apply();
                Toast.makeText(this, "Wake-on-LAN settings saved", Toast.LENGTH_SHORT).show();
            })
            .setNegativeButton("Cancel", null)
            .show();
    }

    private boolean handleIncomingIntent(Intent intent) {
        if (intent == null || intent.getData() == null) return false;
        Uri data = intent.getData();
        if ("farmbot5".equalsIgnoreCase(data.getScheme()) && "connect".equalsIgnoreCase(data.getHost())) {
            String u = data.getQueryParameter("u");
            String k = data.getQueryParameter("k");
            String su = data.getQueryParameter("su");
            String sk = data.getQueryParameter("sk");
            if (u != null && !u.trim().isEmpty()) {
                String cleanBase = u.trim();
                while (cleanBase.endsWith("/")) cleanBase = cleanBase.substring(0, cleanBase.length() - 1);
                persistCurrentIntoActiveProfile();
                // Create or select matching PC profile so scanning another PC never overwrites your existing PC!
                try {
                    org.json.JSONArray arr = loadPcProfiles();
                    String matchedId = "";
                    for (int i = 0; i < arr.length(); i++) {
                        org.json.JSONObject p = arr.optJSONObject(i);
                        if (p != null && cleanBase.equalsIgnoreCase(p.optString("url", ""))) {
                            matchedId = p.optString("id", "");
                            break;
                        }
                    }
                    if (matchedId.isEmpty()) {
                        matchedId = "pc_" + System.currentTimeMillis();
                        org.json.JSONObject np = new org.json.JSONObject();
                        np.put("id", matchedId);
                        np.put("name", "PC " + (arr.length() + 1));
                        np.put("url", cleanBase);
                        np.put("cookie", "");
                        arr.put(np);
                        savePcProfiles(arr);
                    }
                    getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_ACTIVE_PROFILE_ID, matchedId).apply();
                    if (pcSwitcherBtn != null) pcSwitcherBtn.setText(getActivePcName() + " ▾");
                } catch (Exception ignored) {}
                saveServerUrl(cleanBase);
                if (su != null && !su.trim().isEmpty() && sk != null && !sk.trim().isEmpty()) {
                    getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit()
                        .putString(FarmBotApi.KEY_SYNC_URL, su.trim())
                        .putString(FarmBotApi.KEY_SYNC_SECRET, sk.trim())
                        .apply();
                }
                urlInput.setText(cleanBase);
                String target = (k != null && !k.trim().isEmpty())
                    ? cleanBase + "/?pair=" + Uri.encode(k.trim())
                    : cleanBase;
                currentUrl = cleanBase;
                pageHadError = false;
                offlineOverlay.setVisibility(View.GONE);
                setupView.setVisibility(View.GONE);
                statusLabel.setText("  •  Auto-pairing...");
                statusLabel.setTextColor(PURPLE_LIGHT);
                webView.loadUrl(target);
                Toast.makeText(this, "Auto-connecting to PC...", Toast.LENGTH_SHORT).show();
                return true;
            }
        }
        return false;
    }

    private int dp(int value) {
        return (int) TypedValue.applyDimension(
            TypedValue.COMPLEX_UNIT_DIP, value, getResources().getDisplayMetrics());
    }

    private GradientDrawable roundedBox(int fill, int stroke, int radiusDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(fill);
        if (stroke != 0) {
            gd.setStroke(dp(1), stroke);
        }
        gd.setCornerRadius(dp(radiusDp));
        return gd;
    }

    private void buildTopBar() {
        topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        topBar.setBackgroundColor(Color.parseColor("#121827"));
        topBar.setPadding(dp(10), dp(8), dp(10), dp(8));

        // The PC selector also opens the directory. Leave room for long PC names.
        pcSwitcherBtn = makeCompactButton(getActivePcName() + " ▾", Color.parseColor("#1F273A"), PANEL_LINE);
        pcSwitcherBtn.setTypeface(Typeface.DEFAULT_BOLD);
        pcSwitcherBtn.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            openPcSidebar();
        });
        pcSwitcherBtn.setSingleLine(true);
        pcSwitcherBtn.setEllipsize(android.text.TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams pcLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        pcLp.setMarginEnd(dp(6));
        topBar.addView(pcSwitcherBtn, pcLp);

        statusLabel = new TextView(this);
        statusLabel.setText("  •  Setup");
        statusLabel.setTextColor(TEXT_MUTED);
        statusLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        statusLabel.setSingleLine(true);
        statusLabel.setMaxWidth(dp(92));
        statusLabel.setEllipsize(android.text.TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams stLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        stLp.setMarginEnd(dp(6));
        statusLabel.setGravity(Gravity.CENTER);
        statusLabel.setMinHeight(dp(44));
        statusLabel.setMinWidth(dp(48));
        statusLabel.setContentDescription("Connection details");
        statusLabel.setOnClickListener(v -> webView.evaluateJavascript(
            "if (typeof openConnectionPanel === 'function') openConnectionPanel()", null));
        topBar.addView(statusLabel, stLp);

        // Direct one-tap Vault button (works offline anytime!)
        Button vaultBtn = makeCompactButton("Vault", Color.parseColor("#30294B"), PANEL_LINE);
        vaultBtn.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            launchPhoneVault("vault");
        });
        LinearLayout.LayoutParams vLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        vLp.rightMargin = dp(6);
        topBar.addView(vaultBtn, vLp);

        // Clean native overflow menu so topBar NEVER crowds on Pixel 7a!
        Button menuBtn = makeCompactButton("Menu", PURPLE_DEEP, 0);
        menuBtn.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            showDashboardMenu();
        });
        topBar.addView(menuBtn);
        for (Button button : new Button[] {pcSwitcherBtn, vaultBtn, menuBtn}) {
            button.setMinimumHeight(dp(44));
        }
    }

    private void showDashboardMenu() {
        Dialog sheet = new Dialog(this);
        sheet.requestWindowFeature(android.view.Window.FEATURE_NO_TITLE);
        ScrollView scroll = new ScrollView(this);
        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(16), dp(12), dp(16), dp(22));
        body.setBackground(roundedBox(PANEL_BG, PANEL_LINE, 20));
        scroll.addView(body);
        menuHeading(body, "PLAY & STREAM");
        menuAction(body, sheet, 5, "Open console  ·  Ultra 60 FPS");
        menuAction(body, sheet, 11, "Stream settings");
        menuAction(body, sheet, 12, "PC & VM resources");
        menuAction(body, sheet, 13, "Master PDF report (All sessions)");
        menuAction(body, sheet, 9, "Last session report");
        menuAction(body, sheet, 8, "PC files & phone vault");
        menuHeading(body, "CONNECTION");
        menuAction(body, sheet, 3, "Switch PC or change URL");
        menuAction(body, sheet, 10, "Reload dashboard");
        menuAction(body, sheet, 6, "Wake PC");
        menuAction(body, sheet, 7, "Wake-on-LAN settings");
        menuHeading(body, "APP  ·  " + getAppVersionName());
        menuAction(body, sheet, 1, "Check for updates");
        menuAction(body, sheet, 0, "Close");
        sheet.setContentView(scroll);
        sheet.setCanceledOnTouchOutside(true);
        android.view.Window window = sheet.getWindow();
        window.setBackgroundDrawableResource(android.R.color.transparent);
        window.setGravity(Gravity.BOTTOM);
        window.setDimAmount(0.55f);
        sheet.show();
        window.setLayout(Math.min(dp(480), getResources().getDisplayMetrics().widthPixels), ViewGroup.LayoutParams.WRAP_CONTENT);
        scroll.setTranslationY(dp(140));
        scroll.setAlpha(0f);
        scroll.animate().translationY(0).alpha(1f).setDuration(190).start();
    }

    private void menuHeading(LinearLayout body, String text) {
        TextView heading = new TextView(this);
        heading.setText(text);
        heading.setTextSize(12);
        heading.setTextColor(PURPLE_LIGHT);
        heading.setPadding(dp(6), dp(10), 0, dp(4));
        body.addView(heading);
    }

    private void menuAction(LinearLayout body, Dialog sheet, int id, String title) {
        Button action = makeCompactButton(title, id == 5 ? PURPLE_DEEP : Color.parseColor("#22293B"), 0);
        action.setGravity(id == 0 ? Gravity.CENTER : Gravity.START | Gravity.CENTER_VERTICAL);
        action.setTextSize(14);
        action.setPadding(dp(14), dp(6), dp(14), dp(6));
        action.setMinHeight(dp(48));
        action.setMinimumHeight(dp(48));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(4);
        body.addView(action, lp);
        action.setOnClickListener(v -> {
            sheet.dismiss();
            runMenuAction(id);
        });
    }

    private void runMenuAction(int id) {
        if (id == 11 || id == 12) {
            String page = id == 11 ? "settingsHub" : "resources";
            String action = "(function(){const app=document.getElementById('app');" +
                "if(!app||app.hidden||!document.getElementById('" + page + "'))return false;" +
                "if('" + page + "'==='resources' && document.body.classList.contains('guest-restricted'))return null;" +
                "switchPage('" + page + "');return true;})()";
            webView.evaluateJavascript(action, result -> {
                if (!"true".equals(result)) Toast.makeText(this, "null".equals(result) ?
                    "PC resources require admin access" : "Connect to an updated PC to use this page", Toast.LENGTH_SHORT).show();
            });
            return;
        }
        if (id == 10) {
            if (!currentUrl.isEmpty()) {
                pageHadError = false;
                offlineOverlay.setVisibility(View.GONE);
                statusLabel.setText("Linking");
                statusLabel.setTextColor(PURPLE_LIGHT);
                webView.loadUrl(currentUrl);
            }
        } else if (id == 5) {
            launchNativeConsole("monitor:0", "1080u", 60);
        } else if (id == 8) {
            launchPhoneVault("pc");
        } else if (id == 13) {
            downloadAndOpenReportFile("/api/session-reports/master-pdf", "FarmBot-Master-Report.pdf");
        } else if (id == 9) {
            showLatestSessionReportDialog();
        } else if (id == 6) {
            triggerWakePc();
        } else if (id == 7) {
            showWolConfigDialog();
        } else if (id == 1) {
            Toast.makeText(this, "Checking for APK updates...", Toast.LENGTH_SHORT).show();
            checkForApkUpdate(true);
        } else if (id == 3) {
            openPcSidebar();
        }
    }

    private void buildUpdateBanner() {
        updateBanner = new LinearLayout(this);
        updateBanner.setOrientation(LinearLayout.HORIZONTAL);
        updateBanner.setGravity(Gravity.CENTER_VERTICAL);
        updateBanner.setBackgroundColor(Color.parseColor("#30294B"));
        updateBanner.setPadding(dp(12), dp(8), dp(12), dp(8));
        updateBanner.setVisibility(View.GONE);

        updateBannerText = new TextView(this);
        updateBannerText.setText("New FarmBot APK available");
        updateBannerText.setTextColor(TEXT_WHITE);
        updateBannerText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        updateBannerText.setTypeface(Typeface.DEFAULT_BOLD);
        updateBanner.addView(updateBannerText, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        Button installBtn = makeCompactButton("Update Now", PURPLE_DEEP, 0);
        installBtn.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            downloadApkUpdate();
        });
        updateBanner.addView(installBtn);
    }

    private Button makeCompactButton(String text, int bgColor, int strokeColor) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextColor(TEXT_WHITE);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        b.setBackground(roundedBox(bgColor, strokeColor, 8));
        b.setPadding(dp(12), dp(4), dp(12), dp(4));
        b.setMinHeight(0);
        b.setMinimumHeight(dp(32));
        b.setMinWidth(0);
        b.setMinimumWidth(dp(48));
        return b;
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void buildWebView() {
        webView = new WebView(this);
        webView.setBackgroundColor(BG_DARK);

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        s.setBuiltInZoomControls(true);
        s.setDisplayZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);

        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(webView, true);
        webView.addJavascriptInterface(new NativeBridge(), "FarmBotNative");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageCommitVisible(WebView view, String url) {
                super.onPageCommitVisible(view, url);
                if (!pageHadError && url != null && url.startsWith("http")) {
                    offlineOverlay.setVisibility(View.GONE);
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                CookieManager.getInstance().flush();
                if (!pageHadError && url != null && url.startsWith("http")) {
                    offlineOverlay.setVisibility(View.GONE);
                    syncAlertServiceCookie(url);
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame()) {
                    pageHadError = true;
                    offlineOverlay.setVisibility(View.VISIBLE);
                    statusLabel.setText("  •  Reconnecting...");
                    statusLabel.setTextColor(STATUS_RED);
                    tryResolveAndReconnect(view);
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request, android.webkit.WebResourceResponse errorResponse) {
                if (request != null && request.isForMainFrame() && errorResponse != null) {
                    int code = errorResponse.getStatusCode();
                    if (code == 530 || code == 502 || code == 503 || code == 404
                            || (code >= 520 && code <= 526)) {
                        pageHadError = true;
                        offlineOverlay.setVisibility(View.VISIBLE);
                        statusLabel.setText("  •  Refreshing tunnel URL...");
                        statusLabel.setTextColor(PURPLE_LIGHT);
                        tryResolveAndReconnect(view);
                    }
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onShowCustomView(View view, CustomViewCallback callback) {
                if (customView != null) {
                    callback.onCustomViewHidden();
                    return;
                }
                customView = view;
                customViewCallback = callback;
                mainColumn.setVisibility(View.GONE);
                fullscreenContainer.addView(view, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
                fullscreenContainer.setVisibility(View.VISIBLE);
                setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
                enterImmersiveMode();
            }

            @Override
            public void onHideCustomView() {
                exitCustomFullscreen();
            }

            @Override
            public boolean onShowFileChooser(WebView webView, ValueCallback<Uri[]> filePathCallback,
                                             FileChooserParams fileChooserParams) {
                if (MainActivity.this.filePathCallback != null) {
                    MainActivity.this.filePathCallback.onReceiveValue(null);
                }
                MainActivity.this.filePathCallback = filePathCallback;
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType("image/*");
                startActivityForResult(Intent.createChooser(intent, "Select 1920x1080 Screenshot"), FILE_CHOOSER_REQ);
                return true;
            }
        });

        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition,
                                        String mimetype, long contentLength) {
                try {
                    DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                    String cookies = CookieManager.getInstance().getCookie(url);
                    if (cookies != null && !cookies.isEmpty()) {
                        req.addRequestHeader("Cookie", cookies);
                    }
                    req.addRequestHeader("User-Agent", userAgent);
                    String filename = URLUtil.guessFileName(url, contentDisposition, mimetype);
                    if (filename == null || filename.isEmpty()) {
                        filename = "farmbot-events.csv";
                    }
                    req.setTitle(filename);
                    req.setDescription("FarmBot 5 export");
                    req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, filename);
                    DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
                    if (dm != null) {
                        dm.enqueue(req);
                        Toast.makeText(MainActivity.this, "Downloading " + filename + " to Downloads", Toast.LENGTH_LONG).show();
                    }
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Download failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            }
        });
    }

    private void buildSetupView() {
        setupView = new ScrollView(this);
        setupView.setBackgroundColor(BG_DARK);
        setupView.setFillViewport(true);

        LinearLayout outer = new LinearLayout(this);
        outer.setOrientation(LinearLayout.VERTICAL);
        outer.setGravity(Gravity.CENTER_HORIZONTAL);
        outer.setPadding(dp(20), dp(36), dp(20), dp(36));

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(roundedBox(PANEL_BG, PANEL_LINE, 16));
        card.setPadding(dp(20), dp(22), dp(20), dp(22));

        TextView title = new TextView(this);
        title.setText("Connect to a PC");
        title.setTextColor(TEXT_WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(title);

        TextView desc = new TextView(this);
        desc.setText("1. Name your phone  •  2. Tap any PC below to ask the owner for access (they choose permissions & duration).");
        desc.setTextColor(TEXT_MUTED);
        desc.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        desc.setPadding(0, dp(8), 0, dp(14));
        card.addView(desc);

        // STEP 1: Name Your Phone
        TextView nameLbl = new TextView(this);
        nameLbl.setText("1. YOUR PHONE NAME (SHOWN TO PC OWNER)");
        nameLbl.setTextColor(PURPLE_LIGHT);
        nameLbl.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        nameLbl.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(nameLbl);

        phoneNameInput = new EditText(this);
        phoneNameInput.setHint("e.g. Rahul's Phone");
        phoneNameInput.setHintTextColor(Color.parseColor("#6E6285"));
        phoneNameInput.setTextColor(TEXT_WHITE);
        phoneNameInput.setSingleLine(true);
        phoneNameInput.setBackground(roundedBox(Color.parseColor("#110D1B"), Color.parseColor("#4D3B6B"), 10));
        phoneNameInput.setPadding(dp(12), dp(11), dp(12), dp(11));
        String savedPhoneName = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString(KEY_PHONE_NAME, "");
        if (!savedPhoneName.isEmpty()) phoneNameInput.setText(savedPhoneName);
        LinearLayout.LayoutParams pnLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        pnLp.setMargins(0, dp(6), 0, dp(14));
        card.addView(phoneNameInput, pnLp);

        // STEP 2: Available PCs from Cloudflare Directory
        LinearLayout pcHdrRow = new LinearLayout(this);
        pcHdrRow.setOrientation(LinearLayout.HORIZONTAL);
        pcHdrRow.setGravity(Gravity.CENTER_VERTICAL);
        TextView pcLbl = new TextView(this);
        pcLbl.setText("2. AVAILABLE PCS ON CLOUDFLARE");
        pcLbl.setTextColor(PURPLE_LIGHT);
        pcLbl.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        pcLbl.setTypeface(Typeface.DEFAULT_BOLD);
        pcHdrRow.addView(pcLbl, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        Button refPcsBtn = makeCompactButton("↻ Refresh", BG_DARK, PANEL_LINE);
        refPcsBtn.setOnClickListener(v -> refreshSetupPcDirectory());
        pcHdrRow.addView(refPcsBtn);
        card.addView(pcHdrRow);

        setupPcStatusTv = new TextView(this);
        setupPcStatusTv.setText("Checking online PCs...");
        setupPcStatusTv.setTextColor(TEXT_MUTED);
        setupPcStatusTv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        setupPcStatusTv.setPadding(0, dp(6), 0, dp(8));
        card.addView(setupPcStatusTv);

        setupPcList = new LinearLayout(this);
        setupPcList.setOrientation(LinearLayout.VERTICAL);
        card.addView(setupPcList);

        setupReqStatusTv = new TextView(this);
        setupReqStatusTv.setTextColor(STATUS_GREEN);
        setupReqStatusTv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        setupReqStatusTv.setTypeface(Typeface.DEFAULT_BOLD);
        setupReqStatusTv.setPadding(dp(12), dp(10), dp(12), dp(10));
        setupReqStatusTv.setBackground(roundedBox(Color.parseColor("#112922"), Color.parseColor("#1E6B55"), 10));
        setupReqStatusTv.setVisibility(View.GONE);
        LinearLayout.LayoutParams rqLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        rqLp.setMargins(0, dp(6), 0, dp(12));
        card.addView(setupReqStatusTv, rqLp);

        View div = new View(this);
        div.setBackgroundColor(PANEL_LINE);
        LinearLayout.LayoutParams divLp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1));
        divLp.setMargins(0, dp(10), 0, dp(14));
        card.addView(div, divLp);

        TextView lbl = new TextView(this);
        lbl.setText("OR PASTE PC CLOUDFLARE URL / 1-TAP KEY (OWNER)");
        lbl.setTextColor(TEXT_MUTED);
        lbl.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        lbl.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(lbl);

        urlInput = new EditText(this);
        urlInput.setHint("https://xxxx.trycloudflare.com");
        urlInput.setHintTextColor(Color.parseColor("#6E6285"));
        urlInput.setTextColor(TEXT_WHITE);
        urlInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        urlInput.setSingleLine(true);
        urlInput.setBackground(roundedBox(Color.parseColor("#110D1B"), Color.parseColor("#4D3B6B"), 10));
        urlInput.setPadding(dp(12), dp(12), dp(12), dp(12));
        LinearLayout.LayoutParams inLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        inLp.setMargins(0, dp(6), 0, dp(10));
        card.addView(urlInput, inLp);

        setupError = new TextView(this);
        setupError.setTextColor(STATUS_RED);
        setupError.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        setupError.setVisibility(View.GONE);
        setupError.setPadding(0, 0, 0, dp(10));
        card.addView(setupError);

        Button connectBtn = new Button(this);
        connectBtn.setText("Connect to FarmBot");
        connectBtn.setAllCaps(false);
        connectBtn.setTextColor(TEXT_WHITE);
        connectBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        connectBtn.setTypeface(Typeface.DEFAULT_BOLD);
        connectBtn.setBackground(roundedBox(PURPLE_DEEP, 0, 10));
        connectBtn.setPadding(dp(16), dp(13), dp(16), dp(13));
        connectBtn.setOnClickListener(v -> {
            String raw = urlInput.getText().toString().trim();
            if (!raw.startsWith("https://") && !raw.startsWith("http://")) {
                raw = "https://" + raw;
            }
            Uri parsed = Uri.parse(raw);
            if (parsed.getHost() == null || parsed.getHost().isEmpty()) {
                setupError.setText("Enter a valid URL or paste the 1-Tap Magic Link from your PC");
                setupError.setVisibility(View.VISIBLE);
                return;
            }
            // Strip ?pair= when saving permanent base URL, but load full magic link once to auto-pair!
            String baseUrl = parsed.getScheme() + "://" + parsed.getAuthority();
            setupError.setVisibility(View.GONE);
            saveServerUrl(baseUrl);
            currentUrl = baseUrl;
            pageHadError = false;
            setupView.setVisibility(View.GONE);
            statusLabel.setText("  •  Connecting...");
            statusLabel.setTextColor(PURPLE_LIGHT);
            webView.loadUrl(raw);
        });
        card.addView(connectBtn, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        Button standaloneUpdateBtn = makeCompactButton("Check / Update App (v" + getAppVersionName() + ")", Color.parseColor("#1D4E4A"), PANEL_LINE);
        LinearLayout.LayoutParams suLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        suLp.topMargin = dp(10);
        standaloneUpdateBtn.setOnClickListener(v -> {
            Toast.makeText(this, "Checking for latest FarmBot 5 update...", Toast.LENGTH_SHORT).show();
            checkForApkUpdate(true);
        });
        card.addView(standaloneUpdateBtn, suLp);

        if (!currentUrl.isEmpty()) {
            Button backBtn = makeCompactButton("Return to active dashboard", PANEL_BG, PANEL_LINE);
            LinearLayout.LayoutParams bLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            bLp.topMargin = dp(10);
            backBtn.setOnClickListener(v -> setupView.setVisibility(View.GONE));
            card.addView(backBtn, bLp);
        }

        TextView note = new TextView(this);
        note.setText("Supports 1080p full-screen landscape PC control, LDPlayer launch/reboot, worker start/stop/reset, error screenshots, and automatic reconnect whenever internet returns.");
        note.setTextColor(TEXT_MUTED);
        note.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        note.setPadding(0, dp(14), 0, 0);
        card.addView(note);

        LinearLayout.LayoutParams cardLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        outer.addView(card, cardLp);
        setupView.addView(outer);
    }

    private void buildOfflineOverlay() {
        offlineOverlay = new LinearLayout(this);
        offlineOverlay.setOrientation(LinearLayout.VERTICAL);
        offlineOverlay.setGravity(Gravity.CENTER);
        offlineOverlay.setBackgroundColor(BG_DARK);
        offlineOverlay.setPadding(dp(24), dp(24), dp(24), dp(24));
        offlineOverlay.setVisibility(View.GONE);

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(roundedBox(PANEL_BG, PANEL_LINE, 16));
        card.setPadding(dp(22), dp(22), dp(22), dp(22));

        TextView title = new TextView(this);
        title.setText("Cannot reach PC");
        title.setTextColor(TEXT_WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(title);

        TextView body = new TextView(this);
        body.setText("Check that your PC is awake and FarmBot 5 Cloudflare Tunnel is running, or pick another PC from the sidebar.");
        body.setTextColor(TEXT_MUTED);
        body.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        body.setPadding(0, dp(10), 0, dp(18));
        card.addView(body);

        LinearLayout btnRow = new LinearLayout(this);
        btnRow.setOrientation(LinearLayout.HORIZONTAL);

        Button wakeBtn = makeCompactButton("Wake PC", Color.parseColor("#1D6F52"), 0);
        wakeBtn.setOnClickListener(v -> triggerWakePc());
        LinearLayout.LayoutParams wLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        wLp.setMarginEnd(dp(8));
        btnRow.addView(wakeBtn, wLp);

        Button pickBtn = makeCompactButton("Switch PC", PURPLE_DEEP, 0);
        pickBtn.setOnClickListener(v -> openPcSidebar());
        LinearLayout.LayoutParams tsLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        tsLp.setMarginEnd(dp(8));
        btnRow.addView(pickBtn, tsLp);

        Button retryBtn = makeCompactButton("Retry", BG_DARK, PANEL_LINE);
        retryBtn.setOnClickListener(v -> {
            statusLabel.setText("  •  Searching LAN & Cloud...");
            statusLabel.setTextColor(PURPLE_LIGHT);
            tryResolveAndReconnect(webView);
        });
        LinearLayout.LayoutParams rLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        btnRow.addView(retryBtn, rLp);

        card.addView(btnRow);
        offlineOverlay.addView(card, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
    }

    private void buildPcSidebar() {
        sidebarOverlay = new FrameLayout(this);
        sidebarOverlay.setBackgroundColor(Color.parseColor("#A8000000"));
        sidebarOverlay.setVisibility(View.GONE);
        sidebarOverlay.setOnClickListener(v -> closePcSidebar());

        sidebarDrawer = new LinearLayout(this);
        sidebarDrawer.setOrientation(LinearLayout.VERTICAL);
        sidebarDrawer.setBackgroundColor(Color.parseColor("#140F21"));
        sidebarDrawer.setPadding(dp(14), dp(36), dp(14), dp(20));
        sidebarDrawer.setClickable(true);

        LinearLayout head = new LinearLayout(this);
        head.setOrientation(LinearLayout.HORIZONTAL);
        head.setGravity(Gravity.CENTER_VERTICAL);
        TextView hdr = new TextView(this);
        hdr.setText("Available PCs");
        hdr.setTextColor(TEXT_WHITE);
        hdr.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18);
        hdr.setTypeface(Typeface.DEFAULT_BOLD);
        head.addView(hdr, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        Button refBtn = makeCompactButton("↻", PANEL_BG, PANEL_LINE);
        refBtn.setOnClickListener(v -> refreshPcSidebar());
        LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        rlp.rightMargin = dp(6);
        head.addView(refBtn, rlp);

        Button closeBtn = makeCompactButton("✕", PANEL_BG, PANEL_LINE);
        closeBtn.setOnClickListener(v -> closePcSidebar());
        head.addView(closeBtn);
        sidebarDrawer.addView(head);

        sidebarStatusTv = new TextView(this);
        sidebarStatusTv.setText("Select any PC to connect or request access");
        sidebarStatusTv.setTextColor(TEXT_MUTED);
        sidebarStatusTv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        sidebarStatusTv.setPadding(0, dp(6), 0, dp(10));
        sidebarDrawer.addView(sidebarStatusTv);

        ScrollView scroll = new ScrollView(this);
        sidebarPcList = new LinearLayout(this);
        sidebarPcList.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(sidebarPcList);
        sidebarDrawer.addView(scroll, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        Button addBtn = makeCompactButton("+ Add / Enter Custom PC URL", PURPLE_DEEP, 0);
        addBtn.setOnClickListener(v -> {
            closePcSidebar();
            showSetup(null);
        });
        LinearLayout.LayoutParams alp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        alp.topMargin = dp(10);
        sidebarDrawer.addView(addBtn, alp);

        FrameLayout.LayoutParams dlp = new FrameLayout.LayoutParams(dp(290), ViewGroup.LayoutParams.MATCH_PARENT, Gravity.START);
        sidebarOverlay.addView(sidebarDrawer, dlp);
    }

    private void openPcSidebar() {
        if (sidebarOverlay == null) return;
        sidebarOverlay.setVisibility(View.VISIBLE);
        refreshPcSidebar();
    }

    private void closePcSidebar() {
        if (sidebarOverlay != null) sidebarOverlay.setVisibility(View.GONE);
    }

    private void refreshPcSidebar() {
        if (sidebarPcList == null) return;
        sidebarStatusTv.setText("Checking online PCs in system...");
        renderSidebarRows(new java.util.ArrayList<>());
        new Thread(() -> {
            java.util.List<FarmBotApi.SystemPc> pcs = FarmBotApi.fetchSystemPcs(MainActivity.this);
            runOnUiThread(() -> {
                sidebarStatusTv.setText(pcs.isEmpty()
                    ? "No PCs published yet — tap + Add PC URL or open FarmBot on your PC"
                    : pcs.size() + " PC(s) in system · Tap to connect or request access");
                renderSidebarRows(pcs);
            });
        }, "FarmBot6-PcDirectory").start();
    }

    private void renderSidebarRows(java.util.List<FarmBotApi.SystemPc> systemPcs) {
        sidebarPcList.removeAllViews();
        java.util.Set<String> seenIds = new java.util.HashSet<>();

        if (!systemPcs.isEmpty()) {
            TextView sec = new TextView(this);
            sec.setText("SYSTEM PCS (CLOUDFLARE)");
            sec.setTextColor(PURPLE_LIGHT);
            sec.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
            sec.setTypeface(Typeface.DEFAULT_BOLD);
            sec.setPadding(dp(2), dp(6), dp(2), dp(6));
            sidebarPcList.addView(sec);

            for (FarmBotApi.SystemPc pc : systemPcs) {
                seenIds.add(pc.id);
                addSidebarPcCard(pc.id, pc.name, pc.url, pc.online, pc.owner);
            }
        }

        org.json.JSONArray local = loadPcProfiles();
        boolean addedLocalHdr = false;
        for (int i = 0; i < local.length(); i++) {
            org.json.JSONObject o = local.optJSONObject(i);
            if (o == null) continue;
            String id = o.optString("id", "");
            String name = o.optString("name", "Saved PC");
            String url = o.optString("url", "");
            if (url.isEmpty() || seenIds.contains(id)) continue;
            if (!addedLocalHdr) {
                TextView sec = new TextView(this);
                sec.setText("SAVED PROFILES");
                sec.setTextColor(TEXT_MUTED);
                sec.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
                sec.setTypeface(Typeface.DEFAULT_BOLD);
                sec.setPadding(dp(2), dp(12), dp(2), dp(6));
                sidebarPcList.addView(sec);
                addedLocalHdr = true;
            }
            addSidebarPcCard(id, name, url, false, "");
        }
    }

    private void addSidebarPcCard(String pcId, String pcName, String pcUrl, boolean online, String owner) {
        boolean isCurrent = !currentUrl.isEmpty() && currentUrl.equalsIgnoreCase(pcUrl);
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(roundedBox(
            isCurrent ? Color.parseColor("#2B1F47") : PANEL_BG,
            isCurrent ? PURPLE_DEEP : PANEL_LINE, 10));
        card.setPadding(dp(12), dp(10), dp(12), dp(10));
        LinearLayout.LayoutParams clp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        clp.bottomMargin = dp(8);
        card.setLayoutParams(clp);

        TextView t = new TextView(this);
        t.setText((online ? "● " : "○ ") + pcName + (isCurrent ? "  ✓" : ""));
        t.setTextColor(online ? STATUS_GREEN : TEXT_WHITE);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        t.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(t);

        String subTxt = (online ? "Online" : "Saved")
            + (owner != null && !owner.isEmpty() ? (" · " + owner) : "")
            + " · Tap to connect / request permission";
        TextView s = new TextView(this);
        s.setText(subTxt);
        s.setTextColor(TEXT_MUTED);
        s.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        s.setPadding(0, dp(3), 0, 0);
        card.addView(s);

        card.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            closePcSidebar();
            connectToSystemPc(pcId, pcName, pcUrl);
        });
        sidebarPcList.addView(card);
    }

    private String getOrCreateDeviceUuid() {
        SharedPreferences p = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String id = p.getString(KEY_DEVICE_UUID, "");
        if (id == null || id.isEmpty()) {
            id = "android-" + java.util.UUID.randomUUID().toString().replace("-", "").substring(0, 12);
            p.edit().putString(KEY_DEVICE_UUID, id).apply();
        }
        return id;
    }

    private void refreshSetupPcDirectory() {
        if (setupPcList == null || setupPcStatusTv == null) return;
        setupPcStatusTv.setText("Loading PCs from Cloudflare server...");
        setupPcList.removeAllViews();
        new Thread(() -> {
            java.util.List<FarmBotApi.SystemPc> pcs = FarmBotApi.fetchSystemPcs(MainActivity.this);
            runOnUiThread(() -> {
                setupPcList.removeAllViews();
                if (pcs == null || pcs.isEmpty()) {
                    setupPcStatusTv.setText("No PCs published right now — open FarmBot 5 on a PC or paste its URL below.");
                    return;
                }
                setupPcStatusTv.setText(pcs.size() + " PC(s) available · Tap a PC to ask its owner for access");
                for (FarmBotApi.SystemPc pc : pcs) {
                    LinearLayout row = new LinearLayout(MainActivity.this);
                    row.setOrientation(LinearLayout.HORIZONTAL);
                    row.setGravity(Gravity.CENTER_VERTICAL);
                    row.setBackground(roundedBox(Color.parseColor("#130E20"), PANEL_LINE, 10));
                    row.setPadding(dp(12), dp(10), dp(12), dp(10));
                    LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
                    rlp.bottomMargin = dp(8);
                    row.setLayoutParams(rlp);

                    LinearLayout meta = new LinearLayout(MainActivity.this);
                    meta.setOrientation(LinearLayout.VERTICAL);
                    TextView t = new TextView(MainActivity.this);
                    t.setText((pc.online ? "● " : "○ ") + pc.name);
                    t.setTextColor(pc.online ? STATUS_GREEN : TEXT_WHITE);
                    t.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
                    t.setTypeface(Typeface.DEFAULT_BOLD);
                    meta.addView(t);

                    TextView s = new TextView(MainActivity.this);
                    String own = (pc.owner != null && !pc.owner.isEmpty()) ? ("Owner: " + pc.owner + " · ") : "";
                    s.setText(own + (pc.online ? "Online" : "Offline"));
                    s.setTextColor(TEXT_MUTED);
                    s.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
                    meta.addView(s);
                    row.addView(meta, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

                    Button askBtn = makeCompactButton("Ask Access", PURPLE_DEEP, 0);
                    askBtn.setOnClickListener(v -> {
                        v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                        String phoneName = phoneNameInput != null ? phoneNameInput.getText().toString().trim() : "";
                        if (phoneName.isEmpty()) {
                            setupError.setText("First enter your Phone Name above (Step 1) so the PC owner knows who is asking!");
                            setupError.setVisibility(View.VISIBLE);
                            if (phoneNameInput != null) phoneNameInput.requestFocus();
                            return;
                        }
                        setupError.setVisibility(View.GONE);
                        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_PHONE_NAME, phoneName).apply();
                        startAccessRequestFlow(pc.id, pc.name, pc.url, phoneName);
                    });
                    row.addView(askBtn);
                    setupPcList.addView(row);
                }
            });
        }, "FarmBot6-SetupPcs").start();
    }

    private void startAccessRequestFlow(String pcId, String pcName, String pcUrl, String phoneName) {
        final int myGen = ++accessReqPollGen;
        final String cleanUrl = pcUrl.trim().replaceAll("/+$", "");
        if (setupReqStatusTv != null) {
            setupReqStatusTv.setText("⏳ Sending access request to " + pcName + " as \"" + phoneName + "\"...");
            setupReqStatusTv.setTextColor(PURPLE_LIGHT);
            setupReqStatusTv.setVisibility(View.VISIBLE);
        }
        new Thread(() -> {
            java.net.HttpURLConnection conn = null;
            try {
                conn = (java.net.HttpURLConnection) new java.net.URL(cleanUrl + "/api/access-request").openConnection();
                conn.setConnectTimeout(8000);
                conn.setReadTimeout(10000);
                conn.setRequestMethod("POST");
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json");
                conn.setRequestProperty("Origin", cleanUrl);
                org.json.JSONObject body = new org.json.JSONObject();
                body.put("name", phoneName);
                body.put("device_id", getOrCreateDeviceUuid());
                try (java.io.OutputStream os = conn.getOutputStream()) {
                    os.write(body.toString().getBytes("UTF-8"));
                }
                int code = conn.getResponseCode();
                java.io.InputStream is = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
                StringBuilder sb = new StringBuilder();
                if (is != null) {
                    try (java.io.BufferedReader br = new java.io.BufferedReader(new java.io.InputStreamReader(is, "UTF-8"))) {
                        String ln;
                        while ((ln = br.readLine()) != null) sb.append(ln);
                    }
                }
                if (code != 200) {
                    final String errTxt = sb.toString();
                    runOnUiThread(() -> {
                        if (myGen != accessReqPollGen) return;
                        if (setupReqStatusTv != null) {
                            setupReqStatusTv.setText("✕ Could not request access: " + errTxt);
                            setupReqStatusTv.setTextColor(STATUS_RED);
                        }
                    });
                    return;
                }
                org.json.JSONObject resp = new org.json.JSONObject(sb.toString());
                final String reqId = resp.optString("req_id", "");
                final String claimSecret = resp.optString("claim_secret", "");
                runOnUiThread(() -> {
                    if (myGen != accessReqPollGen) return;
                    if (setupReqStatusTv != null) {
                        setupReqStatusTv.setText("⏳ Waiting for " + pcName + " owner to approve \"" + phoneName + "\"...");
                        setupReqStatusTv.setTextColor(STATUS_GREEN);
                    }
                });

                // Poll /api/access-request/claim every 2 seconds until PC Owner clicks Approve or Remove
                for (int tries = 0; tries < 180 && myGen == accessReqPollGen; tries++) {
                    Thread.sleep(2000);
                    if (myGen != accessReqPollGen) return;
                    java.net.HttpURLConnection c2 = null;
                    try {
                        c2 = (java.net.HttpURLConnection) new java.net.URL(cleanUrl + "/api/access-request/claim").openConnection();
                        c2.setConnectTimeout(6000);
                        c2.setReadTimeout(6000);
                        c2.setRequestMethod("POST");
                        c2.setDoOutput(true);
                        c2.setRequestProperty("Content-Type", "application/json");
                        c2.setRequestProperty("Origin", cleanUrl);
                        org.json.JSONObject cb = new org.json.JSONObject();
                        cb.put("req_id", reqId);
                        cb.put("claim_secret", claimSecret);
                        try (java.io.OutputStream os = c2.getOutputStream()) {
                            os.write(cb.toString().getBytes("UTF-8"));
                        }
                        if (c2.getResponseCode() != 200) continue;
                        StringBuilder sb2 = new StringBuilder();
                        try (java.io.BufferedReader br = new java.io.BufferedReader(new java.io.InputStreamReader(c2.getInputStream(), "UTF-8"))) {
                            String ln;
                            while ((ln = br.readLine()) != null) sb2.append(ln);
                        }
                        org.json.JSONObject cr = new org.json.JSONObject(sb2.toString());
                        String st = cr.optString("status", "pending");
                        if ("approved".equals(st)) {
                            String setCookie = c2.getHeaderField("Set-Cookie");
                            String sessionPair = "";
                            if (setCookie != null) {
                                for (String part : setCookie.split(";")) {
                                    String tr = part.trim();
                                    if (tr.startsWith("fb_session=")) {
                                        sessionPair = tr;
                                        break;
                                    }
                                }
                            }
                            final String finalCookie = sessionPair;
                            org.json.JSONObject health = FarmBotApi.fetchHealthIdentity(cleanUrl);
                            final String hid = health != null ? health.optString("host_id", "") : "";
                            final String pid = health != null ? health.optString("pc_id", pcId) : pcId;
                            runOnUiThread(() -> {
                                if (myGen != accessReqPollGen) return;
                                SharedPreferences.Editor ed = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit();
                                ed.putString(KEY_URL, cleanUrl);
                                if (!finalCookie.isEmpty()) ed.putString(AlertService.KEY_COOKIE, finalCookie);
                                if (!hid.isEmpty()) ed.putString(FarmBotApi.KEY_HOST_ID, hid);
                                if (!pid.isEmpty()) ed.putString(FarmBotApi.KEY_PC_ID, pid);
                                ed.apply();
                                if (!finalCookie.isEmpty()) {
                                    CookieManager cm = CookieManager.getInstance();
                                    cm.setCookie(cleanUrl, finalCookie + "; Path=/");
                                    cm.flush();
                                }
                                currentUrl = cleanUrl;
                                urlInput.setText(cleanUrl);
                                persistCurrentIntoActiveProfile();
                                if (setupReqStatusTv != null) setupReqStatusTv.setVisibility(View.GONE);
                                Toast.makeText(MainActivity.this, "Approved by " + pcName + "!", Toast.LENGTH_LONG).show();
                                openDashboard(cleanUrl);
                            });
                            return;
                        } else if ("denied".equals(st) || "blocked".equals(st)) {
                            final String reason = "blocked".equals(st)
                                ? "🚫 Access blocked by " + pcName + " owner."
                                : "✕ Access request removed / denied by " + pcName + " owner.";
                            runOnUiThread(() -> {
                                if (myGen != accessReqPollGen) return;
                                if (setupReqStatusTv != null) {
                                    setupReqStatusTv.setText(reason);
                                    setupReqStatusTv.setTextColor(STATUS_RED);
                                }
                            });
                            return;
                        }
                    } catch (Exception ignored) {
                    } finally {
                        if (c2 != null) c2.disconnect();
                    }
                }
            } catch (Exception e) {
                final String em = e.getMessage() != null ? e.getMessage() : "Unreachable";
                runOnUiThread(() -> {
                    if (myGen != accessReqPollGen) return;
                    if (setupReqStatusTv != null) {
                        setupReqStatusTv.setText("✕ Could not reach " + pcName + " (" + em + ")");
                        setupReqStatusTv.setTextColor(STATUS_RED);
                    }
                });
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "FarmBot6-AccessReq").start();
    }

    private void connectToSystemPc(String pcId, String pcName, String pcUrl) {
        persistCurrentIntoActiveProfile();
        org.json.JSONArray arr = loadPcProfiles();
        org.json.JSONObject matched = null;
        for (int i = 0; i < arr.length(); i++) {
            org.json.JSONObject o = arr.optJSONObject(i);
            if (o != null && (pcId.equals(o.optString("id")) || pcId.equalsIgnoreCase(o.optString("pc_id")) || pcName.equalsIgnoreCase(o.optString("name")))) {
                matched = o;
                try {
                    o.put("url", pcUrl);
                    o.put("pc_id", pcId);
                } catch (Exception ignored) {}
                break;
            }
        }
        // If this phone has NO paired session cookie for this PC yet -> ask for phone name & request access!
        String existingCookie = matched != null ? matched.optString("cookie", "") : "";
        if (existingCookie == null || !existingCookie.contains("fb_session=")) {
            showSetup(null);
            String savedName = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString(KEY_PHONE_NAME, "");
            if (phoneNameInput != null && !savedName.isEmpty()) {
                phoneNameInput.setText(savedName);
            }
            if (!savedName.isEmpty()) {
                startAccessRequestFlow(pcId, pcName, pcUrl, savedName);
            } else {
                setupError.setText("Name your phone (Step 1) then tap Ask Access next to " + pcName + ".");
                setupError.setVisibility(View.VISIBLE);
                if (phoneNameInput != null) phoneNameInput.requestFocus();
            }
            return;
        }
        savePcProfiles(arr);
        switchToPcProfile(matched);
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33) {
            if (checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1002);
            }
        }
    }

    private void syncAlertServiceCookie(String url) {
        try {
            String target = (currentUrl != null && !currentUrl.isEmpty()) ? currentUrl : url;
            if (target == null || target.isEmpty()) return;
            String cookie = CookieManager.getInstance().getCookie(target);
            if (cookie != null && cookie.contains("fb_session=")) {
                getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .edit()
                    .putString(AlertService.KEY_COOKIE, cookie)
                    .apply();
                final String pairedUrl = target;
                new Thread(() -> {
                    org.json.JSONObject h = FarmBotApi.fetchHealthIdentity(pairedUrl);
                    if (h != null) {
                        String hid = h.optString("host_id", "").trim();
                        String pid = h.optString("pc_id", "").trim();
                        if (!hid.isEmpty() || !pid.isEmpty()) {
                            SharedPreferences.Editor ed = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit();
                            if (!hid.isEmpty()) ed.putString(FarmBotApi.KEY_HOST_ID, hid);
                            if (!pid.isEmpty()) ed.putString(FarmBotApi.KEY_PC_ID, pid);
                            ed.apply();
                            runOnUiThread(this::persistCurrentIntoActiveProfile);
                        }
                    }
                }, "FarmBot6-PinHostId").start();
                AlertPollJobService.schedule(this);
                Intent svc = new Intent(this, AlertService.class);
                try {
                    if (Build.VERSION.SDK_INT >= 26) {
                        startForegroundService(svc);
                    } else {
                        startService(svc);
                    }
                } catch (Exception ignored) {
                }
                if (!updateChecked) {
                    updateChecked = true;
                    checkForApkUpdate(false);
                }
            }
        } catch (Exception ignored) {
        }
    }

    private void checkForApkUpdate(boolean manual) {
        new Thread(() -> {
            org.json.JSONObject info = FarmBotApi.fetchApkVersion(this);
            if (info == null) {
                if (manual) {
                    runOnUiThread(() -> Toast.makeText(this, "Could not reach update server — check your internet connection", Toast.LENGTH_LONG).show());
                }
                return;
            }
            int remoteCode = info.optInt("version_code", 0);
            boolean avail = info.optBoolean("available", false);
            String remoteName = info.optString("version_name", "");
            String dlBase = info.optString("download_base", "").trim();
            String dlUrl = info.optString("download_url", "").trim();
            String sha = info.optString("sha256", "").trim().toLowerCase(java.util.Locale.US);
            String src = info.optString("source", "cloud").trim();
            if (!dlBase.isEmpty()) apkDownloadBase = dlBase;
            if (!dlUrl.isEmpty()) apkDownloadUrl = dlUrl;
            apkExpectedSha256 = sha;
            apkUpdateSource = src;
            if (avail && remoteCode > getAppVersionCode()) {
                runOnUiThread(() -> {
                    updateBannerText.setText("FarmBot " + remoteName + " APK available");
                    updateBanner.setVisibility(View.VISIBLE);
                    if (manual) {
                        Toast.makeText(this, "Update v" + remoteName + " found! Downloading...", Toast.LENGTH_SHORT).show();
                        downloadApkUpdate();
                    }
                });
            } else if (manual) {
                runOnUiThread(() -> Toast.makeText(this, "Up to date (v" + getAppVersionName() + ")", Toast.LENGTH_SHORT).show());
            }
        }).start();
    }

    private int getAppVersionCode() {
        try {
            android.content.pm.PackageInfo pi = getPackageManager().getPackageInfo(getPackageName(), 0);
            if (Build.VERSION.SDK_INT >= 28) {
                return (int) pi.getLongVersionCode();
            }
            return pi.versionCode;
        } catch (Exception ignored) {
            return 0;
        }
    }

    private String getAppVersionName() {
        try {
            android.content.pm.PackageInfo pi = getPackageManager().getPackageInfo(getPackageName(), 0);
            return (pi.versionName != null && !pi.versionName.isEmpty()) ? pi.versionName : "6.0";
        } catch (Exception ignored) {
            return "6.0";
        }
    }

    private void registerApkInstallReceiver() {
        if (downloadCompleteReceiver != null) return;
        downloadCompleteReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                if (intent == null || !ACTION_INSTALL_STATUS.equals(intent.getAction())) return;
                int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
                if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
                    Intent confirm = intent.getParcelableExtra(Intent.EXTRA_INTENT);
                    if (confirm != null) {
                        confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                        try {
                            startActivity(confirm);
                        } catch (Exception e) {
                            Toast.makeText(MainActivity.this, "Could not open installer: " + e.getMessage(), Toast.LENGTH_LONG).show();
                        }
                    }
                } else if (status == PackageInstaller.STATUS_SUCCESS) {
                    Toast.makeText(MainActivity.this, "FarmBot 5 updated!", Toast.LENGTH_SHORT).show();
                } else if (status != PackageInstaller.STATUS_FAILURE_ABORTED) {
                    String err = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
                    updateBanner.setVisibility(View.VISIBLE);
                    Toast.makeText(MainActivity.this, "Update failed" + (err != null && !err.isEmpty() ? ": " + err : ""), Toast.LENGTH_LONG).show();
                } else {
                    updateBanner.setVisibility(View.VISIBLE);
                }
            }
        };
        IntentFilter filter = new IntentFilter(ACTION_INSTALL_STATUS);
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(downloadCompleteReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(downloadCompleteReceiver, filter);
        }
    }

    private void downloadApkUpdate() {
        if (Build.VERSION.SDK_INT >= 26 && !getPackageManager().canRequestPackageInstalls()) {
            Toast.makeText(this, "Enable 'Allow from this source' for FarmBot 5, then tap Update again.", Toast.LENGTH_LONG).show();
            try {
                Intent perm = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + getPackageName()));
                startActivity(perm);
            } catch (Exception e) {
                Toast.makeText(this, "Open Android Settings -> Apps -> FarmBot 5 -> Install unknown apps -> Allow.", Toast.LENGTH_LONG).show();
            }
            return;
        }
        registerApkInstallReceiver();
        String pairedBase = FarmBotApi.getCleanBaseUrl(this);
        String targetUrl = (apkDownloadUrl != null && !apkDownloadUrl.isEmpty())
            ? apkDownloadUrl
            : (!apkDownloadBase.isEmpty() ? (apkDownloadBase + "/api/apk/download") : FarmBotApi.CLOUD_APK_DOWNLOAD_URL);
        String expectedSha = apkExpectedSha256 != null ? apkExpectedSha256 : "";
        String cookie = (!pairedBase.isEmpty() && targetUrl.startsWith(pairedBase)) ? FarmBotApi.getCookie(this) : "";
        updateBanner.setVisibility(View.GONE);
        Toast.makeText(this, "cloud".equals(apkUpdateSource) ? "Downloading update from cloud..." : "Downloading update...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            java.net.HttpURLConnection conn = null;
            PackageInstaller.Session session = null;
            try {
                conn = FarmBotApi.openGetFollowingRedirects(targetUrl, cookie, 12000, 45000);
                int code = conn.getResponseCode();
                if (code != 200) {
                    throw new java.io.IOException("Update server returned HTTP " + code);
                }
                java.io.ByteArrayOutputStream baos = new java.io.ByteArrayOutputStream();
                java.security.MessageDigest md = java.security.MessageDigest.getInstance("SHA-256");
                byte[] buf = new byte[16384];
                try (java.io.InputStream in = conn.getInputStream()) {
                    int n;
                    while ((n = in.read(buf)) > 0) {
                        baos.write(buf, 0, n);
                        md.update(buf, 0, n);
                    }
                }
                byte[] apkBytes = baos.toByteArray();
                if (apkBytes.length < 4096) {
                    throw new java.io.IOException("Downloaded APK is invalid (" + apkBytes.length + " bytes)");
                }
                if (!expectedSha.isEmpty()) {
                    byte[] dig = md.digest();
                    StringBuilder hex = new StringBuilder(64);
                    for (byte b : dig) hex.append(String.format(java.util.Locale.US, "%02x", b & 0xFF));
                    if (!expectedSha.equalsIgnoreCase(hex.toString())) {
                        throw new java.io.IOException("APK checksum mismatch; aborting install");
                    }
                }
                PackageInstaller pi = getPackageManager().getPackageInstaller();
                PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                    PackageInstaller.SessionParams.MODE_FULL_INSTALL);
                params.setAppPackageName(getPackageName());
                int sessionId = pi.createSession(params);
                session = pi.openSession(sessionId);
                try (java.io.OutputStream out = session.openWrite("farmbot5_update.apk", 0, apkBytes.length)) {
                    out.write(apkBytes);
                    session.fsync(out);
                }
                Intent statusIntent = new Intent(ACTION_INSTALL_STATUS);
                statusIntent.setPackage(getPackageName());
                int flags = PendingIntent.FLAG_UPDATE_CURRENT;
                if (Build.VERSION.SDK_INT >= 31) {
                    flags |= PendingIntent.FLAG_MUTABLE;
                }
                PendingIntent callback = PendingIntent.getBroadcast(this, 4401, statusIntent, flags);
                session.commit(callback.getIntentSender());
                session.close();
                session = null;
            } catch (Exception e) {
                if (session != null) {
                    try { session.abandon(); } catch (Exception ignored) {}
                }
                final String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                runOnUiThread(() -> {
                    updateBanner.setVisibility(View.VISIBLE);
                    Toast.makeText(MainActivity.this, "Update download failed: " + msg, Toast.LENGTH_LONG).show();
                });
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "FarmBot5-ApkUpdater").start();
    }

    private void showLatestSessionReportDialog() {
        Toast.makeText(this, "Loading latest session report...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                org.json.JSONObject res = FarmBotApi.getJson(MainActivity.this, "/api/session-reports/latest");
                final String txt = res.optString("text", "");
                final String fname = res.optString("file", "Latest Report");
                runOnUiThread(() -> {
                    if (txt.isEmpty()) {
                        Toast.makeText(MainActivity.this, res.optString("error", "No session reports yet"), Toast.LENGTH_LONG).show();
                        return;
                    }
                    ScrollView sv = new ScrollView(MainActivity.this);
                    TextView tv = new TextView(MainActivity.this);
                    tv.setText(txt);
                    tv.setTypeface(Typeface.MONOSPACE);
                    tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f);
                    tv.setTextIsSelectable(true);
                    tv.setPadding(dp(16), dp(12), dp(16), dp(12));
                    sv.addView(tv);
                    new android.app.AlertDialog.Builder(MainActivity.this)
                        .setTitle(fname)
                        .setView(sv)
                        .setPositiveButton("Open PDF", (d, w) -> {
                            try {
                                String enc = java.net.URLEncoder.encode(fname, "UTF-8");
                                String pdfName = fname.replaceAll("\\.(txt|json)$", "") + ".pdf";
                                downloadAndOpenReportFile("/api/session-reports/export?name=" + enc + "&format=pdf", pdfName);
                            } catch (Exception ignored) {}
                        })
                        .setNeutralButton("Copy Text", (d, w) -> {
                            try {
                                android.content.ClipboardManager cm = (android.content.ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                                if (cm != null) cm.setPrimaryClip(android.content.ClipData.newPlainText("FarmBot5 Session Report", txt));
                                Toast.makeText(MainActivity.this, "Report copied to clipboard!", Toast.LENGTH_SHORT).show();
                            } catch (Exception ignored) {}
                        })
                        .setNegativeButton("Close", null)
                        .show();
                });
            } catch (Exception e) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "Report error: " + e.getMessage(), Toast.LENGTH_LONG).show());
            }
        }).start();
    }

    private void downloadAndOpenReportFile(String relPath, String filename) {
        final String safeName = (filename != null && !filename.trim().isEmpty()) ? filename.trim() : "FarmBot-session-report.pdf";
        final String mime = safeName.toLowerCase(java.util.Locale.US).endsWith(".pdf") ? "application/pdf"
            : (safeName.toLowerCase(java.util.Locale.US).endsWith(".json") ? "application/json" : "text/plain");
        Toast.makeText(this, "Downloading " + safeName + "...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            java.net.HttpURLConnection conn = null;
            try {
                String base = FarmBotApi.getActiveLanBase();
                if (base == null || base.isEmpty()) base = currentUrl;
                if (base == null || base.isEmpty()) base = FarmBotApi.getCleanBaseUrl(this);
                while (base.endsWith("/")) base = base.substring(0, base.length() - 1);
                String fullUrl = relPath.startsWith("http") ? relPath : (base + relPath);
                String cookie = CookieManager.getInstance().getCookie(base);
                if (cookie == null || cookie.isEmpty()) cookie = FarmBotApi.getCookie(this);
                conn = FarmBotApi.openGetFollowingRedirects(fullUrl, cookie, 8000, 20000);
                int code = conn.getResponseCode();
                if (code != 200) throw new java.io.IOException("HTTP " + code);
                java.io.ByteArrayOutputStream bos = new java.io.ByteArrayOutputStream();
                byte[] buf = new byte[8192];
                try (java.io.InputStream is = conn.getInputStream()) {
                    int n;
                    while ((n = is.read(buf)) > 0) bos.write(buf, 0, n);
                }
                byte[] bytes = bos.toByteArray();
                if (bytes.length < 32) throw new java.io.IOException("Empty report file");

                Uri savedUri = null;
                if (Build.VERSION.SDK_INT >= 29) {
                    android.content.ContentValues cv = new android.content.ContentValues();
                    cv.put(android.provider.MediaStore.Downloads.DISPLAY_NAME, safeName);
                    cv.put(android.provider.MediaStore.Downloads.MIME_TYPE, mime);
                    cv.put(android.provider.MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FarmBot");
                    savedUri = getContentResolver().insert(android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
                    if (savedUri != null) {
                        try (java.io.OutputStream os = getContentResolver().openOutputStream(savedUri)) {
                            if (os != null) os.write(bytes);
                        }
                    }
                } else {
                    java.io.File dir = new java.io.File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "FarmBot");
                    dir.mkdirs();
                    java.io.File out = new java.io.File(dir, safeName);
                    try (java.io.FileOutputStream fos = new java.io.FileOutputStream(out)) {
                        fos.write(bytes);
                    }
                    savedUri = Uri.fromFile(out);
                }
                final Uri openUri = savedUri;
                runOnUiThread(() -> {
                    Toast.makeText(MainActivity.this, "Saved to Downloads/FarmBot/" + safeName, Toast.LENGTH_LONG).show();
                    if (openUri != null) {
                        try {
                            Intent view = new Intent(Intent.ACTION_VIEW);
                            view.setDataAndType(openUri, mime);
                            view.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                            startActivity(Intent.createChooser(view, "Open " + safeName));
                        } catch (Exception ignored) {}
                    }
                });
            } catch (Exception e) {
                final String em = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "PDF download failed: " + em, Toast.LENGTH_LONG).show());
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "FarmBot-ReportPdf").start();
    }

    @Override
    public void onBackPressed() {
        if (customView != null) {
            exitCustomFullscreen();
            return;
        }
        if (setupView.getVisibility() == View.VISIBLE && !currentUrl.isEmpty()) {
            setupView.setVisibility(View.GONE);
            return;
        }
        if (webView.canGoBack()) {
            webView.goBack();
            return;
        }
        long now = System.currentTimeMillis();
        if (now - lastBackPressMs < 2000L) {
            super.onBackPressed();
        } else {
            lastBackPressMs = now;
            Toast.makeText(this, "Press back again to exit", Toast.LENGTH_SHORT).show();
        }
    }

    private void showSetup(String errorMsg) {
        offlineOverlay.setVisibility(View.GONE);
        if (errorMsg != null && !errorMsg.isEmpty()) {
            setupError.setText(errorMsg);
            setupError.setVisibility(View.VISIBLE);
        } else {
            setupError.setVisibility(View.GONE);
        }
        setupView.setVisibility(View.VISIBLE);
        statusLabel.setText("  •  Choose PC");
        statusLabel.setTextColor(TEXT_MUTED);
        refreshSetupPcDirectory();
        if (!updateChecked) {
            updateChecked = true;
            checkForApkUpdate(false);
        }
    }

    private void openDashboard(String url) {
        String baseOnly = url;
        if (url != null && url.contains("?pair=")) {
            try {
                Uri parsed = Uri.parse(url);
                if (parsed.getScheme() != null && parsed.getAuthority() != null) {
                    baseOnly = parsed.getScheme() + "://" + parsed.getAuthority();
                }
            } catch (Exception ignored) {}
        }
        currentUrl = baseOnly;
        pageHadError = false;
        offlineOverlay.setVisibility(View.GONE);
        setupView.setVisibility(View.GONE);
        statusLabel.setText("  •  Connecting...");
        statusLabel.setTextColor(PURPLE_LIGHT);
        webView.loadUrl(url);
        // Opportunistic 350ms Direct LAN upgrade on startup: if phone is on same hotspot/Wi-Fi, switch straight
        // to 2ms LAN IP so stale/530 Cloudflare Quick Tunnels never cause "Cannot reach PC"!
        String rMode = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("route_mode", "auto");
        if (url != null && !url.contains("?pair=") && url.startsWith("https://") && !"cloudflare".equals(rMode)) {
            final String launchedUrl = baseOnly;
            new Thread(() -> {
                String lanUrl = FarmBotApi.discoverLanHost(MainActivity.this);
                if (lanUrl != null && !lanUrl.isEmpty() && !lanUrl.equalsIgnoreCase(launchedUrl)) {
                    runOnUiThread(() -> {
                        if (launchedUrl.equalsIgnoreCase(currentUrl)) {
                            switchToVerifiedSamePcUrl(lanUrl, "Direct LAN");
                        }
                    });
                }
            }, "FarmBot8-LanFastStart").start();
        }
    }

    private void enterImmersiveMode() {
        getWindow().getDecorView().setSystemUiVisibility(
            View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                | View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
        );
    }

    private void exitImmersiveMode() {
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
    }

    private void exitCustomFullscreen() {
        if (customView == null) return;
        fullscreenContainer.removeView(customView);
        fullscreenContainer.setVisibility(View.GONE);
        customView = null;
        if (customViewCallback != null) {
            customViewCallback.onCustomViewHidden();
            customViewCallback = null;
        }
        mainColumn.setVisibility(View.VISIBLE);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        exitImmersiveMode();
    }

    private void registerNetworkAutoReconnect() {
        try {
            connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (connectivityManager == null) return;
            NetworkRequest req = new NetworkRequest.Builder()
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .build();
            networkCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    runOnUiThread(() -> {
                        if (!currentUrl.isEmpty() && setupView.getVisibility() != View.VISIBLE) {
                            if (pageHadError) {
                                pageHadError = false;
                                statusLabel.setText("  •  Network restored");
                                statusLabel.setTextColor(PURPLE_LIGHT);
                                webView.loadUrl(currentUrl);
                            } else {
                                webView.evaluateJavascript("if (typeof refresh === 'function') refresh();", null);
                            }
                        }
                    });
                }
            };
            connectivityManager.registerNetworkCallback(req, networkCallback);
        } catch (Exception ignored) {
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == FILE_CHOOSER_REQ && filePathCallback != null) {
            Uri[] results = null;
            if (resultCode == RESULT_OK && data != null && data.getData() != null) {
                results = new Uri[]{data.getData()};
            }
            filePathCallback.onReceiveValue(results);
            filePathCallback = null;
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) {
            try { webView.onResume(); } catch (Exception ignored) {}
        }
        // Re-ensure live alert service is running when user returns to app (e.g. after Android 15 6h FGS timeout)
        if (!currentUrl.isEmpty() && FarmBotApi.getCookie(this).contains("fb_session=")) {
            syncAlertServiceCookie(currentUrl);
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (webView != null) {
            try { webView.onPause(); } catch (Exception ignored) {}
        }
        CookieManager.getInstance().flush();
    }

    @Override
    protected void onDestroy() {
        if (connectivityManager != null && networkCallback != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {
            }
        }
        if (downloadCompleteReceiver != null) {
            try {
                unregisterReceiver(downloadCompleteReceiver);
            } catch (Exception ignored) {
            }
            downloadCompleteReceiver = null;
        }
        super.onDestroy();
    }
}
