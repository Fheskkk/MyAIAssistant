//! 桌面 APP 图标：保存当前 AI 头像（手动确认或换头像后自动同步）并在启动时恢复。
//!
//! 图标文件只位于本机应用配置目录；不追踪 Live2D 形象变化。
//! 自定义图标作用于主窗口（含任务栏）与托盘，安装包/快捷方式仍使用打包图标。

use std::fs;
use std::path::{Path, PathBuf};

use tauri::image::Image;
use tauri::{AppHandle, Manager};

const APP_ICON_FILE: &str = "avatar-app-icon";
const MAX_APP_ICON_BYTES: usize = 16 * 1024 * 1024;
const MAX_APP_ICON_DIMENSION: u32 = 4096;

fn decode_icon(bytes: &[u8]) -> Result<Image<'static>, String> {
    if bytes.is_empty() {
        return Err("头像文件为空".into());
    }
    if bytes.len() > MAX_APP_ICON_BYTES {
        return Err("头像文件不能超过 16 MB".into());
    }
    let icon = Image::from_bytes(bytes).map_err(|e| format!("头像不是受支持的图片：{e}"))?;
    if icon.width() == 0
        || icon.height() == 0
        || icon.width() > MAX_APP_ICON_DIMENSION
        || icon.height() > MAX_APP_ICON_DIMENSION
    {
        return Err("头像图片尺寸须为 1–4096 像素".into());
    }
    Ok(icon)
}

fn icon_path(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_config_dir()
        .map(|dir| dir.join(APP_ICON_FILE))
        .map_err(|e| format!("无法定位应用图标配置目录：{e}"))
}

/// 同目录临时文件 + rename，失败时保留上一次可用图标。
fn write_icon_atomic(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| "应用图标路径没有父目录".to_string())?;
    fs::create_dir_all(parent).map_err(|e| format!("创建应用图标目录失败：{e}"))?;
    let temp = path.with_extension(format!("{}.tmp", std::process::id()));
    if let Err(error) = fs::write(&temp, bytes) {
        let _ = fs::remove_file(&temp);
        return Err(format!("写入应用图标临时文件失败：{error}"));
    }
    if let Err(error) = fs::rename(&temp, path) {
        let _ = fs::remove_file(&temp);
        return Err(format!("保存应用图标失败：{error}"));
    }
    Ok(())
}

fn apply_icon(app: &AppHandle, icon: &Image<'static>) -> Result<(), String> {
    let main = app
        .get_webview_window("main")
        .ok_or_else(|| "主窗口不存在".to_string())?;
    main.set_icon(icon.clone())
        .map_err(|e| format!("设置主窗口图标失败：{e}"))?;
    let tray = app
        .tray_by_id("main")
        .ok_or_else(|| "托盘图标不存在".to_string())?;
    tray.set_icon(Some(icon.clone()))
        .map_err(|e| format!("设置托盘图标失败：{e}"))?;
    Ok(())
}

/// 启动时恢复上次显式应用的头像；缺失或损坏时保留出厂图标，不阻断启动。
pub fn restore_saved_icon(app: &AppHandle) {
    let path = match icon_path(app) {
        Ok(path) => path,
        Err(error) => {
            eprintln!("{error}");
            return;
        }
    };
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return,
        Err(error) => {
            eprintln!("读取已保存应用图标失败：{error}");
            return;
        }
    };
    match decode_icon(&bytes).and_then(|icon| apply_icon(app, &icon)) {
        Ok(()) => {}
        Err(error) => eprintln!("恢复已保存应用图标失败：{error}"),
    }
}

/// 单次命令完成校验、持久化与自动重启；校验/写入失败时不会退出应用。
#[tauri::command]
pub fn app_icon_set_from_avatar(app: AppHandle, bytes: Vec<u8>) -> Result<(), String> {
    let _ = decode_icon(&bytes)?;
    let path = icon_path(&app)?;
    write_icon_atomic(&path, &bytes)?;
    tauri::process::restart(&app.env());
}

/// AI 头像更换后的自动同步：持久化并立即应用到主窗口与托盘，不重启应用。
#[tauri::command]
pub fn app_icon_sync_from_avatar(app: AppHandle, bytes: Vec<u8>) -> Result<(), String> {
    let icon = decode_icon(&bytes)?;
    let path = icon_path(&app)?;
    write_icon_atomic(&path, &bytes)?;
    apply_icon(&app, &icon)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_icon_path(name: &str) -> PathBuf {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        std::env::temp_dir().join(format!(
            "assistant-app-icon-{}-{nonce}-{name}",
            std::process::id()
        ))
    }

    #[test]
    fn accepts_bundled_png_and_rejects_invalid_input() {
        let bundled = include_bytes!("../icons/icon.png");
        assert!(decode_icon(bundled).is_ok());
        assert!(decode_icon(&[]).is_err());
        assert!(decode_icon(b"not an image").is_err());
        assert!(decode_icon(&vec![0; MAX_APP_ICON_BYTES + 1]).is_err());
    }

    #[test]
    fn atomic_save_replaces_existing_icon() {
        let path = temp_icon_path("replace");
        write_icon_atomic(&path, b"old").expect("initial save");
        write_icon_atomic(&path, b"new").expect("replacement save");
        assert_eq!(fs::read(&path).expect("read saved icon"), b"new");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_dir(path.parent().expect("parent"));
    }
}
