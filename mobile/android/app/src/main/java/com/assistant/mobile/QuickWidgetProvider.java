package com.assistant.mobile;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.Context;
import android.content.Intent;
import android.widget.RemoteViews;

import java.text.DecimalFormat;
import java.text.DecimalFormatSymbols;
import java.util.Locale;

/** 4×1 账本小部件：显示最近发布的本月收支，点击直达记一笔。 */
public class QuickWidgetProvider extends AppWidgetProvider {
    public static final String EXTRA_OPEN_RECORD = "open_record";

    @Override
    public void onUpdate(Context context, AppWidgetManager manager, int[] ids) {
        for (int id : ids) {
            render(context, manager, id);
        }
    }

    static void render(Context context, AppWidgetManager manager, int widgetId) {
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.widget_quick);
        String month = LedgerWidgetStore.month(context);
        String monthLabel = month.matches("\\d{4}-\\d{2}")
                ? Integer.parseInt(month.substring(5, 7)) + "月 · 支出"
                : "本月 · 支出";
        views.setTextViewText(R.id.widget_month, monthLabel);
        views.setTextViewText(R.id.widget_expense, "¥" + format(LedgerWidgetStore.expense(context)));
        views.setTextViewText(R.id.widget_income, "收入 ¥" + format(LedgerWidgetStore.income(context)));

        Intent intent = new Intent(context, MainActivity.class)
                .putExtra(EXTRA_OPEN_RECORD, true)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent pending = PendingIntent.getActivity(
                context, 0, intent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.widget_root, pending);
        manager.updateAppWidget(widgetId, views);
    }

    private static String format(long minor) {
        DecimalFormat format = new DecimalFormat("#,##0.00",
                DecimalFormatSymbols.getInstance(Locale.CHINA));
        return format.format(minor / 100.0);
    }
}
