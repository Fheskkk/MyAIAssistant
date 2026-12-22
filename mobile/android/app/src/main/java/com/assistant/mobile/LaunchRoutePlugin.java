package com.assistant.mobile;

import android.content.Intent;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

/** 把桌面小部件的启动意图传给 WebView；不持有网络或第二套连接配置。 */
@CapacitorPlugin(name = "LaunchRoute")
public class LaunchRoutePlugin extends Plugin {
    private JSObject payload(Intent intent) {
        boolean openRecord = intent != null
                && intent.getBooleanExtra(QuickWidgetProvider.EXTRA_OPEN_RECORD, false);
        JSObject result = new JSObject();
        result.put("route", openRecord ? "accounting" : "chat");
        result.put("openRecord", openRecord);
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
