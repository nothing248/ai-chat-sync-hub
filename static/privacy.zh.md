**多平台会话同步看板** 的核心定位是：**本地部署、用户自备 Cookie、所有数据完全保留在你的机器上**。我们不提供云端托管，不收集任何遥测、使用统计或账号凭证。

## 1. 数据存储位置与权限保护

- **Cookie 文件**：保存在本机 `data/cookies/<账号名>.json`，目录权限 `700`、文件权限 `600`。API 响应、日志和前端界面**永不回显**任何 Cookie 值。
- **会话内容**：所有抓取的对话均以 Markdown 文件保存至本机存储根目录（默认 `data/exports/`），台账记录在本地 SQLite `data/dashboard.db`。
- **本地登录密码**：使用随机盐 `scrypt` 哈希保存，会话 Token 仅存 SHA-256 哈希并通过 `HttpOnly` + `SameSite=Lax` Cookie 传递，未登录访问业务 API 一律返回 `401`。
- **Telegram 凭证（可选）**：保存在本机 `~/.config/notify/`（权限 `600`），界面仅展示脱敏后的 Token。

## 2. 网络连接与边界声明

- **无第三方上传 / 无遥测**：不包含任何统计脚本、CDN 外链、埋点上报或开发者服务器回传。
- **唯一出站请求**：
  1. 目标平台官网接口（Gemini / Google AI Mode / ChatGPT / Claude Web），仅在你点击检测或同步时，由本机直连拉取你的会话。
  2. `https://api.telegram.org`，仅在你主动配置并开启 Telegram 通知开关时触发。
- **默认本机监听**：宿主机与 Docker Compose 均默认绑定 `127.0.0.1:8787`，如需局域网或内网访问可显式配置 `GSD_HOST` / `GSD_BIND_ADDR`，不直接暴露公网。

## 3. 如何完全删除或备份你的数据

- 在「账号管理」点击「删除」账号时，会同步删除对应的本地 Cookie 文件与会话台账。
- 在「存储与备份」可一键打包导出全部 Markdown 文件为 ZIP 压缩包或完整备份包。
- 如需彻底卸载并清除全部数据，直接删除本机 `data/` 目录（以及可选的 `~/.config/notify/`）即可。

> 安全提示：请勿将 `data/`、`cookies*.json` 或 `~/.config/notify/` 提交到 Git 仓库或发送给他人。
