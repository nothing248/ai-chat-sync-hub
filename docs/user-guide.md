# Gemini 多账号会话同步看板 — 用户使用指南

本指南面向非开发者，一步步说明如何安装、配置、日常使用与排查常见问题。所有数据均保存在你自己的电脑或服务器上，不会上传到任何第三方。

---

## 一、安装前准备

在开始前，只需要准备两样东西：

1. **已登录 Gemini 的浏览器**（Chrome、Edge 或 Firefox），能正常打开 `https://gemini.google.com/app` 并看到你的对话列表。
2. **二选一运行环境**：
   - **推荐**：[Docker Desktop](https://www.docker.com/products/docker-desktop/)（最省心，一键启动）。
   - **备用**：Python 3.11+ 和 `uv`（适合不想装 Docker 的用户）。

---

## 二、安装与启动

### 方式 A：使用 Docker 一键启动（推荐）

1. 下载或克隆本项目文件夹到你的电脑。
2. 在项目文件夹里打开终端（Windows 打开 PowerShell，macOS/Linux 打开终端），执行：

```bash
cp .env.example .env
docker compose up -d --build
```

3. 等待约 1～2 分钟，看到 `Started` 后，打开浏览器访问：

```text
http://127.0.0.1:8787
```

> 如果你的系统没有 `docker compose` 命令，可改用：
> ```bash
> docker build -t gemini-sync-dashboard .
> docker run -d --name gemini-sync-dashboard -p 127.0.0.1:8787:8787 -v "$(pwd)/data:/app/data" gemini-sync-dashboard
> ```

### 方式 B：直接本地运行（不用 Docker）

1. 安装 `uv`（只需一次）：
   - macOS / Linux：`curl -LsSf https://astral.sh/uv/install.sh | sh`
   - Windows PowerShell：`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
2. 在项目目录执行：

```bash
uv sync
GSD_HOST=127.0.0.1 uv run gemini-sync-dashboard
```

3. 浏览器打开 `http://127.0.0.1:8787`。

---

## 三、首次使用（4 步完成）

1. **设置本地管理员密码**
   - 第一次打开看板时，会自动弹出「首次设置管理员密码」向导。
   - 输入至少 6 位密码并确认。以后每次打开看板只需输入这个密码（防止局域网误访问）。
2. **添加 Gemini 账号**
   - 点击左侧「账号管理」→ 输入账号名称（例如 `my-gemini`）和邮箱标识（选填）→ 点击「添加账号」。
3. **导出并上传 Cookie**
   - 点击左侧「Cookie 与导出引导」查看图文教程，或参阅 [docs/export-and-cookie-guide.md](export-and-cookie-guide.md)（含 **Gemini / AI Mode / ChatGPT** Cookie 获取、**Google Takeout** 类别与 JSON 格式选择、**ChatGPT 官方导出**完整步骤）。
   - 最简单的方法：在 Chrome/Edge 安装 **Cookie-Editor** 开源扩展 → 打开目标站点（`https://gemini.google.com/app` 或 `https://chatgpt.com`）→ 点扩展图标 → **Export** → 选择 **JSON** → 保存为 `cookies.json`。
   - 回到对应平台工作区的「账号」页 → 点击「传 Cookie」→ 上传 `cookies.json` → 点击「检测」。
   - 看到绿色「**有效**」即表示 Cookie 正常。
4. **首次同步**
   - 点击右上角「立即同步全部」或左侧「同步管理」→「触发同步」。
   - 同步完成后，点击左侧「会话浏览」即可查看、搜索、排序你的全部 Gemini 历史对话。

---

## 四、日常功能说明

- **定时自动同步**：在「同步管理」中开启「每日定时计划」并设置时间（如 `03:00`），看板会每天自动增量同步。
- **搜索与排序**：在「会话浏览」中可按账号、日期、新增/已变更、关键词筛选；支持按**日期 / 标题 / 轮次**升序或降序排序；向下滚动会自动加载下一页。
- **Telegram 通知（可选）**：在「推送设置」中填入 Telegram Bot Token 与 Chat ID，可开启「同步汇总 / Cookie 失效 / 失败告警」提醒，点击「发送测试推送」验证。
- **备份与恢复**：在「存储设置」中可一键导出**全部数据包（ZIP）**（包含数据库、Cookie 和所有 Markdown 会话）；换新电脑时上传该备份包即可一键恢复。

---

## 五、常见问题（FAQ）

**Q1：我的对话和 Cookie 会被上传到开发者服务器吗？**
不会。看板完全在你的本机运行，没有云端服务器，也没有统计上报。唯一的外部请求是：同步时直连 Google 拉取你的会话，以及你主动配置 Telegram 推送时向 Telegram API 发通知。

**Q2：Cookie 多久会失效？失效怎么办？**
通常几周到数月不等。如果看板提示「已失效」或你收到 Telegram 告警，只需重新在浏览器导出一次 `cookies.json`，在「账号管理」点击「传 Cookie」覆盖上传并点「检测」即可。

**Q3：为什么打开网页提示需要登录？**
为了防止同一局域网下的其他设备误操作你的账号数据，看板默认启用单用户本地密码保护。

**Q4：忘记了本地管理员密码怎么办？**
停止服务后，删除本机 `data/dashboard.db` 中 `settings` 表里 `key = 'auth_password_hash'` 的记录（并不会影响你的会话文件和 Cookie），重启后即可重新设置密码。

**Q5：同步时遇到部分会话失败，会影响其他会话吗？**
不会。看板启用了失败自动重试与单账号/单会话隔离机制，个别失败会被记录在同步历史和日志中，其他账号和会话会继续正常同步。

---

## 六、故障排查

| 现象 | 可能原因 | 解决方法 |
| --- | --- | --- |
| 浏览器打不开 `8787` 端口 | 服务未启动，或端口被占用 | Docker 用户检查 `docker ps`；本地用户确认启动命令无报错；可在 `.env` 中将 `GSD_PORT` 改为其他端口 |
| 上传 Cookie 提示「格式错误」 | 复制的不是 JSON 列表格式 | 确认使用 Cookie-Editor 的 **Export → JSON**，内容应以 `[` 开头、`]` 结尾，每项包含 `name`、`value`、`domain` |
| Cookie 检测提示「未检测到 SNlM0e」 | 未登录、Cookie 已过期，或缺少 `.google.com` 域 Cookie | 在浏览器重新登录 `gemini.google.com/app` 后重新导出完整 JSON Cookie |
| 同步一直提示网络超时 | 本机网络无法访问 `gemini.google.com` | 检查本地网络或代理设置；Docker 内如需走宿主机代理，请在启动时传入 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量 |
| 测试推送失败 | Bot Token 或 Chat ID 填错，或未先向 Bot 发过消息 | 先在 Telegram 中搜索你的 Bot 并点击 Start，再核对 Token 与 Chat ID |
| 换电脑后如何迁移 | 需要同时保留台账、Cookie 与 Markdown | 在旧机器「存储设置」点击「导出全部备份包」，在新机器启动看板后点击「导入恢复备份」上传该 ZIP |
