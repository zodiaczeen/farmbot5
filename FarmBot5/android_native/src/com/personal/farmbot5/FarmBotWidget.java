package com.personal.farmbot5;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.os.Build;
import android.view.View;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

public class FarmBotWidget extends AppWidgetProvider {
    public static final String ACTION_REFRESH = "com.personal.farmbot5.WIDGET_REFRESH";
    public static final String ACTION_PAUSE = "com.personal.farmbot5.WIDGET_PAUSE";
    public static final String ACTION_RESUME = "com.personal.farmbot5.WIDGET_RESUME";
    private static final String KEY_WIDGET_TOKEN = "widget_action_token";
    private static final String EXTRA_WIDGET_TOKEN = "com.personal.farmbot5.EXTRA_WIDGET_TOKEN";

    private static synchronized String getWidgetToken(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(FarmBotApi.PREFS_NAME, Context.MODE_PRIVATE);
        String tok = prefs.getString(KEY_WIDGET_TOKEN, "");
        if (tok == null || tok.isEmpty()) {
            tok = java.util.UUID.randomUUID().toString();
            prefs.edit().putString(KEY_WIDGET_TOKEN, tok).apply();
        }
        return tok;
    }

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager, int[] appWidgetIds) {
        for (int appWidgetId : appWidgetIds) {
            renderWidget(context, appWidgetManager, appWidgetId);
        }
        new Thread(() -> {
            FarmBotApi.fetchStatus(context);
            updateAll(context);
        }).start();
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        super.onReceive(context, intent);
        if (intent == null || intent.getAction() == null) return;
        String act = intent.getAction();
        if (ACTION_REFRESH.equals(act) || ACTION_PAUSE.equals(act) || ACTION_RESUME.equals(act)) {
            // Reject forged broadcasts from external apps by requiring our private per-install widget token.
            String provided = intent.getStringExtra(EXTRA_WIDGET_TOKEN);
            String expected = getWidgetToken(context);
            if (provided == null || !provided.equals(expected)) {
                return;
            }
            PendingResult pr = goAsync();
            new Thread(() -> {
                try {
                    if (ACTION_PAUSE.equals(act)) {
                        FarmBotApi.sendActionAll(context, "pause");
                    } else if (ACTION_RESUME.equals(act)) {
                        FarmBotApi.sendActionAll(context, "resume");
                    }
                    FarmBotApi.fetchStatus(context);
                    updateAll(context);
                } finally {
                    pr.finish();
                }
            }).start();
        }
    }

    public static void updateAll(Context context) {
        AppWidgetManager mgr = AppWidgetManager.getInstance(context);
        ComponentName cn = new ComponentName(context, FarmBotWidget.class);
        int[] ids = mgr.getAppWidgetIds(cn);
        if (ids == null || ids.length == 0) return;
        for (int id : ids) {
            renderWidget(context, mgr, id);
        }
    }

    private static void bindAccount(
        RemoteViews rv, JSONObject a,
        int cardId, int nameId, int metaId, int stateId,
        int goldId, int elixirId, int darkId,
        int goldBarId, int elixirBarId
    ) {
        if (a == null) {
            rv.setViewVisibility(cardId, View.GONE);
            return;
        }
        rv.setViewVisibility(cardId, View.VISIBLE);
        rv.setTextViewText(nameId, a.optString("name", "Account"));
        rv.setTextViewText(metaId, a.optString("meta", ""));
        rv.setTextViewText(stateId, a.optString("state", "Idle"));
        rv.setTextViewText(goldId, a.optString("gold", "G —"));
        rv.setTextViewText(elixirId, a.optString("elixir", "E —"));
        rv.setTextViewText(darkId, a.optString("dark", "DE —"));
        rv.setProgressBar(goldBarId, 100, a.optInt("gold_pct", 0), false);
        rv.setProgressBar(elixirBarId, 100, a.optInt("elixir_pct", 0), false);

        String kind = a.optString("kind", "muted");
        if ("green".equals(kind)) {
            rv.setInt(stateId, "setBackgroundResource", R.drawable.widget_pill_green);
            rv.setTextColor(stateId, Color.parseColor("#6EE7B7"));
        } else if ("amber".equals(kind)) {
            rv.setInt(stateId, "setBackgroundResource", R.drawable.widget_pill_amber);
            rv.setTextColor(stateId, Color.parseColor("#FDE68A"));
        } else if ("red".equals(kind)) {
            rv.setInt(stateId, "setBackgroundResource", R.drawable.widget_pill_red);
            rv.setTextColor(stateId, Color.parseColor("#FCA5A5"));
        } else {
            rv.setInt(stateId, "setBackgroundResource", R.drawable.widget_pill_muted);
            rv.setTextColor(stateId, Color.parseColor("#D8C8F5"));
        }
    }

    private static void renderWidget(Context context, AppWidgetManager mgr, int widgetId) {
        SharedPreferences prefs = context.getSharedPreferences(FarmBotApi.PREFS_NAME, Context.MODE_PRIVATE);
        String badge = prefs.getString(FarmBotApi.KEY_SUMMARY_STATUS, "Tap Refresh");
        String updated = prefs.getString(FarmBotApi.KEY_SUMMARY_UPDATED, "");
        String rawJson = prefs.getString(FarmBotApi.KEY_WIDGET_ACCOUNTS, "[]");

        RemoteViews rv = new RemoteViews(context.getPackageName(), R.layout.widget_farmbot);
        rv.setTextViewText(R.id.widget_status, badge);
        rv.setTextViewText(R.id.widget_updated, updated);
        if ("Offline".equals(badge) || "Not Paired".equals(badge)) {
            rv.setTextColor(R.id.widget_status, Color.parseColor("#F87171"));
        } else if (badge.contains("Active")) {
            rv.setTextColor(R.id.widget_status, Color.parseColor("#6EE7B7"));
        } else {
            rv.setTextColor(R.id.widget_status, Color.parseColor("#A78BFA"));
        }

        JSONObject a1 = null;
        JSONObject a2 = null;
        try {
            JSONArray arr = new JSONArray(rawJson);
            if (arr.length() > 0) a1 = arr.optJSONObject(0);
            if (arr.length() > 1) a2 = arr.optJSONObject(1);
        } catch (Exception ignored) {
        }

        if (a1 == null) {
            // Show clean placeholder card before first sync
            rv.setViewVisibility(R.id.acct1_card, View.VISIBLE);
            rv.setTextViewText(R.id.a1_name, "Tap Refresh to connect");
            rv.setTextViewText(R.id.a1_meta, "");
            rv.setTextViewText(R.id.a1_state, badge);
            rv.setTextViewText(R.id.a1_gold, "G —");
            rv.setTextViewText(R.id.a1_elixir, "E —");
            rv.setTextViewText(R.id.a1_dark, "DE —");
            rv.setProgressBar(R.id.a1_gold_bar, 100, 0, false);
            rv.setProgressBar(R.id.a1_elixir_bar, 100, 0, false);
            rv.setViewVisibility(R.id.acct2_card, View.GONE);
        } else {
            bindAccount(rv, a1, R.id.acct1_card, R.id.a1_name, R.id.a1_meta, R.id.a1_state,
                R.id.a1_gold, R.id.a1_elixir, R.id.a1_dark, R.id.a1_gold_bar, R.id.a1_elixir_bar);
            bindAccount(rv, a2, R.id.acct2_card, R.id.a2_name, R.id.a2_meta, R.id.a2_state,
                R.id.a2_gold, R.id.a2_elixir, R.id.a2_dark, R.id.a2_gold_bar, R.id.a2_elixir_bar);
        }

        int piFlags = Build.VERSION.SDK_INT >= 23
            ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE)
            : PendingIntent.FLAG_UPDATE_CURRENT;

        Intent openIntent = new Intent(context, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        rv.setOnClickPendingIntent(R.id.widget_root, PendingIntent.getActivity(context, 300, openIntent, piFlags));

        rv.setOnClickPendingIntent(R.id.widget_btn_resume, broadcastPi(context, ACTION_RESUME, 301, piFlags));
        rv.setOnClickPendingIntent(R.id.widget_btn_pause, broadcastPi(context, ACTION_PAUSE, 302, piFlags));
        rv.setOnClickPendingIntent(R.id.widget_btn_refresh, broadcastPi(context, ACTION_REFRESH, 303, piFlags));

        mgr.updateAppWidget(widgetId, rv);
    }

    private static PendingIntent broadcastPi(Context ctx, String action, int reqCode, int flags) {
        Intent i = new Intent(ctx, FarmBotWidget.class);
        i.setAction(action);
        i.putExtra(EXTRA_WIDGET_TOKEN, getWidgetToken(ctx));
        return PendingIntent.getBroadcast(ctx, reqCode, i, flags);
    }
}
