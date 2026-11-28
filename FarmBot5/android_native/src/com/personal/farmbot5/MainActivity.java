package com.personal.farmbot5;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ActivityInfo;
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
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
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
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

public class MainActivity extends Activity {
    private static final String PREFS_NAME = "farmbot5_prefs";
    private static final String KEY_URL = "pc_url";
    private static final int FILE_CHOOSER_REQ = 1001;

    private static final int BG_DARK = Color.parseColor("#0E0B16");
    private static final int PANEL_BG = Color.parseColor("#1A1526");
    private static final int PANEL_LINE = Color.parseColor("#342849");
    private static final int PURPLE_DEEP = Color.parseColor("#7544D5");
    private static final int PURPLE_LIGHT = Color.parseColor("#A78BFA");
    private static final int TEXT_WHITE = Color.parseColor("#F7F3FF");
    private static final int TEXT_MUTED = Color.parseColor("#A699BA");
    private static final int STATUS_GREEN = Color.parseColor("#6EE7B7");
    private static final int STATUS_RED = Color.parseColor("#F87171");

    private FrameLayout rootContainer;
    private LinearLayout mainColumn;
    private LinearLayout topBar;
    private TextView statusLabel;
    private WebView webView;
    private LinearLayout offlineOverlay;
    private ScrollView setupView;
    private EditText urlInput;
    private TextView setupError;
    private FrameLayout fullscreenContainer;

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
        buildWebView();
        buildOfflineOverlay();
        buildSetupView();

        FrameLayout contentStack = new FrameLayout(this);
        contentStack.addView(webView, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        contentStack.addView(offlineOverlay, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        contentStack.addView(setupView, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        mainColumn.addView(topBar, new LinearLayout.LayoutParams(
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
        setContentView(rootContainer);

        registerNetworkAutoReconnect();
        requestNotificationPermissionIfNeeded();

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

    private boolean handleIncomingIntent(Intent intent) {
        if (intent == null || intent.getData() == null) return false;
        Uri data = intent.getData();
        if ("farmbot5".equalsIgnoreCase(data.getScheme()) && "connect".equalsIgnoreCase(data.getHost())) {
            String u = data.getQueryParameter("u");
            String k = data.getQueryParameter("k");
            if (u != null && !u.trim().isEmpty()) {
                String cleanBase = u.trim();
                while (cleanBase.endsWith("/")) cleanBase = cleanBase.substring(0, cleanBase.length() - 1);
                getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_URL, cleanBase).apply();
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
        topBar.setBackgroundColor(Color.parseColor("#140F21"));
        topBar.setPadding(dp(12), dp(8), dp(12), dp(8));

        TextView brand = new TextView(this);
        brand.setText("FarmBot 5.2");
        brand.setTextColor(TEXT_WHITE);
        brand.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        brand.setTypeface(Typeface.DEFAULT_BOLD);
        topBar.addView(brand);

        statusLabel = new TextView(this);
        statusLabel.setText("  •  Setup");
        statusLabel.setTextColor(TEXT_MUTED);
        statusLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        LinearLayout.LayoutParams stLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        topBar.addView(statusLabel, stLp);

        Button reloadBtn = makeCompactButton("Reload", PANEL_BG, PANEL_LINE);
        reloadBtn.setOnClickListener(v -> {
            if (!currentUrl.isEmpty()) {
                pageHadError = false;
                offlineOverlay.setVisibility(View.GONE);
                statusLabel.setText("  •  Reconnecting...");
                statusLabel.setTextColor(PURPLE_LIGHT);
                webView.loadUrl(currentUrl);
            }
        });
        LinearLayout.LayoutParams rLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        rLp.setMarginEnd(dp(8));
        topBar.addView(reloadBtn, rLp);

        Button serverBtn = makeCompactButton("PC URL", PURPLE_DEEP, 0);
        serverBtn.setOnClickListener(v -> showSetup(null));
        topBar.addView(serverBtn);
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

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                CookieManager.getInstance().flush();
                if (!pageHadError) {
                    offlineOverlay.setVisibility(View.GONE);
                    statusLabel.setText("  •  Connected");
                    statusLabel.setTextColor(STATUS_GREEN);
                    syncAlertServiceCookie(url);
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame()) {
                    pageHadError = true;
                    offlineOverlay.setVisibility(View.VISIBLE);
                    statusLabel.setText("  •  Offline (check Tailscale VPN)");
                    statusLabel.setTextColor(STATUS_RED);
                    view.postDelayed(() -> {
                        if (pageHadError && !currentUrl.isEmpty() && setupView.getVisibility() != View.VISIBLE) {
                            pageHadError = false;
                            webView.loadUrl(currentUrl);
                        }
                    }, 5000);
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
        title.setText("Connect Pixel 7a to PC");
        title.setTextColor(TEXT_WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(title);

        TextView desc = new TextView(this);
        desc.setText("Enter your PC's private Tailscale HTTPS URL (recommended) or LAN address.\n\n"
            + "On Windows PC run once:\n  tailscale serve --bg 8765\n\n"
            + "Then enter https://your-pc.tailxxxx.ts.net below. "
            + "You will enter the pairing key once inside FarmBot 5 and stay logged in automatically.");
        desc.setTextColor(TEXT_MUTED);
        desc.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        desc.setPadding(0, dp(10), 0, dp(16));
        card.addView(desc);

        TextView lbl = new TextView(this);
        lbl.setText("PC Host URL");
        lbl.setTextColor(PURPLE_LIGHT);
        lbl.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        lbl.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(lbl);

        urlInput = new EditText(this);
        urlInput.setHint("https://your-pc.tailxxxx.ts.net");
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
        connectBtn.setText("Connect to FarmBot 5");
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
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_URL, baseUrl).apply();
            currentUrl = baseUrl;
            pageHadError = false;
            setupView.setVisibility(View.GONE);
            statusLabel.setText("  •  Connecting...");
            statusLabel.setTextColor(PURPLE_LIGHT);
            webView.loadUrl(raw);
        });
        card.addView(connectBtn, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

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
        body.setText("Check that Tailscale VPN is connected on your phone and FarmBot 5 is running on your PC.\n\nAuto-retrying every 5 seconds...");
        body.setTextColor(TEXT_MUTED);
        body.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        body.setPadding(0, dp(10), 0, dp(18));
        card.addView(body);

        LinearLayout btnRow = new LinearLayout(this);
        btnRow.setOrientation(LinearLayout.HORIZONTAL);

        Button tsBtn = makeCompactButton("Open Tailscale", PURPLE_DEEP, 0);
        tsBtn.setOnClickListener(v -> openTailscaleApp());
        LinearLayout.LayoutParams tsLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        tsLp.setMarginEnd(dp(10));
        btnRow.addView(tsBtn, tsLp);

        Button retryBtn = makeCompactButton("Retry Now", BG_DARK, PANEL_LINE);
        retryBtn.setOnClickListener(v -> {
            if (!currentUrl.isEmpty()) {
                pageHadError = false;
                offlineOverlay.setVisibility(View.GONE);
                statusLabel.setText("  •  Reconnecting...");
                statusLabel.setTextColor(PURPLE_LIGHT);
                webView.loadUrl(currentUrl);
            }
        });
        LinearLayout.LayoutParams rLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        btnRow.addView(retryBtn, rLp);

        card.addView(btnRow);
        offlineOverlay.addView(card, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
    }

    private void openTailscaleApp() {
        try {
            Intent intent = getPackageManager().getLaunchIntentForPackage("com.tailscale.ipn");
            if (intent != null) {
                startActivity(intent);
            } else {
                Toast.makeText(this, "Tailscale app not installed", Toast.LENGTH_SHORT).show();
            }
        } catch (Exception e) {
            Toast.makeText(this, "Could not open Tailscale", Toast.LENGTH_SHORT).show();
        }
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
                Intent svc = new Intent(this, AlertService.class);
                if (Build.VERSION.SDK_INT >= 26) {
                    startForegroundService(svc);
                } else {
                    startService(svc);
                }
            }
        } catch (Exception ignored) {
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
        statusLabel.setText("  •  Setup");
        statusLabel.setTextColor(TEXT_MUTED);
    }

    private void openDashboard(String url) {
        currentUrl = url;
        pageHadError = false;
        offlineOverlay.setVisibility(View.GONE);
        setupView.setVisibility(View.GONE);
        statusLabel.setText("  •  Connecting...");
        statusLabel.setTextColor(PURPLE_LIGHT);
        webView.loadUrl(url);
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
    protected void onPause() {
        super.onPause();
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
        super.onDestroy();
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
        super.onBackPressed();
    }
}
