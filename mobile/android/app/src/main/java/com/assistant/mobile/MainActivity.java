package com.assistant.mobile;

import android.content.ComponentName;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.view.WindowManager;

import androidx.lifecycle.Lifecycle;
import androidx.lifecycle.LifecycleEventObserver;

import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(ApkInstallerPlugin.class);
        restoreLauncherEntry();
        registerPlugin(LaunchRoutePlugin.class);
        registerPlugin(AppLockPlugin.class);
        registerPlugin(ShareFilePlugin.class);
        registerPlugin(LedgerWidgetPlugin.class);
        registerPlugin(GallerySharePlugin.class);
        super.onCreate(savedInstanceState);

        getLifecycle().addObserver((LifecycleEventObserver) (source, event) -> {
            if (event == Lifecycle.Event.ON_STOP && ledgerLockEnabled()) {
                runOnUiThread(() -> getWindow().addFlags(
                        WindowManager.LayoutParams.FLAG_SECURE));
            } else if (event == Lifecycle.Event.ON_START && !ledgerLockEnabled()) {
                runOnUiThread(() -> getWindow().clearFlags(
                        WindowManager.LayoutParams.FLAG_SECURE));
            }
        });
    }

    /**
     * 「使用 AI 头像作为 APP 图标」开关已下线：曾拨到 AI 图标的安装里，默认启动入口
     * （IconDefault）被禁用；升级后 AI 别名已不存在，若不恢复默认入口，桌面会没有图标。
     * 每次启动幂等地把默认入口重置回清单状态。
     */
    private void restoreLauncherEntry() {
        getPackageManager().setComponentEnabledSetting(
                new ComponentName(getPackageName(), getPackageName() + ".IconDefault"),
                PackageManager.COMPONENT_ENABLED_STATE_DEFAULT, PackageManager.DONT_KILL_APP);
    }

    private boolean ledgerLockEnabled() {
        return getSharedPreferences("accounting_lock", MODE_PRIVATE)
                .getBoolean("enabled", false);
    }
}
