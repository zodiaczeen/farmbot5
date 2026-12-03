package com.personal.farmbot5;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.net.URLEncoder;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.List;
import java.util.Locale;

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
        LinearLayout card = makeCard();
        LinearLayout info = makeInfoCol(title, subtitle);
        if (isDir) {
            info.setOnClickListener(v -> loadPcFolder(pcPath));
        }
        card.addView(info, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        Button copyBtn = smallBtn("Copy→Phone", PURPLE, Color.WHITE);
        copyBtn.setOnClickListener(v -> startCopyFromPc(pcPath, rawName));
        card.addView(copyBtn);
        listContainer.addView(card);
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
