# 安全与隐私

## 访问边界

- 本程序**没有用户账号登录**，远程访问依靠共享访问令牌 `ASSISTANT_API_TOKEN`。后端与反向代理缺省只监听 `127.0.0.1`，不要直接暴露到公网。
- 远程访问必须放在你自己的带 TLS 与访问控制的反向代理、VPN 或 SSH 隧道之后；不要把 `ASSISTANT_WEB_HOST` 改为 `0.0.0.0` 后直接开放公网端口。
- `ASSISTANT_API_TOKEN` 设置后，Web 面要求 `Authorization: Bearer <token>`，WebSocket 需带 `?token=<token>` 查询参数；未设置或留空时仅本机 loopback 客户端可用，非本机访问一律拒绝。远程接入与安卓局域网直连必须设置强随机令牌。
- `ASSISTANT_WEB_CORS_ORIGINS` 是精确 origin 白名单（永不含 `*`）；桌面端需要放行 `http://tauri.localhost`，安卓端需要追加 `http://localhost`。局域网明文 HTTP 仅建议在可信网络使用，公网访问请走 TLS。

## 密钥

- 密钥只写在 gitignored 的 `.env`（编辑器直接编辑，`0600`）或本机运行时密钥文件 `secrets.local.yaml` 中；YAML 配置只保留 `${ENV_VAR}` 或 `runtime:` 引用。
- 不要把私钥、keystore、密码、令牌、完整 `.env` 或 `secrets.local.yaml` 写入源码、日志、提交、文档或临时交付物。
- 安装包、签名文件和运行产物不提交到 Git，正式安装包只通过 GitHub Releases 分发。

## 数据保存与备份

- 运行时数据（`data/`）、日志（`logs/`）、本机覆盖层（`*.local.yaml`）全部 gitignored，不会随任何提交外泄。
- 对话、记忆、知识、日记、头像、账本等保存在你自己部署的 PostgreSQL 与本地数据目录中。桌面端连接令牌保存在操作系统安全存储（macOS Keychain / Windows Credential Manager / Linux keyutils），安全存储不可用时显式报错，不回退明文；桌面端可选配置的 GitHub 更新令牌保存在应用配置目录的 `updater-token` 文件。安卓端访问令牌与可选的更新令牌保存在应用私有 Preferences 中。
- 调用模型时，相关请求内容会发送给你配置的模型服务商；远程 embedding 同样会外发文本，设置页会在启用时明确提示。配置远程视觉模型时，上传的图片、截屏文本也会发送给视觉服务商。聊天中上传的图片、语音与桌面截屏原件会写入 `data/assets/`。请按自己的隐私要求选择模型渠道与是否使用远程服务。
- 通过 MCP 接入的外部工具可访问的范围由各 MCP 服务自己的配置决定，不受知识库 AI 访问授权开关约束。
- 备份归档包含日记、灵魂历史、聊天头像、账本等个人数据；部分部署快照还可能包含密钥（如 `secrets.local.yaml`）。请妥善保管备份目录与权限，不要外传或提交到公开位置。联合备份默认不包含 `.env`、`*.local.yaml` 与运行时密钥文件，恢复后需要重新配置。

## 报告问题

- 报 Issue 或讨论问题时，只提供结构化结论与合成复现步骤；不要粘贴真实会话、日志原文、本机路径、配置值、令牌或密钥。

更多部署安全细节见[部署与备份](deployment.md)。