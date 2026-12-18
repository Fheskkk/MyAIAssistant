package com.assistant.mobile;

import android.content.SharedPreferences;

import androidx.biometric.BiometricManager;
import androidx.biometric.BiometricPrompt;
import androidx.core.content.ContextCompat;
import androidx.fragment.app.FragmentActivity;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.util.concurrent.Executor;

/** 账本应用锁：开关存应用私有偏好，认证由系统生物识别/设备凭据完成。 */
@CapacitorPlugin(name = "AppLock")
public class AppLockPlugin extends Plugin {
    private static final String PREFS = "accounting_lock";
    private static final String KEY_ENABLED = "enabled";

    private SharedPreferences prefs() {
        return getContext().getSharedPreferences(PREFS, android.content.Context.MODE_PRIVATE);
    }

    @PluginMethod
    public void isEnabled(PluginCall call) {
        JSObject result = new JSObject();
        result.put("enabled", prefs().getBoolean(KEY_ENABLED, false));
        call.resolve(result);
    }

    @PluginMethod
    public void setEnabled(PluginCall call) {
        boolean enabled = Boolean.TRUE.equals(call.getBoolean("enabled"));
        prefs().edit().putBoolean(KEY_ENABLED, enabled).apply();
        setSecureWindow(enabled);
        JSObject result = new JSObject();
        result.put("enabled", enabled);
        call.resolve(result);
    }

    private void setSecureWindow(boolean secure) {
        FragmentActivity activity = getActivity();
        if (activity == null) {
            return;
        }
        activity.runOnUiThread(() -> {
            if (secure) {
                activity.getWindow().addFlags(
                        android.view.WindowManager.LayoutParams.FLAG_SECURE);
            } else {
                activity.getWindow().clearFlags(
                        android.view.WindowManager.LayoutParams.FLAG_SECURE);
            }
        });
    }

    @PluginMethod
    public void unlock(PluginCall call) {
        FragmentActivity activity = getActivity();
        if (activity == null) {
            call.reject("Activity unavailable");
            return;
        }
        BiometricManager manager = BiometricManager.from(getContext());
        int canAuthenticate = manager.canAuthenticate(
                BiometricManager.Authenticators.BIOMETRIC_WEAK
                        | BiometricManager.Authenticators.DEVICE_CREDENTIAL);
        if (canAuthenticate != BiometricManager.BIOMETRIC_SUCCESS) {
            setSecureWindow(false);
            JSObject result = new JSObject();
            result.put("unlocked", false);
            result.put("reason", "no-lock-screen");
            call.resolve(result);
            return;
        }

        Executor executor = ContextCompat.getMainExecutor(getContext());
        BiometricPrompt prompt = new BiometricPrompt(activity, executor,
                new BiometricPrompt.AuthenticationCallback() {
                    @Override
                    public void onAuthenticationSucceeded(
                            BiometricPrompt.AuthenticationResult result) {
                        setSecureWindow(false);
                        JSObject value = new JSObject();
                        value.put("unlocked", true);
                        call.resolve(value);
                    }

                    @Override
                    public void onAuthenticationError(int errorCode, CharSequence errString) {
                        JSObject value = new JSObject();
                        value.put("unlocked", false);
                        value.put("reason", "cancelled");
                        value.put("message", errString == null ? "" : errString.toString());
                        call.resolve(value);
                    }
                });
        BiometricPrompt.PromptInfo info = new BiometricPrompt.PromptInfo.Builder()
                .setTitle("解锁账本")
                .setSubtitle("验证以查看账目")
                .setAllowedAuthenticators(
                        BiometricManager.Authenticators.BIOMETRIC_WEAK
                                | BiometricManager.Authenticators.DEVICE_CREDENTIAL)
                .build();
        activity.runOnUiThread(() -> {
            try {
                prompt.authenticate(info);
            } catch (Exception e) {
                JSObject value = new JSObject();
                value.put("unlocked", false);
                value.put("reason", "unavailable");
                call.resolve(value);
            }
        });
    }
}
