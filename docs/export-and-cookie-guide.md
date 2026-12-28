# Cookie 获取与历史数据导出指南（Gemini / AI Mode / ChatGPT）

本指南覆盖看板内网页平台所需的全部凭证获取与官方导出步骤，所有数据均在本机保存处理（Cookie 文件权限 `600`），不上传任何第三方服务器。

---

## 一、获取网页 Cookie（Gemini / AI Mode / ChatGPT）

### 支持的目标域名与关键 Cookie

| 平台 | 登录地址 | 目标域名 | 关键说明 |
| --- | --- | --- | --- |
| **Gemini** | `https://gemini.google.com/app` | `.google.com` | 需包含完整 Google 登录态 Cookie（看板自动检测 `SNlM0e`） |
| **Google AI Mode** | `https://www.google.com/search?udm=50` | `.google.com` | 可直接复用 Gemini 账号的 Google Cookie |
| **ChatGPT** | `https://chatgpt.com` | `.chatgpt.com` / `.openai.com` | 至少包含 `__Secure-next-auth.session-token`；建议同时导出 `cf_clearance` 与 `oai-did` |

### 方式 A：浏览器扩展导出（推荐，无需写代码）

1. 在 Chrome / Edge 扩展商店安装开源扩展 **Cookie-Editor**。
2. 在浏览器中登录目标平台网页版（确认能看到历史对话列表）。
3. 点击工具栏中的 **Cookie-Editor** 图标 → 点击 **Export** → 选择 **JSON**。
4. 将内容保存为本地文件（如 `gemini-cookies.json` 或 `chatgpt-cookies.json`）。
5. 打开看板 → 进入对应平台工作区 → **账号** → 点击「传 Cookie」上传该文件 → 点击「检测」。

> **ChatGPT 提示**：若服务端请求遇到 Cloudflare 验证拦截（HTTP 403），可重新导出含 `cf_clearance` 的 Cookie，或直接使用下文「三、ChatGPT 官方导出」离线导入。

### 方式 B：使用本地 Python 导出脚本

在看板左侧「Cookie 与导出引导」页面点击「下载本地导出脚本 (.py)」，或通过 `/api/guide/export-script` 下载后在本机运行（文件权限会自动设为 `600`）：

```bash
# 导出 Gemini / AI Mode Cookie（.google.com 域）
uv run --with browser-cookie3 python export_gemini_cookies.py --platform gemini --browser chrome --output gemini-cookies.json

# 导出 ChatGPT Cookie（.chatgpt.com / .openai.com 域）
uv run --with browser-cookie3 python export_gemini_cookies.py --platform chatgpt --browser chrome --output chatgpt-cookies.json
```

### JSON 格式示例（脱敏占位符）

```json
[
  {
    "name": "__Secure-1PSID",
    "value": "<你的 Google Cookie 值>",
    "domain": ".google.com",
    "path": "/",
    "secure": true
  },
  {
    "name": "__Secure-next-auth.session-token",
    "value": "<你的 ChatGPT Cookie 值>",
    "domain": ".chatgpt.com",
    "path": "/",
    "secure": true
  }
]
```

> **安全提醒**：Cookie 等同于账号登录凭证，切勿发送给他人、截图外传或提交到 Git 仓库。

---

## 二、Google Takeout 导出教程（Gemini / AI Mode 类别选择）

适用于补全网页接口未返回的早期历史对话，或回填 Google AI Mode 缺失的模型完整回复。导入时自动去重，**不会覆盖已完整同步的会话**。

1. 打开 <https://takeout.google.com> 并登录对应 Google 账号。
2. 在「选择要包含的数据」顶部点击 **「取消全选」**。
3. 向下滚动找到 **「我的活动记录」（My Activity）** 并勾选。
4. 点击该项下方的 **「包含所有活动数据」**，在弹窗中点击「取消全选」，按需勾选：
   - **Gemini 对话**：勾选 **Gemini 应用（Gemini Apps）**
   - **AI Mode 对话**：勾选 **AI Mode**（部分账号显示在搜索 / AI Mode 类别下）
5. 点击 **「多种格式」**，将活动记录格式从默认的 HTML 改为 **JSON**（**关键步骤**，否则看板无法解析），点击确定。
6. 滑到页面底部点击 **「下一步」** → 方式选「通过电子邮件发送下载链接」→ 文件类型选 **`.zip`** → 点击 **「创建导出任务」**。
7. 收到邮件后下载 `takeout-*.zip`。
8. 打开看板 → 进入 **Gemini** 或 **Google AI Mode** 工作区 → **同步** → 在「导入 Google Takeout 历史备份」卡片选择目标账号并上传 `.zip`。

> **ZIP 校验说明**：压缩包内应包含 `My Activity/Gemini Apps/MyActivity.json` 或 `My Activity/AI Mode/MyActivity.json`。

---

## 三、ChatGPT 官方导出教程（设置 → 数据控制 → 导出）

零风控、100% 离线完整导入全部历史对话（自动从 `current_node` 回溯激活分支、过滤旧编辑分支、保留代码块与引用来源）。推荐用于**首次全量历史归档**，或在线同步遇到 Cloudflare 拦截时的主力导入方式。

1. 打开 <https://chatgpt.com> 并登录你的账号。
2. 点击左下角头像（移动端点击菜单中的头像）→ 进入 **「设置」（Settings）**。
3. 进入 **「数据控制」（Data controls）**。
4. 点击「导出数据」（Export data）旁的 **「导出」（Export）** → 在弹窗中点击 **「确认导出」（Confirm export）**。
5. 查收 OpenAI 发送到账号绑定邮箱的邮件，点击下载链接（通常 24 小时有效），获取 `.zip` 压缩包。
6. 打开看板 → 进入 **ChatGPT 工作区 → 同步** → 在「导入 ChatGPT 官方导出（Data Export）」卡片中选择目标账号，直接上传下载的 `.zip`（或解压后的 `conversations.json`，兼容分片 `conversations-000.json`）。

> **增量去重说明**：重复导入会按 `chatgpt_<conversation_id>` 与 `update_time` 自动跳过未变更会话、仅更新有新回复的对话，且尊重防拉回删除名单（`deleted_blocklist`）。

---

## 四、Claude Web 官方导出与 Cookie 获取

- **官方 Data Export（主力推荐，零风控）**：
  1. 打开 <https://claude.ai> → 左下角头像 → **设置（Settings）→ 隐私（Privacy）→ 导出数据（Export Data）**。
  2. 查收 Anthropic 邮件并下载 `.zip` 压缩包（含 `conversations.json`）。
  3. 进入看板 **Claude Web 工作区 → 同步**，上传 `.zip` 或解压后的 `conversations.json`（按 `claude_web_<uuid>` 与 `updated_at` 幂等增量去重）。
- **网页 Cookie（可选在线增量同步）**：
  - 使用 **Cookie-Editor** 在已登录的 `https://claude.ai` 页面导出 JSON（需包含 `sessionKey`，建议同时包含 `cf_clearance`）。
  - 若遇 Cloudflare 拦截（HTTP 403/503），看板会立即安全停止并提示改用官方导出包导入。
