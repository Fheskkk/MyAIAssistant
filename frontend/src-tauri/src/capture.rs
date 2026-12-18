//! shell capture ——壳端屏幕捕获本体（壳端半面）。
//!
//! capture_request 驱动（服务端下发面；仅请求驱动，零定时/后台监控）：
//! 捕获光标所在显示器整屏（取不到光标位置兜底主显示器并记日志）→ PNG →
//! base64 + 五元组 metadata（display/logical_size/device_size/scale_factor/method）
//! 回传；DRM 黑屏（全帧近黑像素启发式）→ black_screen，权限拒绝 → permission_denied，
//! 其余失败 → capture_failed。任何失败以 Err 结构化返回（kind 经 invoke 拒绝值
//! 透传给 TS 管线），不崩壳、不断连接。
//!
//! 平台差异（错误与边界）：v1 只实现壳目标平台 Windows（GDI BitBlt）；
//! 其余平台一律 capture_failed（不做平台探测矩阵）。黑屏启发式阈值/占比为壳端
//! 常量（非配置键）。
//!
//! 光标屏判定走 tauri 运行时面（cursor_position → monitor_from_point →
//! primary_monitor 兜底），GDI 只做位块搬运与像素读取；兼容位图在 GetDIBits
//! 前必须先取消选择（MSDN 前置条件）。Windows 目标外的本机 check 只覆盖
//! 非 Windows 支路——Windows 支路经 cargo xwin check 验证。

use serde::Serialize;
use tauri::AppHandle;

/// 结构化失败（kind ∈ black_screen / permission_denied / capture_failed——
/// 三帧族冻结集）。
#[derive(Debug, Clone, Serialize)]
pub struct CaptureFailure {
    pub kind: String,
    pub message: String,
}

impl CaptureFailure {
    fn new(kind: &str, message: impl Into<String>) -> Self {
        Self {
            kind: kind.to_string(),
            message: message.into(),
        }
    }

    fn black_screen(message: impl Into<String>) -> Self {
        Self::new("black_screen", message)
    }

    fn permission_denied(message: impl Into<String>) -> Self {
        Self::new("permission_denied", message)
    }

    fn failed(message: impl Into<String>) -> Self {
        Self::new("capture_failed", message)
    }
}

// 回复面类型 pub：#[tauri::command] 宏生成的包装在 generate_handler! 调用点
// （crate 根）按名引用签名内全部类型——非 pub 即 E0446。
#[derive(Debug, Clone, Serialize)]
pub struct CaptureSize {
    width: u32,
    height: u32,
}

/// 五元组 metadata（显示器标识/逻辑尺寸/设备像素尺寸/scale factor/
/// 捕获方式 v1 恒 fullscreen）。HiDPI 双尺寸并存，不做逻辑像素模糊化。
#[derive(Debug, Clone, Serialize)]
pub struct CaptureMetadata {
    display: String,
    logical_size: CaptureSize,
    device_size: CaptureSize,
    scale_factor: f64,
    method: &'static str,
}

#[derive(Debug, Clone, Serialize)]
pub struct CaptureReply {
    image_b64: String,
    metadata: CaptureMetadata,
}

/// 黑屏启发式常量：单像素 max(r,g,b) ≤ 近黑阈值，且近黑像素占比 ≥ 占比阈值
/// → black_screen（DRM 受保护内容在 GDI 路径整帧出黑）。
const BLACK_PIXEL_THRESHOLD: u8 = 8;
const BLACK_RATIO_THRESHOLD: f64 = 0.995;

/// 捕获方式 v1 恒 fullscreen（无窗口定向/region）。
const CAPTURE_METHOD: &str = "fullscreen";

/// 光标所在屏判定结果：display 标识 + 设备像素尺寸 + scale factor + 物理原点。
#[derive(Debug, Clone)]
struct MonitorRect {
    display: String,
    width: u32,
    height: u32,
    scale: f64,
    x: i32,
    y: i32,
}

/// 截屏命令（capture_request 的壳端执行体；TS 侧经 window.__TAURI__.core.invoke
/// 调用）。async = 跑在异步运行时线程池，不阻塞壳事件循环（不抢焦点不卡顿）。
#[tauri::command]
pub async fn shell_capture_screen(app: AppHandle) -> Result<CaptureReply, CaptureFailure> {
    // 平台差异（错误与边界）：v1 只实现 Windows 目标平台；其余 capture_failed。
    #[cfg(windows)]
    {
        capture_windows(&app)
    }
    #[cfg(not(windows))]
    {
        let _ = &app;
        Err(CaptureFailure::failed(
            "shell capture is windows-only in v1",
        ))
    }
}

/// 光标所在屏判定：cursor_position → monitor_from_point；光标位置或
/// 命中监视器取不到 → 兜底主显示器（记日志）。
#[cfg(windows)]
fn locate_cursor_monitor(app: &AppHandle) -> Result<MonitorRect, CaptureFailure> {
    let cursor = match app.cursor_position() {
        Ok(pos) => Some(pos),
        Err(e) => {
            log::warn!("capture: cursor_position unavailable, fallback to primary monitor: {e}");
            None
        }
    };

    let monitor = match cursor {
        Some(pos) => match app.monitor_from_point(pos.x, pos.y) {
            Ok(Some(m)) => Some(m),
            Ok(None) => {
                log::warn!("capture: no monitor at cursor point, fallback to primary monitor");
                None
            }
            Err(e) => {
                log::warn!("capture: monitor_from_point failed ({e}), fallback to primary monitor");
                None
            }
        },
        None => None,
    };

    let monitor = match monitor {
        Some(m) => m,
        None => app
            .primary_monitor()
            .map_err(|e| CaptureFailure::failed(format!("primary_monitor failed: {e}")))?
            .ok_or_else(|| CaptureFailure::failed("no primary monitor detected"))?,
    };

    let display = monitor
        .name()
        .cloned()
        .unwrap_or_else(|| "unknown".to_string());
    Ok(MonitorRect {
        display,
        width: monitor.size().width,
        height: monitor.size().height,
        scale: monitor.scale_factor(),
        x: monitor.position().x,
        y: monitor.position().y,
    })
}

#[cfg(windows)]
fn capture_windows(app: &AppHandle) -> Result<CaptureReply, CaptureFailure> {
    use base64::{engine::general_purpose::STANDARD, Engine as _};

    let rect = locate_cursor_monitor(app)?;
    if rect.width == 0 || rect.height == 0 {
        return Err(CaptureFailure::failed(format!(
            "degenerate monitor size {}x{}",
            rect.width, rect.height
        )));
    }
    // scale 因子防御（tauri 面恒 >0；除零保护只为健全性）
    let scale = if rect.scale > 0.0 { rect.scale } else { 1.0 };
    let logical = CaptureSize {
        width: (rect.width as f64 / scale).round() as u32,
        height: (rect.height as f64 / scale).round() as u32,
    };

    let rgba = blt_monitor_rgba(rect.x, rect.y, rect.width, rect.height)?;

    // DRM 黑屏启发式（先于 PNG 编码——省一步编解码）
    if is_near_black(&rgba) {
        return Err(CaptureFailure::black_screen(
            "captured frame is near-black (protected content or blocked desktop)",
        ));
    }

    let png = encode_png(&rgba, rect.width, rect.height)?;
    Ok(CaptureReply {
        image_b64: STANDARD.encode(png),
        metadata: CaptureMetadata {
            display: rect.display,
            logical_size: logical,
            device_size: CaptureSize {
                width: rect.width,
                height: rect.height,
            },
            scale_factor: scale,
            method: CAPTURE_METHOD,
        },
    })
}

/// GDI 整屏位块搬运：桌面 DC → 兼容位图（BitBlt，含 CAPTUREBLT 分层窗）→
/// GetDIBits 读回 top-down BGRA → 逐像素转 RGBA。失败分类：显式
/// E_ACCESSDENIED → permission_denied，其余 → capture_failed（不崩壳）。
#[cfg(windows)]
fn blt_monitor_rgba(x: i32, y: i32, w: u32, h: u32) -> Result<Vec<u8>, CaptureFailure> {
    use windows::core::Error;
    use windows::Win32::Foundation::E_ACCESSDENIED;
    use windows::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC,
        GetDIBits, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT,
        DIB_RGB_COLORS, HGDIOBJ, SRCCOPY,
    };

    // GDI 失败大多无明细可取，统一 capture_failed；显式拒绝才升格 permission_denied。
    fn classify(err: Error) -> CaptureFailure {
        if err.code() == E_ACCESSDENIED {
            CaptureFailure::permission_denied(format!("gdi access denied: {err}"))
        } else {
            CaptureFailure::failed(format!("gdi failure: {err}"))
        }
    }

    // GetDIBits 读回（前置：位图未选中进任何 DC）+ BGRA→RGBA（top-down 行序）
    fn read_back(
        screen: windows::Win32::Graphics::Gdi::HDC,
        bmp: windows::Win32::Graphics::Gdi::HBITMAP,
        wi: i32,
        hi: i32,
        h: u32,
        buf_len: usize,
    ) -> Result<Vec<u8>, CaptureFailure> {
        unsafe {
            let mut buf = vec![0u8; buf_len];
            let mut bi = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: core::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: wi,
                    biHeight: -hi, // 负高 = top-down 行序
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    biSizeImage: buf_len as u32,
                    ..Default::default()
                },
                ..Default::default()
            };
            let rows = GetDIBits(
                screen,
                bmp,
                0,
                h,
                Some(buf.as_mut_ptr().cast()),
                &mut bi,
                DIB_RGB_COLORS,
            );
            if rows != hi {
                return Err(CaptureFailure::failed(format!(
                    "GetDIBits rows={rows} (expect {hi})"
                )));
            }
            for px in buf.as_chunks_mut::<4>().0 {
                px.swap(0, 2); // BGRA → RGBA
            }
            Ok(buf)
        }
    }

    let (wi, hi) = (w as i32, h as i32);
    let buf_len = w as usize * h as usize * 4;

    unsafe {
        let screen = GetDC(None);
        if screen.is_invalid() {
            return Err(CaptureFailure::failed("GetDC(desktop) failed"));
        }
        let out = (|| -> Result<Vec<u8>, CaptureFailure> {
            let mem = CreateCompatibleDC(Some(screen));
            if mem.is_invalid() {
                return Err(CaptureFailure::failed("CreateCompatibleDC failed"));
            }
            let bmp = CreateCompatibleBitmap(screen, wi, hi);
            if bmp.is_invalid() {
                let _ = DeleteDC(mem);
                return Err(CaptureFailure::failed("CreateCompatibleBitmap failed"));
            }
            let old: HGDIOBJ = SelectObject(mem, bmp.into());
            let blt = BitBlt(mem, 0, 0, wi, hi, Some(screen), x, y, SRCCOPY | CAPTUREBLT);
            // 无论成败先取消选择（GetDIBits 前置：位图不得选中进任何 DC）
            let _ = SelectObject(mem, old);
            let out = match blt {
                Ok(()) => read_back(screen, bmp, wi, hi, h, buf_len),
                Err(e) => Err(classify(e)),
            };
            let _ = DeleteObject(bmp.into());
            let _ = DeleteDC(mem);
            out
        })();

        ReleaseDC(None, screen);
        // 失败分类已在闭包内收口（BitBlt 显式拒绝升格，其余 capture_failed）——
        // 此处 out 已是 Result<_, CaptureFailure>，不再二次映射。
        out
    }
}

/// 全帧近黑像素启发式：近黑像素（max(r,g,b) ≤ 阈值）占比 ≥ 占比阈值 → true。
#[cfg(windows)]
fn is_near_black(rgba: &[u8]) -> bool {
    let pixels = rgba.len() / 4;
    if pixels == 0 {
        return true;
    }
    let black = rgba
        .as_chunks::<4>()
        .0
        .iter()
        .filter(|px| {
            px[0] <= BLACK_PIXEL_THRESHOLD
                && px[1] <= BLACK_PIXEL_THRESHOLD
                && px[2] <= BLACK_PIXEL_THRESHOLD
        })
        .count();
    black as f64 >= BLACK_RATIO_THRESHOLD * pixels as f64
}

/// RGBA → PNG 编码（png crate，8bit RGBA）。
#[cfg(windows)]
fn encode_png(rgba: &[u8], w: u32, h: u32) -> Result<Vec<u8>, CaptureFailure> {
    let mut out = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut out, w, h);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        let mut writer = encoder
            .write_header()
            .map_err(|e| CaptureFailure::failed(format!("png header: {e}")))?;
        writer
            .write_image_data(rgba)
            .map_err(|e| CaptureFailure::failed(format!("png data: {e}")))?;
    }
    Ok(out)
}
