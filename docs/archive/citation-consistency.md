# AI Mode 引用来源一致性与召回率核查报告

> **核查日期**：2026-12-28  
> **核查样本**：多轮会话 `c3kva_D8HJ-e4-EPw_b1uQc`（`Gemini 家庭组额度共享吗`，4 轮用户 / 4 轮模型回复，`/async/folwr` 响应 ~1.43MB）

---

## 一、核心结论

1. **静态固定（非动态随机生成）**：同一会话连续两次独立拉取 `/async/folwr`（间隔 4s），**全部 4 轮模型回复的引用集合与排列顺序 100% 相同**。
2. **零跨轮错位**：按 `<h2 data-rfsp="1">You said: ...</h2>` 切分后，各轮 JSON 内嵌来源与 DOM `<a>` 外链严格归属对应轮次（第 4 轮确实为 0 条）。
3. **修复前存在明显漏采（已修复）**：旧正则只匹配了 `encrypted-tbn0.gstatic.com/faviconV2`，且 `<a>` 外链过滤丢弃了无可见文本的卡片链接（如 X/Reddit/Linux.do/Google Support 图标链接），导致漏采。
4. **修复后零漏采**：所有 4 轮 **`miss_dom = 0`**，总提取引用数从 `13` 提升至 **`32`**。

---

## 二、证据 1：两次拉取 `/async/folwr` 一致性对比

- `FETCH 1`：`HTTP 200`，`len = 1,432,567`
- `FETCH 2`：`HTTP 200`，`len = 1,432,513`
- 轮次数：`fetch1 = 8`、`fetch2 = 8`

| 轮次 | `fetch1` 解析条数 | `fetch2` 解析条数 | 集合完全一致 | 顺序完全一致 |
| :---: | :---: | :---: | :---: | :---: |
| Turn 1 (model) | 3 | 3 | ✅ `True` | ✅ `True` |
| Turn 2 (model) | 4 | 4 | ✅ `True` | ✅ `True` |
| Turn 3 (model) | 6 | 6 | ✅ `True` | ✅ `True` |
| Turn 4 (model) | 0 | 0 | ✅ `True` | ✅ `True` |

---

## 三、证据 2：修复前后召回率对比（vs 页面 DOM 外链）

| 轮次 | 页面 DOM 外链数 | 修复前 `parsed` | 修复前 `miss_dom` | 修复后 `parsed` | 修复后 `miss_dom` |
| :---: | :---: | :---: | :---: | :---: | :---: |
| Turn 1 | 5 | 3 | 3 | **11** | **0** |
| Turn 2 | 10 | 4 | 6 | **11** | **0** |
| Turn 3 | 9 | 6 | 4 | **10** | **0** |
| Turn 4 | 0 | 0 | 0 | **0** | **0** |
| **合计** | **24** | **13** | **13** | **32** | **0** |

*(注：修复后 `parsed` 大于 `dom_links` 是因为额外捕获了 Google 在折叠来源卡片里的结构化 JSON 引用条目，且已过滤 `encrypted-tbn*.gstatic.com`、`google.com/search`、`policies.google.com` 等非来源链接。)*

---

## 四、根因与已应用修复（[app/platforms/ai_mode.py](../../app/platforms/ai_mode.py)）

1. **Favicon 分片域漏匹配**：将写死的 `encrypted-tbn0.gstatic.com/faviconV2` 改为正则 `encrypted-tbn\d+\.gstatic\.com/faviconV2`，覆盖 `tbn0`–`tbn3` 全部分片；同步在 `_is_valid_source_url()` 中屏蔽所有 `encrypted-tbn\d+\.gstatic\.com` 图标 URL。
2. **无文字卡片 `<a>` 链接漏抓**：扫描 `<a href="https://...">` 时改为同时读取 `aria-label` 作为标题，若仍为空则用域名 + 路径片段兜底，不再因为 `len(txt) < 2` 直接丢弃。
3. **验证结果**：复测全部 4 轮均满足 `miss_dom == 0`。
