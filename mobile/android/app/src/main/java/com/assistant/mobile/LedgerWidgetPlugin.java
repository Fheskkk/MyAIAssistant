package com.assistant.mobile;

import android.appwidget.AppWidgetManager;
import android.content.ComponentName;
import android.content.Context;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

/** Web 层发布月汇总后立即刷新桌面小部件。 */
@CapacitorPlugin(name = "LedgerWidget")
public class LedgerWidgetPlugin extends Plugin {
    @PluginMethod
    public void publish(PluginCall call) {
        String month = call.getString("month", "");
        String expense = call.getString("expenseMinor", "0");
        String income = call.getString("incomeMinor", "0");
        LedgerWidgetStore.publish(getContext(), month, expense, income);
        refreshWidgets();
        call.resolve();
    }

    @PluginMethod
    public void refresh(PluginCall call) {
        refreshWidgets();
        call.resolve();
    }

    private void refreshWidgets() {
        Context context = getContext();
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        ComponentName component = new ComponentName(context, QuickWidgetProvider.class);
        int[] ids = manager.getAppWidgetIds(component);
        for (int id : ids) {
            QuickWidgetProvider.render(context, manager, id);
        }
    }
}
