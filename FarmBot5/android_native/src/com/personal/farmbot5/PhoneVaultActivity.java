package com.personal.farmbot5;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.pdf.PdfRenderer;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelFileDescriptor;
import android.text.InputType;
import android.text.TextUtils;
import android.util.LruCache;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.MediaController;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.widget.VideoView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Dedicated native Android layout for:
 *  1) PC Browser: Browse any PC drive/folder and 1-tap "Copy to Phone" (files OR entire folders)
 *  2) Phone Vault: Permanent local on-device storage (works offline, open/share/export locally)
 *  3) Bin: Soft-deleted items kept safely until "Restore", "Delete Forever", or "Clear Bin"
 */
public class PhoneVaultActivity extends Activity {
    public static final String EXTRA_TAB = "tab"; // "pc", "vault", "bin"
    public static final String EXTRA_PC_PATH = "pc_path";

    private static final int BG_DARK = Color.parseColor("#0E0B16");
    private static final int CARD_BG = Color.parseColor("#1A1526");
    private static final int CARD_LINE = Color.parseColor("#342849");
    private static final int PURPLE = Color.parseColor("#7544D5");
    private static final int PURPLE_SOFT = Color.parseColor("#2B1F47");
    private static final int GREEN = Color.parseColor("#6EE7B7");
    private static final int RED = Color.parseColor("#F87171");
    private static final int RED_BG = Color.parseColor("#3B1926");
    private static final int TEXT_MAIN = Color.parseColor("#F7F3FF");
    private static final int TEXT_MUTED = Color.parseColor("#A699BA");

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final SimpleDateFormat fmtDate = new SimpleDateFormat("dd MMM, HH:mm", Locale.US);
    private final java.util.concurrent.ExecutorService thumbExec = java.util.concurrent.Executors.newFixedThreadPool(3);
    private final LruCache<String, Bitmap> thumbCache = new LruCache<String, Bitmap>(80);
    private final java.util.List<String[]> currentPcFiles = new java.util.ArrayList<>(); // [name, path]

    private String activeTab = "vault";
    private String pcCurrentPath = "";
    private String pcParentPath = "";
    private File vaultSubDir = null;

    private Button tabPcBtn, tabVaultBtn, tabBinBtn;
    private LinearLayout searchBarRow;
    private EditText searchInput;
    private Button searchGoBtn, searchClearBtn;
    private String currentSearchQuery = "";
    private LinearLayout transferBar;
    private TextView transferText;
    private ProgressBar transferProg;
    private LinearLayout subHeaderBar;
    private TextView pathLabel;
    private Button upBtn, actionHeaderBtn;
    private LinearLayout listContainer;
    private volatile boolean transferBusy = false;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (getIntent() != null) {
            String t = getIntent().getStringExtra(EXTRA_TAB);
            if ("pc".equals(t) || "vault".equals(t) || "bin".equals(t)) activeTab = t;
            String p = getIntent().getStringExtra(EXTRA_PC_PATH);
            if (p != null) pcCurrentPath = p;
        }

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(BG_DARK);
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            v.setPadding(
                insets.getSystemWindowInsetLeft(),
                insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(),
                insets.getSystemWindowInsetBottom()
            );
            return insets;
        });

        root.addView(buildTopBar());
        root.addView(buildTabRow());
        root.addView(buildSearchBar());
        root.addView(buildTransferBar());
        root.addView(buildSubHeader());

        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        listContainer = new LinearLayout(this);
        listContainer.setOrientation(LinearLayout.VERTICAL);
        listContainer.setPadding(dp(12), dp(8), dp(12), dp(24));
        scroll.addView(listContainer, new ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        root.addView(scroll, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        setContentView(root);
        selectTab(activeTab);
    }

    private int dp(int v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private GradientDrawable box(int fill, int stroke, int radDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(fill);
        if (stroke != 0) gd.setStroke(dp(1), stroke);
        gd.setCornerRadius(dp(radDp));
        return gd;
    }

    private Button smallBtn(String label, int fill, int textColor) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextColor(textColor);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setMinHeight(0);
        b.setMinimumHeight(0);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(10), dp(6), dp(10), dp(6));
        b.setBackground(box(fill, CARD_LINE, 8));
        return b;
    }

    private LinearLayout buildTopBar() {
        LinearLayout bar = new LinearLayout(this);
        bar.setOrientation(LinearLayout.HORIZONTAL);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setBackgroundColor(CARD_BG);
        bar.setPadding(dp(12), dp(10), dp(12), dp(10));

        Button back = smallBtn("← Back", PURPLE_SOFT, TEXT_MAIN);
        back.setOnClickListener(v -> finish());
        bar.addView(back);

        LinearLayout titleCol = new LinearLayout(this);
        titleCol.setOrientation(LinearLayout.VERTICAL);
        titleCol.setPadding(dp(10), 0, dp(8), 0);
        TextView title = new TextView(this);
        title.setText("PC Files & Phone Vault");
        title.setTextColor(TEXT_MAIN);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        TextView sub = new TextView(this);
        sub.setText("Permanent offline phone storage · Copy from PC anytime");
        sub.setTextColor(TEXT_MUTED);
        sub.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        titleCol.addView(title);
        titleCol.addView(sub);
        bar.addView(titleCol, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        Button refresh = smallBtn("Refresh", PURPLE_SOFT, TEXT_MAIN);
        refresh.setOnClickListener(v -> reloadCurrentTab());
        bar.addView(refresh);
        return bar;
    }

    private LinearLayout buildTabRow() {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setPadding(dp(12), dp(10), dp(12), dp(4));

        tabPcBtn = smallBtn("PC Browser", CARD_BG, TEXT_MAIN);
        tabVaultBtn = smallBtn("Phone Vault", CARD_BG, TEXT_MAIN);
        tabBinBtn = smallBtn("Bin", CARD_BG, TEXT_MAIN);

        LinearLayout.LayoutParams lp1 = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        lp1.rightMargin = dp(6);
        LinearLayout.LayoutParams lp2 = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        lp2.rightMargin = dp(6);
        LinearLayout.LayoutParams lp3 = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 0.85f);

        tabPcBtn.setOnClickListener(v -> selectTab("pc"));
        tabVaultBtn.setOnClickListener(v -> selectTab("vault"));
        tabBinBtn.setOnClickListener(v -> selectTab("bin"));

        row.addView(tabPcBtn, lp1);
        row.addView(tabVaultBtn, lp2);
        row.addView(tabBinBtn, lp3);
        return row;
    }

    private LinearLayout buildSearchBar() {
        searchBarRow = new LinearLayout(this);
        searchBarRow.setOrientation(LinearLayout.HORIZONTAL);
        searchBarRow.setGravity(Gravity.CENTER_VERTICAL);
        searchBarRow.setPadding(dp(12), dp(6), dp(12), dp(2));

        searchInput = new EditText(this);
        searchInput.setHint("Search PC folders & files...");
        searchInput.setHintTextColor(TEXT_MUTED);
        searchInput.setTextColor(TEXT_MAIN);
        searchInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        searchInput.setSingleLine(true);
        searchInput.setInputType(InputType.TYPE_CLASS_TEXT);
        searchInput.setImeOptions(EditorInfo.IME_ACTION_SEARCH);
        searchInput.setBackground(box(CARD_BG, CARD_LINE, 8));
        searchInput.setPadding(dp(10), dp(7), dp(10), dp(7));
        searchInput.setOnEditorActionListener((v, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEARCH || actionId == EditorInfo.IME_ACTION_DONE) {
                runSearch();
                return true;
            }
            return false;
        });
        LinearLayout.LayoutParams ilp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        ilp.rightMargin = dp(6);
        searchBarRow.addView(searchInput, ilp);

        searchGoBtn = smallBtn("Search", PURPLE, Color.WHITE);
        searchGoBtn.setOnClickListener(v -> runSearch());
        LinearLayout.LayoutParams glp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        glp.rightMargin = dp(4);
        searchBarRow.addView(searchGoBtn, glp);

        searchClearBtn = smallBtn("✕", CARD_BG, TEXT_MUTED);
        searchClearBtn.setVisibility(View.GONE);
        searchClearBtn.setOnClickListener(v -> {
            currentSearchQuery = "";
            searchInput.setText("");
            searchClearBtn.setVisibility(View.GONE);
            reloadCurrentTab();
        });
        searchBarRow.addView(searchClearBtn);
        return searchBarRow;
    }

    private void runSearch() {
        currentSearchQuery = searchInput.getText() == null ? "" : searchInput.getText().toString().trim();
        searchClearBtn.setVisibility(currentSearchQuery.isEmpty() ? View.GONE : View.VISIBLE);
        if (currentSearchQuery.isEmpty()) {
            reloadCurrentTab();
            return;
        }
        if ("pc".equals(activeTab)) {
            searchPcFiles(currentSearchQuery);
        } else if ("vault".equals(activeTab)) {
            renderVault();
        } else {
            renderBin();
        }
    }

    private void searchPcFiles(String query) {
        upBtn.setVisibility(View.GONE);
        String scope = pcCurrentPath.isEmpty() ? "My PC" : pcCurrentPath;
        pathLabel.setText("Search \"" + query + "\" in " + scope);
        actionHeaderBtn.setVisibility(View.VISIBLE);
        actionHeaderBtn.setText("Clear Search");
        actionHeaderBtn.setBackground(box(CARD_BG, CARD_LINE, 8));
        actionHeaderBtn.setTextColor(TEXT_MAIN);
        actionHeaderBtn.setOnClickListener(v -> {
            currentSearchQuery = "";
            searchInput.setText("");
            searchClearBtn.setVisibility(View.GONE);
            loadPcFolder(pcCurrentPath);
        });

        listContainer.removeAllViews();
        addInfoBanner("Searching PC for \"" + query + "\"...");

        new Thread(() -> {
            try {
                String ep = "/api/pc/search?q=" + URLEncoder.encode(query, "UTF-8")
                    + "&path=" + URLEncoder.encode(pcCurrentPath, "UTF-8");
                JSONObject j = FarmBotApi.getJson(PhoneVaultActivity.this, ep);
                ui.post(() -> renderPcSearchResults(j));
            } catch (Exception e) {
                ui.post(() -> {
                    listContainer.removeAllViews();
                    addInfoBanner("Search failed: " + e.getMessage());
                });
            }
        }, "FarmBot6-PcSearch").start();
    }

    private void renderPcSearchResults(JSONObject j) {
        listContainer.removeAllViews();
        currentPcFiles.clear();
        JSONArray entries = j.optJSONArray("entries");
        if (entries == null || entries.length() == 0) {
            addInfoBanner("No PC folders or files matched \"" + j.optString("query", "") + "\".");
            return;
        }
        boolean trunc = j.optBoolean("truncated", false);
        addSectionTitle("FOUND " + entries.length() + (trunc ? "+" : "") + " MATCHING ITEMS");
        for (int i = 0; i < entries.length(); i++) {
            JSONObject e = entries.optJSONObject(i);
            if (e == null) continue;
            String name = e.optString("name", "");
            String p = e.optString("path", "");
            String parent = e.optString("parent", "");
            boolean isDir = e.optBoolean("is_dir", false);
            long sz = e.optLong("size", 0L);
            String icon = isDir ? "📁 " : fileIcon(name);
            String sub = (isDir ? "Folder" : VaultManager.formatBytes(sz))
                + (parent.isEmpty() ? "" : (" · " + parent));
            addPcRow(icon + name, sub, isDir, name, p);
        }
    }

    private LinearLayout buildTransferBar() {
        transferBar = new LinearLayout(this);
        transferBar.setOrientation(LinearLayout.VERTICAL);
        transferBar.setBackground(box(PURPLE_SOFT, PURPLE, 10));
        transferBar.setPadding(dp(12), dp(8), dp(12), dp(8));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.setMargins(dp(12), dp(6), dp(12), dp(2));
        transferBar.setLayoutParams(lp);
        transferBar.setVisibility(View.GONE);

        transferText = new TextView(this);
        transferText.setTextColor(TEXT_MAIN);
        transferText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        transferText.setTypeface(Typeface.DEFAULT_BOLD);
        transferBar.addView(transferText);

        transferProg = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        transferProg.setMax(100);
        LinearLayout.LayoutParams plp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(8));
        plp.topMargin = dp(5);
        transferBar.addView(transferProg, plp);
        return transferBar;
    }

    private LinearLayout buildSubHeader() {
        subHeaderBar = new LinearLayout(this);
        subHeaderBar.setOrientation(LinearLayout.HORIZONTAL);
        subHeaderBar.setGravity(Gravity.CENTER_VERTICAL);
        subHeaderBar.setPadding(dp(12), dp(6), dp(12), dp(4));

        upBtn = smallBtn("↑ Up", CARD_BG, TEXT_MAIN);
        upBtn.setOnClickListener(v -> navigateUp());
        subHeaderBar.addView(upBtn);

        pathLabel = new TextView(this);
        pathLabel.setTextColor(TEXT_MUTED);
        pathLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        pathLabel.setSingleLine(true);
        pathLabel.setEllipsize(TextUtils.TruncateAt.START);
        pathLabel.setPadding(dp(8), 0, dp(8), 0);
        subHeaderBar.addView(pathLabel, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        actionHeaderBtn = smallBtn("Action", PURPLE, TEXT_MAIN);
        subHeaderBar.addView(actionHeaderBtn);
        return subHeaderBar;
    }

    private void selectTab(String tab) {
        activeTab = tab;
        currentSearchQuery = "";
        if (searchInput != null) {
            searchInput.setText("");
            searchInput.setHint("pc".equals(tab) ? "Search PC folders & files..." : "Filter saved files...");
        }
        if (searchClearBtn != null) searchClearBtn.setVisibility(View.GONE);
        if (searchBarRow != null) searchBarRow.setVisibility("bin".equals(tab) ? View.GONE : View.VISIBLE);
        styleTab(tabPcBtn, "pc".equals(tab));
        styleTab(tabVaultBtn, "vault".equals(tab));
        styleTab(tabBinBtn, "bin".equals(tab));
        updateTabCounts();
        reloadCurrentTab();
    }

    private void styleTab(Button b, boolean active) {
        b.setBackground(box(active ? PURPLE : CARD_BG, active ? Color.parseColor("#A78BFA") : CARD_LINE, 10));
        b.setTextColor(active ? Color.WHITE : TEXT_MUTED);
    }

    private void updateTabCounts() {
        int activeCount = VaultManager.listActive(this).size();
        int binCount = VaultManager.listBin(this).size();
        tabVaultBtn.setText("Vault (" + activeCount + ")");
        tabBinBtn.setText("Bin (" + binCount + ")");
    }

    private void reloadCurrentTab() {
        if ("pc".equals(activeTab)) {
            loadPcFolder(pcCurrentPath);
        } else if ("vault".equals(activeTab)) {
            renderVault();
        } else {
            renderBin();
        }
    }

    private void navigateUp() {
        if ("pc".equals(activeTab)) {
            loadPcFolder(pcParentPath);
        } else if ("vault".equals(activeTab) && vaultSubDir != null) {
            File root = VaultManager.getActiveDir(this);
            File parent = vaultSubDir.getParentFile();
            if (parent == null || parent.equals(root) || !parent.getAbsolutePath().startsWith(root.getAbsolutePath())) {
                vaultSubDir = null;
            } else {
                vaultSubDir = parent;
            }
            renderVault();
        }
    }

    @Override
    public void onBackPressed() {
        if ("pc".equals(activeTab) && !pcCurrentPath.isEmpty()) {
            loadPcFolder(pcParentPath);
            return;
        }
        if ("vault".equals(activeTab) && vaultSubDir != null) {
            navigateUp();
            return;
        }
        super.onBackPressed();
    }

    // ==================== TAB 1: PC BROWSER ====================

    private void loadPcFolder(String path) {
        pcCurrentPath = path == null ? "" : path;
        upBtn.setVisibility(pcCurrentPath.isEmpty() ? View.GONE : View.VISIBLE);
        pathLabel.setText(pcCurrentPath.isEmpty() ? "My PC Drives & Quick Folders" : pcCurrentPath);

        actionHeaderBtn.setVisibility(View.VISIBLE);
        if (pcCurrentPath.isEmpty()) {
            actionHeaderBtn.setText("Grab Explorer Selection");
            actionHeaderBtn.setBackground(box(PURPLE, CARD_LINE, 8));
            actionHeaderBtn.setOnClickListener(v -> copyActiveExplorerSelection());
        } else {
            actionHeaderBtn.setText("Copy This Folder");
            actionHeaderBtn.setBackground(box(PURPLE, CARD_LINE, 8));
            final String cur = pcCurrentPath;
            final String curName = new File(cur).getName();
            actionHeaderBtn.setOnClickListener(v -> startCopyFromPc(cur, curName.isEmpty() ? "Folder" : curName));
        }

        listContainer.removeAllViews();
        addInfoBanner("Loading PC directory...");

        new Thread(() -> {
            try {
                String ep = pcCurrentPath.isEmpty()
                    ? "/api/pc/drives"
                    : "/api/pc/files?path=" + URLEncoder.encode(pcCurrentPath, "UTF-8");
                JSONObject j = FarmBotApi.getJson(PhoneVaultActivity.this, ep);
                ui.post(() -> renderPcResponse(j));
            } catch (Exception e) {
                ui.post(() -> {
                    listContainer.removeAllViews();
                    addInfoBanner("PC unreachable or error: " + e.getMessage()
                        + "\n\nTip: Switch to 'Phone Vault' to access all previously copied files offline!");
                });
            }
        }, "FarmBot6-PcBrowse").start();
    }

    private void renderPcResponse(JSONObject j) {
        listContainer.removeAllViews();
        if (pcCurrentPath.isEmpty()) {
            pcParentPath = "";
            JSONArray shortcuts = j.optJSONArray("shortcuts");
            if (shortcuts != null && shortcuts.length() > 0) {
                addSectionTitle("QUICK FOLDERS");
                for (int i = 0; i < shortcuts.length(); i++) {
                    JSONObject s = shortcuts.optJSONObject(i);
                    if (s == null) continue;
                    String name = s.optString("name");
                    String p = s.optString("path");
                    addPcRow("📁 " + name, p, true, name, p);
                }
            }
            JSONArray drives = j.optJSONArray("drives");
            if (drives != null && drives.length() > 0) {
                addSectionTitle("PC DRIVES");
                for (int i = 0; i < drives.length(); i++) {
                    JSONObject d = drives.optJSONObject(i);
                    if (d == null) continue;
                    String name = d.optString("name");
                    String p = d.optString("path");
                    long free = d.optLong("free", 0L);
                    long tot = d.optLong("total", 0L);
                    String sub = tot > 0
                        ? VaultManager.formatBytes(free) + " free of " + VaultManager.formatBytes(tot)
                        : p;
                    addPcRow("💾 " + name, sub, true, name, p);
                }
            }
            return;
        }

        pcParentPath = j.optString("parent", "");
        currentPcFiles.clear();
        JSONArray entries = j.optJSONArray("entries");
        if (entries == null || entries.length() == 0) {
            addInfoBanner("This PC folder is empty.");
            return;
        }
        for (int i = 0; i < entries.length(); i++) {
            JSONObject e = entries.optJSONObject(i);
            if (e == null) continue;
            String name = e.optString("name", "");
            String p = e.optString("path", "");
            boolean isDir = e.optBoolean("is_dir", false);
            long sz = e.optLong("size", 0L);
            String icon = isDir ? "📁 " : fileIcon(name);
            String sub = isDir ? "Folder · Tap to open" : VaultManager.formatBytes(sz);
            addPcRow(icon + name, sub, isDir, name, p);
        }
    }

    private void addPcRow(String title, String subtitle, boolean isDir, String rawName, String pcPath) {
        if (!isDir) {
            currentPcFiles.add(new String[]{rawName, pcPath});
        }
        LinearLayout card = makeCard();
        String kind = isDir ? "dir" : classifyExt(rawName);
        if (!isDir && ("image".equals(kind) || "video".equals(kind))) {
            FrameLayout thumbBox = new FrameLayout(this);
            thumbBox.setBackground(box(BG_DARK, CARD_LINE, 8));
            ImageView iv = new ImageView(this);
            iv.setScaleType(ImageView.ScaleType.CENTER_CROP);
            thumbBox.addView(iv, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
            if ("video".equals(kind)) {
                TextView playTag = new TextView(this);
                playTag.setText("▶");
                playTag.setTextColor(Color.WHITE);
                playTag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10);
                playTag.setBackgroundColor(Color.parseColor("#B0000000"));
                playTag.setPadding(dp(4), dp(1), dp(4), dp(1));
                thumbBox.addView(playTag, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM | Gravity.END));
            }
            thumbBox.setOnClickListener(v -> showPcFilePreview(rawName, pcPath));
            LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(dp(46), dp(46));
            tlp.rightMargin = dp(10);
            card.addView(thumbBox, tlp);
            loadPcThumbInto(pcPath, iv);
        }

        LinearLayout info = makeInfoCol(title, subtitle);
        if (isDir) {
            info.setOnClickListener(v -> loadPcFolder(pcPath));
        } else {
            info.setOnClickListener(v -> showPcFilePreview(rawName, pcPath));
        }
        card.addView(info, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        if (!isDir) {
            Button viewBtn = smallBtn("View", PURPLE_SOFT, GREEN);
            viewBtn.setOnClickListener(v -> showPcFilePreview(rawName, pcPath));
            LinearLayout.LayoutParams vlp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            vlp.rightMargin = dp(4);
            card.addView(viewBtn, vlp);
        }

        Button copyBtn = smallBtn("Copy", PURPLE, Color.WHITE);
        copyBtn.setOnClickListener(v -> startCopyFromPc(pcPath, rawName));
        card.addView(copyBtn);
        listContainer.addView(card);
    }

    private void loadPcThumbInto(String pcPath, ImageView target) {
        Bitmap cached = thumbCache.get(pcPath);
        if (cached != null) {
            target.setImageBitmap(cached);
            return;
        }
        target.setTag(pcPath);
        thumbExec.execute(() -> {
            HttpURLConnection conn = null;
            try {
                String base = FarmBotApi.getCleanBaseUrl(PhoneVaultActivity.this);
                String cookie = FarmBotApi.getCookie(PhoneVaultActivity.this);
                if (base.isEmpty() || !cookie.contains("fb_session=")) return;
                String u = base + "/api/pc/preview?thumb=1&path=" + URLEncoder.encode(pcPath, "UTF-8");
                conn = (HttpURLConnection) new URL(u).openConnection();
                conn.setConnectTimeout(6000);
                conn.setReadTimeout(10000);
                conn.setRequestProperty("Cookie", cookie);
                if (conn.getResponseCode() != 200) return;
                Bitmap bmp;
                try (InputStream is = new BufferedInputStream(conn.getInputStream(), 16384)) {
                    bmp = BitmapFactory.decodeStream(is);
                }
                if (bmp != null) {
                    thumbCache.put(pcPath, bmp);
                    ui.post(() -> {
                        if (pcPath.equals(target.getTag())) target.setImageBitmap(bmp);
                    });
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        });
    }

    private void attachPinchDoubleTapZoom(ImageView iv) {
        final float[] st = new float[]{1f, 0f, 0f, 0f, 0f, 0f, 1f}; // scale, tx, ty, downX, downY, pinchDist, startScale
        final long[] lastTap = new long[]{0L};
        iv.setOnTouchListener((v, ev) -> {
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN) {
                long now = System.currentTimeMillis();
                if (now - lastTap[0] < 280L) {
                    st[0] = st[0] > 1.2f ? 1f : 2.4f;
                    st[1] = 0f;
                    st[2] = 0f;
                    iv.setScaleX(st[0]);
                    iv.setScaleY(st[0]);
                    iv.setTranslationX(0f);
                    iv.setTranslationY(0f);
                    lastTap[0] = 0L;
                    return true;
                }
                lastTap[0] = now;
                st[3] = ev.getRawX() - st[1];
                st[4] = ev.getRawY() - st[2];
            } else if (act == MotionEvent.ACTION_POINTER_DOWN && ev.getPointerCount() >= 2) {
                st[5] = (float) Math.hypot(ev.getX(0) - ev.getX(1), ev.getY(0) - ev.getY(1));
                st[6] = st[0];
            } else if (act == MotionEvent.ACTION_MOVE) {
                if (ev.getPointerCount() >= 2 && st[5] > 10f) {
                    float d = (float) Math.hypot(ev.getX(0) - ev.getX(1), ev.getY(0) - ev.getY(1));
                    st[0] = Math.max(1f, Math.min(4.5f, st[6] * (d / st[5])));
                    if (st[0] <= 1.03f) { st[0] = 1f; st[1] = 0f; st[2] = 0f; }
                    iv.setScaleX(st[0]);
                    iv.setScaleY(st[0]);
                    iv.setTranslationX(st[1]);
                    iv.setTranslationY(st[2]);
                } else if (ev.getPointerCount() == 1 && st[0] > 1.05f) {
                    float maxX = v.getWidth() * (st[0] - 1f) * 0.5f;
                    float maxY = v.getHeight() * (st[0] - 1f) * 0.5f;
                    st[1] = Math.max(-maxX, Math.min(maxX, ev.getRawX() - st[3]));
                    st[2] = Math.max(-maxY, Math.min(maxY, ev.getRawY() - st[4]));
                    iv.setTranslationX(st[1]);
                    iv.setTranslationY(st[2]);
                }
            }
            return true;
        });
    }

    // ==================== LIVE PC FILE PREVIEW & QUICK OPEN ====================

    private static String classifyExt(String name) {
        String low = name == null ? "" : name.toLowerCase(Locale.US);
        int dot = low.lastIndexOf('.');
        String ext = dot >= 0 ? low.substring(dot + 1) : "";
        if (ext.equals("jpg") || ext.equals("jpeg") || ext.equals("png") || ext.equals("webp")
                || ext.equals("bmp") || ext.equals("gif") || ext.equals("tif") || ext.equals("tiff")) return "image";
        if (ext.equals("pdf")) return "pdf";
        if (ext.equals("mp4") || ext.equals("m4v") || ext.equals("webm") || ext.equals("mov")
                || ext.equals("mkv") || ext.equals("avi") || ext.equals("wmv")) return "video";
        if (ext.equals("mp3") || ext.equals("wav") || ext.equals("m4a") || ext.equals("ogg") || ext.equals("flac") || ext.equals("aac")) return "audio";
        if (ext.equals("txt") || ext.equals("log") || ext.equals("md") || ext.equals("json") || ext.equals("csv")
                || ext.equals("tsv") || ext.equals("xml") || ext.equals("yaml") || ext.equals("yml") || ext.equals("ini")
                || ext.equals("cfg") || ext.equals("conf") || ext.equals("toml") || ext.equals("py") || ext.equals("js")
                || ext.equals("ts") || ext.equals("java") || ext.equals("kt") || ext.equals("c") || ext.equals("cpp")
                || ext.equals("h") || ext.equals("html") || ext.equals("css") || ext.equals("sql") || ext.equals("sh")
                || ext.equals("bat") || ext.equals("ps1") || ext.equals("iss") || ext.equals("spec") || ext.equals("zip")) return "text";
        return "other";
    }

    private File getPreviewCacheDir() {
        File d = new File(VaultManager.getVaultRoot(this), ".preview_cache");
        if (!d.exists()) d.mkdirs();
        return d;
    }

    private File downloadTempForPreview(String pcPath, String name) throws Exception {
        String base = FarmBotApi.getCleanBaseUrl(this);
        String cookie = FarmBotApi.getCookie(this);
        if (base.isEmpty() || !cookie.contains("fb_session=")) throw new IllegalStateException("Not paired with PC");
        String urlStr = base + "/api/pc/preview?raw=1&path=" + URLEncoder.encode(pcPath, "UTF-8");
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        conn.setConnectTimeout(15000);
        conn.setReadTimeout(120000);
        conn.setRequestProperty("Cookie", cookie);
        int code = conn.getResponseCode();
        if (code != 200) {
            conn.disconnect();
            throw new java.io.IOException("Preview HTTP " + code);
        }
        String cleanName = (name == null || name.isEmpty()) ? "preview.bin"
            : name.replace('\\', '_').replace('/', '_').replace(':', '_');
        File outFile = new File(getPreviewCacheDir(), cleanName);
        try (InputStream in = new BufferedInputStream(conn.getInputStream(), 65536);
             OutputStream out = new BufferedOutputStream(new FileOutputStream(outFile), 65536)) {
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) != -1) out.write(buf, 0, n);
        } finally {
            conn.disconnect();
        }
        return outFile;
    }

    private void openPcFileInExternalApp(String rawName, String pcPath, TextView statusTarget) {
        if (statusTarget != null) statusTarget.setText("Fetching " + rawName + " to open in app...");
        else Toast.makeText(this, "Opening " + rawName + "...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                File cached = downloadTempForPreview(pcPath, rawName);
                ui.post(() -> {
                    if (statusTarget != null) statusTarget.setText("Opened " + rawName + " (temp cache)");
                    openLocalFile(cached);
                });
            } catch (Exception e) {
                ui.post(() -> Toast.makeText(this, "Open failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
            }
        }, "FarmBot6-QuickOpen").start();
    }

    private void showPcFilePreview(String rawName, String pcPath) {
        final Dialog dlg = new Dialog(this, android.R.style.Theme_Black_NoTitleBar_Fullscreen);
        dlg.requestWindowFeature(Window.FEATURE_NO_TITLE);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(BG_DARK);

        // Top bar: title + Open + Copy + Close
        LinearLayout top = new LinearLayout(this);
        top.setOrientation(LinearLayout.HORIZONTAL);
        top.setGravity(Gravity.CENTER_VERTICAL);
        top.setBackgroundColor(CARD_BG);
        top.setPadding(dp(10), dp(10), dp(10), dp(10));

        TextView titleTv = new TextView(this);
        titleTv.setText(rawName);
        titleTv.setTextColor(TEXT_MAIN);
        titleTv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        titleTv.setTypeface(Typeface.DEFAULT_BOLD);
        titleTv.setSingleLine(true);
        titleTv.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        top.addView(titleTv, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        int curIdx = -1;
        for (int i = 0; i < currentPcFiles.size(); i++) {
            if (pcPath.equals(currentPcFiles.get(i)[1])) {
                curIdx = i;
                break;
            }
        }
        if (curIdx >= 0 && currentPcFiles.size() > 1) {
            titleTv.setText((curIdx + 1) + "/" + currentPcFiles.size() + " · " + rawName);
            final int prevIdx = curIdx - 1;
            final int nextIdx = curIdx + 1;
            Button prevFBtn = smallBtn("‹", PURPLE_SOFT, prevIdx >= 0 ? TEXT_MAIN : TEXT_MUTED);
            prevFBtn.setEnabled(prevIdx >= 0);
            prevFBtn.setOnClickListener(v -> {
                if (prevIdx >= 0 && prevIdx < currentPcFiles.size()) {
                    String[] it = currentPcFiles.get(prevIdx);
                    dlg.dismiss();
                    showPcFilePreview(it[0], it[1]);
                }
            });
            LinearLayout.LayoutParams pfp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            pfp.leftMargin = dp(4);
            top.addView(prevFBtn, pfp);

            Button nextFBtn = smallBtn("›", PURPLE_SOFT, nextIdx < currentPcFiles.size() ? TEXT_MAIN : TEXT_MUTED);
            nextFBtn.setEnabled(nextIdx < currentPcFiles.size());
            nextFBtn.setOnClickListener(v -> {
                if (nextIdx >= 0 && nextIdx < currentPcFiles.size()) {
                    String[] it = currentPcFiles.get(nextIdx);
                    dlg.dismiss();
                    showPcFilePreview(it[0], it[1]);
                }
            });
            LinearLayout.LayoutParams nfp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            nfp.leftMargin = dp(4);
            top.addView(nextFBtn, nfp);
        }

        Button openAppBtn = smallBtn("Open", PURPLE_SOFT, GREEN);
        LinearLayout.LayoutParams olp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        olp.leftMargin = dp(6);
        top.addView(openAppBtn, olp);

        Button copyBtn = smallBtn("Copy", PURPLE, Color.WHITE);
        LinearLayout.LayoutParams clp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        clp.leftMargin = dp(6);
        copyBtn.setOnClickListener(v -> {
            startCopyFromPc(pcPath, rawName);
            dlg.dismiss();
        });
        top.addView(copyBtn, clp);

        Button closeBtn = smallBtn("✕", CARD_BG, TEXT_MUTED);
        LinearLayout.LayoutParams xlp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        xlp.leftMargin = dp(6);
        closeBtn.setOnClickListener(v -> dlg.dismiss());
        top.addView(closeBtn, xlp);

        root.addView(top);

        FrameLayout stage = new FrameLayout(this);
        stage.setBackgroundColor(Color.BLACK);
        TextView statusTv = new TextView(this);
        statusTv.setText("Loading live preview...");
        statusTv.setTextColor(TEXT_MUTED);
        statusTv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        statusTv.setGravity(Gravity.CENTER);
        statusTv.setPadding(dp(20), dp(20), dp(20), dp(20));
        stage.addView(statusTv, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER));
        root.addView(stage, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        openAppBtn.setOnClickListener(v -> openPcFileInExternalApp(rawName, pcPath, statusTv));

        final PdfRenderer[] pdfHolder = new PdfRenderer[1];
        final ParcelFileDescriptor[] pfdHolder = new ParcelFileDescriptor[1];
        final VideoView[] videoHolder = new VideoView[1];
        dlg.setOnDismissListener(d -> {
            try { if (videoHolder[0] != null) videoHolder[0].stopPlayback(); } catch (Exception ignored) {}
            try { if (pdfHolder[0] != null) pdfHolder[0].close(); } catch (Exception ignored) {}
            try { if (pfdHolder[0] != null) pfdHolder[0].close(); } catch (Exception ignored) {}
        });

        dlg.setContentView(root);
        dlg.show();

        String kind = classifyExt(rawName);
        String base = FarmBotApi.getCleanBaseUrl(this);
        String cookie = FarmBotApi.getCookie(this);

        if ("video".equals(kind) || "audio".equals(kind)) {
            try {
                String lowN = rawName == null ? "" : rawName.toLowerCase(Locale.US);
                boolean needsTranscode = lowN.endsWith(".mkv") || lowN.endsWith(".avi") || lowN.endsWith(".wmv");
                String streamUrl = base + (needsTranscode ? "/api/pc/video-stream?path=" : "/api/pc/preview?raw=1&path=")
                    + URLEncoder.encode(pcPath, "UTF-8");
                VideoView vv = new VideoView(this);
                videoHolder[0] = vv;
                MediaController mc = new MediaController(this);
                mc.setAnchorView(vv);
                vv.setMediaController(mc);
                Map<String, String> hdrs = new HashMap<>();
                hdrs.put("Cookie", cookie);
                vv.setVideoURI(Uri.parse(streamUrl), hdrs);
                vv.setOnPreparedListener(mp -> {
                    statusTv.setVisibility(View.GONE);
                    vv.start();
                });
                vv.setOnErrorListener((mp, what, extra) -> {
                    statusTv.setVisibility(View.VISIBLE);
                    statusTv.setText("Inline playback unsupported for this codec — tap 'Open' above to play in your native player.");
                    return true;
                });
                stage.addView(vv, 0, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER));
            } catch (Exception e) {
                statusTv.setText("Stream error: " + e.getMessage());
            }
            return;
        }

        if ("image".equals(kind)) {
            new Thread(() -> {
                HttpURLConnection conn = null;
                try {
                    String u = base + "/api/pc/preview?path=" + URLEncoder.encode(pcPath, "UTF-8");
                    conn = (HttpURLConnection) new URL(u).openConnection();
                    conn.setConnectTimeout(12000);
                    conn.setReadTimeout(30000);
                    conn.setRequestProperty("Cookie", cookie);
                    if (conn.getResponseCode() != 200) throw new java.io.IOException("HTTP " + conn.getResponseCode());
                    Bitmap bmp;
                    try (InputStream is = new BufferedInputStream(conn.getInputStream(), 65536)) {
                        bmp = BitmapFactory.decodeStream(is);
                    }
                    if (bmp == null) throw new java.io.IOException("Failed to decode image");
                    ui.post(() -> {
                        if (!dlg.isShowing()) return;
                        stage.removeAllViews();
                        ImageView iv = new ImageView(PhoneVaultActivity.this);
                        iv.setScaleType(ImageView.ScaleType.FIT_CENTER);
                        iv.setImageBitmap(bmp);
                        attachPinchDoubleTapZoom(iv);
                        stage.addView(iv, new FrameLayout.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
                    });
                } catch (Exception e) {
                    ui.post(() -> statusTv.setText("Image preview failed: " + e.getMessage()));
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }, "FarmBot6-ImgPrev").start();
            return;
        }

        if ("text".equals(kind)) {
            new Thread(() -> {
                HttpURLConnection conn = null;
                try {
                    String u = base + "/api/pc/preview?path=" + URLEncoder.encode(pcPath, "UTF-8");
                    conn = (HttpURLConnection) new URL(u).openConnection();
                    conn.setConnectTimeout(12000);
                    conn.setReadTimeout(20000);
                    conn.setRequestProperty("Cookie", cookie);
                    if (conn.getResponseCode() != 200) throw new java.io.IOException("HTTP " + conn.getResponseCode());
                    ByteArrayOutputStream baos = new ByteArrayOutputStream();
                    try (InputStream is = conn.getInputStream()) {
                        byte[] buf = new byte[16384];
                        int n;
                        while ((n = is.read(buf)) != -1) baos.write(buf, 0, n);
                    }
                    final String text = baos.toString("UTF-8");
                    ui.post(() -> {
                        if (!dlg.isShowing()) return;
                        stage.removeAllViews();
                        stage.setBackgroundColor(BG_DARK);
                        ScrollView sv = new ScrollView(PhoneVaultActivity.this);
                        TextView tv = new TextView(PhoneVaultActivity.this);
                        tv.setText(text);
                        tv.setTextColor(TEXT_MAIN);
                        tv.setTypeface(Typeface.MONOSPACE);
                        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
                        tv.setTextIsSelectable(true);
                        tv.setPadding(dp(12), dp(12), dp(12), dp(24));
                        sv.addView(tv);
                        stage.addView(sv, new FrameLayout.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
                    });
                } catch (Exception e) {
                    ui.post(() -> statusTv.setText("Text preview failed: " + e.getMessage()));
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }, "FarmBot6-TxtPrev").start();
            return;
        }

        if ("pdf".equals(kind)) {
            new Thread(() -> {
                try {
                    File cached = downloadTempForPreview(pcPath, rawName);
                    ParcelFileDescriptor pfd = ParcelFileDescriptor.open(cached, ParcelFileDescriptor.MODE_READ_ONLY);
                    PdfRenderer renderer = new PdfRenderer(pfd);
                    pfdHolder[0] = pfd;
                    pdfHolder[0] = renderer;
                    final int totalPages = renderer.getPageCount();
                    final int[] pageIdx = new int[]{0};

                    ui.post(() -> {
                        if (!dlg.isShowing() || totalPages <= 0) return;
                        stage.removeAllViews();
                        LinearLayout col = new LinearLayout(PhoneVaultActivity.this);
                        col.setOrientation(LinearLayout.VERTICAL);

                        ImageView pageImg = new ImageView(PhoneVaultActivity.this);
                        pageImg.setScaleType(ImageView.ScaleType.FIT_CENTER);
                        pageImg.setBackgroundColor(Color.WHITE);
                        attachPinchDoubleTapZoom(pageImg);
                        col.addView(pageImg, new LinearLayout.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

                        LinearLayout nav = new LinearLayout(PhoneVaultActivity.this);
                        nav.setOrientation(LinearLayout.HORIZONTAL);
                        nav.setGravity(Gravity.CENTER);
                        nav.setBackgroundColor(CARD_BG);
                        nav.setPadding(dp(10), dp(8), dp(10), dp(8));
                        Button prevBtn = smallBtn("← Prev", PURPLE_SOFT, TEXT_MAIN);
                        TextView pageTv = new TextView(PhoneVaultActivity.this);
                        pageTv.setTextColor(TEXT_MAIN);
                        pageTv.setPadding(dp(16), 0, dp(16), 0);
                        Button nextBtn = smallBtn("Next →", PURPLE_SOFT, TEXT_MAIN);
                        nav.addView(prevBtn);
                        nav.addView(pageTv);
                        nav.addView(nextBtn);
                        col.addView(nav);
                        stage.addView(col, new FrameLayout.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

                        Runnable renderCur = () -> {
                            try (PdfRenderer.Page page = renderer.openPage(pageIdx[0])) {
                                int w = Math.min(1600, Math.max(800, page.getWidth() * 2));
                                int h = Math.max(1, Math.round(w * (float) page.getHeight() / (float) Math.max(1, page.getWidth())));
                                Bitmap bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
                                bmp.eraseColor(Color.WHITE);
                                page.render(bmp, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
                                pageImg.setImageBitmap(bmp);
                                pageTv.setText("Page " + (pageIdx[0] + 1) + " / " + totalPages);
                                prevBtn.setEnabled(pageIdx[0] > 0);
                                nextBtn.setEnabled(pageIdx[0] < totalPages - 1);
                            } catch (Exception ignored) {}
                        };
                        prevBtn.setOnClickListener(v -> { if (pageIdx[0] > 0) { pageIdx[0]--; renderCur.run(); } });
                        nextBtn.setOnClickListener(v -> { if (pageIdx[0] < totalPages - 1) { pageIdx[0]++; renderCur.run(); } });
                        renderCur.run();
                    });
                } catch (Exception e) {
                    ui.post(() -> statusTv.setText("PDF preview failed: " + e.getMessage() + "\nTap 'Open' above to open in your PDF reader."));
                }
            }, "FarmBot6-PdfPrev").start();
            return;
        }

        // Other file types (DOCX, XLSX, APK, etc.): offer direct 1-tap Open in Android App
        stage.removeAllViews();
        LinearLayout boxCol = new LinearLayout(this);
        boxCol.setOrientation(LinearLayout.VERTICAL);
        boxCol.setGravity(Gravity.CENTER);
        boxCol.setPadding(dp(24), dp(24), dp(24), dp(24));
        TextView info = new TextView(this);
        info.setText(rawName + "\n\nTap 'Open in Android App' to view immediately (temporary cache), or 'Copy' to save permanently in Phone Vault.");
        info.setTextColor(TEXT_MAIN);
        info.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        info.setGravity(Gravity.CENTER);
        boxCol.addView(info);
        Button bigOpen = smallBtn("Open in Android App", PURPLE, Color.WHITE);
        bigOpen.setPadding(dp(18), dp(12), dp(18), dp(12));
        LinearLayout.LayoutParams blp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        blp.topMargin = dp(18);
        bigOpen.setOnClickListener(v -> openPcFileInExternalApp(rawName, pcPath, info));
        boxCol.addView(bigOpen, blp);
        stage.addView(boxCol, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER));
    }

    private void copyActiveExplorerSelection() {
        if (transferBusy) {
            Toast.makeText(this, "Transfer already in progress...", Toast.LENGTH_SHORT).show();
            return;
        }
        Toast.makeText(this, "Checking Windows File Explorer selection...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                List<VaultManager.PcItem> items = VaultManager.fetchPcSelection(PhoneVaultActivity.this);
                if (items.isEmpty()) {
                    ui.post(() -> Toast.makeText(this, "No file/folder selected in Windows Explorer (or press Ctrl+C on PC)", Toast.LENGTH_LONG).show());
                    return;
                }
                transferBusy = true;
                for (int i = 0; i < items.size(); i++) {
                    VaultManager.PcItem it = items.get(i);
                    final int idx = i + 1;
                    final int tot = items.size();
                    VaultManager.copyFromPc(PhoneVaultActivity.this, it.path, it.name, (st, done, total) ->
                        ui.post(() -> showProgress("(" + idx + "/" + tot + ") " + st, done, total))
                    );
                }
                ui.post(() -> {
                    transferBusy = false;
                    hideProgress();
                    updateTabCounts();
                    Toast.makeText(this, "Copied " + items.size() + " item(s) permanently to Phone Vault!", Toast.LENGTH_LONG).show();
                    selectTab("vault");
                });
            } catch (Exception e) {
                ui.post(() -> {
                    transferBusy = false;
                    hideProgress();
                    Toast.makeText(this, "Copy failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            }
        }, "FarmBot6-CopySel").start();
    }

    private void startCopyFromPc(String pcPath, String name) {
        if (transferBusy) {
            Toast.makeText(this, "Another copy is already running...", Toast.LENGTH_SHORT).show();
            return;
        }
        transferBusy = true;
        showProgress("Starting copy: " + name + "...", 0, 0);
        new Thread(() -> {
            try {
                File saved = VaultManager.copyFromPc(PhoneVaultActivity.this, pcPath, name, (st, done, total) ->
                    ui.post(() -> showProgress(st, done, total))
                );
                ui.post(() -> {
                    transferBusy = false;
                    hideProgress();
                    updateTabCounts();
                    Toast.makeText(this, "Saved permanently to Phone Vault: " + saved.getName(), Toast.LENGTH_LONG).show();
                });
            } catch (Exception e) {
                ui.post(() -> {
                    transferBusy = false;
                    hideProgress();
                    Toast.makeText(this, "Copy failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            }
        }, "FarmBot6-CopyPc").start();
    }

    private void showProgress(String text, long done, long total) {
        transferBar.setVisibility(View.VISIBLE);
        if (total > 0) {
            int pct = (int) Math.min(100L, (done * 100L) / total);
            transferProg.setIndeterminate(false);
            transferProg.setProgress(pct);
            transferText.setText(text + " · " + VaultManager.formatBytes(done) + " / " + VaultManager.formatBytes(total) + " (" + pct + "%)");
        } else {
            transferProg.setIndeterminate(true);
            transferText.setText(text + (done > 0 ? " · " + VaultManager.formatBytes(done) : ""));
        }
    }

    private void hideProgress() {
        transferBar.setVisibility(View.GONE);
    }

    // ==================== TAB 2: PERMANENT PHONE VAULT ====================

    private void renderVault() {
        listContainer.removeAllViews();
        File targetDir = vaultSubDir != null && vaultSubDir.isDirectory()
            ? vaultSubDir
            : VaultManager.getActiveDir(this);
        boolean atRoot = (vaultSubDir == null);

        upBtn.setVisibility(atRoot ? View.GONE : View.VISIBLE);
        List<VaultManager.VaultItem> allItems = VaultManager.listDir(this, targetDir, false);
        List<VaultManager.VaultItem> items = new java.util.ArrayList<>();
        String filterLow = currentSearchQuery == null ? "" : currentSearchQuery.trim().toLowerCase(Locale.US);
        for (VaultManager.VaultItem it : allItems) {
            if (filterLow.isEmpty() || it.name.toLowerCase(Locale.US).contains(filterLow)) {
                items.add(it);
            }
        }
        long totalSz = VaultManager.computeSize(targetDir);
        pathLabel.setText(atRoot
            ? "Permanent Local Vault · " + items.size() + " items · " + VaultManager.formatBytes(totalSz)
            : "Vault / " + targetDir.getName() + " (" + VaultManager.formatBytes(totalSz) + ")");

        actionHeaderBtn.setVisibility(View.VISIBLE);
        actionHeaderBtn.setText("+ Browse PC");
        actionHeaderBtn.setBackground(box(PURPLE, CARD_LINE, 8));
        actionHeaderBtn.setOnClickListener(v -> selectTab("pc"));

        if (items.isEmpty()) {
            addInfoBanner(atRoot
                ? "Your Phone Vault is empty.\n\nTap '+ Browse PC' (or tap 'Copy→Phone' while viewing your PC screen) to download files & folders permanently to your phone!"
                : "This folder is empty.");
            return;
        }

        for (VaultManager.VaultItem it : items) {
            LinearLayout card = makeCard();
            String icon = it.isDir ? "📁 " : fileIcon(it.name);
            String sub = (it.isDir ? (it.childCount + " files · ") : "")
                + VaultManager.formatBytes(it.sizeBytes)
                + " · " + fmtDate.format(new Date(it.modifiedMs));
            LinearLayout info = makeInfoCol(icon + it.name, sub);
            info.setOnClickListener(v -> {
                if (it.isDir) {
                    vaultSubDir = it.file;
                    renderVault();
                } else {
                    openLocalFile(it.file);
                }
            });
            card.addView(info, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

            if (!it.isDir) {
                Button openBtn = smallBtn("Open", PURPLE_SOFT, GREEN);
                openBtn.setOnClickListener(v -> openLocalFile(it.file));
                LinearLayout.LayoutParams olp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
                olp.rightMargin = dp(4);
                card.addView(openBtn, olp);

                Button moreBtn = smallBtn("⋯", CARD_BG, TEXT_MAIN);
                moreBtn.setOnClickListener(v -> showVaultItemMenu(it));
                card.addView(moreBtn);
            } else {
                Button binBtn = smallBtn("Bin", RED_BG, RED);
                binBtn.setOnClickListener(v -> {
                    VaultManager.moveToBin(this, it.file);
                    updateTabCounts();
                    renderVault();
                    Toast.makeText(this, "Moved folder to Bin", Toast.LENGTH_SHORT).show();
                });
                card.addView(binBtn);
            }
            listContainer.addView(card);
        }
    }

    private void showVaultItemMenu(VaultManager.VaultItem it) {
        String[] opts = new String[]{"Open File", "Share File", "Export Copy to Downloads", "Move to Bin"};
        new AlertDialog.Builder(this)
            .setTitle(it.name)
            .setItems(opts, (d, which) -> {
                if (which == 0) {
                    openLocalFile(it.file);
                } else if (which == 1) {
                    shareLocalFile(it.file);
                } else if (which == 2) {
                    try {
                        boolean ok = VaultManager.exportToPublicDownloads(this, it.file);
                        Toast.makeText(this, ok ? "Exported to Downloads/FarmBotVault!" : "Export failed", Toast.LENGTH_LONG).show();
                    } catch (Exception e) {
                        Toast.makeText(this, "Export error: " + e.getMessage(), Toast.LENGTH_LONG).show();
                    }
                } else if (which == 3) {
                    VaultManager.moveToBin(this, it.file);
                    updateTabCounts();
                    renderVault();
                    Toast.makeText(this, "Moved to Bin (recoverable)", Toast.LENGTH_SHORT).show();
                }
            })
            .show();
    }

    private void openLocalFile(File f) {
        try {
            Uri uri = VaultFileProvider.getUriForFile(this, f);
            String mime = VaultFileProvider.guessMime(f.getName());
            Intent i = new Intent(Intent.ACTION_VIEW);
            i.setDataAndType(uri, mime);
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(Intent.createChooser(i, "Open " + f.getName()));
        } catch (Exception e) {
            Toast.makeText(this, "No viewer app found: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void shareLocalFile(File f) {
        try {
            Uri uri = VaultFileProvider.getUriForFile(this, f);
            String mime = VaultFileProvider.guessMime(f.getName());
            Intent i = new Intent(Intent.ACTION_SEND);
            i.setType(mime);
            i.putExtra(Intent.EXTRA_STREAM, uri);
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(Intent.createChooser(i, "Share " + f.getName()));
        } catch (Exception e) {
            Toast.makeText(this, "Share failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    // ==================== TAB 3: RECYCLE BIN ====================

    private void renderBin() {
        listContainer.removeAllViews();
        upBtn.setVisibility(View.GONE);
        List<VaultManager.VaultItem> items = VaultManager.listBin(this);
        long binSz = VaultManager.computeSize(VaultManager.getBinDir(this));
        pathLabel.setText("Recycle Bin · " + items.size() + " items · " + VaultManager.formatBytes(binSz));

        actionHeaderBtn.setVisibility(items.isEmpty() ? View.GONE : View.VISIBLE);
        actionHeaderBtn.setText("Clear Bin");
        actionHeaderBtn.setBackground(box(RED_BG, RED, 8));
        actionHeaderBtn.setTextColor(RED);
        actionHeaderBtn.setOnClickListener(v -> new AlertDialog.Builder(this)
            .setTitle("Clear Recycle Bin?")
            .setMessage("Permanently delete all " + items.size() + " item(s) (" + VaultManager.formatBytes(binSz) + ")? This cannot be undone.")
            .setPositiveButton("Clear Bin", (d, w) -> {
                int removed = VaultManager.clearBin(this);
                updateTabCounts();
                renderBin();
                Toast.makeText(this, "Cleared " + removed + " item(s) permanently", Toast.LENGTH_SHORT).show();
            })
            .setNegativeButton("Cancel", null)
            .show());

        if (items.isEmpty()) {
            addInfoBanner("Recycle Bin is empty.\n\nItems you remove from Phone Vault stay safely here until you Restore them or tap 'Clear Bin'.");
            return;
        }

        for (VaultManager.VaultItem it : items) {
            LinearLayout card = makeCard();
            String icon = it.isDir ? "📁 " : fileIcon(it.name);
            String sub = VaultManager.formatBytes(it.sizeBytes) + " · In Bin";
            card.addView(makeInfoCol(icon + it.name, sub), new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

            Button restoreBtn = smallBtn("Restore", PURPLE_SOFT, GREEN);
            restoreBtn.setOnClickListener(v -> {
                VaultManager.restoreFromBin(this, it.file);
                updateTabCounts();
                renderBin();
                Toast.makeText(this, "Restored to Phone Vault", Toast.LENGTH_SHORT).show();
            });
            LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            rlp.rightMargin = dp(4);
            card.addView(restoreBtn, rlp);

            Button delBtn = smallBtn("Delete", RED_BG, RED);
            delBtn.setOnClickListener(v -> new AlertDialog.Builder(this)
                .setTitle("Delete Permanently?")
                .setMessage("Delete \"" + it.name + "\" forever?")
                .setPositiveButton("Delete Forever", (d, w) -> {
                    VaultManager.deleteForever(it.file);
                    updateTabCounts();
                    renderBin();
                })
                .setNegativeButton("Cancel", null)
                .show());
            card.addView(delBtn);
            listContainer.addView(card);
        }
    }

    // ==================== UI HELPERS ====================

    private LinearLayout makeCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.HORIZONTAL);
        card.setGravity(Gravity.CENTER_VERTICAL);
        card.setBackground(box(CARD_BG, CARD_LINE, 10));
        card.setPadding(dp(12), dp(10), dp(10), dp(10));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = dp(8);
        card.setLayoutParams(lp);
        return card;
    }

    private LinearLayout makeInfoCol(String title, String subtitle) {
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setPadding(0, 0, dp(8), 0);
        TextView t = new TextView(this);
        t.setText(title);
        t.setTextColor(TEXT_MAIN);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        t.setTypeface(Typeface.DEFAULT_BOLD);
        t.setSingleLine(true);
        t.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        TextView s = new TextView(this);
        s.setText(subtitle);
        s.setTextColor(TEXT_MUTED);
        s.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        s.setSingleLine(true);
        s.setEllipsize(TextUtils.TruncateAt.END);
        col.addView(t);
        col.addView(s);
        return col;
    }

    private void addSectionTitle(String txt) {
        TextView tv = new TextView(this);
        tv.setText(txt);
        tv.setTextColor(Color.parseColor("#A78BFA"));
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        tv.setTypeface(Typeface.DEFAULT_BOLD);
        tv.setPadding(dp(4), dp(8), dp(4), dp(6));
        listContainer.addView(tv);
    }

    private void addInfoBanner(String txt) {
        TextView tv = new TextView(this);
        tv.setText(txt);
        tv.setTextColor(TEXT_MUTED);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        tv.setBackground(box(CARD_BG, CARD_LINE, 10));
        tv.setPadding(dp(16), dp(18), dp(16), dp(18));
        listContainer.addView(tv);
    }

    private static String fileIcon(String name) {
        String low = name == null ? "" : name.toLowerCase(Locale.US);
        if (low.endsWith(".jpg") || low.endsWith(".jpeg") || low.endsWith(".png") || low.endsWith(".webp") || low.endsWith(".gif")) return "🖼️ ";
        if (low.endsWith(".mp4") || low.endsWith(".mkv") || low.endsWith(".mov") || low.endsWith(".webm")) return "🎬 ";
        if (low.endsWith(".mp3") || low.endsWith(".wav") || low.endsWith(".flac")) return "🎵 ";
        if (low.endsWith(".pdf")) return "📕 ";
        if (low.endsWith(".zip") || low.endsWith(".rar") || low.endsWith(".7z")) return "🗜️ ";
        if (low.endsWith(".apk") || low.endsWith(".exe")) return "📦 ";
        return "📄 ";
    }
}
