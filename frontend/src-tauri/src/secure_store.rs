//! 连接令牌的桌面安全存储。
//!
//! 令牌按连接档案 id 存取于操作系统凭证库（keyring crate：macOS Keychain /
//! Windows Credential Manager / Linux keyutils）。命令只返回成功/失败或令牌值，
//! 不写文件、不写日志；错误文案只含底层错误摘要，绝不包含令牌。
//!
//! Linux 无头环境（无 keyutils 会话密钥环/无 Secret Service）时底层返回错误，
//! 命令以 `secure_storage_error: ...` 显式失败，不静默改存明文——由前端展示
//! 明确错误，令牌不落明文。

use keyring::{Entry, Error as KeyringError};

const SERVICE: &str = "my-ai-assistant.connection";

/// 参数校验（独立函数便于单测；不接受空值/超长/路径注入形态）。
fn validate_profile_id(profile_id: &str) -> Result<String, String> {
    let id = profile_id.trim();
    if id.is_empty() {
        return Err("profile_id 不能为空".into());
    }
    if id.len() > 128 {
        return Err("profile_id 过长".into());
    }
    if !id
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
    {
        return Err("profile_id 含非法字符".into());
    }
    Ok(id.to_string())
}

fn validate_token(token: &str) -> Result<&str, String> {
    if token.is_empty() {
        return Err("token 不能为空".into());
    }
    Ok(token)
}

fn entry_for(profile_id: &str) -> Result<Entry, String> {
    let id = validate_profile_id(profile_id)?;
    Entry::new(SERVICE, &id).map_err(|error| format!("secure_storage_error: {error}"))
}

fn storage_error(error: KeyringError) -> String {
    format!("secure_storage_error: {error}")
}

#[tauri::command]
pub fn save_connection_token(profile_id: String, token: String) -> Result<(), String> {
    validate_token(&token)?;
    let entry = entry_for(&profile_id)?;
    entry.set_password(&token).map_err(storage_error)
}

#[tauri::command]
pub fn get_connection_token(profile_id: String) -> Result<Option<String>, String> {
    let entry = entry_for(&profile_id)?;
    match entry.get_password() {
        Ok(token) => Ok(Some(token)),
        Err(KeyringError::NoEntry) => Ok(None),
        Err(error) => Err(storage_error(error)),
    }
}

#[tauri::command]
pub fn delete_connection_token(profile_id: String) -> Result<(), String> {
    let entry = entry_for(&profile_id)?;
    match entry.delete_credential() {
        Ok(()) | Err(KeyringError::NoEntry) => Ok(()),
        Err(error) => Err(storage_error(error)),
    }
}

#[cfg(test)]
mod tests {
    use super::{validate_profile_id, validate_token};

    #[test]
    fn rejects_blank_token() {
        assert!(validate_token("").is_err());
        assert_eq!(validate_token("secret").unwrap(), "secret");
    }

    #[test]
    fn rejects_blank_profile_id() {
        assert!(validate_profile_id("").is_err());
        assert!(validate_profile_id("   ").is_err());
    }

    #[test]
    fn rejects_oversized_or_injected_profile_id() {
        assert!(validate_profile_id(&"a".repeat(129)).is_err());
        assert!(validate_profile_id("../escape").is_err());
        assert!(validate_profile_id("a/b").is_err());
        assert!(validate_profile_id("a b").is_err());
    }

    #[test]
    fn accepts_uuid_like_profile_id() {
        let id = "prf_123e4567-e89b-12d3-a456-426614174000";
        assert_eq!(validate_profile_id(id).unwrap(), id);
        assert_eq!(validate_profile_id("  prf_abc  ").unwrap(), "prf_abc");
    }
}
