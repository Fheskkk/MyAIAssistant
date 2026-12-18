#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

// Assistant Desktop 壳入口（桌面壳基座 + 形象窗口互动 + 自动更新）：
// 主窗口 = 完整 SPA（file:// 形态下经引导态首启填后端地址）；
// 形象窗口 = 第二 webview（label "overlay"——透明无边框置顶，加载
//   index.html#/companion?mode=overlay 单页双形态，前端零 @tauri-apps 依赖）；
// 托盘 = 常驻入口（打开 / 主窗显隐 / 形象互动模式 check / 显示形象 check /
//   检查更新 / 退出）。
// 点任一窗口关闭 = 隐藏到托盘（进程常驻），托盘「退出」才真退——单用户桌面
// 工具语义，无确认对话框。
// 视图层零分叉：前端 src/ 不引入任何 @tauri-apps/* 依赖；更新能力经壳侧 Rust
// 命令 + 窗口事件暴露——前端只读 window.__TAURI__ 全局桥，零包依赖。
// 形象窗口默认互动态（可拖动/右键菜单）；托盘「形象互动模式」取消勾选才切回
// 闲置穿透。右键菜单动作经壳侧命令 overlay_open_main / overlay_hide / overlay_quit。

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use serde::Serialize;
use tauri::menu::{CheckMenuItem, Menu, MenuItem};
use tauri::{AppHandle, Emitter, Manager, State, WebviewWindow, WindowEvent, Wry};
use tauri_plugin_updater::UpdaterExt;

mod app_icon;
mod capture;
mod resource_cache;
mod secure_store;

const MAIN_WINDOW_LABEL: &str = "main";
const OVERLAY_WINDOW_LABEL: &str = "overlay";
/// 独立部件面板窗口（overlay 右侧紧贴；不占用 overlay 尺寸）。
const PARTS_WINDOW_LABEL: &str = "companion-parts";
const PARTS_PANEL_WIDTH: f64 = 240.0;
static PARTS_PANEL_OPEN: AtomicBool = AtomicBool::new(false);
const UPDATER_EVENT: &str = "updater-status";
/// 形象窗口可见性变更事件（主窗设置页订阅——与托盘 check 同一状态源）。
const OVERLAY_VISIBILITY_EVENT: &str = "overlay-visibility-changed";
/// GitHub 更新访问令牌（可选，用于提高 API 限额）：写在应用配置目录，避免进入源码/仓库；环境变量优先。
const UPDATER_TOKEN_FILE: &str = "updater-token";
const UPDATER_TOKEN_ENV: &str = "MYAI_UPDATER_TOKEN";

/// 穿透切换命令：on = 互动态（可拖动/右键），
/// off = 闲置穿透（点击落到桌面）——Tauri 语义 = set_ignore_cursor_events 取反。
#[tauri::command]
fn set_overlay_interactive(window: WebviewWindow, on: bool) -> Result<(), String> {
    window
        .set_ignore_cursor_events(!on)
        .map_err(|e| e.to_string())
}

/// 形象右键菜单：打开/唤回主窗口。
#[tauri::command]
fn overlay_open_main(app: AppHandle) -> Result<(), String> {
    let window = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .ok_or_else(|| "main window absent".to_string())?;
    window.show().map_err(|e| e.to_string())?;
    window.set_focus().map_err(|e| e.to_string())
}

/// 形象右键菜单：隐藏形象窗口（托盘「显示形象」/ 设置页开关可再唤回）。
#[tauri::command]
fn overlay_hide(app: AppHandle, window: WebviewWindow) -> Result<(), String> {
    if window.label() != OVERLAY_WINDOW_LABEL {
        return Err("only overlay window can hide itself".into());
    }
    // 与托盘 check / 设置页开关共用同一状态入口，避免三面状态漂移。
    apply_overlay_visibility(&app, false);
    Ok(())
}

/// 设置页「显示形象」开关：读取形象窗口当前可见性。
#[tauri::command]
fn overlay_get_visible(app: AppHandle) -> bool {
    app.get_webview_window(OVERLAY_WINDOW_LABEL)
        .and_then(|w| w.is_visible().ok())
        .unwrap_or(true)
}

/// 设置页「显示形象」开关：显隐形象窗口，并同步托盘 check。
#[tauri::command]
fn overlay_set_visible(app: AppHandle, visible: bool) -> Result<bool, String> {
    apply_overlay_visibility(&app, visible);
    Ok(overlay_get_visible(app))
}

/// 形象窗口尺寸恢复：前端记住用户上次拖拽的窗口尺寸（逻辑像素），启动时回写。
#[tauri::command]
fn overlay_set_size(app: AppHandle, width: f64, height: f64) -> Result<(), String> {
    if !width.is_finite() || !height.is_finite() || width < 1.0 || height < 1.0 {
        return Err("invalid overlay size".into());
    }
    let window = app
        .get_webview_window(OVERLAY_WINDOW_LABEL)
        .ok_or_else(|| "overlay window absent".to_string())?;
    window
        .set_size(tauri::LogicalSize::new(width, height))
        .map_err(|e| e.to_string())
}

/// 把部件面板贴到形象窗口右侧（顶部对齐、高度跟随；右侧空间不足时退回左侧）。
fn sync_parts_panel(app: &AppHandle) -> Result<(), String> {
    if !PARTS_PANEL_OPEN.load(Ordering::SeqCst) {
        return Ok(());
    }
    let overlay = app
        .get_webview_window(OVERLAY_WINDOW_LABEL)
        .ok_or_else(|| "overlay window absent".to_string())?;
    let Some(panel) = app.get_webview_window(PARTS_WINDOW_LABEL) else {
        return Ok(());
    };
    let position = overlay.outer_position().map_err(|e| e.to_string())?;
    let size = overlay.outer_size().map_err(|e| e.to_string())?;
    let scale = overlay.scale_factor().map_err(|e| e.to_string())?;
    let panel_width = (PARTS_PANEL_WIDTH * scale).round() as u32;
    let panel_height = size.height.max((360.0 * scale).round() as u32);
    let mut x = position.x + size.width as i32;
    if let Ok(Some(monitor)) = overlay.current_monitor() {
        let monitor_pos = monitor.position();
        let monitor_size = monitor.size();
        let monitor_right = monitor_pos.x + monitor_size.width as i32;
        if x + panel_width as i32 > monitor_right {
            x = (position.x - panel_width as i32).max(monitor_pos.x);
        }
    }
    panel
        .set_position(tauri::PhysicalPosition::new(x, position.y))
        .map_err(|e| e.to_string())?;
    panel
        .set_size(tauri::PhysicalSize::new(panel_width, panel_height))
        .map_err(|e| e.to_string())
}

/// 打开独立部件面板窗口（配置里的常驻隐藏窗；只显示/贴位，不改形象窗口尺寸）。
#[tauri::command]
fn overlay_parts_open(app: AppHandle) -> Result<(), String> {
    let panel = app
        .get_webview_window(PARTS_WINDOW_LABEL)
        .ok_or_else(|| "parts panel window absent".to_string())?;
    PARTS_PANEL_OPEN.store(true, Ordering::SeqCst);
    sync_parts_panel(&app)?;
    panel.show().map_err(|e| e.to_string())?;
    let _ = panel.set_focus();
    Ok(())
}

/// 切换部件面板：已打开则关闭（面板不可见/跑出屏幕时可再次点击菜单恢复）。
#[tauri::command]
fn overlay_parts_toggle(app: AppHandle) {
    if PARTS_PANEL_OPEN.load(Ordering::SeqCst) {
        overlay_parts_close(app);
    } else if let Err(error) = overlay_parts_open(app) {
        eprintln!("open parts panel failed: {error}");
    }
}

/// 关闭独立部件面板窗口（隐藏保留 webview；下次打开复用）。
#[tauri::command]
fn overlay_parts_close(app: AppHandle) {
    PARTS_PANEL_OPEN.store(false, Ordering::SeqCst);
    if let Some(panel) = app.get_webview_window(PARTS_WINDOW_LABEL) {
        let _ = panel.hide();
    }
}

/// 托盘「显示形象」check 句柄：形象可见性单一状态源——托盘点击、形象右键
/// 隐藏、设置页开关都经 `apply_overlay_visibility` 回写这一枚。
struct OverlayTrayMenu(CheckMenuItem<Wry>);

/// 形象窗口显隐 + 托盘 check + 主窗设置页通知三面同步（唯一入口）。
fn apply_overlay_visibility(app: &AppHandle, visible: bool) {
    if let Some(w) = app.get_webview_window(OVERLAY_WINDOW_LABEL) {
        let _ = if visible { w.show() } else { w.hide() };
    }
    // 形象窗口隐藏时同步收起独立部件面板（避免留下孤立工具窗）。
    if !visible {
        PARTS_PANEL_OPEN.store(false, Ordering::SeqCst);
        if let Some(panel) = app.get_webview_window(PARTS_WINDOW_LABEL) {
            let _ = panel.hide();
        }
    }
    if let Some(state) = app.try_state::<OverlayTrayMenu>() {
        let _ = state.0.set_checked(visible);
    }
    // 主窗可能未展示/未挂载设置页——emit 失败静默即可。
    let _ = app.emit_to(MAIN_WINDOW_LABEL, OVERLAY_VISIBILITY_EVENT, visible);
}

/// 形象右键菜单：退出应用（与托盘「退出」同一真退路径）。
#[tauri::command]
fn overlay_quit(app: AppHandle) {
    app.exit(0);
}

/// 更新状态（前端经 updater-status 事件 + updater_get_status 命令读取）。
/// phase = idle/checking/available/up-to-date/downloading/installing/failed；
/// manual 区分托盘/前端手动检查（三态必须展示）与启动静默检查（失败零打扰）。
#[derive(Clone, Serialize)]
struct UpdaterStatus {
    phase: String,
    manual: bool,
    version: Option<String>,
    notes: Option<String>,
    error: Option<String>,
    downloaded: Option<u64>,
    total: Option<u64>,
}

impl Default for UpdaterStatus {
    fn default() -> Self {
        Self {
            phase: "idle".into(),
            manual: false,
            version: None,
            notes: None,
            error: None,
            downloaded: None,
            total: None,
        }
    }
}

struct UpdaterState(Mutex<UpdaterStatus>);

fn updater_lock(state: &UpdaterState) -> std::sync::MutexGuard<'_, UpdaterStatus> {
    state
        .0
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn publish(app: &AppHandle, status: &UpdaterStatus) {
    let _ = app.emit(UPDATER_EVENT, status.clone());
}

fn set_status(app: &AppHandle, f: impl FnOnce(&mut UpdaterStatus)) -> UpdaterStatus {
    let state = app.state::<UpdaterState>();
    let snapshot = {
        let mut guard = updater_lock(&state);
        f(&mut guard);
        guard.clone()
    };
    publish(app, &snapshot);
    snapshot
}

fn fail(app: &AppHandle, message: String) -> String {
    set_status(app, |s| {
        s.phase = "failed".into();
        s.manual = true;
        s.error = Some(message.clone());
    });
    message
}

fn updater_token_path(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_config_dir()
        .map(|dir| dir.join(UPDATER_TOKEN_FILE))
        .map_err(|e| format!("无法定位更新令牌目录：{e}"))
}

/// 令牌来源：环境变量 MYAI_UPDATER_TOKEN > 应用配置目录 updater-token 文件。
fn load_updater_token(app: &AppHandle) -> Option<String> {
    if let Ok(value) = std::env::var(UPDATER_TOKEN_ENV) {
        let value = value.trim().to_string();
        if !value.is_empty() {
            return Some(value);
        }
    }
    let path = updater_token_path(app).ok()?;
    std::fs::read_to_string(path)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

/// 公开仓库无需鉴权即可检查与下载更新；已配置令牌时附带，用于提高 GitHub API 限额。
fn build_updater(app: &AppHandle) -> Result<tauri_plugin_updater::Updater, String> {
    let builder = if let Some(token) = load_updater_token(app) {
        app.updater_builder()
            .header("authorization", format!("Bearer {token}"))
            .map_err(|e| format!("更新令牌无效：{e}"))?
    } else {
        app.updater_builder()
    };
    builder.build().map_err(|e| e.to_string())
}

#[derive(Serialize)]
struct UpdaterInfo {
    current_version: String,
    token_configured: bool,
    token_path: String,
}

fn updater_info_snapshot(app: &AppHandle) -> UpdaterInfo {
    UpdaterInfo {
        current_version: app.package_info().version.to_string(),
        token_configured: load_updater_token(app).is_some(),
        token_path: updater_token_path(app)
            .map(|path| path.display().to_string())
            .unwrap_or_default(),
    }
}

#[tauri::command]
fn updater_info(app: AppHandle) -> UpdaterInfo {
    updater_info_snapshot(&app)
}

#[tauri::command]
fn updater_set_token(app: AppHandle, token: String) -> Result<UpdaterInfo, String> {
    let token = token.trim();
    if token.is_empty() {
        return Err("更新令牌不能为空".into());
    }
    if token.chars().any(char::is_whitespace) {
        return Err("更新令牌不能包含空白字符".into());
    }
    let path = updater_token_path(&app)?;
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建配置目录失败：{e}"))?;
    }
    std::fs::write(&path, token).map_err(|e| format!("写入更新令牌失败：{e}"))?;
    Ok(updater_info_snapshot(&app))
}

#[tauri::command]
fn updater_clear_token(app: AppHandle) -> Result<UpdaterInfo, String> {
    let path = updater_token_path(&app)?;
    if path.exists() {
        std::fs::remove_file(&path).map_err(|e| format!("删除更新令牌失败：{e}"))?;
    }
    Ok(updater_info_snapshot(&app))
}

/// 检查更新：manual=false 为启动静默检查；并发时直接回当前状态。
async fn check_update(app: &AppHandle, manual: bool) -> UpdaterStatus {
    {
        let state = app.state::<UpdaterState>();
        let guard = updater_lock(&state);
        if matches!(
            guard.phase.as_str(),
            "checking" | "downloading" | "installing"
        ) {
            return guard.clone();
        }
    }
    set_status(app, |s| {
        s.phase = "checking".into();
        s.manual = manual;
        s.version = None;
        s.notes = None;
        s.error = None;
        s.downloaded = None;
        s.total = None;
    });

    let checked = match build_updater(app) {
        Ok(updater) => updater.check().await.map_err(|e| e.to_string()),
        Err(e) => Err(e),
    };
    match checked {
        Ok(Some(update)) => {
            let version = update.version.clone();
            let notes = update.body.clone();
            set_status(app, |s| {
                s.phase = "available".into();
                s.manual = manual;
                s.version = Some(version);
                s.notes = notes;
            })
        }
        Ok(None) => set_status(app, |s| {
            s.phase = "up-to-date".into();
            s.manual = manual;
        }),
        Err(e) => set_status(app, |s| {
            s.phase = "failed".into();
            s.manual = manual;
            s.error = Some(e);
        }),
    }
}

#[tauri::command]
fn updater_get_status(state: State<'_, UpdaterState>) -> UpdaterStatus {
    updater_lock(&state).clone()
}

#[tauri::command]
async fn updater_check(app: AppHandle) -> Result<UpdaterStatus, String> {
    Ok(check_update(&app, true).await)
}

/// 下载 + 签名校验 + 安装。Windows 上 tauri-plugin-updater 会启动 NSIS
/// 覆盖安装并以 /UPDATE 参数重启应用；本进程随后退出。
#[tauri::command]
async fn updater_install(app: AppHandle) -> Result<(), String> {
    {
        let state = app.state::<UpdaterState>();
        let guard = updater_lock(&state);
        if matches!(guard.phase.as_str(), "downloading" | "installing") {
            return Err("更新已在进行中".into());
        }
    }
    set_status(&app, |s| {
        s.phase = "downloading".into();
        s.manual = true;
        s.error = None;
        s.downloaded = Some(0);
        s.total = None;
    });

    let updater = match build_updater(&app) {
        Ok(updater) => updater,
        Err(e) => return Err(fail(&app, e)),
    };
    let update = match updater.check().await {
        Ok(Some(update)) => update,
        Ok(None) => return Err(fail(&app, "当前已是最新版本".into())),
        Err(e) => return Err(fail(&app, e.to_string())),
    };

    let app_chunk = app.clone();
    let app_finish = app.clone();
    let result = update
        .download_and_install(
            move |chunk_length, content_length| {
                let state = app_chunk.state::<UpdaterState>();
                let snapshot = {
                    let mut guard = updater_lock(&state);
                    let downloaded = guard
                        .downloaded
                        .unwrap_or(0)
                        .saturating_add(chunk_length as u64);
                    guard.downloaded = Some(downloaded);
                    guard.total = content_length;
                    guard.clone()
                };
                publish(&app_chunk, &snapshot);
            },
            move || {
                set_status(&app_finish, |s| s.phase = "installing".into());
            },
        )
        .await;

    match result {
        Ok(()) => {
            // Windows：install_inner 已启动 NSIS 覆盖安装并退出本进程；
            // 非 Windows 构建（本应用不发布）由 Tauri 请求重启。
            #[cfg(not(target_os = "windows"))]
            app.request_restart();
            Ok(())
        }
        Err(e) => Err(fail(&app, e.to_string())),
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .manage(UpdaterState(Mutex::new(UpdaterStatus::default())))
        .manage(resource_cache::ResourceCacheState::default())
        .invoke_handler(tauri::generate_handler![
            set_overlay_interactive,
            overlay_open_main,
            overlay_hide,
            overlay_get_visible,
            overlay_set_visible,
            overlay_set_size,
            overlay_parts_open,
            overlay_parts_close,
            overlay_parts_toggle,
            overlay_quit,
            updater_get_status,
            updater_check,
            updater_install,
            updater_info,
            updater_set_token,
            updater_clear_token,
            app_icon::app_icon_set_from_avatar,
            app_icon::app_icon_sync_from_avatar,
            capture::shell_capture_screen,
            secure_store::save_connection_token,
            secure_store::get_connection_token,
            secure_store::delete_connection_token,
            resource_cache::resource_cache_stat,
            resource_cache::resource_cache_ensure,
            resource_cache::resource_cache_clear,
            resource_cache::resource_cache_usage
        ])
        .on_window_event(|window, event| {
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    // 面板窗关闭 = 只隐藏并清状态，不退出进程。
                    if window.label() == PARTS_WINDOW_LABEL {
                        api.prevent_close();
                        let _ = window.hide();
                        PARTS_PANEL_OPEN.store(false, Ordering::SeqCst);
                        return;
                    }
                    // 关闭主窗口/形象窗口 = 隐藏到托盘，不退出进程；真退只走托盘「退出」菜单项。
                    api.prevent_close();
                    let _ = window.hide();
                    // 形象窗口经 Alt+F4 等路径隐藏时，同样回写托盘 check 与设置页开关。
                    if window.label() == OVERLAY_WINDOW_LABEL {
                        apply_overlay_visibility(window.app_handle(), false);
                    }
                }
                // 形象窗口移动/缩放时，部件面板保持右侧紧贴（跨屏 DPI 用物理坐标同步）。
                WindowEvent::Moved(_) | WindowEvent::Resized(_)
                    if window.label() == OVERLAY_WINDOW_LABEL =>
                {
                    let _ = sync_parts_panel(window.app_handle());
                }
                _ => {}
            }
        })
        .setup(|app| {
            let open_i = MenuItem::with_id(app, "open", "打开主窗口", true, None::<&str>)?;
            let vis_i =
                CheckMenuItem::with_id(app, "toggle", "显示主窗口", true, true, None::<&str>)?;
            let inter_i = CheckMenuItem::with_id(
                app,
                "overlay-interactive",
                "形象互动模式",
                true,
                true,
                None::<&str>,
            )?;
            let overlay_vis_i = CheckMenuItem::with_id(
                app,
                "overlay-visible",
                "显示形象",
                true,
                true,
                None::<&str>,
            )?;
            let update_i = MenuItem::with_id(app, "check-update", "检查更新", true, None::<&str>)?;
            let quit_i = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
            let menu = Menu::with_items(
                app,
                &[
                    &open_i,
                    &vis_i,
                    &inter_i,
                    &overlay_vis_i,
                    &update_i,
                    &quit_i,
                ],
            )?;
            // 配置托盘由 Tauri 在 App::build 阶段自动创建（app.trayIcon，id = main）；
            // 这里只接管并挂菜单——不得再建第二枚托盘（单一来源契约）。
            let tray = app.tray_by_id("main").ok_or_else(|| {
                std::io::Error::new(std::io::ErrorKind::NotFound, "tray icon absent")
            })?;
            tray.set_menu(Some(menu))?;
            // 主窗口与托盘均已创建，再恢复用户上次显式保存的头像图标。
            app_icon::restore_saved_icon(app.handle());
            // 托盘「显示形象」check 句柄交给全局状态：设置页开关/右键隐藏
            // 都经同一入口回写，勾选态始终等于形象窗口真实可见性。
            app.manage(OverlayTrayMenu(overlay_vis_i.clone()));
            // 首启即互动态：默认形象窗口可拖动/右键操作；托盘 check 初始勾选与
            // 初始态一致。取消勾选 = 临时切回闲置穿透（点击落到桌面）。
            if let Some(w) = app.get_webview_window("overlay") {
                let _ = set_overlay_interactive(w, true);
            }
            // 启动静默检查（延迟 4s，让主窗口先完成装载与事件订阅；
            // 失败/无更新零 UI 打扰，仅状态面留痕）。
            let startup_handle = app.handle().clone();
            std::thread::spawn(move || {
                std::thread::sleep(std::time::Duration::from_secs(4));
                let _ = tauri::async_runtime::block_on(check_update(&startup_handle, false));
            });
            // 形象互动 check 句柄克隆进事件闭包（菜单项句柄为 Rc 包装——零成本克隆；
            // CheckMenuItem 点击由系统先翻转勾选态，事件内 is_checked 读新态）。
            let inter_handle = inter_i.clone();
            app.on_menu_event(move |app, event| match event.id().as_ref() {
                // 托盘「退出」：唯一真退路径。
                "quit" => app.exit(0),
                // 托盘「打开」：唤回主窗口并聚焦（无论当前显隐）。
                "open" => {
                    if let Some(w) = app.get_webview_window(MAIN_WINDOW_LABEL) {
                        let _ = w.show();
                        let _ = w.set_focus();
                    }
                }
                // 托盘「显示/隐藏」切换（CheckMenuItem 勾选态 = 当前可见）。
                "toggle" => {
                    if let Some(w) = app.get_webview_window(MAIN_WINDOW_LABEL) {
                        if w.is_visible().unwrap_or(false) {
                            let _ = w.hide();
                        } else {
                            let _ = w.show();
                            let _ = w.set_focus();
                        }
                    }
                }
                // 托盘「形象互动模式」：check 型——勾选 = 互动态（可拖动/右键），
                // 未勾选 = 闲置穿透（点击落到桌面）。联动穿透命令（取反形态）。
                "overlay-interactive" => {
                    let on = inter_handle.is_checked().unwrap_or(false);
                    if let Some(w) = app.get_webview_window("overlay") {
                        let _ = set_overlay_interactive(w, on);
                    }
                }
                // 托盘「显示形象」：check 型——勾选 = 形象窗口可见（与主窗口显隐解耦）；
                // 经统一入口联动窗口 / check / 设置页开关。
                "overlay-visible" => {
                    let visible = overlay_vis_i.is_checked().unwrap_or(true);
                    apply_overlay_visibility(app, visible);
                }
                // 托盘「检查更新」——唤回主窗口并触发手动检查
                // （检查结果经 updater-status 事件在前端横幅三态展示）。
                "check-update" => {
                    if let Some(w) = app.get_webview_window(MAIN_WINDOW_LABEL) {
                        let _ = w.show();
                        let _ = w.set_focus();
                    }
                    let handle = app.clone();
                    tauri::async_runtime::spawn(async move {
                        let _ = check_update(&handle, true).await;
                    });
                }
                _ => {}
            });
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
