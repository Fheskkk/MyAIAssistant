//! 按连接档案隔离的静态资源文件库。
//!
//! 前端只提交服务端清单中的相对 URL、预期大小和 SHA-256；本模块负责安全
//! 落盘、校验、原子替换与本地 asset URL。Token 仅用于下载请求头，不写盘、
//! 不进入错误信息。不同连接档案（profile_id）永不共享目录；删除连接时由
//! 前端调用 resource_cache_clear 清掉对应分区。

use std::collections::HashMap;
use std::io::Write;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Manager};
use tokio::sync::{Mutex, RwLock};

const MAX_RESOURCE_BYTES: u64 = 256 * 1024 * 1024;
const MAX_TOTAL_CACHE_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const MAX_PROFILE_ID_LEN: usize = 128;
const MAX_PATH_LEN: usize = 1024;
const QUOTA_CHECK_INTERVAL: u64 = 16;
static TEMP_SEQUENCE: AtomicU64 = AtomicU64::new(0);
static SUCCESSFUL_DOWNLOADS: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug, Deserialize)]
pub struct ResourceSpec {
    /// Stable, slash-separated request path relative to the API base.
    pub path: String,
    pub sha256: String,
    #[serde(default)]
    pub size: Option<u64>,
    #[serde(default)]
    pub url: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
pub struct CachedResource {
    pub path: String,
    pub sha256: String,
    pub size: u64,
    pub local_path: String,
    pub cached: bool,
}

#[derive(Default)]
pub struct ResourceCacheState {
    inflight: Mutex<HashMap<String, Arc<Mutex<()>>>>,
    /// 清目录与下载写入的互斥闸：clear 拿写锁，ensure 拿读锁，避免清理后
    /// 又被在途下载重新写回文件。
    write_barrier: RwLock<()>,
}

fn validate_profile_id(profile_id: &str) -> Result<String, String> {
    let id = profile_id.trim();
    if id.is_empty() || id.len() > MAX_PROFILE_ID_LEN {
        return Err("invalid_profile_id".into());
    }
    if !id
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_'))
    {
        return Err("invalid_profile_id".into());
    }
    Ok(id.to_string())
}

fn percent_decode(input: &str) -> Result<String, String> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return Err("invalid_resource_path".into());
            }
            let hex =
                std::str::from_utf8(&bytes[i + 1..i + 2]).map_err(|_| "invalid_resource_path")?;
            let second =
                std::str::from_utf8(&bytes[i + 2..i + 3]).map_err(|_| "invalid_resource_path")?;
            let value = u8::from_str_radix(&format!("{hex}{second}"), 16)
                .map_err(|_| "invalid_resource_path")?;
            out.push(value);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| "invalid_resource_path".into())
}

fn allowed_file_name(name: &str) -> bool {
    if matches!(name, "brand.json" | "live2dcubismcore.min.js") {
        return true;
    }
    const SUFFIXES: &[&str] = &[
        ".json", ".moc3", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".wav", ".mp3", ".ogg",
    ];
    SUFFIXES.iter().any(|suffix| name.ends_with(suffix))
}

fn normalize_relative_path(path: &str) -> Result<String, String> {
    let decoded = percent_decode(path)?;
    let text = decoded.trim();
    if text.is_empty() || text.len() > MAX_PATH_LEN || text.contains('\\') || text.contains('\0') {
        return Err("invalid_resource_path".into());
    }
    if text.starts_with('/') || text.contains("://") || text.contains('?') || text.contains('#') {
        return Err("invalid_resource_path".into());
    }
    let mut normalized = Vec::new();
    for part in Path::new(text).components() {
        match part {
            Component::Normal(value) => {
                let value = value.to_str().ok_or("invalid_resource_path")?;
                if value == "." || value.starts_with('.') {
                    return Err("invalid_resource_path".into());
                }
                normalized.push(value);
            }
            _ => return Err("invalid_resource_path".into()),
        }
    }
    if normalized.is_empty() {
        return Err("invalid_resource_path".into());
    }
    let rel = normalized.join("/");
    let file_name = normalized.last().ok_or("invalid_resource_path")?;
    if !allowed_file_name(file_name) {
        return Err("resource_file_type_not_allowed".into());
    }
    Ok(rel)
}

fn validate_sha256(value: &str) -> Result<String, String> {
    let hash = value.trim().to_ascii_lowercase();
    if hash.len() != 64 || !hash.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("invalid_sha256".into());
    }
    Ok(hash)
}

fn cache_resources_root(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_data_dir()
        .map_err(|_| "resource_cache_unavailable".to_string())
        .map(|root| root.join("resources"))
}

fn profile_root(app: &AppHandle, profile_id: &str) -> Result<PathBuf, String> {
    let profile_id = validate_profile_id(profile_id)?;
    let resources = cache_resources_root(app)?;
    if let Ok(metadata) = std::fs::symlink_metadata(&resources) {
        if metadata.file_type().is_symlink() || !metadata.is_dir() {
            return Err("resource_cache_root_invalid".into());
        }
    }
    let root = resources.join(profile_id);
    if let Ok(metadata) = std::fs::symlink_metadata(&root) {
        if metadata.file_type().is_symlink() || !metadata.is_dir() {
            return Err("resource_cache_root_invalid".into());
        }
    }
    Ok(root)
}

fn target_path(root: &Path, relative: &str) -> Result<PathBuf, String> {
    let rel = normalize_relative_path(relative)?;
    let mut cursor = root.to_path_buf();
    let components: Vec<_> = Path::new(&rel).components().collect();
    for (index, component) in components.iter().enumerate() {
        let part = match component {
            Component::Normal(value) => value,
            _ => return Err("resource_path_escape".into()),
        };
        cursor.push(part);
        // Existing intermediate directories and the final file must not be
        // symlinks. Non-existent tails are created as real directories/files.
        if let Ok(metadata) = std::fs::symlink_metadata(&cursor) {
            if metadata.file_type().is_symlink() {
                return Err("resource_path_symlink".into());
            }
            if index + 1 < components.len() && !metadata.is_dir() {
                return Err("resource_path_invalid".into());
            }
        }
    }
    if !cursor.starts_with(root) {
        return Err("resource_path_escape".into());
    }
    Ok(cursor)
}

fn file_hash(path: &Path) -> Result<String, String> {
    let mut file = std::fs::File::open(path).map_err(|_| "resource_read_failed".to_string())?;
    let mut hasher = Sha256::new();
    std::io::copy(&mut file, &mut hasher).map_err(|_| "resource_read_failed".to_string())?;
    Ok(format!("{:x}", hasher.finalize()))
}

fn valid_existing(path: &Path, expected: &str, expected_size: Option<u64>) -> Option<u64> {
    let metadata = std::fs::symlink_metadata(path).ok()?;
    if !metadata.file_type().is_file() || metadata.len() > MAX_RESOURCE_BYTES {
        return None;
    }
    if let Some(size) = expected_size {
        if metadata.len() != size {
            return None;
        }
    }
    if file_hash(path).ok().as_deref() != Some(expected) {
        return None;
    }
    Some(metadata.len())
}

fn cached(path: &str, hash: &str, size: u64, target: &Path, cached: bool) -> CachedResource {
    CachedResource {
        path: path.to_string(),
        sha256: hash.to_string(),
        size,
        local_path: target.to_string_lossy().into_owned(),
        cached,
    }
}

fn validate_download_url(base_url: &str, url_path: &str) -> Result<String, String> {
    let base = reqwest::Url::parse(base_url).map_err(|_| "invalid_base_url")?;
    if !matches!(base.scheme(), "http" | "https")
        || base.cannot_be_a_base()
        || !base.username().is_empty()
        || base.password().is_some()
        || base.query().is_some()
        || base.fragment().is_some()
    {
        return Err("invalid_base_url".into());
    }
    let base = base.join("./").map_err(|_| "invalid_base_url")?;
    let url = base.join(url_path).map_err(|_| "invalid_resource_url")?;
    if url.origin() != base.origin()
        || !url.as_str().starts_with(base.as_str())
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("invalid_resource_url".into());
    }
    Ok(url.to_string())
}

#[tauri::command]
pub fn resource_cache_stat(
    app: AppHandle,
    profile_id: String,
    path: String,
    sha256: String,
    size: Option<u64>,
) -> Result<Option<CachedResource>, String> {
    let expected = validate_sha256(&sha256)?;
    let root = profile_root(&app, &profile_id)?;
    let rel = normalize_relative_path(&path)?;
    let target = target_path(&root, &rel)?;
    let Some(actual_size) = valid_existing(&target, &expected, size) else {
        return Ok(None);
    };
    Ok(Some(cached(&rel, &expected, actual_size, &target, true)))
}

#[tauri::command]
pub async fn resource_cache_ensure(
    app: AppHandle,
    state: tauri::State<'_, ResourceCacheState>,
    profile_id: String,
    base_url: String,
    token: String,
    resource: ResourceSpec,
) -> Result<CachedResource, String> {
    let expected = validate_sha256(&resource.sha256)?;
    if let Some(size) = resource.size {
        if size > MAX_RESOURCE_BYTES {
            return Err("resource_too_large".into());
        }
    }
    let profile_id = validate_profile_id(&profile_id)?;
    let _barrier = state.write_barrier.read().await;
    let root = profile_root(&app, &profile_id)?;
    let rel = normalize_relative_path(&resource.path)?;
    let target = target_path(&root, &rel)?;

    if let Some(size) = valid_existing(&target, &expected, resource.size) {
        return Ok(cached(&rel, &expected, size, &target, true));
    }

    let key = format!("{profile_id}:{rel}");
    let lock = {
        let mut inflight = state.inflight.lock().await;
        inflight
            .entry(key.clone())
            .or_insert_with(|| Arc::new(Mutex::new(())))
            .clone()
    };
    let _guard = lock.lock().await;
    let result = if let Some(size) = valid_existing(&target, &expected, resource.size) {
        Ok(cached(&rel, &expected, size, &target, true))
    } else {
        download_and_install(
            &root, &rel, &target, &expected, &base_url, &token, &resource,
        )
        .await
    };
    state.inflight.lock().await.remove(&key);

    if result.is_ok() {
        let count = SUCCESSFUL_DOWNLOADS.fetch_add(1, Ordering::Relaxed);
        if count.is_multiple_of(QUOTA_CHECK_INTERVAL) {
            // Quota cleanup is best-effort and never touches the profile that
            // just completed a possibly active snapshot.
            let _ = enforce_cache_quota(&app, &profile_id);
        }
    }
    result
}

async fn download_and_install(
    root: &Path,
    rel: &str,
    target: &Path,
    expected: &str,
    base_url: &str,
    token: &str,
    resource: &ResourceSpec,
) -> Result<CachedResource, String> {
    let url_path = resource.url.as_deref().unwrap_or(rel);
    let url_path = url_path.trim_start_matches('/');
    // Manifest URLs are encoded; normalization decodes before path checks.
    let _ = normalize_relative_path(url_path)?;
    let url = validate_download_url(base_url, url_path)?;
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(std::time::Duration::from_secs(300))
        .build()
        .map_err(|_| "resource_http_client_failed".to_string())?;
    let mut request = client.get(url);
    if !token.is_empty() {
        request = request.header(reqwest::header::AUTHORIZATION, format!("Bearer {token}"));
    }
    let response = request
        .send()
        .await
        .map_err(|_| "resource_download_failed".to_string())?;
    if !response.status().is_success() {
        return Err(format!(
            "resource_download_http_{}",
            response.status().as_u16()
        ));
    }
    if let Some(length) = response.content_length() {
        if length > MAX_RESOURCE_BYTES {
            return Err("resource_too_large".into());
        }
    }

    // Check chunked responses too; never buffer an unbounded response.
    let mut bytes = Vec::new();
    let mut response = response;
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| "resource_download_failed".to_string())?
    {
        if bytes.len() as u64 + chunk.len() as u64 > MAX_RESOURCE_BYTES {
            return Err("resource_too_large".into());
        }
        bytes.extend_from_slice(&chunk);
    }
    if let Some(expected_size) = resource.size {
        if bytes.len() as u64 != expected_size {
            return Err("resource_size_mismatch".into());
        }
    }
    let actual_hash = format!("{:x}", Sha256::digest(&bytes));
    if actual_hash != expected {
        return Err("resource_hash_mismatch".into());
    }

    let parent = target.parent().ok_or("resource_path_invalid")?;
    std::fs::create_dir_all(parent).map_err(|_| "resource_cache_mkdir_failed".to_string())?;
    // create_dir_all follows symlinks, so revalidate after creating parents.
    let _ = target_path(root, rel)?;
    let unique = format!(
        "{}-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0),
        TEMP_SEQUENCE.fetch_add(1, Ordering::Relaxed),
    );
    let temp = target.with_extension(format!("tmp-{unique}"));
    let backup = target.with_extension(format!("bak-{unique}"));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)
        .map_err(|_| "resource_temp_open_failed".to_string())?;
    if let Err(error) = file.write_all(&bytes).and_then(|_| file.sync_all()) {
        drop(file);
        let _ = std::fs::remove_file(&temp);
        return Err(format!("resource_temp_write_failed: {error}"));
    }
    drop(file);

    if target.exists() {
        if let Err(error) = std::fs::rename(target, &backup) {
            let _ = std::fs::remove_file(&temp);
            return Err(format!("resource_backup_failed: {error}"));
        }
    }
    if let Err(error) = std::fs::rename(&temp, target) {
        let mut restored = true;
        if backup.exists() {
            restored = std::fs::rename(&backup, target).is_ok();
        }
        let _ = std::fs::remove_file(&temp);
        return Err(if restored {
            format!("resource_atomic_replace_failed: {error}")
        } else {
            "resource_atomic_replace_failed_backup_preserved".into()
        });
    }
    if backup.exists() {
        // The new known-good file is in place. Only now remove the old backup.
        let _ = std::fs::remove_file(&backup);
    }

    Ok(cached(rel, expected, bytes.len() as u64, target, false))
}

#[tauri::command]
pub async fn resource_cache_clear(
    app: AppHandle,
    state: tauri::State<'_, ResourceCacheState>,
    profile_id: String,
) -> Result<(), String> {
    let profile_id = validate_profile_id(&profile_id)?;
    let _barrier = state.write_barrier.write().await;
    let root = profile_root(&app, &profile_id)?;
    if root.exists() {
        if root.is_symlink() {
            return Err("resource_cache_root_invalid".into());
        }
        std::fs::remove_dir_all(root).map_err(|_| "resource_cache_clear_failed".to_string())?;
    }
    Ok(())
}

fn tree_bytes(root: &Path) -> u64 {
    let mut total = 0u64;
    for entry in walkdir::WalkDir::new(root).follow_links(false) {
        let Ok(entry) = entry else { continue };
        if entry.file_type().is_file() {
            if let Ok(metadata) = entry.metadata() {
                total = total.saturating_add(metadata.len());
            }
        }
    }
    total
}

/// Conservative LRU: never evict the currently protected profile. Other
/// profile partitions are oldest-first until the shared total is below the cap.
fn enforce_cache_quota(app: &AppHandle, protected_profile: &str) -> Result<(), String> {
    let resources = cache_resources_root(app)?;
    if !resources.is_dir() {
        return Ok(());
    }
    let mut total = tree_bytes(&resources);
    if total <= MAX_TOTAL_CACHE_BYTES {
        return Ok(());
    }
    let mut candidates = Vec::new();
    for server in std::fs::read_dir(&resources).map_err(|_| "resource_cache_usage_failed")? {
        let Ok(server) = server else { continue };
        let name = server.file_name().to_string_lossy().to_string();
        if name == protected_profile {
            continue;
        }
        let root = server.path();
        if server.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            for entry in walkdir::WalkDir::new(&root).follow_links(false) {
                let Ok(entry) = entry else { continue };
                if !entry.file_type().is_file() {
                    continue;
                }
                let Ok(metadata) = entry.metadata() else {
                    continue;
                };
                let age = metadata
                    .accessed()
                    .or_else(|_| metadata.modified())
                    .unwrap_or(UNIX_EPOCH);
                candidates.push((age, entry.path().to_path_buf(), metadata.len()));
            }
        }
    }
    candidates.sort_by_key(|(age, _, _)| *age);
    for (_age, path, size) in candidates {
        if total <= MAX_TOTAL_CACHE_BYTES {
            break;
        }
        if std::fs::remove_file(&path).is_ok() {
            total = total.saturating_sub(size);
        }
    }
    Ok(())
}

#[tauri::command]
pub fn resource_cache_usage(app: AppHandle, profile_id: String) -> Result<u64, String> {
    let root = profile_root(&app, &profile_id)?;
    if !root.exists() {
        return Ok(0);
    }
    Ok(tree_bytes(&root))
}

#[cfg(test)]
mod tests {
    use super::{normalize_relative_path, target_path, validate_profile_id, validate_sha256};
    use std::path::PathBuf;

    #[test]
    fn rejects_escape_and_url_paths() {
        for path in [
            "../secret",
            "%2e%2e/secret",
            "/etc/passwd",
            "a/../../b",
            "https://x/y",
            "a?x=1",
            ".hidden",
            "a\\b",
            "a/evil.html",
        ] {
            assert!(normalize_relative_path(path).is_err(), "{path}");
        }
        assert_eq!(
            normalize_relative_path("companion/avatars/a/files/x.png").unwrap(),
            "companion/avatars/a/files/x.png"
        );
        assert_eq!(
            normalize_relative_path("live2d/live2dcubismcore.min.js").unwrap(),
            "live2d/live2dcubismcore.min.js"
        );
    }

    #[test]
    fn validates_ids_and_hashes() {
        assert_eq!(validate_profile_id("prf_1234-abc").unwrap(), "prf_1234-abc");
        assert!(validate_profile_id("../x").is_err());
        assert!(validate_profile_id("prf_1234.abc").is_err());
        assert!(validate_sha256(&"a".repeat(63)).is_err());
        assert!(validate_sha256(&"A".repeat(64)).is_ok());
    }

    #[test]
    fn rejects_symlink_beneath_cache_root() {
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root: PathBuf = std::env::temp_dir().join(format!("mai-cache-test-{unique}"));
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(root.join("model")).unwrap();
        assert!(target_path(&root, "model/texture.png").is_ok());

        #[cfg(unix)]
        {
            let outside = std::env::temp_dir().join(format!("mai-outside-{unique}"));
            std::fs::create_dir_all(&outside).unwrap();
            std::os::unix::fs::symlink(&outside, root.join("linked")).unwrap();
            assert!(target_path(&root, "linked/texture.png").is_err());
            let _ = std::fs::remove_dir_all(outside);
        }
        let _ = std::fs::remove_dir_all(root);
    }
}
