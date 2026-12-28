# Gemini 多账号会话同步看板

基于 FastAPI + SQLite + 原生单页 HTML/JS 的多 Gemini 账号会话同步管理看板。无需前端构建步骤，仅绑定 Tailscale 内网地址，开箱即用。

## 功能特性

1. **总览**：账号数、会话总数、今日新增/变更、异常数、最近同步结果，以及新用户空状态三步向导（加账号 → 传 Cookie → 首次同步）。
2. **账号管理**：新增账号（名称 + 邮箱标识）、上传/更新 JSON 列表格式 Cookie（自动校验并设为 `600` 权限，页面永不回显 Cookie 值）、检测 Cookie 有效性（请求 `gemini.google.com/app` 检查 `SNlM0e` token）、启用/停用、删除。
3. **同步管理**：手动触发单账号或全部启用账号同步（后台任务，支持中止）、每日定时同步计划、实时进度、同步历史（时间、新增/变更/未变/失败及原因）。
4. **会话浏览**：按账号、日期、变更状态、关键词筛选，右侧安全渲染 Markdown 内容，标记新增/已变更。
5. **存储设置**：配置存储根目录、目录结构预览、文件数与占用空间统计、一键打包导出 ZIP 下载。
6. **推送设置**：Telegram Bot Token 与 Chat ID 配置（保存至 `~/.config/notify/`，`600` 权限）、测试推送、通知开关（同步汇总 / Cookie 失效 / 失败告警）。
7. **日志查看**：按级别（INFO/WARNING/ERROR）与关键词筛选运行日志。

## 环境要求

- Python >= 3.11
- [uv](https://docs.astral.sh/uv/)

## 安装与启动

```bash
# 安装依赖
uv sync

# 启动服务（默认绑定 100.116.77.98:8787）
uv run gemini-sync-dashboard
```

或显式使用 uvicorn：

```bash
uv run uvicorn app.main:app --host 100.116.77.98 --port 8787
```

访问地址：`http://100.116.77.98:8787`

## 环境变量（可选）

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `GSD_HOST` | `100.116.77.98` | 监听地址（默认仅绑定 Tailscale IP） |
| `GSD_PORT` | `8787` | 监听端口 |
| `GSD_DATA_DIR` | `./data` | 数据库、Cookie、日志目录 |
| `GSD_STORAGE_ROOT` | `./data/exports` | 默认 Markdown 会话导出根目录 |

## 存储格式

同步后的会话以 Markdown 文件落盘：

```text
<存储根>/<账号>/<YYYY-MM-DD>_<标题>_<cid后8位>.md
```

文件头部包含 `cid`、`timestamp`、`updated_at`、`account`、`is_pinned` 等元信息。每个账号目录下同时生成 `ledger.json` 台账文件；主台账记录在 SQLite `conversations` 表中。当远端 `timestamp` 变新时会自动重抓覆盖并标记为 `updated`。

## 安全说明

- 默认只监听 Tailscale 内网 IP `100.116.77.98:8787`，不暴露公网。
- 上传的 Cookie 文件保存在 `data/cookies/`（目录 `700`，文件 `600`），API 和界面永不返回 Cookie 内容。
- Telegram 凭证保存在 `~/.config/notify/telegram-token` 和 `~/.config/notify/telegram-chat-id`（`600` 权限），界面仅显示脱敏 Token。
- `data/`、`cookies*.json`、数据库和日志已加入 `.gitignore`。
