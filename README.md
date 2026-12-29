# AI Sync Hub — 多平台会话同步看板

> **本地部署 · 用户自备 Cookie · 数据不出你的机器**

一个轻量、开箱即用的多平台 AI 会话备份与管理网页看板，现已支持 **Gemini**、**Google AI Mode**、**ChatGPT**、**Claude Web** 以及 **6 个本地/SSH Agent CLI**（Antigravity、Pi、Claude Code、Grok、DeepSeek DSH、Hermes）。基于 **FastAPI + SQLite + 原生单页 HTML/JS**（无前端构建步骤），将对话增量同步到本地 `<存储根>/<平台>/<账号>/` Markdown 文件，支持中英双语切换、跨平台全局搜索、按账号独立定时同步、通用 Cookie 保活、备份恢复与 Telegram 告警。

![Version](https://img.shields.io/badge/version-0.2.0-blue) ![License](https://img.shields.io/badge/license-MIT-green)

---

## 核心功能

- **多平台模块化架构**：左侧导航分为「在线平台」（Gemini / Google AI Mode / ChatGPT / Claude Web / GitHub / WebDAV / Fetch）与「本地 Agent」（6 个 CLI），各平台工作区按需提供「账号 / 同步 / 会话浏览」Tab。
- **聚合网址抓取（Fetch）**：固定三页（账户 / 同步 / 会话浏览）。账户页按类型下拉动态展示表单（Jina / Firecrawl / OpenAI-Anthropic-Gemini 三协议 / Crawl4AI / Scrapling），支持同类型多实例与拖拽/上下移排序决定 fallback 优先级；需要 API Key / PAT 的表单旁（含 Fetch 官方默认地址与 GitHub PAT）内嵌官方获取链接；同步页提供只读优先级链、质量门禁/超时参数、批量 URL 执行与轨迹表；结果自动落盘 Markdown 并进入会话浏览与全局搜索。
- **ChatGPT & Claude Web 接入**：支持官方 Data Export（`.zip` / `conversations.json`）零风控离线增量导入，以及可选网页 Cookie 增量同步与通用多平台保活架构（`app/keepalive.py`，持久化冷却防频繁请求）。
- **Agent CLI 本地与 SSH 同步**：全局设置统一管理 SSH 主机，各 Agent CLI 平台支持本地只读发现或 SSH 远程拉取，并自动脱敏常见 Secret。
- **Google AI Mode 接入**：基于 `AimThreadsService`（`ListThreads` / `GetThread`），支持与 Gemini 共用 Google Cookie、独立登录态探活、低频限速与 HTTP 429 退避、独立后台回填守护（支持重启后冷却自动恢复）。
- **完整国际化（i18n）**：内置中英双语语言包（541 词条）、独立双语文档（`privacy.{zh|en}.md`、`guide.{zh|en}.md`）、自定义文件选择器与移动端友好日期选择器、全仓结构化事件码（91/91 覆盖）及规范英文日志落盘。
- **跨平台全局搜索**：统一检索全部在线平台会话，按平台汇总命中数、筛选与安全渲染 Markdown 正文。
- **多账号管理**：支持多平台多账号、启用/停用、上传 JSON Cookie（自动设 `600` 权限且永不回显）、复用已有 Google 账号 Cookie、在线检测登录态与按账号独立定时计划。
- **增量同步引擎**：自动分页拉取置顶与历史对话，基于 `cid + timestamp` 台账仅重抓新增或变更会话；内置指数退避自动重试与错误分类（Cookie 失效、网络超时、限流、解析异常等）。
- **会话浏览**：支持 `offset` 分页与滚动自动加载更多，按账号/日期/变更状态/关键词筛选，按**日期 / 标题 / 轮次**升序或降序排序，安全渲染 Markdown 正文。
- **定时计划与告警**：支持每日定时自动同步，可选配置 Telegram Bot 接收「同步汇总 / Cookie 失效 / 失败告警」通知。
- **全部数据备份与恢复**：一键导出包含数据库、Cookie 与全部 Markdown 的 ZIP 备份包；支持导入恢复（防路径穿越校验，恢复前自动创建本地回滚快照）。
- **Google Takeout 导入**：支持上传 Google Takeout 导出的 ZIP（解析 `My Activity/Gemini Apps/MyActivity.json`），按 `cid` 与已有会话自动去重（已有跳过、缺失补充），生成统一格式 Markdown 入库并报告新增/跳过数与时间范围。
- **开箱即用新手引导**：内置空状态三步向导、Cookie 获取图文教程页（含本地 Python 导出脚本下载）、首次访问本地管理员密码设置向导。
- **安全与隐私**：默认仅绑定 `127.0.0.1:8787`，单用户 `scrypt` 密码哈希保护，未登录访问任何业务 API 均返回 `401`。

---

## Docker 快速开始（推荐）

```bash
git clone <仓库地址>
cd gemini-sync-dashboard
cp .env.example .env
docker compose up -d --build
```

启动后访问：**`http://127.0.0.1:8787`**

首次打开会自动进入「设置管理员密码」向导，随后按界面提示：
1. 添加账号
2. 在「Cookie 引导」页按图文导出并上传 `cookies.json`
3. 点击「立即同步全部」

> 没有 `docker compose` 插件时，可直接使用：
> ```bash
> docker build -t gemini-sync-dashboard .
> docker run -d --name gemini-sync-dashboard \
>   -p 127.0.0.1:8787:8787 \
>   -v "$(pwd)/data:/app/data" \
>   gemini-sync-dashboard
> ```

### 使用 `uv` 本地运行（免 Docker）

环境要求：Python >= 3.11、[uv](https://docs.astral.sh/uv/)

```bash
uv sync
uv run gemini-sync-dashboard
```

默认监听：`http://127.0.0.1:8787`（可通过 `GSD_HOST`、`GSD_PORT`、`GSD_DATA_DIR`、`GSD_STORAGE_ROOT` 按需调整）。

---

## 隐私定位：数据不出你的机器

本项目坚持**纯本地化**原则：

- **无云端托管、无遥测**：不包含任何统计上报、CDN 外链、埋点脚本或开发者服务器回传。
- **本地存储与权限隔离**：
  - Cookie 文件保存在 `data/cookies/`（目录 `700` / 文件 `600`），API 与界面永不回显 Cookie 值。
  - 会话台账保存在 `data/dashboard.db`，Markdown 文件保存在 `data/exports/`。
  - 本地密码采用随机盐 `scrypt` 哈希存储，未登录请求业务 API 一律返回 `401`。
- **仅有的两类出站请求**（均由你主动触发）：
  1. `https://gemini.google.com/app`（检测 Cookie 有效性并拉取你自己的 Gemini 会话）。
  2. `https://api.telegram.org`（仅在你主动配置并开启通知开关时推送告警）。
- **彻底删除**：直接删除本地 `data/` 目录即可清除全部数据。

---

## 开源与付费支持说明

- **核心软件永久开源免费**（MIT License）：个人与团队均可自由下载、本地部署、二次修改，无任何功能锁定。
- **不做付费云端托管**：为贯彻「数据不出用户机器」的隐私原则，本项目不提供任何需要上传 Cookie 或会话的 SaaS 托管服务。
- **可选付费支持**（按需）：面向非技术用户或有定制需求的团队，可提供远程部署协助、跨平台环境排查、定制导出格式（如 Obsidian/Notion）与私有化功能开发等技术支持（可通过仓库 Issue 联系）。

---

## 文档导航

- [多平台导出与 Cookie 指南](docs/export-and-cookie-guide.md) — Gemini / AI Mode / ChatGPT / Claude Web 导出步骤
- [Agent CLI 集成说明](docs/agent-cli-integration.md) — 本地与 SSH 同步说明
- [用户使用指南（面向非开发者）](docs/user-guide.md) — 安装、首次配置、FAQ、故障排查
- [多平台部署说明](docs/platforms.md) — Linux / macOS / Windows 部署差异与验证清单
- [更新日志](CHANGELOG.md) — 版本历史与变更说明
- [系统设计文档](docs/design.md) — 架构设计、模块说明与同步引擎机制
- [开发者与 Agent 指南](AGENTS.md) — 项目结构与开发约定
- [过程文档归档](docs/archive/README.md) — 历史调研、排查与审计记录

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
