# 多平台部署验证说明（Windows / macOS / Linux）

本文档说明在 Linux、macOS、Windows 三大平台上部署 **Gemini 多账号会话同步看板** 的具体步骤、差异与验证状态。

## 验证状态总览

| 平台 | Docker 部署 | uv 原生部署 | 实测状态 |
| --- | --- | --- | --- |
| **Linux (Ubuntu 24.04 x86_64)** | ✅ 已实测（Docker 29.1.3，容器内完成 Cookie 检测与会话同步） | ✅ 已实测（Python 3.12 + uv 0.13.15，940 条会话完整同步/分页/排序/认证/备份恢复） | **已实测通过** |
| **macOS (Intel / Apple Silicon)** | 文档就绪（推荐 Docker Desktop） | 文档就绪 | 待目标机实测 |
| **Windows 10/11 (x86_64)** | 文档就绪（推荐 Docker Desktop + WSL2） | 文档就绪（PowerShell） | 待目标机实测 |

---

## 一、Linux（已实测）

### Docker 部署

```bash
cp .env.example .env
# 如需 Tailscale/局域网访问，将 GSD_BIND_ADDR 设为对应 IP
docker compose up -d --build
```

若系统未安装 `docker compose` 插件：

```bash
docker build -t gemini-sync-dashboard .
docker run -d --name gemini-sync-dashboard \
  -p 127.0.0.1:8787:8787 \
  -v "$(pwd)/data:/app/data" \
  gemini-sync-dashboard
```

### uv 原生部署

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync
GSD_HOST=127.0.0.1 uv run gemini-sync-dashboard
```

**注意事项**：
- Cookie 文件自动设置权限 `600`，`data/cookies/` 目录权限为 `700`。
- 如需开机自启与崩溃自动重启，可使用仓库提供的 systemd user 服务模板 [deploy/gemini-sync-dashboard.service](../deploy/gemini-sync-dashboard.service)：

```bash
# 1. 复制模板到用户 systemd 目录并修改 WorkingDirectory / GSD_HOST
mkdir -p ~/.config/systemd/user
cp deploy/gemini-sync-dashboard.service ~/.config/systemd/user/

# 2. 开启 linger（确保登出后服务保持运行）
loginctl enable-linger "$USER"

# 3. 重载并开机自启 + 立即启动
systemctl --user daemon-reload
systemctl --user enable --now gemini-sync-dashboard.service

# 4. 日常运维与状态检查
systemctl --user status gemini-sync-dashboard.service
systemctl --user is-enabled gemini-sync-dashboard.service
systemctl --user restart gemini-sync-dashboard.service
journalctl --user -u gemini-sync-dashboard.service -n 50 --no-pager
```

---

## 二、macOS（待目标机实测）

### Docker 部署（推荐）

1. 安装并启动 [Docker Desktop for Mac](https://www.docker.com/products/docker-desktop/)。
2. 在 Terminal 中执行：

```bash
cp .env.example .env
docker compose up -d --build
```

3. 浏览器访问 `http://127.0.0.1:8787`。

### uv 原生部署

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync
GSD_HOST=127.0.0.1 uv run gemini-sync-dashboard
```

**macOS 注意事项**：
- 若使用 `export_gemini_cookies.py` 读取 Chrome Cookie，首次运行可能弹出系统钥匙串授权提示，请点击「允许」。
- Apple Silicon（M1/M2/M3/M4）构建 Docker 镜像时会拉取 `arm64` 基础镜像，无需额外参数。

---

## 三、Windows 10/11（待目标机实测）

### Docker 部署（推荐）

1. 安装 [Docker Desktop for Windows](https://www.docker.com/products/docker-desktop/)（建议启用 WSL2 后端）。
2. 在 PowerShell 中进入项目目录并执行：

```powershell
Copy-Item .env.example .env
docker compose up -d --build
```

3. 浏览器访问 `http://127.0.0.1:8787`。

### uv 原生部署（PowerShell）

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv sync
$env:GSD_HOST="127.0.0.1"
uv run gemini-sync-dashboard
```

**Windows 注意事项**：
- Windows NTFS 对 POSIX `chmod 600` 行为不同，Cookie 安全性依赖本机用户目录 ACL 隔离；不要将 `data/` 放在共享目录或网盘同步目录中。
- 如使用 `export_gemini_cookies.py` 读取本地浏览器 Cookie，建议先关闭浏览器或改用「Cookie-Editor」扩展导出 JSON 文件（兼容性更稳定）。
- 导出文件路径使用反斜杠或正斜杠均可；看板 API 内部已使用 `pathlib.Path` 跨平台处理。

---

## 四、通用验收清单（换平台部署后照做）

1. 访问 `http://127.0.0.1:8787/api/health`，确认返回 `{"status":"ok"}`。
2. 访问 `http://127.0.0.1:8787/api/version`，确认返回当前版本号。
3. 浏览器打开 `http://127.0.0.1:8787`，完成首次管理员密码设置向导。
4. 在「账号管理」上传 `cookies.json` 并点击「检测」，确认返回「有效」。
5. 触发一次同步，确认「会话浏览」可见 Markdown 对话且文件已落盘至 `data/exports/`。
6. 在「存储设置」导出全部备份包，确认 ZIP 内含 `dashboard.db`、`cookies/`、`exports/`、`manifest.json`。
