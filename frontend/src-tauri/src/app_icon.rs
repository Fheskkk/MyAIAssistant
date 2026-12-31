//! 桌面窗口图标与托盘图标：默认跟随 AI 助手头像，没有用户开关。
//!
//! 换头像后由前端自动同步（`app_icon_sync_from_avatar`），启动时恢复上次保存的头像；
//! 图标文件只位于本机应用配置目录。作用面只有运行中的窗口（标题栏 / Alt-Tab /
//! 未固定到任务栏时的任务栏按钮）与托盘；安装包、exe、快捷方式、开始菜单与
//! 固定到任务栏的图标永远是打包图标。
//!
//! 头像先整成图标形状：中心裁正方形 + 盒式缩小到 256px——非正方头像不拉伸，
//! 小尺寸不再靠系统把 4096px 的原图硬缩。

use std::fs;
use std::path::{Path, PathBuf};

use tauri::image::Image;
use tauri::{AppHandle, Manager};

const APP_ICON_FILE: &str = "avatar-app-icon";
const MAX_APP_ICON_BYTES: usize = 16 * 1024 * 1024;
const MAX_APP_ICON_DIMENSION: u32 = 4096;
/// 图标边长：Windows 大图标 32px（DPI 缩放后约 48）、托盘 16–24px；256 足够且内存小。
const APP_ICON_SIZE: u32 = 256;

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
    Ok(to_app_icon(icon))
}

/// 中心裁正方形，再按整数倍盒式缩小到不超过 `APP_ICON_SIZE`。
fn to_app_icon(icon: Image<'static>) -> Image<'static> {
    let (width, height) = (icon.width(), icon.height());
    let side = width.min(height);
    let rgba = icon.rgba();
    let (x0, y0) = ((width - side) / 2, (height - side) / 2);
    let row_bytes = side as usize * 4;
    let mut square = Vec::with_capacity(side as usize * side as usize * 4);
    for y in y0..y0 + side {
        let start = ((y * width + x0) * 4) as usize;
        square.extend_from_slice(&rgba[start..start + row_bytes]);
    }
    // ceil：缩小后边长 ≤ 256（scale ≥ 2）
    let scale = side.div_ceil(APP_ICON_SIZE);
    if scale <= 1 {
        return Image::new_owned(square, side, side);
    }
    let out_side = side / scale;
    let samples = scale * scale;
    let mut out = Vec::with_capacity(out_side as usize * out_side as usize * 4);
    for oy in 0..out_side {
        for ox in 0..out_side {
            let mut sum = [0u32; 4];
            for dy in 0..scale {
                let row = ((oy * scale + dy) * side + ox * scale) as usize * 4;
                for dx in 0..scale {
                    let pixel = row + dx as usize * 4;
                    for (total, channel) in sum.iter_mut().zip(&square[pixel..pixel + 4]) {
                        *total += *channel as u32;
                    }
                }
            }
            out.extend(sum.iter().map(|total| (*total / samples) as u8));
        }
    }
    Image::new_owned(out, out_side, out_side)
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

/// 启动时恢复上次保存的头像；缺失或损坏时保留打包图标，不阻断启动。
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

    fn solid(width: u32, height: u32, rgba: [u8; 4]) -> Image<'static> {
        Image::new_owned(rgba.repeat(width as usize * height as usize), width, height)
    }

    #[test]
    fn accepts_bundled_png_and_rejects_invalid_input() {
        let bundled = include_bytes!("../icons/icon.png");
        let icon = decode_icon(bundled).expect("bundled png");
        assert!(icon.width() <= APP_ICON_SIZE && icon.height() <= APP_ICON_SIZE);
        assert_eq!(icon.width(), icon.height()); // 中心裁正方形
        assert!(decode_icon(&[]).is_err());
        assert!(decode_icon(b"not an image").is_err());
        assert!(decode_icon(&vec![0; MAX_APP_ICON_BYTES + 1]).is_err());
    }

    #[test]
    fn wide_image_is_center_cropped_to_a_square() {
        // 4x2：左右两列红、中间两列绿 → 裁中间 2x2，全绿。
        let mut rgba = Vec::new();
        for _ in 0..2 {
            for x in 0..4 {
                let mut px = [255u8, 0, 0, 255];
                if x == 1 || x == 2 {
                    px = [0, 255, 0, 255];
                }
                rgba.extend_from_slice(&px);
            }
        }
        let icon = to_app_icon(Image::new_owned(rgba, 4, 2));
        assert_eq!((icon.width(), icon.height()), (2, 2));
        let pixels: &[[u8; 4]] = icon.rgba().as_chunks::<4>().0;
        assert!(pixels.iter().all(|px| *px == [0u8, 255, 0, 255]));
    }

    #[test]
    fn large_image_is_box_downscaled_to_the_cap() {
        // 1024x1024 → 256x256（4x4 块取平均）；右下角最后一块里只有右下 1 个像素是红，
        // 其余全蓝 → 缩小后右下角那格 = 平均后取整：红 255/16 → 15，蓝 15×255/16 → 239。
        let side = 1024;
        let mut rgba = vec![0u8; side as usize * side as usize * 4];
        for (index, px) in rgba.as_chunks_mut::<4>().0.iter_mut().enumerate() {
            let (x, y) = (index as u32 % side, index as u32 / side);
            let mut color = [0u8, 0, 255, 255];
            if x == side - 1 && y == side - 1 {
                color = [255, 0, 0, 255];
            }
            px.copy_from_slice(&color);
        }
        let icon = to_app_icon(Image::new_owned(rgba, side, side));
        assert_eq!((icon.width(), icon.height()), (256, 256));
        let pixels: &[[u8; 4]] = icon.rgba().as_chunks::<4>().0;
        let last = pixels.last().copied().expect("last pixel");
        assert_eq!(last, [15u8, 0, 239, 255]);
    }

    #[test]
    fn small_image_keeps_its_size() {
        let icon = to_app_icon(solid(64, 64, [1, 2, 3, 255]));
        assert_eq!((icon.width(), icon.height()), (64, 64));
        assert_eq!(icon.rgba(), [1, 2, 3, 255].repeat(64 * 64));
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
