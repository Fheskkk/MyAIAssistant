package com.assistant.mobile;

import android.os.Bundle;
import android.view.WindowManager;

import androidx.lifecycle.Lifecycle;
import androidx.lifecycle.LifecycleEventObserver;

import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(ApkInstallerPlugin.class);
        registerPlugin(AppIconPlugin.class);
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

    private boolean ledgerLockEnabled() {
        return getSharedPreferences("accounting_lock", MODE_PRIVATE)
                .getBoolean("enabled", false);
    }
}
