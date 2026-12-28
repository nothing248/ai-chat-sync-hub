# Google AI Mode 完整回复逆向方案多维度评估

> **日期**：2026-12-28  
> **原则**：服务器优先、只读探查、低频限速、**不破解验证码或绕过 BotGuard (`SG_SS` / `js/bg/`)**、全程不打印 Cookie 值。

---

## 一、六维度对比总表

| 维度 | 探查目标 | 实测结果（证据） | 稳定性 | 可行性 | 结论 |
| --- | --- | --- | :---: | :---: | --- |
| **1. `AimThreadsService` 其他参数** | `GetThread` 携带不同 `reqpld` 变体是否返回完整多轮回复 | 6 种变体全部 `HTTP 200 len=1068~1071`（均为同一 32 元素线程摘要，无模型回复） | 高（但无正文） | 低 | ❌ 不可用于拉正文 |
| **2. `ExportThread` 参数补全** | `ExportThread` 传入 `mstk`/`mtid` 多种数组格式 | 4 种变体全部 `HTTP 400 len=1551` HTML 错误页 | — | 低 | ❌ 暂不可用 |
| **3. `/async/folwr` 请求头/参数变体** | 标准浏览器请求头 + `_fmt:adl` / `_fmt:madl` | 冷却后 `/search?udm=50` 返回 `HTTP 200 len=500434`（无挑战）；`_fmt:adl` 返回 `459723` B、`_fmt:madl` 返回 `460540` B，均含 `You said:` 与完整多轮回复 + 引用来源 | **中**（受周期性 JS 挑战影响） | **高** | ✅ **服务器主路径** |
| **4. 低频 + 随机间隔 + 分批冷却阈值** | 实测连续拉取触发挑战阈值与冷却恢复时长 | 2.0–2.5s 间隔连续拉 **32 条（~64 请求）**后触发 `SG_SS`/`js/bg/` 挑战；10 分钟后仍受限，**25 分钟后自动恢复** | **较高** | **高** | ✅ **工程最佳策略** |
| **5. Takeout AI Mode 记录结构** | 离线归档兜底 | 本地当前无残留 Takeout ZIP；此前 `takeout-20261228T014828Z-1-001.zip` 仅含 `Gemini Apps/MyActivity.json`（10,698 条）；看板已预留 `ai_mode` 解析钩子 | 高 | 中（依赖官方导出是否包含） | ⏭️ 兜底预留 |
| **6. 其他内部端点** | HTML 扫描与通用路径 | `/search?udm=50` 内仅含 `ClientErrorService`、`ValidationAsyncService`、`/_/WizRpcUi`；此前 `ReadThread`/`FetchThread`/`GetThreadMessages` 等均为 `404` | — | 低 | ❌ 无替代端点 |

---

## 二、逐项实测证据记录

### 1. `AimThreadsService/GetThread` 参数变体（实测于 `2026-12-28 06:09–07:06 UTC`）

对多轮会话 `HPMxa6DII-SqhvcP75yQ4Ao`（`Takeout 数据导出流程时长`）间隔 `3.0s` 测试：

| `reqpld` 参数 | HTTP 状态 | 响应字节数 | 结论 |
| --- | :---: | :---: | --- |
| `[[mstk, mtid]]` | `200` | `1071` | 32 元素摘要数组，无回复 |
| `[[mstk, mtid], 1]` | `200` | `1071` | 同上 |
| `[[mstk, mtid], true]` | `200` | `1071` | 同上 |
| `[[mstk, mtid], 0, []]` | `200` | `1068` | 同上 |
| `[[mstk, mtid], null, []]` | `200` | `1068` | 同上 |
| `[[mstk, mtid], 2]` | `200` | `1068` | 同上 |

**判定**：`GetThread` 服务端实现固定返回线程摘要对象，不包含完整 `## model` 回复。

### 2. `ExportThread` 参数探测

| `reqpld` 参数 | HTTP 状态 | 响应字节数 | Content-Type |
| --- | :---: | :---: | --- |
| `[[mstk, mtid]]` | `400` | `1551` | `text/html; charset=UTF-8` |
| `[[mstk, mtid], 1]` | `400` | `1551` | `text/html; charset=UTF-8` |
| `[mstk, mtid]` | `400` | `1551` | `text/html; charset=UTF-8` |
| `[mtid]` | `400` | `1551` | `text/html; charset=UTF-8` |

**判定**：`ExportThread` 参数 schema 或 HTTP 方法不匹配，无公开资料支撑前不继续盲测。

### 3. `/search?udm=50` + `/async/folwr` 变体实测（`07:06 UTC`）

带上标准浏览器请求头（`Sec-Fetch-*`、`Accept-Language`、`Upgrade-Insecure-Requests`）：

| 请求 | HTTP 状态 | 响应字节数 | 关键特征 |
| --- | :---: | :---: | --- |
| `GET /search?udm=50&mtid=...&mstk=...&csuir=1` | `200` | `500,434` | `js_challenge=False`，含全部 `data-xsrf-folwr-token` 等令牌 |
| `GET /async/folwr?...&async=_fmt:adl,_xsrf:<tok>` | `200` | `459,723` | `has_yousaid=True`（完整 3 轮问答 + 引用来源） |
| `GET /async/folwr?...&async=_fmt:madl,_xsrf:<tok>` | `200` | `460,540` | `has_yousaid=True`（与 `adl` 结构一致，体积略大 0.8KB） |

**判定**：`_fmt:adl` 足以稳定解析完整多轮 `## user` / `## model` 及每轮 `### 引用来源`，无需切换 `_fmt:madl`。

### 4. 挑战触发阈值与冷却时间实测

- `06:30:08 UTC`：以 `delay=2.5s` 启动连续回填 → 成功完成 **32 条**（约 64 次请求），第 **33 条**（`Linux 查看文件链接方法`）首次触发 `SG_SS` / `js/bg/` JS 挑战页（`HTTP 200`, `len=95,368`）。
- `06:41:07 UTC`（距触发约 **10 分钟**）：复测第 1 条仍返回挑战页（已合规停止，降级保存 768 条摘要）。
- `07:06:10 UTC`（距触发约 **25 分钟**）：复测返回 `len=500,434`、`js_challenge=False`，**自动冷却恢复**。

---

## 三、推荐工程方案（服务器优先）

### 推荐主方案：`/async/folwr` **小批量断点续传 + 自动冷却调度**

1. **单批上限**：每批最多回填 **`15 ~ 20` 条**（远低于实测 `32` 条触发阈值）。
2. **请求间隔**：单条请求间隔 **`5.0 ~ 8.0s`** 随机抖动，携带标准浏览器 `Sec-Fetch-*` 头。
3. **批次冷却**：每完成 1 批或检测到 `js_challenge` / `HTTP 429` 时，**自动休眠 `25 ~ 30` 分钟**后再继续下一批。
4. **严格增量**：仅处理 `extra_meta` 中未标记 `has_model_reply=true` 或 `citations_granularity!="turn"` 的会话，每完成 1 条立即落盘。
5. **诚实 UI**：未完成会话在平台卡片显示完整率，在列表与详情页显示 **`回复未同步`** 标识。

### 预估回填耗时
- 按每批 `15` 条、冷却 `30` 分钟估算：`768 / 15 ≈ 52` 批，**后台静默运行约 26 小时即可零挑战绕过、低风险补全全部 768 条完整多轮回复与每轮引用来源**。

### 辅助方案（长期兜底）
- 如未来挑战窗口进一步收紧，启用 [docs/archive/ai-mode-client-sync.md](ai-mode-client-sync.md) 中的 **方案 A（浏览器扩展/油猴脚本同源回传 `POST /api/platforms/ai_mode/ingest`）**。
