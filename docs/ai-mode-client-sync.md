# Google AI Mode 用户端协同同步方案评估

> **合规原则声明**：本方案仅面向**用户自己的 Google 账号、用户自己的浏览器、本地部署的看板**。**不做任何验证码破解、不逆向或伪造 BotGuard (`js/bg/`、`SG_SS`) 签名、不绕过服务端限流。**

## 一、背景与现状

通过 `AimThreadsService/ListThreads` 可以稳定、合规地增量拉取 AI Mode 会话列表元数据（标题、首轮提问、最新追问、时间、`mtid`/`mstk`）。

但在无浏览器 JS 环境的纯后端 `httpx` 请求中，拉取完整多轮答复（`GET /search?udm=50` + `GET /async/folwr`）会周期性触发 Google SearchGuard/BotGuard JS 挑战壳页面（`HTTP 200`、`len≈95KB`、`SG_SS`/`js/bg/`）或 `HTTP 429` 限流。

因此，**纯服务端脚本无法长期稳定地 100% 自动化抓取全部模型回复**；需要引入「用户浏览器端合法上下文协同」作为主力方案。

---

## 二、三种合法方案对比

| 方案 | 原理 | 可行性 | 稳定性 | 用户操作成本 | 推荐度 |
| --- | --- | :---: | :---: | :---: | :---: |
| **A. 浏览器扩展 / 油猴脚本同源回传** | 用户在已登录的 `google.com/search?udm=50` 标签页内，由扩展/脚本调用同源 `fetch('/async/folwr?...')` 或读取已渲染 DOM，本地 POST 回传至看板 `127.0.0.1:8787` | **高** | **高**（复用真实浏览器会话与 JS 上下文） | 低（安装一次，打开会话自动/一键回传） | ⭐⭐⭐ **首选** |
| **B. 用户手动过挑战后刷新 Cookie** | 用户在自己浏览器正常打开 AI Mode 页面通过校验后，重新导出 `cookies.json` 更新到看板账号，继续跑低频断点续传 | 中 | 中（短时间有效，连续 ~30 条后易再次触发挑战） | 中（需重复导出上传） | ⭐⭐ 辅助 |
| **C. Google Takeout 离线导入** | 定期导出 Google Takeout ZIP，由看板离线解析归档 | 高（视 Google 是否包含 AI Mode 类别） | 高 | 低（但非实时） | ⭐⭐ 兜底 |

---

## 三、推荐架构：方案 A（浏览器同源回传）

```mermaid
flowchart LR
    B["用户浏览器 (已登录 google.com/search?udm=50)"]
    E["扩展 / Tampermonkey 脚本 (用户点击触发)"]
    L["本地看板 API (127.0.0.1:8787)"]
    D["SQLite + Markdown (<存储根>/ai_mode/<账号>/)"]

    B -- "正常浏览，页面已完成 JS 校验" --> E
    E -- "同源读取已渲染 DOM 或 /async/folwr" --> B
    E -- "POST 本地回传（携带看板本地 Token）" --> L
    L -- "解析每轮 ## user / ## model + ### 引用来源" --> D
```

### 为什么方案 A 最合规且最稳定？
1. **真实用户上下文**：完全在用户正常打开并已通过 Google 校验的标签页内运行，不伪造指纹、不破解 `js/bg/`、不脱离浏览器模拟请求。
2. **数据不出本机**：脚本仅将提取到的会话文本 POST 到用户本机 `http://127.0.0.1:8787`，无任何第三方服务器中转。
3. **断点续传友好**：用户平时边查资料边点「同步当前会话到看板」，或低速队列同步自己指定的「未同步」列表（仅处理看板 `is_complete=false` 的 `mtid`）。

---

## 四、方案 A 的 MVP 实现路径

1. **后端新增接收端点**（仅限本机认证）：
   - `POST /api/platforms/ai_mode/ingest`
   - 接收 `{ account_id, mtid, title, created_ts, updated_ts, html_or_turns }`
   - 复用现有 `parse_folwr_turns()` 与 `_write_aimode_markdown()` 生成标准多轮 `## user` / `## model` + 每轮 `### 引用来源` Markdown。
   - 更新 SQLite 中 `extra_meta.has_model_reply = true`、`citations_granularity = "turn"`。
2. **用户端轻量化脚本 / 扩展**：
   - 提供可一键下载的 Tampermonkey 脚本（或 Chrome Manifest V3 最小扩展）。
   - 在 `https://www.google.com/search?udm=50*` 页面右下角增加一个低调按钮 **「同步到看板」**。
   - 用户点击后，脚本从当前页面提取已渲染的问答与每轮引用（或同源 `fetch` 该会话的 `/async/folwr`），直接回传本机看板。
3. **安全边界**：
   - 默认不自动批量静默抓取，由用户主动点击触发或开启低速单标签队列。
   - 看板接口强制要求认证（复用登录态或专用本地 ingest token）。
   - 不在脚本中保存或上报用户的 Google Cookie 值。
   - 看板 UI 对缺失模型回复的会话显式标注 **`回复未同步`** 并在平台卡片展示 **完整率**，避免误以为本地归档已完整。

---

## 五、当前阶段已落地能力

- ✅ `ListThreads` 全量元数据同步（768 条已入库，零丢失）。
- ✅ 服务端显式识别 `SG_SS`/`js/bg/` 挑战与 `HTTP 429`，立即安全暂停不绕过。
- ✅ 每轮 `## model` 后紧跟 `### 引用来源` 答复粒度解析与 Markdown 生成。
- ✅ UI 完整性标识：平台卡片展示 **完整率**，列表与详情明确标注 **`回复未同步 / 不完整`**。
- ⏭️ 下一步（按需）：新增 `POST /api/platforms/ai_mode/ingest` 与油猴/扩展回传客户端。
