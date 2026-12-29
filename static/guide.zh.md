本看板采用**用户自备 Cookie、本地部署运行**模式，所有 Cookie 仅保存于本机 `data/cookies/`（权限 `600`），绝不上传到任何第三方服务器。同步网页会话前，可按下方四类教程完成凭证导出或历史包导出。

## 一、如何获取网页 Cookie（支持 Gemini / AI Mode / ChatGPT） {#guide-cookie}

### 快速步骤

1. **登录目标平台**：Gemini / AI Mode 打开 `https://gemini.google.com/app`；ChatGPT 打开 `https://chatgpt.com`，确认能看到历史对话。
2. **选择导出方式**：推荐使用 **Cookie-Editor** 浏览器扩展导出 JSON，或下载上方本地 Python 脚本（支持 `--platform gemini/chatgpt`）。
3. **核对目标域名**：Gemini / AI Mode 需含 `.google.com` 域；ChatGPT 需含 `.chatgpt.com` 域（至少含 `__Secure-next-auth.session-token`）。
4. **上传并检测**：在对应平台「账号」页点击「传 Cookie」，上传完成后点击「检测」，显示绿色「有效」即可开始同步。

> **Gemini / AI Mode 导出要点（必读）**：
> - **按「无 PSIDRTS」判据选浏览器**：优先使用导出后**不含** `__Secure-1PSIDRTS` / `__Secure-3PSIDRTS` 的浏览器会话（如 **Safari、Firefox** 等非 DBSC 环境）。新版 Chrome 导出若含 `*PSIDRTS`，表示会话已被 DBSC（Device Bound Session Credentials）设备绑定，刷新需原设备私钥签名（`RotateBoundCookies`），**服务器脚本无法长期保活，通常约 1-2 小时失效**。
> - **导出前浏览器只登录目标账号**：Google 多账号登录时，在页面里切换账号不会改变核心 Cookie，服务器同步默认会走**第一个登录账号**。
> - **勿用无痕/隐身窗口导出**：无痕窗口 Cookie 不落盘，本地导出脚本通常读不到。
> - **同一账号只需上传一次**：Gemini 与 AI Mode 共享同一份 Google 会话 Cookie（若重复上传同一会话，看板也会自动识别指纹并复用单一 Cookie 文件，避免双文件互相轮换导致一方失效）。
> - **上传后核对同步条数**：完成首次同步后，请用同步到的对话条数与标题核验是否确实为目标 Google 账号。
> - **如何检测 DBSC**：看板在上传与保活时**仅检查 Cookie 键名**（绝不读取或记录 Cookie 值），若检测到 `*PSIDRTS` 会给出明确警告。
> - **安全提醒**：不建议为导出 Cookie 而关闭浏览器安全功能；即使手动禁用 Chrome DBSC，也会降低浏览器防会话盗用能力，存在明显安全代价，**非推荐方案**。

### 方式 A：浏览器扩展导出（推荐）

1. Gemini / AI Mode 优先在**导出结果不含 `PSIDRTS` 的浏览器**（如 **Safari / Firefox**）安装开源扩展 **Cookie-Editor**（ChatGPT / Claude Web 可用 Safari / Chrome / Edge / Firefox）。
2. 分别打开已登录的目标标签页：
   - Gemini / AI Mode：`https://gemini.google.com/app`（AI Mode 可直接复用 Gemini Cookie）
   - ChatGPT：`https://chatgpt.com`
3. 点击 Cookie-Editor 图标 → **Export** → 选择 **JSON**，保存为 `cookies.json`。
4. 前往对应平台工作区的「账号」页上传该文件并点击「检测」。

> ChatGPT 提示：若服务端同步遇 Cloudflare 验证拦截（HTTP 403），可重新导出含 `cf_clearance` 的 Cookie，或直接使用下方「ChatGPT 官方导出」离线导入。

### 方式 B：本地 Python 脚本导出

全程本机运行，自动将文件权限设为 `600`：

```bash
# 导出 Gemini / AI Mode Cookie（.google.com 域）
uv run --with browser-cookie3 python export_gemini_cookies.py --platform gemini --browser chrome --output gemini-cookies.json

# 导出 ChatGPT Cookie（.chatgpt.com / .openai.com 域）
uv run --with browser-cookie3 python export_gemini_cookies.py --platform chatgpt --browser chrome --output chatgpt-cookies.json
```

> 安全提醒：Cookie 等同于账号登录凭证，请勿发送给他人、截图外传或提交到 Git 仓库。

### JSON 文件格式示例（脱敏占位符）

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

## 二、Google Takeout 导出教程（Gemini / AI Mode 类别选择） {#guide-takeout}

适合补全网页接口未返回的早期历史记录，或回填 Google AI Mode 缺失的模型完整回复。导入时会自动去重，不覆盖已完整的会话。

1. 打开 [https://takeout.google.com](https://takeout.google.com) 并登录对应 Google 账号。
2. 在「选择要包含的数据」顶部点击 **「取消全选」**（避免导出几十 GB 无关数据）。
3. 向下滚动找到 **「我的活动记录」（My Activity）** 并勾选。
4. 点击该项下方的 **「包含所有活动数据」** 按钮，在弹窗中点击「取消全选」，按需勾选：
   - Gemini 对话：勾选 **Gemini 应用（Gemini Apps）**
   - AI Mode 对话：勾选 **AI Mode**（部分账号显示在搜索 / AI Mode 类别下）
5. 点击 **「多种格式」** 按钮，将活动记录格式从 HTML 改为 **JSON**（关键步骤，否则看板无法解析），点击确定。
6. 滑到页面底部点击 **「下一步」** → 选择「通过电子邮件发送下载链接」→ 文件类型选 **.zip** → 点击 **「创建导出任务」**。
7. 收到邮件后下载 `takeout-*.zip`，进入看板对应平台（Gemini 或 Google AI Mode）的 **「同步」** 页 → 在「导入 Google Takeout 历史备份」卡片中选择目标账号并上传 `.zip`。

> 提示：ZIP 内路径应包含 `My Activity/Gemini Apps/MyActivity.json` 或 `My Activity/AI Mode/MyActivity.json`；切勿将格式选为 HTML。

## 三、ChatGPT 官方导出教程（设置 → 数据控制 → 导出） {#guide-chatgpt-export}

零风控、100% 离线完整导入全部历史会话（含分支过滤、代码块与引用来源提取），强烈推荐用于首次全量归档或 Cloudflare 拦截时的主力同步方式。

1. 打开 [https://chatgpt.com](https://chatgpt.com) 并登录你的账号。
2. 点击左下角头像（移动端点击菜单中的头像）→ 进入 **「设置」（Settings）**。
3. 选择左侧/菜单中的 **「数据控制」（Data controls）**。
4. 点击「导出数据」（Export data）右侧的 **「导出」（Export）** → 在弹窗中点击 **「确认导出」（Confirm export）**。
5. 前往账号绑定邮箱查收来自 OpenAI 的邮件，点击邮件中的下载链接（链接通常 24 小时有效），得到 `.zip` 压缩包。
6. 进入看板 **ChatGPT 工作区 → 同步** → 在「导入 ChatGPT 官方导出（Data Export）」卡片中选择目标账号，直接上传下载的 `.zip`（或解压后的 `conversations.json`，支持 `conversations-000.json` 分片）。

> 提示：重复导入会自动按会话 ID 与 `update_time` 跳过未变更会话、仅更新有新回复的对话，且会保留防拉回删除名单。

## 四、Claude Web 官方导出教程（设置 → 隐私 → 导出数据） {#guide-claude-export}

零风控、100% 离线完整导入全部 Claude 网页版对话（含文本 Artifacts），推荐作为主力导入方式；在线增量同步使用含 `sessionKey` 的 `claude.ai` Cookie。

1. 打开 [https://claude.ai](https://claude.ai) 并登录你的账号。
2. 点击左下角头像进入 **「设置」（Settings）** → **「隐私」（Privacy）**。
3. 点击 **「导出数据」（Export Data）**，查收 Anthropic 发送的邮件并下载 `.zip` 压缩包（内含 `conversations.json`）。
4. 进入看板 **Claude Web 工作区 → 同步** → 上传 `.zip` 或解压后的 `conversations.json`（按 `uuid` 与 `updated_at` 自动增量去重）。
