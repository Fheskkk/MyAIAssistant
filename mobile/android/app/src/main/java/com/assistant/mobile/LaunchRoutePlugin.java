package com.assistant.mobile;

import android.content.Intent;
import android.content.ComponentName;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

/** 把启动 Alias 的来源传给 WebView；不持有网络或第二套连接配置。 */
@CapacitorPlugin(name = "LaunchRoute")
public class LaunchRoutePlugin extends Plugin {
    private static final String ACCOUNTING_ALIAS = "Accounting";

    private String routeFrom(Intent intent) {
        if (intent == null || intent.getComponent() == null) {
            return "chat";
        }
        ComponentName component = intent.getComponent();
        String className = component.getClassName();
        if (className != null && className.endsWith("." + ACCOUNTING_ALIAS)) {
            return "accounting";
        }
        return "chat";
    }

    private JSObject payload(Intent intent) {
        JSObject result = new JSObject();
        String route = routeFrom(intent);
        boolean openRecord = intent != null
                && intent.getBooleanExtra(QuickWidgetProvider.EXTRA_OPEN_RECORD, false);
        if (openRecord) {
            route = "accounting";
        }
        result.put("route", route);
        result.put("openRecord", openRecord);
        result.put("component", intent != null && intent.getComponent() != null
                ? intent.getComponent().getClassName() : "");
        return result;
    }

    @PluginMethod
    public void getInitial(PluginCall call) {
        call.resolve(payload(getActivity() != null ? getActivity().getIntent() : null));
    }

    @Override
    protected void handleOnNewIntent(Intent intent) {
        super.handleOnNewIntent(intent);
        if (getActivity() != null) {
            getActivity().setIntent(intent);
        }
        notifyListeners("routeChange", payload(intent), false);
    }
}
