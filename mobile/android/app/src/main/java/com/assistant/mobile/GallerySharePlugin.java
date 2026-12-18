package com.assistant.mobile;

import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.provider.OpenableColumns;
import android.webkit.MimeTypeMap;

import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.Closeable;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * 其他应用分享进来的图片：把 content:// 复制到应用缓存目录，只把路径交给 Web 层。
 *
 * 设计：
 * - 冷启动：启动 Intent 由 getPending() 读一次（initialConsumed 防重复复制）；
 * - 热启动（singleTask）：onNewIntent → shareReceived 事件；
 * - 单张上限 10MB（与服务端一致），超过的直接跳过并由 Web 层给出原因；
 * - 不申请存储权限（分享 URI 自带读授权），也不在原生层做业务判断。
 */
@CapacitorPlugin(name = "GalleryShare")
public class GallerySharePlugin extends Plugin {
    private static final int MAX_FILES = 50;
    private static final long MAX_BYTES = 10L * 1024 * 1024;

    private boolean initialConsumed = false;

    @PluginMethod
    public void getPending(final PluginCall call) {
        Intent intent = null;
        if (!initialConsumed && getActivity() != null) {
            initialConsumed = true;
            intent = getActivity().getIntent();
        }
        if (!isShareIntent(intent)) {
            call.resolve(empty());
            return;
        }
        final Intent source = intent;
        new Thread(() -> call.resolve(collect(source))).start();
    }

    @Override
    protected void handleOnNewIntent(Intent intent) {
        super.handleOnNewIntent(intent);
        if (!isShareIntent(intent)) {
            return;
        }
        final Intent source = intent;
        new Thread(() -> {
            final JSObject payload = collect(source);
            if (getActivity() != null) {
                getActivity().runOnUiThread(
                        () -> notifyListeners("shareReceived", payload, false));
            }
        }).start();
    }

    private boolean isShareIntent(Intent intent) {
        if (intent == null) {
            return false;
        }
        String action = intent.getAction();
        return Intent.ACTION_SEND.equals(action)
                || Intent.ACTION_SEND_MULTIPLE.equals(action);
    }

    private JSObject empty() {
        JSObject result = new JSObject();
        result.put("files", new JSArray());
        return result;
    }

    private JSObject collect(Intent intent) {
        JSArray files = new JSArray();
        List<Uri> uris = new ArrayList<>();
        try {
            if (Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
                ArrayList<Uri> list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
                if (list != null) {
                    uris.addAll(list);
                }
            } else {
                Uri single = intent.getParcelableExtra(Intent.EXTRA_STREAM);
                if (single != null) {
                    uris.add(single);
                }
            }
        } catch (Exception ignored) {
            // 个别 ROM 的 Intent 结构异常：当作没有图片，交给界面提示
        }
        if (uris.size() > MAX_FILES) {
            uris = uris.subList(0, MAX_FILES);
        }
        int index = 0;
        for (Uri uri : uris) {
            JSObject entry = copy(uri, index);
            if (entry != null) {
                files.put(entry);
            }
            index += 1;
        }
        JSObject result = new JSObject();
        result.put("files", files);
        return result;
    }

    private JSObject copy(Uri uri, int index) {
        if (uri == null) {
            return null;
        }
        String mime = String.valueOf(
                getContext().getContentResolver().getType(uri) != null
                        ? getContext().getContentResolver().getType(uri)
                        : "image/*");
        String name = displayName(uri);
        if (name == null || name.isEmpty()) {
            name = "shared-" + System.currentTimeMillis() + "-" + index + "." + extension(mime);
        }
        File dir = new File(getContext().getCacheDir(), "gallery-share");
        if (!dir.exists() && !dir.mkdirs()) {
            return null;
        }
        File target = new File(
                dir, System.currentTimeMillis() + "-" + index + "-" + sanitize(name));
        InputStream input = null;
        FileOutputStream output = null;
        try {
            input = getContext().getContentResolver().openInputStream(uri);
            if (input == null) {
                return null;
            }
            output = new FileOutputStream(target);
            byte[] buffer = new byte[8192];
            long total = 0;
            int read;
            while ((read = input.read(buffer)) > 0) {
                total += read;
                if (total > MAX_BYTES) {
                    closeQuietly(output);
                    output = null;
                    target.delete();
                    return null;
                }
                output.write(buffer, 0, read);
            }
            JSObject entry = new JSObject();
            entry.put("path", target.getAbsolutePath());
            entry.put("name", name);
            entry.put("mimeType", mime);
            entry.put("size", total);
            return entry;
        } catch (Exception error) {
            target.delete();
            return null;
        } finally {
            closeQuietly(input);
            closeQuietly(output);
        }
    }

    private String displayName(Uri uri) {
        Cursor cursor = null;
        try {
            cursor = getContext().getContentResolver().query(uri, null, null, null, null);
            if (cursor != null && cursor.moveToFirst()) {
                int index = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (index >= 0) {
                    return cursor.getString(index);
                }
            }
        } catch (Exception ignored) {
            // 拿不到名字就用时间戳生成的
        } finally {
            if (cursor != null) {
                cursor.close();
            }
        }
        return null;
    }

    private String extension(String mime) {
        String ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(mime);
        return ext == null || ext.isEmpty() ? "jpg" : ext;
    }

    private String sanitize(String name) {
        return name.replaceAll("[\\\\/:*?\"<>|\\s]+", "_");
    }

    private void closeQuietly(Closeable closeable) {
        if (closeable == null) {
            return;
        }
        try {
            closeable.close();
        } catch (Exception ignored) {
            // 关闭失败不影响已复制的数据
        }
    }
}
