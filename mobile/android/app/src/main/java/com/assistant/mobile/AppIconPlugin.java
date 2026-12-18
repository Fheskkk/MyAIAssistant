package com.assistant.mobile;

import android.content.ComponentName;
import android.content.pm.PackageManager;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

/** 在两个打包好的启动入口之间切换；任时刻先启用目标，避免桌面没有入口。 */
@CapacitorPlugin(name = "AppIcon")
public class AppIconPlugin extends Plugin {
    private static final String DEFAULT_ALIAS = "com.assistant.mobile.IconDefault";
    private static final String AI_ALIAS = "com.assistant.mobile.IconAi";

    private ComponentName component(String className) {
        return new ComponentName(getContext().getPackageName(), className);
    }

    @PluginMethod
    public void get(PluginCall call) {
        try {
            int state = getContext().getPackageManager()
                    .getComponentEnabledSetting(component(AI_ALIAS));
            JSObject result = new JSObject();
            result.put("choice", state == PackageManager.COMPONENT_ENABLED_STATE_ENABLED
                    ? "ai" : "default");
            call.resolve(result);
        } catch (Exception error) {
            call.reject("读取桌面图标设置失败：" + error.getMessage());
        }
    }

    @PluginMethod
    public void set(PluginCall call) {
        String choice = call.getString("choice", "");
        if (!"ai".equals(choice) && !"default".equals(choice)) {
            call.reject("未知图标选项");
            return;
        }
        ComponentName target = component("ai".equals(choice) ? AI_ALIAS : DEFAULT_ALIAS);
        ComponentName other = component("ai".equals(choice) ? DEFAULT_ALIAS : AI_ALIAS);
        PackageManager manager = getContext().getPackageManager();
        try {
            manager.setComponentEnabledSetting(
                    target,
                    PackageManager.COMPONENT_ENABLED_STATE_ENABLED,
                    PackageManager.DONT_KILL_APP);
            manager.setComponentEnabledSetting(
                    other,
                    PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
                    PackageManager.DONT_KILL_APP);
            JSObject result = new JSObject();
            result.put("choice", choice);
            call.resolve(result);
        } catch (Exception error) {
            // 只完成一半时恢复原入口，避免桌面同时出现两个图标。
            try {
                manager.setComponentEnabledSetting(
                        other,
                        PackageManager.COMPONENT_ENABLED_STATE_ENABLED,
                        PackageManager.DONT_KILL_APP);
                manager.setComponentEnabledSetting(
                        target,
                        PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
                        PackageManager.DONT_KILL_APP);
            } catch (Exception rollbackError) {
                error.addSuppressed(rollbackError);
            }
            call.reject("切换桌面图标失败：" + error.getMessage());
        }
    }
}
