package com.personal.farmbot5;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.widget.RemoteViews;

public class FarmBotWidget extends AppWidgetProvider {
    public static final String ACTION_REFRESH = "com.personal.farmbot5.WIDGET_REFRESH";
    public static final String ACTION_PAUSE = "com.personal.farmbot5.WIDGET_PAUSE";
    public static final String ACTION_RESUME = "com.personal.farmbot5.WIDGET_RESUME";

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

    private static void renderWidget(Context context, AppWidgetManager mgr, int widgetId) {
        SharedPreferences prefs = context.getSharedPreferences(FarmBotApi.PREFS_NAME, Context.MODE_PRIVATE);
        String badge = prefs.getString(FarmBotApi.KEY_SUMMARY_STATUS, "Tap Refresh");
        String line1 = prefs.getString(FarmBotApi.KEY_SUMMARY_LINE1, "Open FarmBot 5 to connect");
        String line2 = prefs.getString(FarmBotApi.KEY_SUMMARY_LINE2, "");

        RemoteViews rv = new RemoteViews(context.getPackageName(), R.layout.widget_farmbot);
        rv.setTextViewText(R.id.widget_status, badge);
        rv.setTextViewText(R.id.widget_line1, line1);
        rv.setTextViewText(R.id.widget_line2, line2);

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
        return PendingIntent.getBroadcast(ctx, reqCode, i, flags);
    }
}
