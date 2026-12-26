package com.assistant.mobile;

import android.app.Activity;
import android.content.ClipData;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.provider.OpenableColumns;
import android.webkit.MimeTypeMap;

import androidx.activity.result.ActivityResult;
import androidx.activity.result.PickVisualMediaRequest;
import androidx.activity.result.contract.ActivityResultContracts;

import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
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
 * - 另提供 pickImages()：系统照片选择器（Photo Picker，按「照片 / 相册」多选），
 *   同样走临时 URI 授权复制到缓存，不申请相册权限；尺寸上限交给 Web 导入队列统一判定。
 */
@CapacitorPlugin(name = "GalleryShare")
public class GallerySharePlugin extends Plugin {
    private static final int MAX_FILES = 100;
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

    /**
     * 系统照片选择器多选（ActivityResultContracts.PickMultipleVisualMedia 自动按系统版本
     * 选择 Photo Picker 或回退 SAF，零相册权限）。用户取消 resolve 空数组；无法调起时 reject，
     * 由 Web 层回退 <input type="file">。
     */
    @PluginMethod
    public void pickImages(final PluginCall call) {
        ActivityResultContracts.PickMultipleVisualMedia contract =
                new ActivityResultContracts.PickMultipleVisualMedia(MAX_FILES);
        PickVisualMediaRequest request =
                new PickVisualMediaRequest.Builder()
                        .setMediaType(ActivityResultContracts.PickVisualMedia.ImageOnly.INSTANCE)
                        .build();
        Intent intent = contract.createIntent(getContext(), request);
        if (intent.resolveActivity(getContext().getPackageManager()) == null) {
            intent = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                    .setType("image/*")
                    .addCategory(Intent.CATEGORY_OPENABLE)
                    .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        }
        if (intent.resolveActivity(getContext().getPackageManager()) == null) {
            call.reject("没有可用的系统图片选择器");
            return;
        }
        startActivityForResult(call, intent, "onImagesPicked");
    }

    @ActivityCallback
    private void onImagesPicked(PluginCall call, ActivityResult result) {
        if (call == null) {
            return;
        }
        if (result.getResultCode() != Activity.RESULT_OK || result.getData() == null) {
            call.resolve(empty());
            return;
        }
        final List<Uri> uris = new ArrayList<>();
        int truncatedCount = 0;
        Intent data = result.getData();
        ClipData clip = data.getClipData();
        if (clip != null) {
            // 回退文件选择器（ACTION_OPEN_DOCUMENT）本身不限张数：超上限部分不能静默丢弃，
            // 通过 truncatedCount 告知 Web 层提示用户；系统 Photo Picker 已按 MAX_FILES 限量。
            truncatedCount = Math.max(0, clip.getItemCount() - MAX_FILES);
            int count = Math.min(clip.getItemCount(), MAX_FILES);
            for (int i = 0; i < count; i++) {
                Uri uri = clip.getItemAt(i).getUri();
                if (uri != null) {
                    uris.add(uri);
                }
            }
        } else if (data.getData() != null) {
            uris.add(data.getData());
        }
        final int dropped = truncatedCount;
        new Thread(() -> {
            JSObject resultBody = collectUris(uris, 0L);
            resultBody.put("truncatedCount", dropped);
            call.resolve(resultBody);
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
        return collectUris(uris, MAX_BYTES);
    }

    private JSObject collectUris(List<Uri> uris, long maxBytes) {
        JSArray files = new JSArray();
        if (uris.size() > MAX_FILES) {
            uris = uris.subList(0, MAX_FILES);
        }
        int index = 0;
        for (Uri uri : uris) {
            JSObject entry = copy(uri, index, maxBytes);
            if (entry != null) {
                files.put(entry);
            }
            index += 1;
        }
        JSObject result = new JSObject();
        result.put("files", files);
        return result;
    }

    private JSObject copy(Uri uri, int index, long maxBytes) {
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
                if (maxBytes > 0 && total > maxBytes) {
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
