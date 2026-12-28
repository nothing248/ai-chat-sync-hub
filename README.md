# Gemini 多账号会话同步看板

基于 FastAPI + SQLite + 原生单页 HTML/JS 的多 Gemini 账号会话同步管理看板。

> **定位声明**：**本地部署 · 用户自备 Cookie · 数据不出用户机器**。无云端托管、无遥测统计、无任何第三方回传。

## 功能特性

1. **总览**：账号数、会话总数、今日新增/变更、异常数、最近同步结果，以及新用户空状态三步向导（加账号 → 传 Cookie → 首次同步）。
2. **账号管理**：新增账号（名称 + 邮箱标识）、上传/更新 JSON 列表格式 Cookie（自动校验并设为 `600` 权限，页面永不回显 Cookie 值）、检测 Cookie 有效性（请求 `gemini.google.com/app` 检查 `SNlM0e` token）、启用/停用、删除。
3. **同步管理**：手动触发单账号或全部启用账号同步（后台任务，支持中止）、每日定时同步计划、实时进度、同步历史。
4. **会话浏览**：支持 `offset` 分页与滚动自动加载更多（解决大列表截断），支持按账号/日期/变更状态/关键词筛选，支持按日期/标题/轮次升序或降序排序（后端白名单防 SQL 注入），安全渲染 Markdown 内容。
5. **存储设置**：配置存储根目录、目录结构预览、文件数与占用空间统计、一键打包导出 ZIP 下载。
6. **推送设置**：Telegram Bot Token 与 Chat ID 配置（保存至 `~/.config/notify/`，`600` 权限）、测试推送、通知开关（同步汇总 / Cookie 失效 / 失败告警）。
7. **Cookie 获取引导**：看板内嵌图文向导页（浏览器扩展导出 / 本地 Python 脚本导出），支持一键下载本地导出脚本 `export_gemini_cookies.py`。
8. **本地认证**：单用户密码保护 + 首次设置向导（标准库 `scrypt` 哈希 + `HttpOnly` 会话 Cookie），未登录访问任何业务 API 均返回 `401`。
9. **隐私说明**：看板内置隐私与数据本地化声明页，明确说明存储位置、文件权限、出站网络边界及数据清除方式。
10. **日志查看**：按级别（INFO/WARNING/ERROR）与关键词筛选运行日志。

## 方式一：Docker 一键部署（推荐）

```bash
cp .env.example .env
# 默认仅绑定 127.0.0.1:8787；如需局域网/Tailscale 访问请修改 .env 中 GSD_BIND_ADDR
docker compose up -d --build
```

访问：`http://127.0.0.1:8787`（首次打开会进入管理员密码设置向导）。

无 `docker compose` 插件时可直接用 `docker` 命令：

```bash
docker build -t gemini-sync-dashboard .
docker run -d --name gemini-sync-dashboard \
  -p 127.0.0.1:8787:8787 \
  -v "$(pwd)/data:/app/data" \
  gemini-sync-dashboard
```

## 方式二：uv 本地运行

环境要求：Python >= 3.11、[uv](https://docs.astral.sh/uv/)

```bash
# 安装依赖
uv sync

# 启动服务（默认绑定 100.116.77.98:8787）
uv run gemini-sync-dashboard
```

访问地址：`http://100.116.77.98:8787`

## 环境变量（可选）

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `GSD_HOST` | `100.116.77.98` | 服务监听地址（Docker 内为 `0.0.0.0`，通过 compose 端口绑定控制暴露范围） |
| `GSD_PORT` | `8787` | 监听端口 |
| `GSD_DATA_DIR` | `./data` | 数据库、Cookie、日志目录 |
| `GSD_STORAGE_ROOT` | `./data/exports` | 默认 Markdown 会话导出根目录 |
| `GSD_AUTH_DISABLED` | `false` | 仅限本地调试排查；生产/局域网请保持 `false` |

## 隐私与安全声明（数据不出机器）

- **本地存储**：所有账号信息、会话台账（SQLite `data/dashboard.db`）、Markdown 导出文件（`data/exports/`）、Cookie 文件（`data/cookies/`，目录 `700` / 文件 `600`）和日志全部保存在你的本机磁盘。
- **不回显凭证**：API、日志与前端界面永不回显任何 Cookie 值，Telegram Token 仅显示脱敏字符。
- **密码保护**：首次访问引导设置单用户本地访问密码，采用随机盐 `scrypt` 哈希存储；未登录调用任何业务 `/api/*` 均返回 `401`。
- **零第三方上传 / 零遥测**：项目不包含任何统计上报、CDN 外链或开发者服务器通信。仅存在两类由你主动触发的出站请求：
  1. `https://gemini.google.com/app`（检测 Cookie 与同步你自己的 Gemini 会话）
  2. `https://api.telegram.org`（仅在你主动配置并开启通知开关时推送提醒）
- **彻底清除**：删除 `data/` 目录（以及可选的 `~/.config/notify/`）即可清除全部本地数据。
