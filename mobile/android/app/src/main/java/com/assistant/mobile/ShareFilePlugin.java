package com.assistant.mobile;

import android.content.Intent;
import android.net.Uri;

import androidx.core.content.FileProvider;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.File;

/** 分享 Cache/share 下由 Web 层写入的账本文件；拒绝任何路径穿越。 */
@CapacitorPlugin(name = "ShareFile")
public class ShareFilePlugin extends Plugin {
    @PluginMethod
    public void share(PluginCall call) {
        String fileName = call.getString("fileName");
        String mimeType = call.getString("mimeType", "application/octet-stream");
        String title = call.getString("title", "分享账本文件");
        if (fileName == null || fileName.isEmpty()
                || fileName.contains("/") || fileName.contains("\\")
                || fileName.contains("..")) {
            call.reject("fileName 非法");
            return;
        }
        File shareDir = new File(getContext().getCacheDir(), "share");
        File file = new File(shareDir, fileName);
        if (!file.exists() || !file.isFile()) {
            call.reject("待分享文件不存在");
            return;
        }
        try {
            Uri uri = FileProvider.getUriForFile(
                    getContext(), getContext().getPackageName() + ".fileprovider", file);
            Intent intent = new Intent(Intent.ACTION_SEND);
            intent.setType(mimeType);
            intent.putExtra(Intent.EXTRA_STREAM, uri);
            intent.putExtra(Intent.EXTRA_SUBJECT, title);
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            Intent chooser = Intent.createChooser(intent, title);
            chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            getContext().startActivity(chooser);
            JSObject result = new JSObject();
            result.put("started", true);
            call.resolve(result);
        } catch (Exception e) {
            call.reject("无法打开系统分享面板：" + e.getMessage());
        }
    }
}
