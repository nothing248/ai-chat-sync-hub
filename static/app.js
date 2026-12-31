(() => {
  const PAGE_TITLES = {
    overview: "总览",
    accounts: "账号管理",
    sync: "同步管理",
    conversations: "会话浏览",
    storage: "存储与备份",
    trash: "回收站",
    notify: "消息推送",
    "cookie-guide": "使用引导",
    logs: "运行日志",
    search: "全局搜索",
    retrieval: "知识检索",
    cli: "SSH 主机",
    privacy: "隐私说明",
  };

  const PLATFORM_NAMES = {
    gemini: "Gemini",
    ai_mode: "Google AI Mode",
    chatgpt: "ChatGPT",
    claude_web: "Claude Web",
    github: "GitHub",
    webdav: "WebDAV",
    web_fetch: "Fetch",
    files: "文件",
    antigravity: "Antigravity",
    pi: "Pi Agent",
    claude_code: "Claude Code",
    grok: "Grok CLI",
    deepseek_dsh: "DeepSeek DSH",
    hermes: "Hermes Agent",
  };
  const WORKSPACE_PAGES = new Set(["accounts", "sync", "conversations"]);
  const CLI_PLATFORMS = new Set(["antigravity", "pi", "claude_code", "grok", "deepseek_dsh", "hermes"]);

  function isCliPlatform(platformId = currentPlatform) {
    const pdef = platformMetaMap[platformId];
    return pdef ? pdef.source_kind === "local_cli" : CLI_PLATFORMS.has(platformId);
  }

  let currentPage = "overview";
  let currentPlatform = "gemini";
  let platformMetaMap = {};
  let uploadTargetAccountId = null;
  let activeConvId = null;
  let activeGlobalConvId = null;
  let cachedAccounts = [];

  const CONV_PAGE_SIZE = 100;
  let convOffset = 0;
  let convTotal = 0;
  let convLoaded = 0;
  let convHasMore = false;
  let convLoading = false;
  let convRequestSeq = 0;
  let convSortOrder = "desc";

  let globalOffset = 0;
  let globalTotal = 0;
  let globalLoaded = 0;
  let globalHasMore = false;
  let globalLoading = false;
  let globalRequestSeq = 0;
  let globalSortOrder = "desc";
  let convBatchMode = false;
  let convSelectedIds = new Set();
  let lastPurgePreview = null;
  let isAuthenticated = false;
  let authEnabled = true;

  function tr(key, fallback = "") {
    return window.gsdI18n ? window.gsdI18n.t(key, fallback) : (fallback || key);
  }

  function formatBackendMsg(code, params = {}, fallback = "", isErr = false) {
    if (code) {
      for (const prefix of ["msg.", "log."]) {
        const key = `${prefix}${code}`;
        let tpl = tr(key, "");
        if (tpl && tpl !== key) {
          const p = params || {};
          for (const [k, v] of Object.entries(p)) {
            tpl = tpl.replaceAll(`{${k}}`, String(v ?? ""));
          }
          return tpl;
        }
      }
    }
    const fb = String(fallback || "");
    if (window.gsdI18n && window.gsdI18n.getLang() === "en-US" && /[\u4e00-\u9fff]/.test(fb)) {
      if (fb.includes("已有同步任务")) return tr("msg.sync_already_running", "A sync job is already running");
      if (fb.includes("无运行中") && fb.includes("同步")) return tr("msg.sync_no_running_task", "No sync job is currently running");
      if (fb.includes("停止")) return tr("msg.sync_stop_sent", "Stop signal sent");
      if (fb.includes("测试") && fb.includes("成功")) return tr("msg.notify_test_ok", "Test notification sent");
      if (fb.includes("空闲")) return tr("msg.idle", "Idle");
      if (fb.includes("完整")) return tr("backfill.btn_done", "All complete");
      return isErr ? tr("msg.action_failed", "Operation failed; check Logs for details") : tr("msg.action_done", "Operation completed");
    }
    return fb;
  }

  function updatePageTitle(page) {
    const fallback = PAGE_TITLES[page] || page;
    const el = document.getElementById("page-title");
    if (el) el.textContent = tr(`page.${page}`, fallback);
  }

  // 初始化并绑定语言切换
  if (window.gsdI18n) {
    window.gsdI18n.applyI18n(document);
  }
  document.getElementById("btn-topbar-lang")?.addEventListener("click", () => {
    if (window.gsdI18n) {
      window.gsdI18n.toggleLang();
      updatePageTitle(currentPage);
      refreshCurrentPage();
      loadSyncStatus().catch(() => {});
      showToast(tr("lang.switched", "Language updated"));
    }
  });

  // 1. 认证状态检查
  function showAuthOverlay(mode) {
    const overlay = document.getElementById("auth-overlay");
    const setupForm = document.getElementById("form-auth-setup");
    const loginForm = document.getElementById("form-auth-login");
    overlay.classList.remove("hidden");
    setupForm.classList.toggle("hidden", mode !== "setup");
    loginForm.classList.toggle("hidden", mode !== "login");
    document.getElementById("auth-setup-error").classList.add("hidden");
    document.getElementById("auth-login-error").classList.add("hidden");
  }

  function hideAuthOverlay() {
    document.getElementById("auth-overlay").classList.add("hidden");
    document.getElementById("btn-logout").classList.toggle("hidden", !authEnabled);
  }

  async function checkAuthAndBoot() {
    const st = await api("/api/auth/status", { skipAuthRedirect: true, cache: "no-store" });
    authEnabled = !!st.auth_enabled;
    isAuthenticated = !!st.authenticated;
    if (!st.auth_enabled || st.authenticated) {
      hideAuthOverlay();
      loadSyncStatus().catch(() => {});
      loadOverview().catch((err) => showToast(err.message, "err"));
      return;
    }
    showAuthOverlay(st.configured ? "login" : "setup");
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  let toastTimer = null;
  function showToast(msg, type = "ok") {
    const safeMsg = (window.gsdI18n && window.gsdI18n.getLang() === "en-US" && /[\u4e00-\u9fff]/.test(String(msg || "")))
      ? formatBackendMsg("", {}, msg, type === "err")
      : msg;
    const el = document.getElementById("toast");
    el.textContent = safeMsg;
    el.className = `toast ${type}`;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.classList.add("hidden");
      toastTimer = null;
    }, 3200);
  }

  async function api(url, opts = {}) {
    const { skipAuthRedirect, ...fetchOpts } = opts;
    const res = await fetch(url, fetchOpts);
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      // ignore non-json
    }
    if (res.status === 401 && !skipAuthRedirect && !url.startsWith("/api/auth/")) {
      isAuthenticated = false;
      showAuthOverlay(data.code === "auth_setup_required" ? "setup" : "login");
    }
    if (!res.ok) {
      const d = data.detail;
      let errMsg = "";
      if (d && typeof d === "object") {
        errMsg = formatBackendMsg(d.code || d.message_code, d.params || d.message_params, d.message);
      } else {
        errMsg = formatBackendMsg(data.message_code || data.code, data.message_params || data.params, d || data.error);
      }
      throw new Error(errMsg || tr("common.req_failed", "请求失败 ({s})").replace("{s}", res.status));
    }
    return data;
  }

  function fmtBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    let n = bytes;
    while (n >= 1024 && i < units.length - 1) {
      n /= 1024;
      i++;
    }
    return `${n.toFixed(i === 0 ? 0 : 2)} ${units[i]}`;
  }

  function badgeForStatus(status) {
    const map = {
      valid: [tr("status.valid", "有效"), "badge-ok"],
      success: [tr("status.success", "成功"), "badge-ok"],
      new: [tr("th.added", "新增"), "badge-info"],
      updated: [tr("th.updated", "已变更"), "badge-warn"],
      partial: [tr("status.partial", "部分成功"), "badge-warn"],
      running: [tr("status.running", "运行中"), "badge-info"],
      unchecked: [tr("status.unchecked", "待检测"), "badge-muted"],
      missing: [tr("status.missing", "未上传"), "badge-muted"],
      invalid: [tr("status.invalid", "已失效"), "badge-err"],
      error: [tr("status.error", "异常"), "badge-err"],
      failed: [tr("status.failed", "失败"), "badge-err"],
      cookie_invalid: [tr("status.cookie_invalid", "Cookie失效"), "badge-err"],
      missing_cookie: [tr("status.missing_cookie", "缺少Cookie"), "badge-warn"],
      network_timeout: [tr("status.network_timeout", "网络超时"), "badge-warn"],
      rate_limit: [tr("status.rate_limit", "请求限流"), "badge-warn"],
      parse_error: [tr("status.parse_error", "解析异常"), "badge-err"],
      unknown: [tr("status.unknown", "未知错误"), "badge-muted"],
    };
    const [label, cls] = map[status] || [status || "-", "badge-muted"];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  function renderMarkdownSafe(md) {
    let text = esc(md || "");
    const codeBlocks = [];
    text = text.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code>${code}</code></pre>`);
      return `__CODE_BLOCK_${idx}__`;
    });

    text = text.replace(/^### (.*)$/gm, "<h3>$1</h3>");
    text = text.replace(/^## (.*)$/gm, "<h2>$1</h2>");
    text = text.replace(/^# (.*)$/gm, "<h1>$1</h1>");
    text = text.replace(/^---$/gm, "<hr />");
    text = text.replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/`([^`]+)`/g, "<code>$1</code>");
    text = text.replace(/^- (.*)$/gm, "• $1");
    text = text.replace(/\n/g, "<br />");

    text = text.replace(/__CODE_BLOCK_(\d+)__/g, (_, i) => codeBlocks[Number(i)]);
    return text;
  }

  function updateWorkspaceHeader() {
    const inWorkspace = WORKSPACE_PAGES.has(currentPage);
    const hdr = document.getElementById("workspace-header");
    if (!hdr) return;
    hdr.classList.toggle("hidden", !inWorkspace);
    if (!inWorkspace) return;
    const badge = document.getElementById("workspace-platform-badge");
    const desc = document.getElementById("workspace-platform-desc");
    const pdef = platformMetaMap[currentPlatform];
    badge.textContent = pdef ? tr(`platform.name.${currentPlatform}`, pdef.name) : tr(`platform.name.${currentPlatform}`, PLATFORM_NAMES[currentPlatform] || currentPlatform);
    badge.className = `platform-badge ${currentPlatform}`;
    desc.textContent = pdef ? tr(`platform.desc.${currentPlatform}`, pdef.description) : "";
    document.querySelectorAll(".ws-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.page === currentPage);
    });
    const hint = document.getElementById("acc-platform-hint");
    if (hint) hint.textContent = pdef ? tr(`platform.cookie_hint.${currentPlatform}`, pdef.cookie_hint) : "";
    const cliMode = isCliPlatform(currentPlatform);
    const ghMode = currentPlatform === "github";
    const wdMode = currentPlatform === "webdav";
    const wfMode = currentPlatform === "web_fetch";
    const filesMode = currentPlatform === "files";
    const syncTabBtn = document.querySelector('.ws-tab[data-page="sync"]');
    if (syncTabBtn) syncTabBtn.classList.toggle("hidden", wdMode);
    const wsSyncBtn = document.getElementById("btn-ws-sync-platform");
    if (wsSyncBtn) {
      wsSyncBtn.classList.toggle("hidden", wfMode || filesMode);
      wsSyncBtn.textContent = wdMode
        ? tr("webdav.action.rescan", "重新扫描")
        : tr("ws.action.sync_platform", "同步本平台");
    }
    const compSel = document.getElementById("conv-filter-completeness");
    if (compSel) {
      if (filesMode) {
        const curVal = compSel.value;
        compSel.innerHTML = [
          `<option value="">${esc(tr("files.filter.all_status", "全部转换状态"))}</option>`,
          `<option value="success">${esc(tr("files.filter.success", "成功"))}</option>`,
          `<option value="failed">${esc(tr("files.filter.failed", "失败"))}</option>`,
          `<option value="pending">${esc(tr("files.filter.pending", "待处理"))}</option>`,
          `<option value="empty">${esc(tr("files.filter.empty", "空文本"))}</option>`,
        ].join("");
        if (["", "success", "failed", "pending", "empty"].includes(curVal)) compSel.value = curVal;
      } else {
        const curVal = compSel.value;
        compSel.innerHTML = [
          `<option value="">${esc(ghMode ? tr("gh.filter.all_index", "全部索引状态") : tr("filter.all_comp", "全部完整性"))}</option>`,
          `<option value="complete">${esc(ghMode ? tr("gh.filter.indexed", "已索引") : tr("filter.complete", "已完整同步"))}</option>`,
          `<option value="incomplete">${esc(ghMode ? tr("gh.filter.unindexed", "未索引") : tr("filter.incomplete", "未同步完成"))}</option>`,
        ].join("");
        if (["", "complete", "incomplete"].includes(curVal)) compSel.value = curVal;
      }
    }
    const addAccCard = document.getElementById("add-account-card");
    if (addAccCard) addAccCard.classList.toggle("hidden", ghMode || wdMode || wfMode || filesMode);
    const accListCard = document.getElementById("accounts-list-card");
    if (accListCard) accListCard.classList.toggle("hidden", wfMode || filesMode);
    const ghCard = document.getElementById("github-auth-card");
    if (ghCard) ghCard.classList.toggle("hidden", !ghMode);
    const filesAccPanel = document.getElementById("files-accounts-panel");
    if (filesAccPanel) {
      filesAccPanel.classList.toggle("hidden", !filesMode);
      if (filesMode && currentPage === "accounts") {
        loadFilesAccounts().catch(() => {});
      }
    }
    const filesSyncPanel = document.getElementById("files-sync-panel");
    if (filesSyncPanel) {
      filesSyncPanel.classList.toggle("hidden", !filesMode);
      if (filesMode && currentPage === "sync") {
        loadFilesSyncPage().catch(() => {});
      }
    }
    const wfAccPanel = document.getElementById("wf-accounts-panel");
    if (wfAccPanel) {
      wfAccPanel.classList.toggle("hidden", !wfMode);
      if (wfMode && currentPage === "accounts") {
        loadWfAccounts().catch(() => {});
      }
    }
    const wfSyncPanel = document.getElementById("wf-sync-panel");
    if (wfSyncPanel) {
      wfSyncPanel.classList.toggle("hidden", !wfMode);
      if (wfMode && currentPage === "sync") {
        loadWfSyncPage().catch(() => {});
      }
    }
    const platSchedCard = document.getElementById("platform-schedule-card");
    if (platSchedCard) platSchedCard.classList.toggle("hidden", wfMode || filesMode);
    const syncHistCard = document.getElementById("sync-history-card");
    if (syncHistCard) syncHistCard.classList.toggle("hidden", wfMode);
    const wdCard = document.getElementById("webdav-config-card");
    if (wdCard) {
      wdCard.classList.toggle("hidden", !wdMode);
      if (wdMode && currentPage === "accounts") {
        loadWebdavEndpoints().catch(() => {});
      }
    }
    const reuseSel = document.getElementById("acc-reuse-cookie");
    if (reuseSel) reuseSel.classList.toggle("hidden", cliMode || ghMode || wdMode);
    const cliSourceSel = document.getElementById("acc-cli-source");
    const sshFields = document.getElementById("acc-ssh-fields");
    if (cliSourceSel) cliSourceSel.classList.toggle("hidden", !cliMode);
    if (sshFields) {
      sshFields.classList.toggle("hidden", !cliMode || cliSourceSel?.value !== "ssh");
    }
    const emailInput = document.getElementById("acc-email");
    if (emailInput) {
      emailInput.placeholder = cliMode
        ? tr("accounts.add.email_ph_cli", "备注标识（选填，如本机 / 开发机）")
        : tr("accounts.add.email_ph", "邮箱标识（选填，如 user@example.com）");
    }
    const accNote = document.getElementById("accounts-table-note");
    if (accNote) {
      accNote.textContent = cliMode
        ? tr("accounts.note_cli", "本地 / SSH Agent CLI 会话源，无需 Cookie；请直接点击账户内「本地发现同步 / SSH拉取同步」执行")
        : tr("accounts.list.note", "Cookie 文件以 600 权限存储，页面永不回显 cookie 值");
    }
    document.querySelectorAll('#page-accounts th[data-cookie-col="1"]').forEach((th) => {
      th.classList.toggle("hidden", cliMode);
    });
    const bfBar = document.getElementById("aimode-backfill-bar");
    if (bfBar) {
      const showBf = currentPlatform === "ai_mode";
      bfBar.classList.toggle("hidden", !showBf);
      if (showBf) loadBackfillStatus().catch(() => {});
    }
    const takeoutCard = document.getElementById("takeout-import-card");
    if (takeoutCard) {
      const showTakeout = pdef
        ? !!pdef.supports_takeout
        : (currentPlatform === "gemini" || currentPlatform === "ai_mode" || currentPlatform === "chatgpt" || currentPlatform === "claude_web");
      takeoutCard.classList.toggle("hidden", !showTakeout);
      const tTitle = document.getElementById("takeout-card-title");
      const tDesc = document.getElementById("takeout-card-desc");
      const tInput = document.getElementById("takeout-zip-input");
      const tGuide = document.getElementById("btn-takeout-guide");
      if (currentPlatform === "claude_web") {
        if (tTitle) tTitle.textContent = tr("takeout.title_claude", "导入 Claude Web 官方导出（Data Export）");
        if (tDesc) tDesc.textContent = tr("takeout.desc_claude", "上传 .zip 导出包或 conversations.json（按 uuid 与更新时间增量去重）");
        if (tInput) tInput.setAttribute("accept", ".zip,.json,application/zip,application/json");
        if (tGuide) tGuide.setAttribute("data-guide-anchor", "guide-claude-export");
      } else if (currentPlatform === "chatgpt") {
        if (tTitle) tTitle.textContent = tr("takeout.title_chatgpt", "导入 ChatGPT 官方导出（Data Export）");
        if (tDesc) tDesc.textContent = tr("takeout.desc_chatgpt", "上传 .zip 导出包或 conversations.json（支持分片，按会话 ID 与更新时间增量去重）");
        if (tInput) tInput.setAttribute("accept", ".zip,.json,application/zip,application/json");
        if (tGuide) tGuide.setAttribute("data-guide-anchor", "guide-chatgpt-export");
      } else if (currentPlatform === "ai_mode") {
        if (tTitle) tTitle.textContent = tr("takeout.title_gemini", "导入 Google Takeout 历史备份");
        if (tDesc) tDesc.textContent = tr("takeout.desc_ai_mode", "解析 My Activity/AI Mode/MyActivity.json 并与现有会话对齐补全回复");
        if (tInput) tInput.setAttribute("accept", ".zip,application/zip");
        if (tGuide) tGuide.setAttribute("data-guide-anchor", "guide-takeout");
      } else {
        if (tTitle) tTitle.textContent = tr("takeout.title_gemini", "导入 Google Takeout 历史备份");
        if (tDesc) tDesc.textContent = tr("takeout.desc_gemini", "解析 My Activity/Gemini Apps/MyActivity.json 并按 cid 自动去重");
        if (tInput) tInput.setAttribute("accept", ".zip,application/zip");
        if (tGuide) tGuide.setAttribute("data-guide-anchor", "guide-takeout");
      }
    }
  }

  async function loadBackfillStatus() {
    const bfBar = document.getElementById("aimode-backfill-bar");
    if (!bfBar || bfBar.classList.contains("hidden")) return;
    const d = await api("/api/platforms/ai_mode/backfill/status");
    const statusMap = {
      idle: [tr("backfill.idle", "空闲"), "badge-muted"],
      starting: [tr("backfill.starting", "启动中"), "badge-info"],
      running: [tr("backfill.running", "回填中"), "badge-info"],
      cooling: [tr("backfill.cooling", "冷却中"), "badge-warn"],
      completed: [tr("backfill.completed", "全部完成"), "badge-ok"],
      stopped: [tr("backfill.stopped", "已停止"), "badge-muted"],
      cookie_invalid: [tr("status.cookie_invalid", "Cookie失效"), "badge-err"],
      error: [tr("status.error", "异常"), "badge-err"],
    };
    const [lbl, cls] = statusMap[d.status] || [d.status || tr("backfill.idle", "空闲"), "badge-muted"];
    const badge = document.getElementById("backfill-status-badge");
    badge.textContent = lbl;
    badge.className = `badge ${cls}`;

    document.getElementById("backfill-rate-label").textContent =
      tr("backfill.rate_tpl", "完整率 {r}%（{c}/{t}）").replace("{r}", d.completeness_rate).replace("{c}", d.complete_count).replace("{t}", d.total_conversations);
    document.getElementById("backfill-progress-fill").style.width = `${d.completeness_rate || 0}%`;

    const extra = d.cooldown_until && d.status === "cooling" ? tr("backfill.eta_tpl", " · 预计续传：{t}").replace("{t}", d.cooldown_until) : "";
    const bfMsg = formatBackendMsg(d.message_code, d.message_params, d.message || tr("backfill.idle", "空闲"));
    document.getElementById("backfill-message").textContent = `${bfMsg}${extra}`;

    const startBtn = document.getElementById("btn-backfill-start");
    const stopBtn = document.getElementById("btn-backfill-stop");
    startBtn.disabled = !!d.running || d.incomplete_count === 0;
    startBtn.textContent = d.incomplete_count === 0 ? tr("backfill.btn_done", "已全部完整") : (d.running ? tr("backfill.btn_running", "后台回填中...") : tr("backfill.btn_start", "回填未同步回复"));
    stopBtn.classList.toggle("hidden", !d.running);
  }

  function enterPlatform(platformId, tab = "accounts") {
    currentPlatform = PLATFORM_NAMES[platformId] ? platformId : "gemini";
    switchPage(tab);
  }

  const SIDEBAR_COLLAPSED_KEY = "gsd_sidebar_collapsed";
  const NAV_GROUPS_KEY = "gsd_nav_groups";
  const DEFAULT_NAV_GROUPS_COLLAPSED = {
    web_platforms: false,
    agent_platforms: false,
  };

  function readSidebarCollapsed() {
    try {
      return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function applySidebarCollapsed(collapsed, persist = true) {
    const sb = document.getElementById("sidebar");
    const btn = document.getElementById("btn-sidebar-collapse");
    if (sb) sb.classList.toggle("collapsed", !!collapsed);
    if (btn) {
      btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      btn.setAttribute("aria-label", collapsed ? tr("sidebar.expand", "展开侧边栏") : tr("sidebar.collapse", "收起侧边栏"));
      btn.title = collapsed ? tr("sidebar.expand", "展开侧边栏") : tr("sidebar.collapse", "收起侧边栏");
    }
    if (persist) {
      try {
        localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? "1" : "0");
      } catch (_) {
        // ignore storage errors
      }
    }
  }

  function readNavGroupsState() {
    try {
      const raw = localStorage.getItem(NAV_GROUPS_KEY);
      if (!raw) return { ...DEFAULT_NAV_GROUPS_COLLAPSED };
      const parsed = JSON.parse(raw);
      return {
        ...DEFAULT_NAV_GROUPS_COLLAPSED,
        ...(parsed && typeof parsed === "object" ? parsed : {}),
      };
    } catch (_) {
      return { ...DEFAULT_NAV_GROUPS_COLLAPSED };
    }
  }

  let navGroupsCollapsed = readNavGroupsState();

  function saveNavGroupsState() {
    try {
      localStorage.setItem(NAV_GROUPS_KEY, JSON.stringify(navGroupsCollapsed));
    } catch (_) {
      // ignore storage errors
    }
  }

  function applyNavGroupState(groupName, collapsed) {
    const groupEl = document.querySelector(`.nav-group[data-nav-group="${groupName}"]`);
    const toggleBtn = document.querySelector(`[data-group-toggle="${groupName}"]`);
    if (groupEl) groupEl.classList.toggle("collapsed", !!collapsed);
    if (toggleBtn) toggleBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }

  function initSidebarState() {
    applySidebarCollapsed(readSidebarCollapsed(), false);
    Object.entries(navGroupsCollapsed).forEach(([groupName, collapsed]) => {
      applyNavGroupState(groupName, !!collapsed);
    });
  }

  function ensureActiveNavGroupExpanded() {
    const activeBtn = document.querySelector(".nav-item.active");
    if (!activeBtn) return;
    const groupEl = activeBtn.closest(".nav-group");
    if (!groupEl) return;
    const groupName = groupEl.dataset.navGroup;
    if (groupName && navGroupsCollapsed[groupName]) {
      navGroupsCollapsed[groupName] = false;
      applyNavGroupState(groupName, false);
      saveNavGroupsState();
    }
  }

  function closeMobileSidebar() {
    const sb = document.getElementById("sidebar");
    const bd = document.getElementById("sidebar-backdrop");
    if (sb) sb.classList.remove("open");
    if (bd) bd.classList.add("hidden");
  }

  function openMobileSidebar() {
    const sb = document.getElementById("sidebar");
    const bd = document.getElementById("sidebar-backdrop");
    if (sb) sb.classList.add("open");
    if (bd) bd.classList.remove("hidden");
  }

  function switchPage(page) {
    if (!PAGE_TITLES[page]) return;
    if (currentPlatform === "webdav" && page === "sync") {
      page = "accounts";
    }
    currentPage = page;
    closeMobileSidebar();
    const inWorkspace = WORKSPACE_PAGES.has(page);
    document.querySelectorAll(".nav-item").forEach((btn) => {
      if (btn.dataset.enterPlatform) {
        btn.classList.toggle("active", inWorkspace && btn.dataset.enterPlatform === currentPlatform);
      } else {
        btn.classList.toggle("active", btn.dataset.page === page);
      }
    });
    ensureActiveNavGroupExpanded();
    document.querySelectorAll(".page").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `page-${page}`);
    });
    const prefix = inWorkspace ? `${tr(`platform.name.${currentPlatform}`, PLATFORM_NAMES[currentPlatform] || currentPlatform)} · ` : "";
    document.getElementById("page-title").textContent = prefix + tr(`page.${page}`, PAGE_TITLES[page]);
    updateWorkspaceHeader();
    refreshCurrentPage();
  }

  async function refreshCurrentPage() {
    try {
      if (currentPage === "overview") await loadOverview();
      else if (currentPage === "accounts") {
        if (currentPlatform === "web_fetch") await loadWfAccounts();
        else if (currentPlatform === "files") await loadFilesAccounts();
        else await loadAccounts();
      } else if (currentPage === "sync") {
        if (currentPlatform === "web_fetch") await loadWfSyncPage();
        else if (currentPlatform === "files") await loadFilesSyncPage();
        else await loadSyncPage();
      }
      else if (currentPage === "conversations") {
        await loadAccountsCacheOnly();
        await loadConversations({ reset: true });
      } else if (currentPage === "search") await loadGlobalSearch();
      else if (currentPage === "retrieval") await loadRetrievalPage();
      else if (currentPage === "cli") await loadCliCenter();
      else if (currentPage === "storage") {
        await loadStorage();
        await loadRemoteBackup().catch(() => {});
        await loadPurgeAccounts();
        await loadSyncStatus().catch(() => {});
      } else if (currentPage === "trash") await loadTrashPage();
      else if (currentPage === "notify") await loadNotify();
      else if (currentPage === "logs") await loadLogs();
      else if (currentPage === "cookie-guide") await loadGuideDoc();
      else if (currentPage === "privacy") await loadPrivacyDoc();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  async function loadPlatformCards() {
    const grid = document.getElementById("platform-cards-grid");
    if (!grid) return;
    const data = await api("/api/platforms");
    const list = data.platforms || [];
    platformMetaMap = {};
    list.forEach((p) => {
      platformMetaMap[p.id] = p;
    });
    if (!list.length) {
      grid.innerHTML = `<div class="card muted">${esc(tr("overview.no_platforms", "暂无注册平台"))}</div>`;
      return;
    }
    grid.innerHTML = list
      .map((p) => {
        const s = p.stats || {};
        const last = p.last_run
          ? `${tr("overview.card.last_prefix", "最近：")}${badgeForStatus(p.last_run.status)} ${esc(p.last_run.started_at || "")}`
          : tr("overview.card.never_synced", "尚未同步");
        return `
          <div class="platform-card" data-enter-platform="${esc(p.id)}">
            <div class="platform-card-top">
              <div class="platform-icon" style="background:${esc(p.color || "#2563eb")}">${esc(p.icon || "P")}</div>
              <div style="min-width:0; flex:1;">
                <div class="platform-card-title">${esc(p.name)}</div>
                <div class="muted small">${esc(tr(`platform.desc.${p.id}`, p.description))}</div>
              </div>
              <span class="btn btn-sm btn-secondary">${tr("ws.action.enter", "进入工作区")}</span>
            </div>
            <div class="platform-card-metrics">
              <div><div class="metric-num">${s.accounts_total || 0}</div><div class="metric-lbl">${tr("overview.card.accounts_lbl", "账号（有效 {va}）").replace("{va}", s.accounts_valid || 0)}</div></div>
              <div><div class="metric-num">${s.conversations_total || 0}</div><div class="metric-lbl">${tr("overview.card.chats_lbl", "会话总数")}</div></div>
              <div><div class="metric-num ${(s.completeness_rate ?? 100) < 100 ? "stat-warn" : "stat-ok"}">${s.completeness_rate ?? 100}%</div><div class="metric-lbl">${tr("overview.card.rate_lbl", "完整率 ({c}/{t})").replace("{c}", s.complete_count ?? s.conversations_total ?? 0).replace("{t}", s.conversations_total || 0)}</div></div>
              <div><div class="metric-num ${s.accounts_error ? "stat-danger" : ""}">${s.accounts_error || 0}</div><div class="metric-lbl">${tr("overview.card.err_lbl", "异常账号")}</div></div>
            </div>
            <div class="muted small" style="margin-top:10px;">${last}</div>
          </div>`;
      })
      .join("");
  }

  function renderErrorCell(errorCategory, errorMessage) {
    const msg = String(errorMessage || "").trim();
    const cat = errorCategory ? `${badgeForStatus(errorCategory)} ` : "";
    if (!msg) return `<td class="muted small err-cell">${cat}-</td>`;
    return `<td class="muted small err-cell" title="${esc(msg)}">${cat}<span class="err-text">${esc(msg)}</span></td>`;
  }

  // 1. 总览
  async function loadOverview() {
    await loadPlatformCards().catch(() => {});
    const data = await api("/api/overview");
    document.getElementById("stat-accounts").textContent = data.accounts_total;
    document.getElementById("stat-accounts-sub").textContent = tr("overview.stat.accounts_sub_tpl", "启用 {en} · 有效 {va}").replace("{en}", data.accounts_enabled).replace("{va}", data.accounts_valid);
    document.getElementById("stat-conversations").textContent = data.conversations_total;
    document.getElementById("stat-today").textContent = `${data.today_added} / ${data.today_updated}`;
    document.getElementById("stat-errors").textContent = data.errors_count;

    const wiz = data.wizard || {};
    const wizCard = document.getElementById("wizard-card");
    wizCard.classList.toggle("hidden", !wiz.show);
    document.getElementById("wiz-step-1").classList.toggle("done", !!wiz.step1_account_added);
    document.getElementById("wiz-step-2").classList.toggle("done", !!wiz.step2_cookie_uploaded);
    document.getElementById("wiz-step-3").classList.toggle("done", !!wiz.step3_first_synced);

    const tbody = document.getElementById("overview-runs-body");
    if (!data.recent_runs.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">${tr("overview.empty_runs", "暂无同步记录")}</td></tr>`;
      return;
    }
    tbody.innerHTML = data.recent_runs
      .map(
        (r) => `
        <tr>
          <td>#${r.id}</td>
          <td>${esc(r.account_name)}</td>
          <td>${esc(r.trigger_type)}</td>
          <td class="col-status">${badgeForStatus(r.status)}</td>
          <td class="col-status">${esc(r.started_at)}</td>
          <td class="col-status">${r.added_count} / ${r.updated_count} / ${r.unchanged_count} / ${r.failed_count}</td>
          ${renderErrorCell(r.error_category, r.error_message)}
        </tr>`
      )
      .join("");
  }

  // 2. 账号管理（按当前平台过滤，支持复用已有 Google Cookie 或全局 SSH 主机）
  async function loadAccountsCacheOnly() {
    const [curData, allData, hostsData] = await Promise.all([
      api(`/api/accounts?platform=${encodeURIComponent(currentPlatform)}`),
      api("/api/accounts"),
      api("/api/cli/hosts").catch(() => ({ items: [] })),
    ]);
    cachedAccounts = curData.accounts || [];
    const allWithCookie = (allData.accounts || []).filter((a) => a.has_cookie);
    const sshHostSel = document.getElementById("acc-ssh-host-select");
    if (sshHostSel) {
      const prevHost = sshHostSel.value;
      const hosts = hostsData.items || [];
      sshHostSel.innerHTML =
        (hosts.length
          ? `<option value="">${esc(tr("accounts.ssh_pick", "请选择已配置的全局 SSH 主机"))}</option>`
          : `<option value="">${esc(tr("accounts.ssh_none", "暂无全局 SSH 主机，请先点击右侧「管理全局 SSH 主机」添加"))}</option>`) +
        hosts
          .map(
            (h) =>
              `<option value="${h.id}">${esc(h.name)} (${esc(h.username)}@${esc(h.host)}:${esc(h.port)})</option>`
          )
          .join("");
      sshHostSel.value = prevHost;
    }

    const reuseSel = document.getElementById("acc-reuse-cookie");
    if (reuseSel) {
      const prevReuse = reuseSel.value;
      reuseSel.innerHTML =
        `<option value="">${tr("accounts.reuse_none", "不复用（稍后上传 Cookie）")}</option>` +
        allWithCookie
          .map(
            (a) =>
              `<option value="${a.id}">${tr("accounts.reuse_tpl", "复用 [{p}] {name} 的 Cookie").replace("{p}", esc(PLATFORM_NAMES[a.platform] || a.platform)).replace("{name}", esc(a.name))}</option>`
          )
          .join("");
      reuseSel.value = prevReuse;
    }

    const syncSel = document.getElementById("sync-account-select");
    const convSel = document.getElementById("conv-filter-account");
    const takeoutSel = document.getElementById("takeout-account-select");
    const prevSync = syncSel ? syncSel.value : "";
    const prevConv = convSel.value;
    const prevTakeout = takeoutSel ? takeoutSel.value : "";
    const accOpts = cachedAccounts.map((a) => `<option value="${a.id}">${esc(a.name)}</option>`).join("");
    const ghSel = document.getElementById("gh-account-select");
    if (ghSel) {
      const prevGh = ghSel.value;
      ghSel.innerHTML = `<option value="">${esc(tr("gh.auth.auto_account", "自动识别 / 新建账号"))}</option>` + accOpts;
      ghSel.value = prevGh || (cachedAccounts[0] ? String(cachedAccounts[0].id) : "");
      if (currentPlatform === "github" && ghSel.value) {
        loadGitHubAuthStatus(ghSel.value).catch(() => {});
      }
    }
    if (syncSel) {
      syncSel.innerHTML = `<option value="">${esc(tr("accounts.sync_all_tpl", "全部启用账号（{p}）").replace("{p}", PLATFORM_NAMES[currentPlatform] || currentPlatform))}</option>` + accOpts;
      syncSel.value = prevSync;
    }
    convSel.innerHTML = `<option value="">${esc(tr("accounts.all_accounts", "全部账号"))}</option>` + accOpts;
    if (takeoutSel) {
      takeoutSel.innerHTML = `<option value="">${esc(tr("accounts.pick_target", "选择目标账号"))}</option>` + accOpts;
      takeoutSel.value = prevTakeout || (cachedAccounts[0] ? String(cachedAccounts[0].id) : "");
    }
    convSel.value = prevConv;
  }

  async function loadAccounts() {
    await loadAccountsCacheOnly();
    const tbody = document.getElementById("accounts-body");
    const cliMode = isCliPlatform(currentPlatform);
    const colSpan = cliMode ? 6 : 8;
    if (!cachedAccounts.length) {
      tbody.innerHTML = `<tr><td colspan="${colSpan}" class="empty-cell">${esc(tr("accounts.empty", "暂无账号，请先添加账号"))}</td></tr>`;
      return;
    }
    tbody.innerHTML = cachedAccounts
      .map((a) => {
        const cookieCols = cliMode
          ? ""
          : `<td>${a.has_cookie ? `<span class="badge badge-ok">${esc(tr("accounts.cookie_count_tpl", "{n} 条").replace("{n}", a.cookie_count))}</span>` : `<span class="badge badge-muted">${esc(tr("status.missing", "未上传"))}</span>`}</td>
          <td>
            ${badgeForStatus(a.cookie_status)}
            <div class="${/PSIDRTS|DBSC/.test(a.cookie_message || "") ? "small badge-warn" : "muted small"}">${esc(a.cookie_message || "")}</div>
          </td>`;
        const ghMode = currentPlatform === "github";
        const wdMode = currentPlatform === "webdav";
        const actionsHtml = cliMode
          ? `<button class="btn btn-sm btn-primary" data-act="sync-cli" data-id="${a.id}">${a.source_mode === "ssh" ? tr("accounts.btn.sync_cli_ssh", "SSH拉取同步") : tr("accounts.btn.sync_cli_local", "本地发现同步")}</button>
             <button class="btn btn-sm btn-danger" data-act="delete" data-id="${a.id}" data-name="${esc(a.name)}">${tr("accounts.btn.delete", "删除")}</button>`
          : (wdMode
            ? `<button class="btn btn-sm btn-primary" data-act="scan-webdav" data-id="${a.id}">${tr("webdav.btn.rescan", "重新扫描")}</button>
             <button class="btn btn-sm btn-danger" data-act="delete" data-id="${a.id}" data-name="${esc(a.name)}">${tr("accounts.btn.delete", "删除")}</button>`
            : `${ghMode ? "" : `<button class="btn btn-sm btn-secondary" data-act="upload" data-id="${a.id}">${tr("accounts.btn.upload", "传 Cookie")}</button>`}
             <button class="btn btn-sm btn-secondary" data-act="check" data-id="${a.id}">${tr("accounts.btn.check", "检测")}</button>
             <button class="btn btn-sm btn-primary" data-act="sync" data-id="${a.id}">${tr("accounts.btn.sync", "同步")}</button>
             <button class="btn btn-sm btn-danger" data-act="delete" data-id="${a.id}" data-name="${esc(a.name)}">${tr("accounts.btn.delete", "删除")}</button>`);
        const cliSourceBadge = cliMode
          ? (a.source_mode === "ssh" && a.remote_host
              ? `<div class="muted small">SSH: ${esc(a.remote_host.username)}@${esc(a.remote_host.host)}:${esc(a.remote_host.port)}${a.remote_host.has_key ? tr("accounts.key_tag", " · 密钥") : ""}</div>`
              : `<div class="muted small">${a.source_mode === "ssh" ? tr("accounts.source_ssh", "SSH 远程主机") : tr("accounts.source_local", "本地发现")}</div>`)
          : "";
        return `
        <tr>
          <td><strong>${esc(a.name)}</strong>${cliSourceBadge}</td>
          <td class="muted">${esc(a.email || "-")}</td>
          <td>
            <button class="btn btn-sm ${a.enabled ? "btn-secondary" : "btn-primary"}" data-act="toggle" data-id="${a.id}" data-enabled="${a.enabled}">
              ${a.enabled ? tr("status.enabled", "已启用") : tr("status.disabled", "已停用")}
            </button>
          </td>
          ${cookieCols}
          <td>${a.conversation_count}</td>
          <td class="small muted">${a.last_sync_at ? `${esc(a.last_sync_at)}<br/>${badgeForStatus(a.last_sync_status)}` : "-"}</td>
          <td>
            <div class="actions-cell">
              ${actionsHtml}
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // 3. 同步管理
  let lastSyncRunning = false;
  let syncStatusSeq = 0;

  function applySyncState(st) {
    if (!st || typeof st !== "object") return false;
    const isRunning = !!st.running;
    const isStopping = isRunning && !!st.stop_requested;
    const justFinished = lastSyncRunning && !isRunning;
    lastSyncRunning = isRunning;

    const syncBar = document.getElementById("global-sync-bar");
    if (syncBar) {
      syncBar.classList.toggle("hidden", !isRunning);
    }
    const badgeEl = document.getElementById("sync-state-badge");
    if (badgeEl) {
      badgeEl.textContent = isStopping ? tr("status.stopping", "正在停止") : tr("status.running", "同步中");
      badgeEl.className = `badge ${isStopping ? "badge-warn" : "badge-info"}`;
    }
    const runEl = document.getElementById("sync-state-running");
    if (runEl) {
      runEl.textContent = isRunning ? (st.current_account || tr("status.preparing", "准备中")) : "";
    }
    const pct = st.current_total > 0 ? Math.min(100, Math.round((st.current_progress / st.current_total) * 100)) : 0;
    const fillEl = document.getElementById("sync-progress-fill");
    if (fillEl) {
      fillEl.style.width = `${isRunning ? pct : 0}%`;
    }
    const progEl = document.getElementById("sync-state-progress");
    if (progEl) {
      if (isRunning && st.current_total > 0) {
        const batchTxt = st.batch_total > 1 ? `[${st.batch_current}/${st.batch_total}] ` : "";
        progEl.textContent = `${batchTxt}${st.current_progress}/${st.current_total} (${pct}%)`;
      } else {
        progEl.textContent = "";
      }
    }
    const msgEl = document.getElementById("sync-state-msg");
    if (msgEl) {
      msgEl.textContent = formatBackendMsg(st.last_message_code, st.last_message_params, st.last_message || tr("status.idle", "空闲"));
    }
    const stopBtn = document.getElementById("btn-sync-stop");
    if (stopBtn) {
      stopBtn.classList.toggle("hidden", !isRunning);
      stopBtn.disabled = isStopping;
      stopBtn.textContent = isStopping ? tr("sync.action.stopping", "停止中...") : tr("sync.action.stop", "停止");
    }
    return justFinished;
  }

  async function loadSyncStatus() {
    const seq = ++syncStatusSeq;
    const data = await api(`/api/sync/status?platform=${encodeURIComponent(currentPlatform)}`, { cache: "no-store" });
    if (seq !== syncStatusSeq) return;
    const st = data.state || {};
    const justFinished = applySyncState(st);

    const sched = data.schedule || {};
    const schedEnabledEl = document.getElementById("schedule-enabled");
    if (schedEnabledEl) schedEnabledEl.checked = !!sched.enabled;
    const schedTimeEl = document.getElementById("schedule-time");
    if (schedTimeEl) schedTimeEl.value = sched.time || "03:00";
    const schedLastEl = document.getElementById("schedule-last-date");
    if (schedLastEl) {
      schedLastEl.textContent = sched.last_scheduled_date
        ? tr("sched.last_global_tpl", "上次全局触发日期：{d}").replace("{d}", sched.last_scheduled_date)
        : tr("sched.last_global_none", "尚未触发过全局定时任务");
    }

    const globalHintEl = document.getElementById("account-schedule-global-hint");
    if (globalHintEl) {
      globalHintEl.innerHTML =
        tr("sched.global_default_html", "全局默认：<strong>{s}</strong> · 可前往 <a href=\"#\" data-goto=\"storage\">系统设置 → 存储设置</a> 修改默认值").replace("{s}", sched.enabled ? tr("sched.global_default_on", "已启用（{t}）").replace("{t}", esc(sched.time || "03:00")) : tr("sched.global_default_off", "已停用"));
    }

    const accListEl = document.getElementById("account-schedules-list");
    if (accListEl) {
      const list = (data.account_schedules || []).filter(
        (x) => (x.platform || "gemini") === currentPlatform
      );
      if (!list.length) {
        accListEl.innerHTML = `<div class="muted small">${esc(tr("sched.no_accounts", "当前平台暂无账号"))}</div>`;
      } else {
        accListEl.innerHTML = list
          .map((item) => {
            const modeVal = item.schedule_enabled === null
              ? "inherit"
              : (item.schedule_enabled ? "on" : "off");
            const effBadge = item.effective_enabled
              ? `<span class="badge badge-ok">${esc(tr("sched.effective_tpl", "生效 {t}").replace("{t}", item.effective_time))}</span>`
              : `<span class="badge badge-muted">${esc(tr("sched.disabled", "已停用"))}</span>`;
            const lastInfo = item.last_scheduled_date ? esc(tr("sched.last_date_tpl", " · 上次 {d}").replace("{d}", item.last_scheduled_date)) : "";
            return `
              <div class="inline-form" style="padding:8px 0; border-bottom:1px dashed var(--border);" data-sched-row="${item.account_id}">
                <div style="min-width:120px; flex:1;">
                  <div style="font-weight:600;">${esc(item.account_name)}</div>
                  <div class="muted small">${effBadge}${lastInfo}</div>
                </div>
                <select class="acc-sched-mode" data-account-id="${item.account_id}">
                  <option value="inherit" ${modeVal === "inherit" ? "selected" : ""}>${tr("sched.inherit", "跟随全局")}</option>
                  <option value="on" ${modeVal === "on" ? "selected" : ""}>${tr("sched.on", "独立开启")}</option>
                  <option value="off" ${modeVal === "off" ? "selected" : ""}>${tr("sched.off", "独立停用")}</option>
                </select>
                <input type="time" lang="${esc(window.gsdI18n ? window.gsdI18n.getLang() : "zh-CN")}" class="acc-sched-time" data-account-id="${item.account_id}" value="${esc(item.schedule_time || "")}" title="${esc(tr("sched.time_title", "留空则跟随全局时间"))}" />
                <button type="button" class="btn btn-sm btn-secondary btn-save-acc-sched" data-account-id="${item.account_id}">${tr("sched.save", "保存")}</button>
              </div>
            `;
          })
          .join("");
        accListEl.querySelectorAll(".btn-save-acc-sched").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const aid = Number(btn.dataset.accountId);
            const row = accListEl.querySelector(`[data-sched-row="${aid}"]`);
            const mode = row?.querySelector(".acc-sched-mode")?.value || "inherit";
            const timeVal = row?.querySelector(".acc-sched-time")?.value || "";
            const enabled = mode === "inherit" ? null : (mode === "on");
            btn.disabled = true;
            try {
              await api(`/api/sync/accounts/${aid}/schedule`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ enabled, time: timeVal }),
              });
              showToast(tr("toast.acc_sched_saved"));
              await loadSyncStatus();
            } catch (err) {
              showToast(err.message, "err");
            } finally {
              btn.disabled = false;
            }
          });
        });
      }
    }

    // 同步完成时自动局部刷新当前页面数据（免手动点刷新）
    if (justFinished) {
      if (currentPage === "overview") loadOverview().catch(() => {});
      else if (currentPage === "accounts") loadAccounts().catch(() => {});
      else if (currentPage === "sync") {
        api(`/api/sync/history?platform=${encodeURIComponent(currentPlatform)}&limit=50`)
          .then((h) => renderSyncHistory(h.history || []))
          .catch(() => {});
      } else if (currentPage === "conversations") loadConversations({ reset: true }).catch(() => {});
    }
  }

  function renderSyncHistory(history) {
    const tbody = document.getElementById("sync-history-body");
    if (!tbody) return;
    if (!history.length) {
      tbody.innerHTML = `<tr><td colspan="12" class="empty-cell">${tr("sync.history.empty", "暂无同步历史")}</td></tr>`;
      return;
    }
    tbody.innerHTML = history
      .map(
        (r) => `
        <tr>
          <td>#${r.id}</td>
          <td>${esc(r.account_name)}</td>
          <td>${esc(r.trigger_type)}</td>
          <td class="col-status">${badgeForStatus(r.status)}</td>
          <td class="small col-status">${esc(r.started_at)}</td>
          <td class="small col-status">${esc(r.finished_at || "-")}</td>
          <td>${r.total_found}</td>
          <td>${r.added_count}</td>
          <td>${r.updated_count}</td>
          <td>${r.unchanged_count}</td>
          <td>${r.failed_count}</td>
          ${renderErrorCell(r.error_category, r.error_message)}
        </tr>`
      )
      .join("");
  }

  async function loadSyncPage() {
    await loadAccountsCacheOnly();
    await loadSyncStatus();
    const data = await api(`/api/sync/history?platform=${encodeURIComponent(currentPlatform)}&limit=50`);
    renderSyncHistory(data.history || []);
  }

  // 4. 会话浏览（offset 分页 + 滚动到底自动加载更多）
  function updateConvFooter() {
    const listEl = document.getElementById("conv-list");
    const oldFooter = document.getElementById("conv-list-footer");
    if (oldFooter) oldFooter.remove();
    if (convTotal === 0) return;

    const footer = document.createElement("div");
    footer.id = "conv-list-footer";
    footer.className = "conv-list-footer";
    if (convLoading) {
      footer.textContent = tr("common.loading", "加载中...");
    } else if (convHasMore) {
      footer.classList.add("clickable");
      footer.textContent = tr("common.loaded_more_tpl", "已加载 {loaded} / {total} 条，下滑自动加载更多（或点击加载）").replace("{loaded}", convLoaded).replace("{total}", convTotal);
      footer.addEventListener("click", () => loadConversations({ reset: false }));
    } else {
      footer.textContent = tr("common.loaded_all_tpl", "已加载全部 {total} 条").replace("{total}", convTotal);
    }
    listEl.appendChild(footer);
  }

  function updateConvTotalLabel() {
    const label = document.getElementById("conv-total-label");
    label.textContent = convTotal > 0 ? tr("common.loaded_total_tpl", "已加载 {loaded} / 共 {total} 条").replace("{loaded}", convLoaded).replace("{total}", convTotal) : tr("common.total_zero", "共 0 条");
  }

  async function loadConversations({ reset = true } = {}) {
    if (reset) {
      convOffset = 0;
      convTotal = 0;
      convLoaded = 0;
      convHasMore = false;
      convLoading = false;
    } else if (!convHasMore || convLoading) {
      return;
    }

    const reqSeq = ++convRequestSeq;
    convLoading = true;
    const listEl = document.getElementById("conv-list");
    if (reset) {
      listEl.scrollTop = 0;
    } else {
      updateConvFooter();
    }

    const params = new URLSearchParams();
    const accId = document.getElementById("conv-filter-account").value;
    const date = document.getElementById("conv-filter-date").value;
    const chg = document.getElementById("conv-filter-change").value;
    const comp = document.getElementById("conv-filter-completeness")?.value || "";
    const kw = document.getElementById("conv-filter-keyword").value.trim();
    const sortField = document.getElementById("conv-sort-field").value || "date";
    params.set("platform", currentPlatform);
    if (accId) params.set("account_id", accId);
    if (date) params.set("date", date);
    if (chg) params.set("change_status", chg);
    if (comp) params.set("completeness", comp);
    if (kw) params.set("keyword", kw);
    params.set("sort", sortField);
    params.set("order", convSortOrder);
    params.set("limit", String(CONV_PAGE_SIZE));
    params.set("offset", String(convOffset));

    try {
      const data = await api(`/api/conversations?${params.toString()}`);
      if (reqSeq !== convRequestSeq) return;

      const items = data.items || [];
      convTotal = Number(data.total || 0);
      convHasMore = Boolean(data.has_more ?? (convOffset + items.length < convTotal));

      if (reset) {
        if (!items.length) {
          listEl.innerHTML = `<div class="empty-cell">${esc(tr("conv.empty", "没有匹配的会话"))}</div>`;
          convLoaded = 0;
          convOffset = 0;
          updateConvTotalLabel();
          return;
        }
        listEl.innerHTML = "";
        convLoaded = 0;
      }

      const oldFooter = document.getElementById("conv-list-footer");
      if (oldFooter) oldFooter.remove();

      const html = items
        .map(
          (c) => `
          <div class="conv-item ${c.id === activeConvId ? "active" : ""}" data-conv-id="${c.id}">
            <div class="conv-item-row">
              ${convBatchMode ? `<input type="checkbox" class="conv-select-cb" data-select-id="${c.id}" ${convSelectedIds.has(c.id) ? "checked" : ""} />` : ""}
              <div style="min-width:0; flex:1;">
                <div class="conv-item-title">${c.is_pinned ? "📌 " : ""}${esc(c.title || tr("conv.untitled", "无标题会话"))}</div>
                ${c.rel_path ? `<div class="muted small" style="word-break:break-all;">📁 ${esc(c.rel_path)}</div>` : ""}
                ${c.platform === "web_fetch" && c.wf_meta ? renderWfConvExtra(c.wf_meta) : ""}
                <div class="conv-item-meta">
                  <span>${esc(c.account_name)}</span>
                  <span>${esc(c.conv_date)}</span>
                  ${badgeForStatus(c.change_status)}
                  ${c.platform === "github"
                    ? (c.deepwiki_indexed
                        ? `<span class="badge badge-ok">${esc(tr("gh.index.yes", "已索引"))}</span>`
                        : `<span class="badge badge-warn">${esc(tr("gh.index.no", "未索引"))}</span>${c.deepwiki_url ? ` <a class="small" href="${esc(c.deepwiki_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">${esc(tr("gh.index.manual_link", "手动索引 ↗"))}</a>` : ""}`)
                    : (c.platform === "web_fetch" && c.wf_meta
                        ? renderWfProbeBadges(c.wf_meta)
                        : (c.is_complete === false ? `<span class="badge badge-warn">${esc(tr("conv.incomplete_badge", "回复未同步"))}</span>` : ""))}
                  <span>${esc(tr("conv.turns_tpl", "{n} 轮").replace("{n}", c.turn_count))}</span>
                </div>
              </div>
            </div>
          </div>`
        )
        .join("");
      listEl.insertAdjacentHTML("beforeend", html);
      document.getElementById("btn-conv-batch-reprobe")?.classList.toggle("hidden", currentPlatform !== "web_fetch");

      convLoaded += items.length;
      convOffset = convLoaded;
      updateConvTotalLabel();
    } catch (err) {
      if (reqSeq !== convRequestSeq) return;
      showToast(err.message, "err");
    } finally {
      if (reqSeq === convRequestSeq) {
        convLoading = false;
        updateConvFooter();
      }
    }
  }

  async function viewConversation(id) {
    activeConvId = id;
    document.querySelectorAll(".conv-item").forEach((el) => {
      el.classList.toggle("active", Number(el.dataset.convId) === id);
    });
    const data = await api(`/api/conversations/${id}`);
    const c = data.conversation;
    document.getElementById("conv-view-title").textContent = c.title || tr("conv.untitled", "无标题会话");
    document.getElementById("conv-view-meta").textContent =
      tr("conv.meta_tpl", "账号: {a} · 日期: {d} · CID: {c} · 最近同步: {t}").replace("{a}", c.account_name).replace("{d}", c.conv_date).replace("{c}", c.cid).replace("{t}", c.last_synced_at);
    let warnHtml = "";
    if (c.platform === "web_fetch" && c.wf_meta) {
      warnHtml = renderWfConvBanner(c.wf_meta);
    } else if (c.platform === "files") {
      try {
        const fData = await api(`/api/files/items/${id}`);
        const item = fData.item || {};
        const meta = item.meta || c.file_meta || {};
        const cstat = meta.conversion_status || "success";
        const cstatLabel = tr(`files.status.${cstat}`, cstat);
        const versions = Array.isArray(item.versions) ? item.versions : [];
        const verRows = versions
          .map((v) => {
            const vSha = String(v.sha256 || "");
            const vStat = v.status || "success";
            return `<div class="files-version-row">
              <span><strong>v${esc(v.version_no)}</strong> · <code>${esc(vSha.slice(0, 12))}</code> · ${esc(fmtBytes(v.size_bytes || 0))} · ${esc(v.converted_at || "")} · <span class="status-pill ${esc(vStat)}">${esc(tr(`files.status.${vStat}`, vStat))}</span></span>
              <a class="btn btn-sm btn-secondary" href="/api/files/items/${id}/download?sha256=${encodeURIComponent(vSha)}" target="_blank" rel="noopener">${esc(tr("files.btn.download", "下载原文件"))}</a>
            </div>`;
          })
          .join("");
        warnHtml = `<div class="files-meta-card">
          <div class="files-meta-grid">
            <div><span class="files-meta-label">${esc(tr("files.meta.filename", "原始文件名"))}</span><span class="files-meta-val">${esc(meta.original_filename || c.title)}</span></div>
            <div><span class="files-meta-label">${esc(tr("files.meta.format", "格式"))}</span><span class="files-meta-val">${esc((meta.format || "").toUpperCase() || "-")}</span></div>
            <div><span class="files-meta-label">${esc(tr("files.meta.size", "大小"))}</span><span class="files-meta-val">${esc(fmtBytes(meta.size_bytes || 0))}</span></div>
            <div><span class="files-meta-label">${esc(tr("files.meta.status", "转换状态"))}</span><span class="files-meta-val"><span class="status-pill ${esc(cstat)}">${esc(cstatLabel)}</span></span></div>
            <div><span class="files-meta-label">${esc(tr("files.meta.converted_at", "转换时间"))}</span><span class="files-meta-val">${esc(meta.converted_at || c.last_synced_at || "-")}</span></div>
            <div><span class="files-meta-label">${esc(tr("files.meta.version", "版本"))}</span><span class="files-meta-val">v${esc(meta.version_no || 1)}</span></div>
            <div style="grid-column:1/-1;"><span class="files-meta-label">${esc(tr("files.meta.sha256", "SHA-256"))}</span><span class="files-meta-val"><code>${esc(meta.sha256 || "-")}</code></span></div>
            ${meta.from_zip ? `<div style="grid-column:1/-1;"><span class="files-meta-label">${esc(tr("files.meta.from_zip", "来源压缩包"))}</span><span class="files-meta-val">${esc(meta.from_zip)}</span></div>` : ""}
          </div>
          <div style="margin-top:10px; display:flex; flex-wrap:wrap; gap:8px;">
            <a class="btn btn-sm btn-primary" href="/api/files/items/${id}/download" target="_blank" rel="noopener">${esc(tr("files.btn.download", "下载原文件"))}</a>
          </div>
          ${versions.length ? `<div class="files-versions-list"><strong>${esc(tr("files.meta.versions_title", "历史版本记录"))} (${versions.length})</strong>${verRows}</div>` : ""}
        </div>`;
      } catch (_) {}
    } else if (c.is_complete === false) {
      warnHtml = c.platform === "github"
        ? `<div class="incomplete-banner">${tr("gh.unindexed_banner", "⚠️ <strong>DeepWiki 未索引</strong>：当前仓库尚未在 DeepWiki 完成索引，仅保存 README / 元信息。")}${c.deepwiki_url ? ` <a href="${esc(c.deepwiki_url)}" target="_blank" rel="noopener noreferrer">${esc(tr("gh.index.manual_link", "手动索引 ↗"))}</a>` : ""}</div>`
        : `<div class="incomplete-banner">${tr("conv.incomplete_banner", "⚠️ <strong>回复未同步 / 不完整</strong>：当前仅包含列表摘要元数据，尚未拉取到模型完整回复。")}</div>`;
    }
    const viewBody = document.getElementById("conv-view-body");
    viewBody.innerHTML = warnHtml + renderMarkdownSafe(data.markdown);
    document.getElementById("btn-conv-delete-current")?.classList.remove("hidden");
    document.getElementById("btn-conv-reprobe-current")?.classList.toggle("hidden", c.platform !== "web_fetch");
    if (window.innerWidth <= 768) {
      viewBody.closest(".conv-viewer-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  // 5. 存储设置
  async function loadStorage() {
    const data = await api("/api/storage");
    document.getElementById("storage-root-input").value = data.storage_root;
    document.getElementById("storage-stats").textContent =
      tr("storage.summary_tpl", "文件数：{f} · 占用空间：{s}").replace("{f}", data.total_files).replace("{s}", fmtBytes(data.total_size_bytes));
    const treeEl = document.getElementById("storage-tree");
    if (!data.tree.length) {
      treeEl.innerHTML = `<div class="empty-cell">${esc(tr("storage.dir_empty", "目录为空"))}</div>`;
      return;
    }
    treeEl.innerHTML = data.tree
      .map((node) => {
        if (node.type === "dir") {
          const files = (node.sample_files || []).map((f) => `<li>${esc(f)}</li>`).join("");
          return `
            <div class="tree-dir">
              <strong>📁 ${esc(node.name)}/</strong>
              <span class="muted small">${esc(tr("storage.dir_meta_tpl", "（{f} 个文件 · {s}）").replace("{f}", node.file_count).replace("{s}", fmtBytes(node.size_bytes)))}</span>
              ${files ? `<ul class="tree-files">${files}</ul>` : ""}
            </div>`;
        }
        return `<div class="tree-dir">📄 ${esc(node.name)} <span class="muted small">（${fmtBytes(node.size_bytes)}）</span></div>`;
      })
      .join("");
  }

  // 6. 推送设置
  async function loadNotify() {
    const data = await api("/api/notify");
    document.getElementById("notify-token").value = "";
    document.getElementById("notify-token-status").textContent = data.has_token
      ? tr("notify.configured_tpl", "当前已配置：{m}（文件：{f}）").replace("{m}", data.token_masked).replace("{f}", data.token_file)
      : tr("notify.unconfigured", "当前状态：未配置");
    document.getElementById("notify-chat-id").value = data.chat_id || "";
    document.getElementById("notify-on-summary").checked = !!data.notify_on_summary;
    document.getElementById("notify-on-cookie-invalid").checked = !!data.notify_on_cookie_invalid;
    document.getElementById("notify-on-failure").checked = !!data.notify_on_failure;
  }

  // 7. 日志查看
  async function loadLogs() {
    const params = new URLSearchParams();
    const level = document.getElementById("log-filter-level").value;
    const kw = document.getElementById("log-filter-keyword").value.trim();
    if (level) params.set("level", level);
    if (kw) params.set("keyword", kw);
    params.set("limit", "300");

    const data = await api(`/api/logs?${params.toString()}`);
    document.getElementById("log-count").textContent = tr("logs.count_tpl", "{n} 条").replace("{n}", data.count);
    const viewer = document.getElementById("log-viewer");
    if (!data.items.length) {
      viewer.textContent = tr("logs.empty", "暂无日志");
      return;
    }
    viewer.innerHTML = data.items
      .map((l) => {
        let msg = l.message || "";
        let tagHtml = "";
        if (l.event_code) {
          const key = `log.${l.event_code}`;
          let tpl = tr(key, "");
          if (tpl && tpl !== key) {
            const p = l.event_params || {};
            for (const [k, v] of Object.entries(p)) {
              tpl = tpl.replaceAll(`{${k}}`, String(v ?? ""));
            }
            msg = tpl;
          }
        } else {
          const hasZh = /[\u4e00-\u9fff]/.test(msg);
          if (hasZh && window.gsdI18n && window.gsdI18n.getLang() === "en-US") {
            tagHtml = ` <span class="log-legacy-tag">${esc(tr("log.legacy_badge", "[Legacy]"))}</span>`;
          }
        }
        return `<div class="log-line-${esc(l.level)}">${esc(l.timestamp)} [${esc(l.level)}] [${esc(l.source)}]${tagHtml} ${esc(msg)}</div>`;
      })
      .join("");
    viewer.scrollTop = viewer.scrollHeight;
  }

  // 全局跨平台搜索（支持排序字段 + 升降序 + offset 滚动分页）
  function updateGlobalSearchFooter() {
    const listEl = document.getElementById("global-search-list");
    const oldFooter = document.getElementById("global-search-footer");
    if (oldFooter) oldFooter.remove();
    if (globalTotal === 0) return;
    const footer = document.createElement("div");
    footer.id = "global-search-footer";
    footer.className = "conv-list-footer";
    if (globalLoading) {
      footer.textContent = tr("common.loading", "加载中...");
    } else if (globalHasMore) {
      footer.classList.add("clickable");
      footer.textContent = tr("common.loaded_more_tpl", "已加载 {loaded} / {total} 条，下滑自动加载更多（或点击加载）").replace("{loaded}", globalLoaded).replace("{total}", globalTotal);
      footer.addEventListener("click", () => loadGlobalSearch({ reset: false }).catch((err) => showToast(err.message, "err")));
    } else {
      footer.textContent = tr("common.loaded_all_tpl", "已加载全部 {total} 条").replace("{total}", globalTotal);
    }
    listEl.appendChild(footer);
  }

  function updateGlobalSearchTotalLabel() {
    const el = document.getElementById("global-search-total");
    el.textContent = globalTotal > 0 ? tr("common.loaded_total_tpl", "已加载 {loaded} / 共 {total} 条").replace("{loaded}", globalLoaded).replace("{total}", globalTotal) : tr("common.total_zero", "共 0 条");
  }

  function updateGlobalSortOrderBtn() {
    const btn = document.getElementById("btn-global-search-order");
    if (btn) btn.textContent = globalSortOrder === "asc" ? tr("common.sort_asc", "↑ 升序") : tr("common.sort_desc", "↓ 降序");
  }

  async function loadGlobalSearch({ reset = true } = {}) {
    if (reset) {
      globalOffset = 0;
      globalTotal = 0;
      globalLoaded = 0;
      globalHasMore = false;
      globalLoading = false;
    } else if (!globalHasMore || globalLoading) {
      return;
    }

    const reqSeq = ++globalRequestSeq;
    globalLoading = true;
    const listEl = document.getElementById("global-search-list");
    if (reset) {
      listEl.scrollTop = 0;
    } else {
      updateGlobalSearchFooter();
    }

    const params = new URLSearchParams();
    const kw = document.getElementById("global-search-keyword").value.trim();
    const plat = document.getElementById("global-search-platform").value;
    const comp = document.getElementById("global-search-completeness")?.value || "";
    const date = document.getElementById("global-search-date").value;
    const sort = document.getElementById("global-search-sort").value || "date";
    if (kw) params.set("keyword", kw);
    if (plat) params.set("platform", plat);
    if (comp) params.set("completeness", comp);
    if (date) params.set("date", date);
    params.set("sort", sort);
    params.set("order", globalSortOrder);
    params.set("limit", String(CONV_PAGE_SIZE));
    params.set("offset", String(globalOffset));

    try {
      const data = await api(`/api/search?${params.toString()}`);
      if (reqSeq !== globalRequestSeq) return;

      const items = data.items || [];
      globalTotal = Number(data.total || 0);
      globalHasMore = Boolean(data.has_more ?? (globalOffset + items.length < globalTotal));

      const cp = data.counts_by_platform || {};
      document.getElementById("global-search-stats").textContent =
        tr("search.stats_tpl", "跨平台命中：Gemini {g} 条 · Google AI Mode {a} 条 · ChatGPT {c} 条 · Claude Web {cw} 条")
          .replace("{g}", cp.gemini || 0)
          .replace("{a}", cp.ai_mode || 0)
          .replace("{c}", cp.chatgpt || 0)
          .replace("{cw}", cp.claude_web || 0);

      if (reset) {
        if (!items.length) {
          listEl.innerHTML = `<div class="empty-cell">${esc(tr("search.empty", "未找到匹配的跨平台会话"))}</div>`;
          globalLoaded = 0;
          globalOffset = 0;
          updateGlobalSearchTotalLabel();
          return;
        }
        listEl.innerHTML = "";
        globalLoaded = 0;
      }

      const oldFooter = document.getElementById("global-search-footer");
      if (oldFooter) oldFooter.remove();

      const html = items
        .map(
          (c) => `
          <div class="conv-item ${c.id === activeGlobalConvId ? "active" : ""}" data-global-conv-id="${c.id}">
            <div class="conv-item-title">${esc(c.title || tr("conv.untitled", "无标题会话"))}</div>
            <div class="conv-item-meta">
              <span class="platform-badge-sm ${esc(c.platform)}">${esc(PLATFORM_NAMES[c.platform] || c.platform)}</span>
              <span>${esc(c.account_name)}</span>
              <span>${esc(c.conv_date)}</span>
              ${c.platform === "github"
                ? (c.deepwiki_indexed
                    ? `<span class="badge badge-ok">${esc(tr("gh.index.yes", "已索引"))}</span>`
                    : `<span class="badge badge-warn">${esc(tr("gh.index.no", "未索引"))}</span>`)
                : (c.platform === "web_fetch" && c.wf_meta
                    ? renderWfProbeBadges(c.wf_meta)
                    : (c.is_complete === false ? `<span class="badge badge-warn">${esc(tr("conv.incomplete_badge", "回复未同步"))}</span>` : ""))}
              <span>${esc(tr("conv.turns_tpl", "{n} 轮").replace("{n}", c.turn_count))}</span>
            </div>
          </div>`
        )
        .join("");
      listEl.insertAdjacentHTML("beforeend", html);

      globalLoaded += items.length;
      globalOffset = globalLoaded;
      updateGlobalSearchTotalLabel();
    } catch (err) {
      if (reqSeq !== globalRequestSeq) return;
      showToast(err.message, "err");
    } finally {
      if (reqSeq === globalRequestSeq) {
        globalLoading = false;
        updateGlobalSearchFooter();
      }
    }
  }

  async function viewGlobalConversation(id) {
    activeGlobalConvId = id;
    document.querySelectorAll("[data-global-conv-id]").forEach((el) => {
      el.classList.toggle("active", Number(el.dataset.globalConvId) === id);
    });
    const data = await api(`/api/conversations/${id}`);
    const c = data.conversation;
    document.getElementById("global-view-title").textContent = c.title || tr("conv.untitled", "无标题会话");
    document.getElementById("global-view-meta").textContent =
      tr("search.meta_tpl", "平台: {p} · 账号: {a} · 日期: {d} · CID: {c}").replace("{p}", PLATFORM_NAMES[c.platform] || c.platform).replace("{a}", c.account_name).replace("{d}", c.conv_date).replace("{c}", c.cid);
    const warnHtml = c.is_complete === false
      ? (c.platform === "github"
          ? `<div class="incomplete-banner">${tr("gh.unindexed_banner", "⚠️ <strong>DeepWiki 未索引</strong>：当前仓库尚未在 DeepWiki 完成索引，仅保存 README / 元信息。")}</div>`
          : `<div class="incomplete-banner">${tr("conv.incomplete_banner", "⚠️ <strong>回复未同步 / 不完整</strong>：当前仅包含列表摘要元数据，尚未拉取到模型完整回复。")}</div>`)
      : "";
    const gBody = document.getElementById("global-view-body");
    gBody.innerHTML = warnHtml + renderMarkdownSafe(data.markdown);
    document.getElementById("btn-global-delete-current")?.classList.remove("hidden");
    if (window.innerWidth <= 768) {
      gBody.closest(".conv-viewer-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  // 回收站与删除名单
  async function loadPurgeAccounts() {
    const data = await api("/api/accounts");
    const sel = document.getElementById("purge-scope-account");
    if (!sel) return;
    sel.innerHTML =
      `<option value="">${esc(tr("accounts.pick_target", "选择账号"))}</option>` +
      (data.accounts || []).map((a) => `<option value="${a.id}">[${esc(PLATFORM_NAMES[a.platform] || a.platform)}] ${esc(a.name)}</option>`).join("");
  }

  function updateBatchBar() {
    const bar = document.getElementById("conv-batch-bar");
    const cnt = document.getElementById("conv-batch-count");
    if (bar) bar.classList.toggle("hidden", !convBatchMode);
    if (cnt) cnt.textContent = tr("conv.selected_tpl", "已选 {n} 条").replace("{n}", convSelectedIds.size);
  }

  async function loadTrashPage() {
    const [trashData, blData] = await Promise.all([
      api("/api/trash"),
      api("/api/trash/blocklist"),
    ]);
    document.getElementById("trash-total-label").textContent = tr("common.total_tpl", "共 {n} 条").replace("{n}", trashData.total);
    const tb = document.getElementById("trash-body");
    if (!trashData.items.length) {
      tb.innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(tr("trash.empty", "回收站为空"))}</td></tr>`;
    } else {
      tb.innerHTML = trashData.items
        .map(
          (r) => `
          <tr>
            <td><span class="platform-badge-sm ${esc(r.platform)}">${esc(PLATFORM_NAMES[r.platform] || r.platform)}</span></td>
            <td>${esc(r.account_name || "-")}</td>
            <td>${esc(r.title || r.cid)}</td>
            <td class="small">${esc(r.conv_date)}</td>
            <td class="small muted">${esc(r.deleted_at)}</td>
            <td>
              <div class="actions-cell">
                <button class="btn btn-sm btn-primary" data-trash-act="restore" data-id="${r.id}">${esc(tr("trash.restore_btn", "恢复"))}</button>
                <button class="btn btn-sm btn-danger" data-trash-act="purge" data-id="${r.id}">${esc(tr("trash.purge_btn", "彻底删除"))}</button>
              </div>
            </td>
          </tr>`
        )
        .join("");
    }

    document.getElementById("blocklist-total-label").textContent = tr("common.total_tpl", "共 {n} 条").replace("{n}", blData.total);
    const bb = document.getElementById("blocklist-body");
    if (!blData.items.length) {
      bb.innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(tr("blocklist.empty", "删除名单为空"))}</td></tr>`;
    } else {
      bb.innerHTML = blData.items
        .map(
          (b) => `
          <tr>
            <td><span class="platform-badge-sm ${esc(b.platform)}">${esc(PLATFORM_NAMES[b.platform] || b.platform)}</span></td>
            <td>${esc(b.account_name || "-")}</td>
            <td class="small"><code>${esc(b.cid)}</code></td>
            <td>${esc(b.title || "-")}</td>
            <td class="small muted">${esc(b.deleted_at)}</td>
            <td><button class="btn btn-sm btn-secondary" data-bl-revoke="${b.id}">${esc(tr("blocklist.revoke_btn", "撤销名单"))}</button></td>
          </tr>`
        )
        .join("");
    }
  }

  // 事件绑定
  document.getElementById("btn-conv-batch-toggle")?.addEventListener("click", () => {
    convBatchMode = !convBatchMode;
    convSelectedIds.clear();
    updateBatchBar();
    document.getElementById("btn-conv-batch-toggle").textContent = convBatchMode ? tr("conv.batch_exit", "退出多选") : tr("conv.batch_enter", "多选");
    loadConversations({ reset: true });
  });
  document.getElementById("btn-conv-select-all")?.addEventListener("click", () => {
    document.querySelectorAll(".conv-select-cb").forEach((cb) => {
      cb.checked = true;
      convSelectedIds.add(Number(cb.dataset.selectId));
    });
    updateBatchBar();
  });
  document.getElementById("btn-conv-batch-delete")?.addEventListener("click", async () => {
    if (!convSelectedIds.size) {
      showToast(tr("toast.select_conv_first"), "err");
      return;
    }
    if (!confirm(tr("conv.confirm_batch_del", "确认批量删除已选的 {n} 条会话？（移入回收站并加入防拉回名单）").replace("{n}", convSelectedIds.size))) return;
    try {
      const res = await api("/api/conversations/batch-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: Array.from(convSelectedIds), permanent: false }),
      });
      showToast(tr("toast.batch_trashed").replace("{n}", res.deleted_count));
      convSelectedIds.clear();
      updateBatchBar();
      await loadConversations({ reset: true });
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("btn-conv-delete-current")?.addEventListener("click", async () => {
    if (!activeConvId) return;
    if (!confirm(tr("conv.confirm_trash", "确认将该会话移入回收站并加入防拉回名单？"))) return;
    try {
      await api(`/api/conversations/${activeConvId}`, { method: "DELETE" });
      showToast(tr("toast.trashed"));
      activeConvId = null;
      document.getElementById("btn-conv-delete-current").classList.add("hidden");
      document.getElementById("conv-view-title").textContent = tr("conv.pick_title", "选择左侧会话查看内容");
      document.getElementById("conv-view-meta").textContent = "";
      document.getElementById("conv-view-body").innerHTML = `<p class="muted">${esc(tr("conv.pick_body", "支持查看完整 Markdown 对话内容与元信息。"))}</p>`;
      await loadConversations({ reset: true });
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("btn-global-delete-current")?.addEventListener("click", async () => {
    if (!activeGlobalConvId) return;
    if (!confirm(tr("conv.confirm_trash", "确认将该会话移入回收站并加入防拉回名单？"))) return;
    try {
      await api(`/api/conversations/${activeGlobalConvId}`, { method: "DELETE" });
      showToast(tr("toast.trashed"));
      activeGlobalConvId = null;
      document.getElementById("btn-global-delete-current").classList.add("hidden");
      document.getElementById("global-view-title").textContent = tr("search.pick_title", "选择左侧结果查看内容");
      document.getElementById("global-view-meta").textContent = "";
      document.getElementById("global-view-body").innerHTML = `<p class="muted">${esc(tr("search.pick_body", "点击任意平台搜索结果即可预览 Markdown 内容。"))}</p>`;
      await loadGlobalSearch({ reset: true });
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("trash-body")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-trash-act]");
    if (!btn) return;
    const id = Number(btn.dataset.id);
    const act = btn.dataset.trashAct;
    try {
      if (act === "restore") {
        await api(`/api/trash/${id}/restore`, { method: "POST" });
        showToast(tr("toast.restored"));
      } else if (act === "purge") {
        if (!confirm(tr("trash.confirm_purge", "确认彻底删除该会话及其本地 Markdown 文件？（不可恢复）"))) return;
        await api(`/api/trash/${id}/purge`, { method: "DELETE" });
        showToast(tr("toast.deleted_perm"));
      }
      await loadTrashPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("blocklist-body")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-bl-revoke]");
    if (!btn) return;
    try {
      await api(`/api/trash/blocklist/${Number(btn.dataset.blRevoke)}`, { method: "DELETE" });
      showToast(tr("toast.blocklist_removed"));
      await loadTrashPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("purge-scope-type")?.addEventListener("change", (e) => {
    const isAcc = e.target.value === "account";
    document.getElementById("purge-scope-platform").classList.toggle("hidden", isAcc);
    document.getElementById("purge-scope-account").classList.toggle("hidden", !isAcc);
    document.getElementById("purge-preview-box").classList.add("hidden");
  });
  document.getElementById("btn-purge-preview")?.addEventListener("click", async () => {
    const scope = document.getElementById("purge-scope-type").value;
    const body = scope === "platform"
      ? { scope, platform: document.getElementById("purge-scope-platform").value }
      : { scope, account_id: Number(document.getElementById("purge-scope-account").value || 0) || null };
    try {
      const res = await api("/api/trash/purge-scope/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      lastPurgePreview = { ...body, ...res };
      document.getElementById("purge-preview-text").textContent =
        tr("trash.confirm_word_tpl", "将彻底删除 {n} 条会话及本地 Markdown 文件。请输入确认词：{w}").replace("{n}", res.count).replace("{w}", res.confirm_word);
      document.getElementById("purge-confirm-input").value = "";
      document.getElementById("purge-preview-box").classList.remove("hidden");
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("btn-purge-execute")?.addEventListener("click", async () => {
    if (!lastPurgePreview) return;
    const confirmText = document.getElementById("purge-confirm-input").value.trim();
    const addToBl = document.getElementById("purge-add-blocklist").checked;
    try {
      const res = await api("/api/trash/purge-scope", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scope: lastPurgePreview.scope,
          platform: lastPurgePreview.platform || null,
          account_id: lastPurgePreview.account_id || null,
          confirm_text: confirmText,
          add_to_blocklist: addToBl,
        }),
      });
      showToast(tr("toast.purged").replace("{n}", res.deleted_count));
      document.getElementById("purge-preview-box").classList.add("hidden");
      await loadStorage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  initSidebarState();
  document.getElementById("btn-sidebar-collapse")?.addEventListener("click", () => {
    const sb = document.getElementById("sidebar");
    applySidebarCollapsed(!sb?.classList.contains("collapsed"), true);
  });
  document.querySelectorAll("[data-group-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const groupName = btn.dataset.groupToggle;
      if (!groupName) return;
      const next = !navGroupsCollapsed[groupName];
      navGroupsCollapsed[groupName] = next;
      applyNavGroupState(groupName, next);
      saveNavGroupsState();
    });
  });

  document.getElementById("btn-mobile-menu")?.addEventListener("click", () => {
    const sb = document.getElementById("sidebar");
    if (sb?.classList.contains("open")) closeMobileSidebar();
    else openMobileSidebar();
  });
  document.getElementById("sidebar-backdrop")?.addEventListener("click", () => closeMobileSidebar());
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.enterPlatform) {
        enterPlatform(btn.dataset.enterPlatform, "accounts");
      } else if (btn.dataset.page) {
        switchPage(btn.dataset.page);
      }
    });
  });

  document.querySelectorAll(".ws-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchPage(btn.dataset.page));
  });

  function closeAllTopbarMenus() {
    document.querySelectorAll(".topbar-dropdown").forEach((dd) => dd.classList.add("hidden"));
    document.querySelectorAll("[data-topbar-menu]").forEach((btn) => btn.setAttribute("aria-expanded", "false"));
  }
  document.querySelectorAll("[data-topbar-menu]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const target = document.getElementById(btn.dataset.topbarMenu);
      if (!target) return;
      const willOpen = target.classList.contains("hidden");
      closeAllTopbarMenus();
      if (willOpen) {
        target.classList.remove("hidden");
        btn.setAttribute("aria-expanded", "true");
      }
    });
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".topbar-menu-wrap")) closeAllTopbarMenus();
  });
  document.querySelectorAll(".topbar-dropdown").forEach((dd) => {
    dd.addEventListener("click", (e) => {
      if (e.target.closest("[data-goto]")) closeAllTopbarMenus();
    });
  });

  document.body.addEventListener("click", (e) => {
    const errCell = e.target.closest(".err-cell");
    if (errCell && errCell.querySelector(".err-text")) {
      errCell.classList.toggle("expanded");
      return;
    }
    const enterGuideSync = e.target.closest("[data-enter-guide-sync]");
    if (enterGuideSync) {
      enterPlatform(enterGuideSync.dataset.enterGuideSync, "sync");
      return;
    }
    const scrollBtn = e.target.closest("[data-scroll-target]");
    if (scrollBtn) {
      const target = document.getElementById(scrollBtn.dataset.scrollTarget);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    const enterCard = e.target.closest("[data-enter-platform]");
    if (enterCard && !enterCard.classList.contains("nav-item")) {
      enterPlatform(enterCard.dataset.enterPlatform, "accounts");
      return;
    }
    const goto = e.target.closest("[data-goto]");
    if (goto) {
      switchPage(goto.dataset.goto);
      const anchorId = goto.dataset.guideAnchor;
      if (anchorId) {
        setTimeout(() => {
          document.getElementById(anchorId)?.scrollIntoView({ behavior: "smooth", block: "start" });
        }, 60);
      }
    }
  });

  document.getElementById("btn-global-search").addEventListener("click", () => loadGlobalSearch({ reset: true }));
  document.getElementById("global-search-keyword").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      loadGlobalSearch({ reset: true });
    }
  });
  ["global-search-platform", "global-search-completeness", "global-search-date", "global-search-sort"].forEach((id) => {
    document.getElementById(id).addEventListener("change", () => loadGlobalSearch({ reset: true }));
  });
  document.getElementById("btn-global-search-order").addEventListener("click", () => {
    globalSortOrder = globalSortOrder === "asc" ? "desc" : "asc";
    updateGlobalSortOrderBtn();
    loadGlobalSearch({ reset: true });
  });
  document.getElementById("btn-global-search-reset").addEventListener("click", () => {
    document.getElementById("global-search-keyword").value = "";
    document.getElementById("global-search-platform").value = "";
    document.getElementById("global-search-completeness").value = "";
    setDatePickerValue("global-search-date", "");
    document.getElementById("global-search-sort").value = "date";
    globalSortOrder = "desc";
    updateGlobalSortOrderBtn();
    loadGlobalSearch({ reset: true });
  });
  const globalListEl = document.getElementById("global-search-list");
  globalListEl.addEventListener("scroll", () => {
    if (globalHasMore && !globalLoading && globalListEl.scrollTop + globalListEl.clientHeight >= globalListEl.scrollHeight - 60) {
      loadGlobalSearch({ reset: false });
    }
  });
  globalListEl.addEventListener("click", (e) => {
    const item = e.target.closest("[data-global-conv-id]");
    if (item) viewGlobalConversation(Number(item.dataset.globalConvId)).catch((err) => showToast(err.message, "err"));
  });

  document.getElementById("btn-overview-sync-all")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api("/api/sync/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ account_id: null }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      loadSyncStatus().catch(() => {});
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-ws-sync-platform")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      if (currentPlatform === "webdav") {
        const res = await api("/api/webdav/scan-all", { method: "POST" });
        showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
        await loadWebdavEndpoints().catch(() => {});
        await loadAccounts().catch(() => {});
        if (currentPage === "conversations") await loadConversations({ reset: true }).catch(() => {});
        await loadOverview().catch(() => {});
        return;
      }
      const res = await api("/api/sync/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ platform: currentPlatform }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      loadSyncStatus().catch(() => {});
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // 新增账号
  document.getElementById("acc-cli-source")?.addEventListener("change", (e) => {
    const sshFields = document.getElementById("acc-ssh-fields");
    if (sshFields) sshFields.classList.toggle("hidden", e.target.value !== "ssh");
  });

  document.getElementById("form-add-account").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = document.getElementById("acc-name").value.trim();
    const email = document.getElementById("acc-email").value.trim();
    const reuseId = document.getElementById("acc-reuse-cookie")?.value || "";
    const cliMode = isCliPlatform(currentPlatform);
    const sourceMode = cliMode ? (document.getElementById("acc-cli-source")?.value || "local") : "local";
    const remoteHostId = cliMode && sourceMode === "ssh"
      ? (document.getElementById("acc-ssh-host-select")?.value || "")
      : "";
    if (!name) return;
    if (cliMode && sourceMode === "ssh" && !remoteHostId) {
      showToast(tr("toast.select_ssh_host"), "err");
      return;
    }
    try {
      await api("/api/accounts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          email,
          platform: currentPlatform,
          reuse_cookie_from_id: cliMode ? null : (reuseId ? Number(reuseId) : null),
          source_mode: sourceMode,
          remote_host_id: remoteHostId ? Number(remoteHostId) : null,
        }),
      });
      document.getElementById("acc-name").value = "";
      document.getElementById("acc-email").value = "";
      if (document.getElementById("acc-reuse-cookie")) {
        document.getElementById("acc-reuse-cookie").value = "";
      }
      if (document.getElementById("acc-ssh-host-select")) {
        document.getElementById("acc-ssh-host-select").value = "";
      }
      showToast(tr("toast.acc_added").replace("{p}", PLATFORM_NAMES[currentPlatform] || currentPlatform).replace("{name}", name));
      await loadAccounts();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 账号表格操作
  document.getElementById("accounts-body").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const id = Number(btn.dataset.id);
    const act = btn.dataset.act;
    try {
      if (act === "toggle") {
        const cur = btn.dataset.enabled === "true";
        await api(`/api/accounts/${id}/toggle`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !cur }),
        });
        showToast(cur ? tr("toast.acc_disabled") : tr("toast.acc_enabled"));
        await loadAccounts();
      } else if (act === "upload") {
        uploadTargetAccountId = id;
        const inp = document.getElementById("hidden-cookie-input");
        inp.value = "";
        inp.click();
      } else if (act === "check") {
        btn.disabled = true;
        btn.textContent = tr("accounts.checking", "检测中...");
        const res = await api(`/api/accounts/${id}/check`, { method: "POST" });
        showToast(formatBackendMsg(res.message_code, res.message_params, res.message), res.valid ? "ok" : "err");
        await loadAccounts();
      } else if (act === "scan-webdav") {
        btn.disabled = true;
        const origText = btn.textContent;
        btn.textContent = tr("accounts.syncing", "同步中...");
        try {
          const res = await api(`/api/webdav/accounts/${id}/scan`, { method: "POST" });
          showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
          await loadWebdavEndpoints().catch(() => {});
          await loadAccounts().catch(() => {});
          await loadOverview().catch(() => {});
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
        }
      } else if (act === "sync-cli") {
        btn.disabled = true;
        const origText = btn.textContent;
        btn.textContent = tr("accounts.syncing", "同步中...");
        try {
          const res = await api(`/api/accounts/${id}/sync-cli`, { method: "POST" });
          showToast(formatBackendMsg(res.message_code, res.message_params, res.message || tr("toast.pull_done"), res.status === "partial"), res.status === "partial" ? "err" : "ok");
          await loadAccounts();
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
        }
      } else if (act === "cli-sync") {
        switchPage("cli");
      } else if (act === "sync") {
        btn.disabled = true;
        try {
          const res = await api("/api/sync/trigger", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ account_id: id }),
          });
          showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
          loadSyncStatus().catch(() => {});
        } finally {
          btn.disabled = false;
        }
      } else if (act === "delete") {
        if (!confirm(tr("accounts.confirm_del", "确认删除账号「{name}」及其会话台账和 cookie 文件？").replace("{name}", btn.dataset.name))) return;
        await api(`/api/accounts/${id}`, { method: "DELETE" });
        showToast(tr("toast.acc_deleted"));
        await loadAccounts();
      }
    } catch (err) {
      showToast(err.message, "err");
      await loadAccounts().catch(() => {});
    }
  });

  // 上传 cookie 文件
  document.getElementById("hidden-cookie-input").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file || !uploadTargetAccountId) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await api(`/api/accounts/${uploadTargetAccountId}/cookie`, {
        method: "POST",
        body: fd,
      });
      if (res.has_psidrts) {
        const dbscList = (res.dbsc_cookie_names || []).join(", ");
        const warnMsg = formatBackendMsg(
          res.warning_code,
          res.warning_params,
          tr("toast.cookie_dbsc_warning").replace("{n}", res.cookie_count).replace("{cookies}", dbscList),
        );
        showToast(warnMsg, "warning");
      } else if (res.shared_cookie) {
        const sharedAccs = (res.shared_with_accounts || []).join(", ");
        showToast(
          tr("toast.cookie_shared_session")
            .replace("{n}", res.cookie_count)
            .replace("{accounts}", sharedAccs),
        );
      } else {
        showToast(tr("toast.cookie_uploaded").replace("{n}", res.cookie_count));
      }
      await loadAccounts();
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      uploadTargetAccountId = null;
    }
  });

  // 同步管理操作
  document.getElementById("btn-sync-trigger")?.addEventListener("click", async () => {
    const val = document.getElementById("sync-account-select").value;
    try {
      const res = await api("/api/sync/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          account_id: val ? Number(val) : null,
          platform: val ? null : currentPlatform,
        }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      await loadSyncPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-sync-stop")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api("/api/sync/stop", { method: "POST" });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      await loadSyncStatus();
    } catch (err) {
      btn.disabled = false;
      showToast(err.message, "err");
    }
  });

  // 自定义文件选择控件（替代原生文件选择器文案）
  const takeoutFileInput = document.getElementById("takeout-zip-input");
  const takeoutFileName = document.getElementById("takeout-file-name");
  function syncTakeoutFileLabel() {
    if (!takeoutFileName) return;
    const f = takeoutFileInput?.files?.[0];
    if (f) {
      takeoutFileName.removeAttribute("data-i18n");
      takeoutFileName.textContent = f.name;
    } else {
      takeoutFileName.setAttribute("data-i18n", "takeout.no_file");
      takeoutFileName.textContent = tr("takeout.no_file", "未选择文件");
    }
  }
  document.getElementById("btn-takeout-pick")?.addEventListener("click", () => {
    takeoutFileInput?.click();
  });
  takeoutFileInput?.addEventListener("change", syncTakeoutFileLabel);

  // 导入 Google Takeout ZIP
  document.getElementById("form-takeout-import").addEventListener("submit", async (e) => {
    e.preventDefault();
    const accountId = document.getElementById("takeout-account-select").value;
    const file = document.getElementById("takeout-zip-input").files?.[0];
    const btn = document.getElementById("btn-takeout-import");
    const resEl = document.getElementById("takeout-result");
    if (!accountId || !file) {
      showToast((currentPlatform === "chatgpt" || currentPlatform === "claude_web") ? tr("toast.select_export_file") : tr("toast.select_takeout_zip"), "err");
      return;
    }
    const fd = new FormData();
    fd.append("account_id", accountId);
    fd.append("platform", currentPlatform);
    fd.append("file", file);
    btn.disabled = true;
    btn.textContent = tr("takeout.importing", "解析导入中...");
    resEl.classList.remove("hidden");
    resEl.textContent = (currentPlatform === "chatgpt" || currentPlatform === "claude_web")
      ? tr("takeout.uploading_conv", "正在上传并解析 conversations.json，文件较大时请稍候...")
      : tr("takeout.uploading_act", "正在上传并解析 MyActivity.json，文件较大时请稍候...");
    try {
      const data = await api("/api/takeout/import", { method: "POST", body: fd });
      const compInfo = data.completeness_rate_after !== undefined
        ? tr("takeout.rate_after_tpl", "<br/>导入后完整率：<strong>{a}/{t} ({r}%)</strong>").replace("{a}", data.complete_after).replace("{t}", data.total_after).replace("{r}", data.completeness_rate_after)
        : "";
      const updLabel = (currentPlatform === "chatgpt" || currentPlatform === "claude_web") ? tr("takeout.upd_word_export", "更新") : tr("takeout.upd_word_takeout", "补全回复");
      const updInfo = data.updated_count ? ` · ${updLabel}：<strong>${data.updated_count}</strong>` : "";
      const emptyInfo = data.empty_count ? tr("takeout.empty_info_tpl", " · 空会话：<strong>{n}</strong>").replace("{n}", data.empty_count) : "";
      const totalLabel = (currentPlatform === "chatgpt" || currentPlatform === "claude_web") ? tr("takeout.total_label_export", "导出会话总数") : tr("takeout.total_label_takeout", "Takeout 会话总数");
      resEl.innerHTML =
        tr("takeout.done_html_tpl", "✅ 导入完成（账号：<strong>{acc}</strong>，解析文件：<code>{file}</code>）<br/>{totalLabel}：<strong>{total}</strong>{upd} · 新增入库：<strong>{added}</strong> · 跳过（已完整/已存在）：<strong>{skipped}</strong>")
          .replace("{acc}", esc(data.account_name))
          .replace("{file}", esc(data.json_entry))
          .replace("{totalLabel}", totalLabel)
          .replace("{total}", data.takeout_sessions)
          .replace("{upd}", updInfo)
          .replace("{added}", data.added_count)
          .replace("{skipped}", data.skipped_count) +
        emptyInfo +
        (data.failed_count ? tr("takeout.failed_info_tpl", " · 失败：<strong>{n}</strong>").replace("{n}", data.failed_count) : "") +
        tr("takeout.range_tpl", "<br/>时间范围：{min} ~ {max}")
          .replace("{min}", esc(data.time_range_min || "-"))
          .replace("{max}", esc(data.time_range_max || "-")) +
        (data.added_count && data.added_time_range_min
          ? tr("takeout.added_range_tpl", "<br/>本次新增范围：{min} ~ {max}")
              .replace("{min}", esc(data.added_time_range_min))
              .replace("{max}", esc(data.added_time_range_max))
          : "") +
        compInfo;
      showToast(tr("toast.import_done").replace("{a}", data.added_count).replace("{s}", data.skipped_count));
      document.getElementById("takeout-zip-input").value = "";
      syncTakeoutFileLabel();
      await loadSyncPage();
    } catch (err) {
      resEl.textContent = tr("takeout.failed_tpl", "❌ 导入失败：{msg}").replace("{msg}", err.message);
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = tr("takeout.upload_btn", "上传并导入");
    }
  });

  document.getElementById("form-schedule").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/sync/schedule", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: document.getElementById("schedule-enabled").checked,
          time: document.getElementById("schedule-time").value,
        }),
      });
      showToast(tr("toast.schedule_saved"));
      await loadSyncStatus();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 会话筛选与查看
  document.getElementById("btn-conv-search").addEventListener("click", () => loadConversations({ reset: true }));
  document.getElementById("conv-filter-keyword").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      loadConversations({ reset: true });
    }
  });
  function updateConvSortOrderBtn() {
    const btn = document.getElementById("btn-conv-sort-order");
    btn.textContent = convSortOrder === "asc" ? tr("common.sort_asc", "↑ 升序") : tr("common.sort_desc", "↓ 降序");
  }

  ["conv-filter-account", "conv-filter-date", "conv-filter-change", "conv-filter-completeness", "conv-sort-field"].forEach((id) => {
    document.getElementById(id).addEventListener("change", () => loadConversations({ reset: true }));
  });
  document.getElementById("btn-conv-sort-order").addEventListener("click", () => {
    convSortOrder = convSortOrder === "asc" ? "desc" : "asc";
    updateConvSortOrderBtn();
    loadConversations({ reset: true });
  });
  document.getElementById("btn-conv-reset").addEventListener("click", () => {
    document.getElementById("conv-filter-account").value = "";
    setDatePickerValue("conv-filter-date", "");
    document.getElementById("conv-filter-change").value = "";
    document.getElementById("conv-filter-completeness").value = "";
    document.getElementById("conv-filter-keyword").value = "";
    document.getElementById("conv-sort-field").value = "date";
    convSortOrder = "desc";
    updateConvSortOrderBtn();
    loadConversations({ reset: true });
  });
  const convListEl = document.getElementById("conv-list");
  convListEl.addEventListener("scroll", () => {
    if (convHasMore && !convLoading && convListEl.scrollTop + convListEl.clientHeight >= convListEl.scrollHeight - 60) {
      loadConversations({ reset: false });
    }
  });
  convListEl.addEventListener("click", (e) => {
    const cb = e.target.closest(".conv-select-cb");
    if (cb) {
      const id = Number(cb.dataset.selectId);
      if (cb.checked) convSelectedIds.add(id);
      else convSelectedIds.delete(id);
      updateBatchBar();
      return;
    }
    const item = e.target.closest("[data-conv-id]");
    if (item) {
      if (convBatchMode) {
        const innerCb = item.querySelector(".conv-select-cb");
        if (innerCb) {
          innerCb.checked = !innerCb.checked;
          const id = Number(innerCb.dataset.selectId);
          if (innerCb.checked) convSelectedIds.add(id);
          else convSelectedIds.delete(id);
          updateBatchBar();
        }
        return;
      }
      viewConversation(Number(item.dataset.convId)).catch((err) => showToast(err.message, "err"));
    }
  });

  // 存储设置
  document.getElementById("form-storage").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/storage", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ storage_root: document.getElementById("storage-root-input").value.trim() }),
      });
      showToast(tr("toast.storage_updated"));
      await loadStorage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 全部数据备份与恢复
  document.getElementById("btn-backup-restore").addEventListener("click", () => {
    const inp = document.getElementById("input-backup-file");
    inp.value = "";
    inp.click();
  });
  document.getElementById("input-backup-file").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (!confirm(tr("storage.confirm_restore", "确认从「{name}」恢复全部数据？恢复前会自动生成本地回滚快照。").replace("{name}", file.name))) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await api("/api/backup/restore", { method: "POST", body: fd });
      showToast(formatBackendMsg(res.message_code, res.message_params, tr("toast.backup_restored").replace("{c}", res.restored_cookies).replace("{e}", res.restored_exports)));
      await loadStorage();
      await checkAuthAndBoot().catch(() => {});
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 远程备份（R2 / S3 兼容存储）
  function fmtRemoteErrCode(code) {
    if (!code) return "";
    return tr(`backup.remote.err.${code}`, code);
  }

  function renderRemoteBackupState(cfg) {
    const badge = document.getElementById("rb-status-badge");
    const bar = document.getElementById("rb-status-bar");
    if (!badge || !bar) return;

    document.getElementById("rb-endpoint").value = cfg.endpoint || "";
    document.getElementById("rb-region").value = cfg.region || "auto";
    document.getElementById("rb-bucket").value = cfg.bucket || "";
    document.getElementById("rb-prefix").value = cfg.prefix || "";
    document.getElementById("rb-retain").value = cfg.retain_count ?? 7;
    document.getElementById("rb-interval").value = cfg.interval_hours ?? 24;
    document.getElementById("rb-enabled").checked = !!cfg.enabled;
    document.getElementById("rb-access-key").value = "";
    document.getElementById("rb-secret-key").value = "";
    document.getElementById("rb-passphrase").value = "";

    document.getElementById("rb-access-key-hint").textContent = cfg.has_access_key_id
      ? tr("backup.remote.configured_hint", "已设置：{m}（留空保持不变）").replace("{m}", cfg.access_key_id_masked)
      : tr("backup.remote.not_set_hint", "未设置");
    document.getElementById("rb-secret-key-hint").textContent = cfg.has_secret_access_key
      ? tr("backup.remote.configured_hint", "已设置：{m}（留空保持不变）").replace("{m}", cfg.secret_access_key_masked)
      : tr("backup.remote.not_set_hint", "未设置");
    document.getElementById("rb-passphrase-hint").textContent = cfg.has_passphrase
      ? tr("backup.remote.pass_set_hint", "已设置口令（上传将使用 AES-256-GCM 加密，留空保持不变）")
      : tr("backup.remote.pass_unset_hint", "未设置口令（上传为明文 ZIP，建议设置口令）");
    document.getElementById("btn-rb-clear-pass").classList.toggle("hidden", !cfg.has_passphrase);

    const last = cfg.last_backup || {};
    bar.classList.remove("is-error");
    badge.className = "badge";
    if (last.status === "ok") {
      badge.classList.add("badge-ok");
      badge.textContent = tr("backup.remote.status_ok", "备份成功");
      const encLabel = last.last_encrypted
        ? tr("backup.remote.enc_yes", "已加密")
        : tr("backup.remote.enc_no", "未加密");
      bar.textContent = tr("backup.remote.status_bar_ok", "上次备份：{time} · 大小：{size} · {enc} · 清理旧份：{pruned}")
        .replace("{time}", last.last_at || "-")
        .replace("{size}", fmtBytes(last.last_size || 0))
        .replace("{enc}", encLabel)
        .replace("{pruned}", String(last.last_pruned || 0));
    } else if (last.status === "failed") {
      badge.classList.add("badge-err");
      badge.textContent = tr("backup.remote.status_failed", "备份失败");
      bar.classList.add("is-error");
      bar.textContent = tr("backup.remote.status_bar_failed", "上次备份失败（{time}）：{err}")
        .replace("{time}", last.last_at || "-")
        .replace("{err}", fmtRemoteErrCode(last.error_code));
    } else {
      badge.classList.add("badge-muted");
      badge.textContent = tr("backup.remote.status_none", "未备份");
      bar.textContent = tr("backup.remote.status_bar_never", "尚未执行过远程备份");
    }
  }

  async function loadRemoteBackupList(isConfigured) {
    const listEl = document.getElementById("rb-list");
    if (!listEl) return;
    if (isConfigured === false) {
      listEl.innerHTML = `<div class="muted small">${esc(tr("backup.remote.list_not_configured", "请先配置并保存远程存储参数"))}</div>`;
      return;
    }
    try {
      const data = await api("/api/backup/remote/list");
      const items = data.items || [];
      if (!items.length) {
        listEl.innerHTML = `<div class="muted small">${esc(tr("backup.remote.list_empty", "暂无远程备份"))}</div>`;
        return;
      }
      listEl.innerHTML = items.map((item) => {
        const encBadge = item.encrypted
          ? `<span class="badge badge-info">${esc(tr("backup.remote.enc_yes", "已加密"))}</span>`
          : `<span class="badge badge-muted">${esc(tr("backup.remote.enc_no", "未加密"))}</span>`;
        const meta = `${fmtBytes(item.size || 0)} · ${item.last_modified || "-"}`;
        return `
          <div class="rb-item">
            <div class="rb-item-main">
              <div class="rb-item-name">
                <span>${esc(item.filename)}</span>
                ${encBadge}
              </div>
              <div class="rb-item-meta muted small">${esc(meta)}</div>
            </div>
            <div class="rb-item-actions">
              <button type="button" class="btn btn-secondary btn-sm btn-rb-restore" data-key="${esc(item.key)}" data-name="${esc(item.filename)}">${esc(tr("backup.remote.restore_btn", "恢复此备份"))}</button>
            </div>
          </div>`;
      }).join("");
      listEl.querySelectorAll(".btn-rb-restore").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const key = btn.getAttribute("data-key");
          const name = btn.getAttribute("data-name") || key;
          const promptMsg = tr("backup.remote.confirm_restore", "危险操作：确认从远程备份「{name}」恢复全部数据？").replace("{name}", name);
          if (!confirm(promptMsg)) return;
          btn.disabled = true;
          try {
            const res = await api("/api/backup/remote/restore", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ key }),
            });
            showToast(formatBackendMsg(res.message_code, res.message_params, tr("toast.backup_restored").replace("{c}", res.restored_cookies).replace("{e}", res.restored_exports)));
            await loadStorage();
            await checkAuthAndBoot().catch(() => {});
          } catch (err) {
            showToast(err.message, "err");
          } finally {
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      listEl.innerHTML = `<div class="rb-status-bar is-error small">${esc(err.message)}</div>`;
    }
  }

  async function loadRemoteBackup() {
    if (!document.getElementById("remote-backup-card")) return;
    const cfg = await api("/api/backup/remote/config");
    renderRemoteBackupState(cfg);
    await loadRemoteBackupList(cfg.is_configured);
  }

  const formRemoteBackup = document.getElementById("form-remote-backup");
  if (formRemoteBackup) {
    formRemoteBackup.addEventListener("submit", async (e) => {
      e.preventDefault();
      const saveBtn = document.getElementById("btn-rb-save");
      saveBtn.disabled = true;
      const body = {
        enabled: document.getElementById("rb-enabled").checked,
        endpoint: document.getElementById("rb-endpoint").value.trim(),
        region: document.getElementById("rb-region").value.trim() || "auto",
        bucket: document.getElementById("rb-bucket").value.trim(),
        prefix: document.getElementById("rb-prefix").value.trim(),
        retain_count: parseInt(document.getElementById("rb-retain").value, 10) || 7,
        interval_hours: parseInt(document.getElementById("rb-interval").value, 10) || 24,
        test_connection: true,
      };
      const ak = document.getElementById("rb-access-key").value.trim();
      const sk = document.getElementById("rb-secret-key").value.trim();
      const pp = document.getElementById("rb-passphrase").value;
      if (ak) body.access_key_id = ak;
      if (sk) body.secret_access_key = sk;
      if (pp) body.passphrase = pp;
      try {
        const res = await api("/api/backup/remote/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        renderRemoteBackupState(res);
        showToast(res.tested
          ? tr("backup.remote.saved_toast", "远程备份配置已保存并通过连通性测试")
          : tr("backup.remote.saved_untested_toast", "远程备份配置已保存"));
        await loadRemoteBackupList(res.is_configured);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        saveBtn.disabled = false;
      }
    });

    document.getElementById("btn-rb-test").addEventListener("click", async () => {
      const btn = document.getElementById("btn-rb-test");
      btn.disabled = true;
      try {
        const res = await api("/api/backup/remote/test", { method: "POST" });
        showToast(tr("backup.remote.test_ok_toast", "连接测试成功：{bucket}").replace("{bucket}", res.bucket || ""));
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btn-rb-run").addEventListener("click", async () => {
      const btn = document.getElementById("btn-rb-run");
      btn.disabled = true;
      try {
        const res = await api("/api/backup/remote/run", { method: "POST" });
        showToast(tr("backup.remote.run_ok_toast", "远程备份完成：{filename}（{size}）")
          .replace("{filename}", res.filename)
          .replace("{size}", fmtBytes(res.size || 0)));
        await loadRemoteBackup();
      } catch (err) {
        showToast(err.message, "err");
        await loadRemoteBackup().catch(() => {});
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btn-rb-refresh").addEventListener("click", async () => {
      await loadRemoteBackupList(true);
    });

    document.getElementById("btn-rb-clear-pass").addEventListener("click", async () => {
      if (!confirm(tr("backup.remote.confirm_clear_pass", "确认清除已保存的加密口令？"))) return;
      try {
        const res = await api("/api/backup/remote/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ clear_passphrase: true, test_connection: false }),
        });
        renderRemoteBackupState(res);
        showToast(tr("backup.remote.pass_cleared_toast", "已清除加密口令"));
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  // 推送设置
  document.getElementById("form-notify").addEventListener("submit", async (e) => {
    e.preventDefault();
    const tokenVal = document.getElementById("notify-token").value.trim();
    try {
      await api("/api/notify", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: tokenVal || null,
          chat_id: document.getElementById("notify-chat-id").value.trim(),
          notify_on_summary: document.getElementById("notify-on-summary").checked,
          notify_on_cookie_invalid: document.getElementById("notify-on-cookie-invalid").checked,
          notify_on_failure: document.getElementById("notify-on-failure").checked,
        }),
      });
      showToast(tr("toast.notify_saved"));
      await loadNotify();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-notify-test").addEventListener("click", async () => {
    try {
      const res = await api("/api/notify/test", { method: "POST" });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 日志
  document.getElementById("btn-log-refresh").addEventListener("click", () => loadLogs());

  // 认证表单
  document.getElementById("form-auth-setup").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pwd = document.getElementById("auth-setup-password").value;
    const confirmPwd = document.getElementById("auth-setup-confirm").value;
    const errEl = document.getElementById("auth-setup-error");
    if (pwd !== confirmPwd) {
      errEl.textContent = tr("auth.pwd_mismatch", "两次输入的密码不一致");
      errEl.classList.remove("hidden");
      return;
    }
    try {
      await api("/api/auth/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pwd }),
      });
      isAuthenticated = true;
      document.getElementById("form-auth-setup").reset();
      hideAuthOverlay();
      showToast(tr("toast.pwd_set"));
      refreshCurrentPage();
      loadSyncStatus().catch(() => {});
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  document.getElementById("form-auth-login").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pwd = document.getElementById("auth-login-password").value;
    const errEl = document.getElementById("auth-login-error");
    try {
      await api("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pwd }),
      });
      isAuthenticated = true;
      document.getElementById("form-auth-login").reset();
      hideAuthOverlay();
      showToast(tr("toast.login_ok"));
      refreshCurrentPage();
      loadSyncStatus().catch(() => {});
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  document.getElementById("btn-logout").addEventListener("click", async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch (_) {
      // ignore
    }
    isAuthenticated = false;
    showAuthOverlay("login");
  });

  document.getElementById("btn-backfill-start")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/platforms/ai_mode/backfill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_size: 25, delay_seconds: 2.5, cooldown_minutes: 25 }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      await loadBackfillStatus();
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("btn-backfill-stop")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/platforms/ai_mode/backfill/stop", { method: "POST" });
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      await loadBackfillStatus();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  async function loadCliCenter() {
    const [disc, hostsData] = await Promise.all([
      api("/api/cli/discover"),
      api("/api/cli/hosts"),
    ]);
    const summaryEl = document.getElementById("cli-discover-summary");
    if (summaryEl) {
      summaryEl.textContent = tr("cli.local_summary_tpl", "主目录 {h} · 已发现 {t} 个工具 · 共 {s} 个会话文件").replace("{h}", disc.home).replace("{t}", disc.detected_tools).replace("{s}", disc.total_sessions);
    }
    const grid = document.getElementById("cli-tools-grid");
    if (grid) {
      const tools = disc.tools || [];
      grid.innerHTML = tools
        .map((t) => {
          const pname = PLATFORM_NAMES[t.platform] || t.platform;
          const badge = t.detected
            ? `<span class="badge badge-ok">${esc(tr("cli.detected", "已发现"))}</span>`
            : `<span class="badge badge-muted">${esc(tr("cli.not_detected", "未安装/无会话"))}</span>`;
          return `
            <div class="platform-card" style="cursor:default;">
              <div class="platform-card-top">
                <div style="min-width:0; flex:1;">
                  <div class="platform-card-title">${esc(pname)} ${badge}</div>
                  <div class="muted small" style="word-break:break-all;">${esc(t.root_path)}</div>
                </div>
              </div>
              <div class="platform-card-stats" style="margin:10px 0;">
                <div><strong>${t.session_count}</strong><span>${esc(tr("cli.stat_sessions", "会话"))}</span></div>
                <div><strong>${esc(fmtBytes(t.total_bytes))}</strong><span>${esc(tr("cli.stat_size", "体积"))}</span></div>
                <div><strong>${esc((t.latest_mtime || "-").slice(0, 10))}</strong><span>${esc(tr("cli.stat_latest", "最新"))}</span></div>
              </div>
              <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <button type="button" class="btn btn-sm btn-primary btn-cli-import-one" data-cli-platform="${esc(t.platform)}" ${t.detected ? "" : "disabled"}>${esc(tr("cli.btn_import_one", "增量导入"))}</button>
                <button type="button" class="btn btn-sm btn-secondary" data-enter-platform="${esc(t.platform)}">${esc(tr("cli.btn_enter", "进入工作区"))}</button>
              </div>
            </div>
          `;
        })
        .join("");
      grid.querySelectorAll(".btn-cli-import-one").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pid = btn.dataset.cliPlatform;
          btn.disabled = true;
          try {
            const res = await api("/api/cli/import", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ platforms: [pid], device: "local" }),
            });
            showToast(tr("toast.cli_import_one").replace("{p}", PLATFORM_NAMES[pid] || pid).replace("{a}", res.added).replace("{u}", res.updated).replace("{n}", res.unchanged));
            await loadCliCenter();
          } catch (err) {
            showToast(err.message, "err");
          } finally {
            btn.disabled = false;
          }
        });
      });
      grid.querySelectorAll("[data-enter-platform]").forEach((el) => {
        el.addEventListener("click", () => enterPlatform(el.dataset.enterPlatform, "conversations"));
      });
    }

    const tbody = document.getElementById("cli-hosts-body");
    if (tbody) {
      const items = hostsData.items || [];
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">${esc(tr("cli.host_empty", "暂无远程主机"))}</td></tr>`;
      } else {
        tbody.innerHTML = items
          .map((h) => {
            const probeTools = (h.last_probe && h.last_probe.tools) || [];
            const probeCnt = probeTools.reduce((acc, x) => acc + (x.session_count || 0), 0);
            const probeText = h.last_probe_at
              ? tr("cli.host_probe_tpl", "{t} 工具 / {s} 会话").replace("{t}", probeTools.filter((x) => x.detected).length).replace("{s}", probeCnt)
              : tr("cli.host_unprobed", "未探测");
            const syncText = h.last_sync_at
              ? `${badgeForStatus(h.last_sync_status)} <span class="muted small">${esc(h.last_sync_message || h.last_sync_at)}</span>`
              : `<span class="muted small">${esc(tr("cli.host_unsynced", "未同步"))}</span>`;
            return `
              <tr>
                <td><strong>${esc(h.name)}</strong></td>
                <td class="mono">${esc(h.host)}:${esc(h.port)}</td>
                <td>${esc(h.username)}</td>
                <td class="muted small">${esc(h.has_key ? tr("cli.host_key_custom", "已配置") : tr("cli.host_key_default", "默认密钥"))}</td>
                <td class="small">${esc(probeText)}</td>
                <td>${syncText}</td>
                <td>
                  <div class="action-btns">
                    <button type="button" class="btn btn-sm btn-secondary btn-host-edit" data-host-id="${h.id}">${esc(tr("cli.host_btn_edit", "编辑"))}</button>
                    <button type="button" class="btn btn-sm btn-secondary btn-host-probe" data-host-id="${h.id}">${esc(tr("cli.host_btn_probe", "探测"))}</button>
                    <button type="button" class="btn btn-sm btn-primary btn-host-sync" data-host-id="${h.id}">${esc(tr("cli.host_btn_sync", "增量拉取"))}</button>
                    <button type="button" class="btn btn-sm btn-danger btn-host-del" data-host-id="${h.id}">${esc(tr("cli.host_btn_del", "删除"))}</button>
                  </div>
                </td>
              </tr>
            `;
          })
          .join("");
        tbody.querySelectorAll(".btn-host-edit").forEach((btn) => {
          btn.addEventListener("click", () => {
            const h = items.find((x) => String(x.id) === String(btn.dataset.hostId));
            if (!h) return;
            editingHostId = h.id;
            document.getElementById("cli-host-name").value = h.name || "";
            document.getElementById("cli-host-addr").value = h.host || "";
            document.getElementById("cli-host-port").value = String(h.port || 22);
            document.getElementById("cli-host-user").value = h.username || "";
            document.getElementById("cli-host-key").value = "";
            document.getElementById("btn-cli-host-submit").textContent = tr("cli.host_btn_save", "保存修改");
            document.getElementById("btn-cli-host-cancel")?.classList.remove("hidden");
            document.getElementById("form-cli-add-host")?.scrollIntoView({ behavior: "smooth", block: "center" });
          });
        });
        tbody.querySelectorAll(".btn-host-probe").forEach((btn) => {
          btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
              const res = await api(`/api/cli/hosts/${btn.dataset.hostId}/probe`, { method: "POST" });
              const found = (res.probe.tools || []).filter((t) => t.detected);
              showToast(tr("toast.host_probed").replace("{n}", found.length));
              await loadCliCenter();
            } catch (err) {
              showToast(err.message, "err");
            } finally {
              btn.disabled = false;
            }
          });
        });
        tbody.querySelectorAll(".btn-host-sync").forEach((btn) => {
          btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
              const res = await api(`/api/cli/hosts/${btn.dataset.hostId}/sync`, { method: "POST" });
              showToast(formatBackendMsg(res.message_code, res.message_params, res.message || tr("toast.ssh_pull_done")));
              await loadCliCenter();
            } catch (err) {
              showToast(err.message, "err");
            } finally {
              btn.disabled = false;
            }
          });
        });
        tbody.querySelectorAll(".btn-host-del").forEach((btn) => {
          btn.addEventListener("click", async () => {
            if (!confirm(tr("cli.host_confirm_del", "确定删除该远程主机配置？"))) return;
            try {
              await api(`/api/cli/hosts/${btn.dataset.hostId}`, { method: "DELETE" });
              showToast(tr("toast.host_deleted"));
              await loadCliCenter();
            } catch (err) {
              showToast(err.message, "err");
            }
          });
        });
      }
    }
  }

  document.getElementById("btn-cli-rescan")?.addEventListener("click", () => {
    loadCliCenter().then(() => showToast(tr("toast.local_rescanned"))).catch((err) => showToast(err.message, "err"));
  });

  document.getElementById("btn-cli-import-all")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api("/api/cli/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device: "local" }),
      });
      showToast(tr("toast.cli_import_all").replace("{t}", res.total_found).replace("{a}", res.added).replace("{u}", res.updated).replace("{n}", res.unchanged));
      await loadCliCenter();
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  let editingHostId = null;
  function resetCliHostForm() {
    editingHostId = null;
    const form = document.getElementById("form-cli-add-host");
    if (form) form.reset();
    const portEl = document.getElementById("cli-host-port");
    if (portEl) portEl.value = "22";
    const subBtn = document.getElementById("btn-cli-host-submit");
    if (subBtn) subBtn.textContent = tr("cli.host_btn_add", "添加主机");
    document.getElementById("btn-cli-host-cancel")?.classList.add("hidden");
  }

  document.getElementById("btn-cli-host-cancel")?.addEventListener("click", resetCliHostForm);

  document.getElementById("form-cli-add-host")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      name: document.getElementById("cli-host-name").value.trim(),
      host: document.getElementById("cli-host-addr").value.trim(),
      port: Number(document.getElementById("cli-host-port").value || 22),
      username: document.getElementById("cli-host-user").value.trim(),
      key_path: document.getElementById("cli-host-key").value.trim(),
    };
    try {
      if (editingHostId !== null) {
        await api(`/api/cli/hosts/${editingHostId}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        showToast(tr("toast.host_updated"));
      } else {
        await api("/api/cli/hosts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        showToast(tr("toast.host_added"));
      }
      resetCliHostForm();
      await loadCliCenter();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // 定时轮询同步状态（轻量）
  setInterval(() => {
    if (!authEnabled || isAuthenticated) {
      loadSyncStatus().catch(() => {});
      if (WORKSPACE_PAGES.has(currentPage) && currentPlatform === "ai_mode") {
        loadBackfillStatus().catch(() => {});
      }
    }
  }, 4000);

  // 自定义国际化日期选择器（替代原生 input[type="date"]）
  let activeDpInput = null;
  let dpViewYear = new Date().getFullYear();
  let dpViewMonth = new Date().getMonth();
  let dpBackdrop = null;
  let dpPopover = null;

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function fmtDateISO(y, m, d) {
    return `${y}-${pad2(m + 1)}-${pad2(d)}`;
  }

  function parseDateISO(str) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec((str || "").trim());
    if (!m) return null;
    const y = Number(m[1]);
    const mo = Number(m[2]) - 1;
    const d = Number(m[3]);
    if (mo < 0 || mo > 11 || d < 1 || d > 31) return null;
    return { y, m: mo, d };
  }

  function syncDatePickerUI(id) {
    const inp = document.getElementById(id);
    if (!inp) return;
    const wrap = inp.closest(".datepicker-wrap");
    const clr = wrap?.querySelector(".datepicker-clear");
    const hasVal = !!inp.value;
    wrap?.classList.toggle("has-value", hasVal);
    clr?.classList.toggle("hidden", !hasVal);
  }

  function setDatePickerValue(id, val, emit = false) {
    const inp = document.getElementById(id);
    if (!inp) return;
    inp.value = val || "";
    syncDatePickerUI(id);
    if (emit) inp.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function closeDatePicker() {
    activeDpInput = null;
    if (dpBackdrop) { dpBackdrop.remove(); dpBackdrop = null; }
    if (dpPopover) { dpPopover.remove(); dpPopover = null; }
  }

  function positionDatePicker() {
    if (!dpPopover || !activeDpInput || window.innerWidth <= 640) return;
    const rect = activeDpInput.getBoundingClientRect();
    const popW = dpPopover.offsetWidth || 276;
    const popH = dpPopover.offsetHeight || 320;
    let left = rect.left;
    let top = rect.bottom + 6;
    if (left + popW > window.innerWidth - 12) {
      left = Math.max(12, window.innerWidth - popW - 12);
    }
    if (top + popH > window.innerHeight - 12 && rect.top - popH - 6 > 12) {
      top = rect.top - popH - 6;
    }
    dpPopover.style.left = `${Math.max(12, left)}px`;
    dpPopover.style.top = `${Math.max(12, top)}px`;
  }

  function renderDatePicker() {
    if (!dpPopover || !activeDpInput) return;
    const months = tr("dp.months", "1月,2月,3月,4月,5月,6月,7月,8月,9月,10月,11月,12月").split(",");
    const weekdays = tr("dp.weekdays", "一,二,三,四,五,六,日").split(",");
    const titleText = tr("dp.header_tpl", "{y}年 {m}")
      .replace("{y}", String(dpViewYear))
      .replace("{m}", months[dpViewMonth] || String(dpViewMonth + 1));

    const firstDay = new Date(dpViewYear, dpViewMonth, 1);
    const startOffset = (firstDay.getDay() + 6) % 7;
    const daysInMonth = new Date(dpViewYear, dpViewMonth + 1, 0).getDate();
    const prevMonthDays = new Date(dpViewYear, dpViewMonth, 0).getDate();

    const now = new Date();
    const todayStr = fmtDateISO(now.getFullYear(), now.getMonth(), now.getDate());
    const selStr = activeDpInput.value || "";

    const cells = [];
    for (let i = startOffset - 1; i >= 0; i--) {
      const d = prevMonthDays - i;
      const dt = new Date(dpViewYear, dpViewMonth - 1, d);
      cells.push({ y: dt.getFullYear(), m: dt.getMonth(), d, outside: true });
    }
    for (let d = 1; d <= daysInMonth; d++) {
      cells.push({ y: dpViewYear, m: dpViewMonth, d, outside: false });
    }
    while (cells.length % 7 !== 0) {
      const d = cells.length - startOffset - daysInMonth + 1;
      const dt = new Date(dpViewYear, dpViewMonth + 1, d);
      cells.push({ y: dt.getFullYear(), m: dt.getMonth(), d, outside: true });
    }

    dpPopover.innerHTML = `
      <div class="dp-header">
        <button type="button" class="dp-nav" data-dp-nav="-1" title="${esc(tr("dp.prev_month", "上个月"))}" aria-label="${esc(tr("dp.prev_month", "上个月"))}">‹</button>
        <span class="dp-title">${esc(titleText)}</span>
        <button type="button" class="dp-nav" data-dp-nav="1" title="${esc(tr("dp.next_month", "下个月"))}" aria-label="${esc(tr("dp.next_month", "下个月"))}">›</button>
      </div>
      <div class="dp-weekdays">${weekdays.map((w) => `<div class="dp-weekday">${esc(w)}</div>`).join("")}</div>
      <div class="dp-days">
        ${cells.map((c) => {
          const val = fmtDateISO(c.y, c.m, c.d);
          const cls = ["dp-day"];
          if (c.outside) cls.push("outside");
          if (val === todayStr) cls.push("today");
          if (val === selStr) cls.push("selected");
          return `<button type="button" class="${cls.join(" ")}" data-dp-val="${val}">${c.d}</button>`;
        }).join("")}
      </div>
      <div class="dp-footer">
        <button type="button" class="dp-footer-btn" data-dp-act="clear">${esc(tr("dp.clear", "清除"))}</button>
        <button type="button" class="dp-footer-btn primary" data-dp-act="today">${esc(tr("dp.today", "今天"))}</button>
        <button type="button" class="dp-footer-btn" data-dp-act="close">${esc(tr("dp.close", "关闭"))}</button>
      </div>
    `;

    dpPopover.querySelectorAll("[data-dp-nav]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const delta = Number(btn.dataset.dpNav);
        const dt = new Date(dpViewYear, dpViewMonth + delta, 1);
        dpViewYear = dt.getFullYear();
        dpViewMonth = dt.getMonth();
        renderDatePicker();
      });
    });
    dpPopover.querySelectorAll("[data-dp-val]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!activeDpInput) return;
        const id = activeDpInput.id;
        setDatePickerValue(id, btn.dataset.dpVal, true);
        closeDatePicker();
      });
    });
    dpPopover.querySelectorAll("[data-dp-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.dataset.dpAct;
        if (act === "clear" && activeDpInput) {
          setDatePickerValue(activeDpInput.id, "", true);
          closeDatePicker();
        } else if (act === "today" && activeDpInput) {
          setDatePickerValue(activeDpInput.id, todayStr, true);
          closeDatePicker();
        } else {
          closeDatePicker();
        }
      });
    });

    positionDatePicker();
  }

  function openDatePicker(inp) {
    if (!inp) return;
    if (activeDpInput === inp) {
      closeDatePicker();
      return;
    }
    closeDatePicker();
    activeDpInput = inp;
    const parsed = parseDateISO(inp.value);
    const now = new Date();
    dpViewYear = parsed ? parsed.y : now.getFullYear();
    dpViewMonth = parsed ? parsed.m : now.getMonth();

    dpBackdrop = document.createElement("div");
    dpBackdrop.className = "dp-backdrop";
    dpBackdrop.addEventListener("click", closeDatePicker);

    dpPopover = document.createElement("div");
    dpPopover.className = "dp-popover";
    dpPopover.setAttribute("role", "dialog");

    document.body.appendChild(dpBackdrop);
    document.body.appendChild(dpPopover);
    renderDatePicker();
  }

  document.querySelectorAll(".datepicker-input").forEach((inp) => {
    syncDatePickerUI(inp.id);
    inp.addEventListener("click", () => openDatePicker(inp));
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openDatePicker(inp);
      } else if (e.key === "Escape") {
        closeDatePicker();
      }
    });
    inp.addEventListener("change", () => syncDatePickerUI(inp.id));
  });
  document.querySelectorAll("[data-dp-clear]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      setDatePickerValue(btn.dataset.dpClear, "", true);
      closeDatePicker();
    });
  });
  window.addEventListener("resize", positionDatePicker);
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && activeDpInput) closeDatePicker();
  });
  window.addEventListener("gsd:locale-change", () => {
    if (activeDpInput) renderDatePicker();
  });

  // 隐私页与引导页按当前语言动态 fetch 渲染独立 Markdown 文件
  const staticDocCache = {};
  function renderSimpleDocMarkdown(md) {
    const inlineFmt = (s) =>
      esc(s)
        .replace(/\[([^\]]+)\]\((https:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let inUl = false;
    let inOl = false;
    let inCode = false;
    let codeBuf = [];
    const closeLists = () => {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (inUl) { out.push("</ul>"); inUl = false; }
    };
    for (const raw of lines) {
      const trimmed = raw.trim();
      if (trimmed.startsWith("```")) {
        closeLists();
        if (!inCode) {
          inCode = true;
          codeBuf = [];
        } else {
          out.push(`<pre class="code-block"><code>${esc(codeBuf.join("\n"))}</code></pre>`);
          inCode = false;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(raw);
        continue;
      }
      if (!trimmed) {
        closeLists();
        continue;
      }
      const h2 = /^##\s+(.*?)(?:\s+\{#([a-zA-Z0-9_-]+)\})?$/.exec(trimmed);
      if (h2) {
        closeLists();
        const idAttr = h2[2] ? ` id="${esc(h2[2])}"` : "";
        out.push(`<h2${idAttr} style="margin-top:20px;">${inlineFmt(h2[1])}</h2>`);
      } else if (/^###\s+/.test(trimmed)) {
        closeLists();
        out.push(`<h3 style="margin-top:14px;">${inlineFmt(trimmed.replace(/^###\s+/, ""))}</h3>`);
      } else if (/^>\s+/.test(trimmed)) {
        closeLists();
        out.push(`<div class="callout-warn">${inlineFmt(trimmed.replace(/^>\s+/, ""))}</div>`);
      } else if (/^\d+\.\s+/.test(trimmed)) {
        if (inUl && /^\s+\d+\.\s+/.test(raw)) {
          // 嵌套在 ul 内的有序项
        } else if (inUl) {
          out.push("</ul>"); inUl = false;
        }
        if (!inOl) { out.push('<ol class="guide-list">'); inOl = true; }
        out.push(`<li>${inlineFmt(trimmed.replace(/^\d+\.\s+/, ""))}</li>`);
      } else if (/^-\s+/.test(trimmed)) {
        if (!inUl) { out.push('<ul class="guide-list">'); inUl = true; }
        out.push(`<li>${inlineFmt(trimmed.replace(/^-\s+/, ""))}</li>`);
      } else {
        closeLists();
        out.push(`<p class="privacy-lead">${inlineFmt(trimmed)}</p>`);
      }
    }
    if (inCode) {
      out.push(`<pre class="code-block"><code>${esc(codeBuf.join("\n"))}</code></pre>`);
    }
    closeLists();
    return out.join("\n");
  }

  async function loadLocalizedDoc(docName, targetId) {
    const el = document.getElementById(targetId);
    if (!el) return;
    const langCode = window.gsdI18n && window.gsdI18n.getLang() === "en-US" ? "en" : "zh";
    const key = `${docName}.${langCode}`;
    if (!staticDocCache[key]) {
      const res = await fetch(`/static/${key}.md`, { cache: "no-cache" });
      if (!res.ok) throw new Error(`Failed to load ${key}.md (${res.status})`);
      staticDocCache[key] = await res.text();
    }
    el.innerHTML = renderSimpleDocMarkdown(staticDocCache[key]);
  }

  const loadPrivacyDoc = () => loadLocalizedDoc("privacy", "privacy-md-body");
  const loadGuideDoc = () => loadLocalizedDoc("guide", "guide-md-body");

  window.addEventListener("gsd:locale-change", () => {
    if (currentPage === "privacy") loadPrivacyDoc().catch(() => {});
    if (currentPage === "cookie-guide") loadGuideDoc().catch(() => {});
  });

  // GitHub 数据源：工具内授权与收藏列表预览
  function switchGhAuthTab(tabName) {
    const activeTab = tabName === "oauth" ? "oauth" : "pat";
    document.querySelectorAll(".gh-auth-tab").forEach((btn) => {
      const isActive = btn.dataset.ghTab === activeTab;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
    });
    document.getElementById("gh-tab-panel-pat")?.classList.toggle("hidden", activeTab !== "pat");
    document.getElementById("gh-tab-panel-oauth")?.classList.toggle("hidden", activeTab !== "oauth");
  }

  document.querySelectorAll(".gh-auth-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchGhAuthTab(btn.dataset.ghTab));
  });

  async function loadGitHubAuthStatus(accountId) {
    const el = document.getElementById("gh-auth-status");
    if (!el || !accountId) return;
    const d = await api(`/api/github/accounts/${accountId}/auth`);
    el.textContent = d.configured
      ? tr("gh.auth.configured_tpl", "已授权账号：{login}（{mask}）").replace("{login}", d.login || "-").replace("{mask}", d.token_masked || "")
      : tr("gh.auth.unconfigured", "尚未配置 GitHub Token");
  }

  document.getElementById("gh-account-select")?.addEventListener("change", (e) => {
    const id = e.target.value;
    if (id) loadGitHubAuthStatus(id).catch(() => {});
  });

  document.getElementById("form-github-auth")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const idVal = document.getElementById("gh-account-select")?.value || "";
    const token = document.getElementById("gh-token-input")?.value.trim();
    if (!token) return;
    try {
      const body = { token };
      if (idVal) body.account_id = Number(idVal);
      const res = await api("/api/github/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      document.getElementById("gh-token-input").value = "";
      showToast(formatBackendMsg(res.message_code, res.message_params, res.message));
      await loadAccounts();
      const ghSel = document.getElementById("gh-account-select");
      if (ghSel && res.account_id) ghSel.value = String(res.account_id);
      if (res.account_id) await loadGitHubAuthStatus(res.account_id);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  let ghOAuthPollTimer = null;
  function stopGhOAuthPoll() {
    if (ghOAuthPollTimer) {
      clearInterval(ghOAuthPollTimer);
      ghOAuthPollTimer = null;
    }
  }

  document.getElementById("btn-gh-oauth-start")?.addEventListener("click", async () => {
    const id = document.getElementById("gh-account-select")?.value;
    const clientId = document.getElementById("gh-oauth-client-id")?.value.trim() || "";
    const box = document.getElementById("gh-oauth-box");
    if (!id) {
      showToast(tr("accounts.pick_target", "选择目标账号"), "err");
      return;
    }
    stopGhOAuthPoll();
    try {
      const start = await api(`/api/github/accounts/${id}/oauth/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ client_id: clientId }),
      });
      if (box) {
        box.classList.remove("hidden");
        box.innerHTML = tr("gh.oauth.code_tpl", "请打开 {url} 并输入授权码：{code}（授权完成后自动保存）")
          .replace("{url}", `<a href="${esc(start.verification_uri)}" target="_blank" rel="noopener noreferrer">${esc(start.verification_uri)}</a>`)
          .replace("{code}", `<code>${esc(start.user_code)}</code>`);
      }
      const intervalMs = Math.max(4, Number(start.interval || 5)) * 1000;
      ghOAuthPollTimer = setInterval(async () => {
        try {
          const poll = await api(`/api/github/accounts/${id}/oauth/poll`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ client_id: clientId, device_code: start.device_code }),
          });
          if (poll.status === "authorized") {
            stopGhOAuthPoll();
            box?.classList.add("hidden");
            showToast(formatBackendMsg(poll.message_code, poll.message_params, poll.message));
            await loadGitHubAuthStatus(id);
            await loadAccounts();
          }
        } catch (err) {
          stopGhOAuthPoll();
          showToast(err.message, "err");
        }
      }, intervalMs);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-gh-preview-stars")?.addEventListener("click", async () => {
    const id = document.getElementById("gh-account-select")?.value;
    if (!id) {
      showToast(tr("accounts.pick_target", "选择目标账号"), "err");
      return;
    }
    try {
      const d = await api(`/api/github/accounts/${id}/starred`);
      const wrap = document.getElementById("gh-stars-preview");
      const tb = document.getElementById("gh-stars-tbody");
      const statusEl = document.getElementById("gh-auth-status");
      if (statusEl && d.excluded_private > 0) {
        statusEl.textContent += tr("gh.private_excluded_tpl", "（已排除 {n} 个私有仓库）").replace("{n}", d.excluded_private);
      }
      wrap?.classList.remove("hidden");
      if (!d.items?.length) {
        tb.innerHTML = `<tr><td colspan="5" class="empty-cell">${esc(tr("gh.auth.stars_empty", "暂无收藏仓库"))}</td></tr>`;
        return;
      }
      tb.innerHTML = d.items
        .map((r) => {
          let idxBadge = `<span class="badge badge-muted">${esc(tr("gh.index.pending", "待同步"))}</span>`;
          if (r.deepwiki_indexed === true) {
            idxBadge = `<span class="badge badge-ok">${esc(tr("gh.index.yes", "已索引"))}</span>`;
          } else if (r.deepwiki_indexed === false) {
            idxBadge = `<span class="badge badge-warn">${esc(tr("gh.index.no", "未索引"))}</span> <a class="small" href="${esc(r.deepwiki_url)}" target="_blank" rel="noopener noreferrer">${esc(tr("gh.index.manual_link", "手动索引 ↗"))}</a>`;
          }
          return `<tr>
            <td><a href="${esc(r.html_url)}" target="_blank" rel="noopener noreferrer">${esc(r.full_name)}</a></td>
            <td>${idxBadge}</td>
            <td>${esc(r.language || "-")}</td>
            <td>${esc(String(r.stars || 0))}</td>
            <td class="muted small">${esc(r.pushed_at || "-")}</td>
          </tr>`;
        })
        .join("");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // ================= WebDAV Notes 服务端配置 =================
  let lastWebdavCreds = null;

  function showWebdavCreds(creds) {
    lastWebdavCreds = creds;
    const box = document.getElementById("webdav-cred-box");
    if (!box || !creds) return;
    document.getElementById("wd-cred-url").textContent = creds.endpoint_url || "";
    document.getElementById("wd-cred-user").textContent = creds.username || "";
    document.getElementById("wd-cred-pass").textContent = creds.password || "";
    box.classList.remove("hidden");
  }

  async function loadWebdavEndpoints() {
    const tbody = document.getElementById("webdav-endpoints-tbody");
    if (!tbody) return;
    const d = await api("/api/webdav/endpoints");
    const items = d.items || [];
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">${esc(tr("webdav.empty", "暂无 WebDAV Endpoint，请在上方配置目录并创建"))}</td></tr>`;
      return;
    }
    tbody.innerHTML = items
      .map((ep) => {
        const statusBadge = ep.enabled
          ? `<span class="badge badge-ok">${esc(tr("status.enabled", "已启用"))}</span>`
          : `<span class="badge badge-muted">${esc(tr("status.disabled", "已停用"))}</span>`;
        const rwTag = ep.allow_write
          ? tr("webdav.rw", "读写")
          : tr("webdav.ro", "只读");
        const recvLines = [];
        if (ep.last_write_at) recvLines.push(`${esc(tr("webdav.status.last_write", "写入："))}${esc(ep.last_write_at)}`);
        if (ep.last_access_at) recvLines.push(`${esc(tr("webdav.status.last_access", "访问："))}${esc(ep.last_access_at)}`);
        if (!recvLines.length) recvLines.push(esc(tr("webdav.status.waiting", "等待写入")));
        const folders = Array.isArray(ep.folders) ? ep.folders : [];
        const foldersHtml = folders.length
          ? `<div class="muted small" style="margin-top:4px; line-height:1.45;">${folders
              .map((f) => `<div>📁 <code>${esc(f.path)}</code> (${esc(String(f.count))})</div>`)
              .join("")}</div>`
          : `<div class="muted small">${esc(tr("webdav.folders.none", "根目录无文件"))}</div>`;
        return `<tr>
          <td><strong>${esc(ep.account_name)}</strong><div class="muted small">/${esc(ep.slug)}/ · ${esc(rwTag)}</div></td>
          <td><code class="small">${esc(ep.endpoint_url)}</code></td>
          <td><code class="small">${esc(ep.username)}</code></td>
          <td class="small muted" style="word-break:break-all;">${esc(ep.root_dir)}</td>
          <td><strong>${esc(String(ep.note_count || 0))}</strong>${foldersHtml}</td>
          <td>${statusBadge}<div class="muted small" style="margin-top:4px; line-height:1.4;">${recvLines.join("<br/>")}</div></td>
          <td>
            <div class="actions-cell">
              <button type="button" class="btn btn-sm btn-primary" data-wd-act="scan" data-id="${ep.id}">${esc(tr("webdav.btn.rescan", "重新扫描"))}</button>
              <button type="button" class="btn btn-sm btn-secondary" data-wd-act="rotate" data-id="${ep.id}">${esc(tr("webdav.btn.rotate", "重置密码"))}</button>
              <button type="button" class="btn btn-sm btn-secondary" data-wd-act="toggle" data-id="${ep.id}" data-enabled="${ep.enabled ? "1" : "0"}">${esc(ep.enabled ? tr("status.disabled", "停用") : tr("status.enabled", "启用"))}</button>
              <button type="button" class="btn btn-sm btn-danger" data-wd-act="delete" data-id="${ep.id}" data-name="${esc(ep.account_name)}">${esc(tr("accounts.btn.delete", "删除"))}</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  document.getElementById("form-webdav-create")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = document.getElementById("wd-name-input").value.trim();
    const root_dir = document.getElementById("wd-dir-input").value.trim();
    const slug = document.getElementById("wd-slug-input").value.trim();
    const username = document.getElementById("wd-user-input").value.trim();
    const allow_write = !!document.getElementById("wd-write-checkbox").checked;
    if (!name) return;
    try {
      const res = await api("/api/webdav/endpoints", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, root_dir, slug, username, allow_write }),
      });
      e.target.reset();
      document.getElementById("wd-write-checkbox").checked = true;
      showWebdavCreds(res.credentials);
      showToast(tr("webdav.msg.created", "WebDAV Endpoint 已创建，请保存凭证"), "ok");
      await Promise.all([loadWebdavEndpoints(), loadAccounts(), loadOverview(), loadConversations()]);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-wd-cred-close")?.addEventListener("click", () => {
    lastWebdavCreds = null;
    document.getElementById("webdav-cred-box")?.classList.add("hidden");
    ["wd-cred-url", "wd-cred-user", "wd-cred-pass"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.textContent = "";
    });
  });

  document.getElementById("webdav-cred-box")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-wd-copy]");
    if (!btn || !lastWebdavCreds) return;
    const k = btn.dataset.wdCopy;
    const val = k === "url" ? lastWebdavCreds.endpoint_url : (k === "user" ? lastWebdavCreds.username : lastWebdavCreds.password);
    try {
      await navigator.clipboard.writeText(val || "");
      showToast(tr("webdav.msg.copied", "已复制到剪贴板"), "ok");
    } catch (_) {
      showToast(tr("webdav.msg.copy_failed", "复制失败，请手动选择"), "err");
    }
  });

  document.getElementById("webdav-endpoints-tbody")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-wd-act]");
    if (!btn) return;
    const id = btn.dataset.id;
    const act = btn.dataset.wdAct;
    try {
      if (act === "scan") {
        const res = await api(`/api/webdav/endpoints/${id}/scan`, { method: "POST" });
        const sc = res.scan || {};
        showToast(
          tr("webdav.msg.scanned", "扫描完成：共 {total} 条（新增 {added} / 更新 {updated}）")
            .replace("{total}", sc.total ?? 0)
            .replace("{added}", sc.added ?? 0)
            .replace("{updated}", sc.updated ?? 0),
          "ok"
        );
        await Promise.all([loadWebdavEndpoints(), loadAccounts(), loadOverview(), loadConversations()]);
      } else if (act === "rotate") {
        const res = await api(`/api/webdav/endpoints/${id}/rotate`, { method: "POST" });
        showWebdavCreds(res.credentials);
        showToast(tr("webdav.msg.rotated", "密码已重置，请立即保存新密码"), "ok");
        await loadWebdavEndpoints();
      } else if (act === "toggle") {
        const enabled = btn.dataset.enabled !== "1";
        await api(`/api/webdav/endpoints/${id}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        });
        await Promise.all([loadWebdavEndpoints(), loadAccounts(), loadOverview(), loadConversations()]);
      } else if (act === "delete") {
        const name = btn.dataset.name || "";
        if (!confirm(tr("webdav.msg.confirm_delete", "确认删除 WebDAV Endpoint「{name}」？磁盘笔记文件会保留。").replace("{name}", name))) {
          return;
        }
        await api(`/api/webdav/endpoints/${id}`, { method: "DELETE" });
        showToast(tr("webdav.msg.deleted", "已删除 WebDAV Endpoint（磁盘目录已保留）"), "ok");
        await Promise.all([loadWebdavEndpoints(), loadAccounts(), loadOverview(), loadConversations()]);
      }
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // ================= 聚合网址抓取（Web Fetch：三页 + 多账户 + 拖拽排序） =================
  const OFFICIAL_KEY_URLS = {
    jina: "https://jina.ai/api-dashboard/key-manager",
    firecrawl: "https://www.firecrawl.dev/app/api-keys",
    ai_openai: "https://platform.openai.com/api-keys",
    ai_anthropic: "https://platform.claude.com/settings/keys",
    ai_gemini: "https://aistudio.google.com/apikey",
    github_pat: "https://github.com/settings/personal-access-tokens/new",
  };

  function normalizeOfficialUrl(url) {
    return String(url || "").trim().replace(/\/+$/, "").toLowerCase();
  }

  function isWfOfficialEndpoint(type, rawUrl) {
    const spec = WF_TYPE_DEFAULTS[type];
    if (!spec) return false;
    const defUrl = (spec.defaults && (spec.defaults.endpoint || spec.defaults.base_url)) || "";
    if (!defUrl) return true;
    const val = normalizeOfficialUrl(rawUrl);
    if (!val) return true;
    return val === normalizeOfficialUrl(defUrl);
  }

  function updateWfApiKeyLinkVisibility(type) {
    const link = document.getElementById("wf-dyn-api-key-link");
    if (!link) return;
    const urlInput = document.getElementById("wf-dyn-endpoint") || document.getElementById("wf-dyn-base-url");
    const show = !urlInput || isWfOfficialEndpoint(type, urlInput.value);
    link.classList.toggle("hidden", !show);
  }

  const ghPatLinkEl = document.getElementById("gh-pat-help-link");
  if (ghPatLinkEl) ghPatLinkEl.href = OFFICIAL_KEY_URLS.github_pat;

  const WF_TYPE_DEFAULTS = {
    jina: { fields: ["api_key"], required: [], defaults: {} },
    firecrawl: { fields: ["endpoint", "api_key"], required: ["endpoint", "api_key"], defaults: { endpoint: "https://api.firecrawl.dev/v1/scrape" } },
    ai_openai: { fields: ["base_url", "model", "api_key"], required: ["base_url", "model", "api_key"], defaults: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" } },
    ai_anthropic: { fields: ["base_url", "model", "api_key"], required: ["base_url", "model", "api_key"], defaults: { base_url: "https://api.anthropic.com", model: "claude-3-5-haiku-latest" } },
    ai_gemini: { fields: ["base_url", "model", "api_key"], required: ["base_url", "model", "api_key"], defaults: { base_url: "https://generativelanguage.googleapis.com", model: "gemini-2.0-flash" } },
    crawl4ai: { fields: ["endpoint"], required: ["endpoint"], defaults: { endpoint: "http://127.0.0.1:11235/crawl" } },
    scrapling: { fields: [], required: [], defaults: {} },
  };
  let wfAccountsCache = [];
  let wfEditingId = null;
  let wfDragSrcId = null;
  let wfLastBatchResult = null;
  let wfBatchInFlight = false;

  function wfTypeLabel(type) {
    return tr(`wf.type.${type}`, type);
  }

  function wfAttemptStatusLabel(status) {
    if (status === "ok") return tr("wf.attempt.ok", "成功");
    if (status === "gate_rejected") return tr("wf.attempt.gate_rejected", "未通过门禁");
    if (status === "error") return tr("wf.attempt.error", "错误");
    return status || "-";
  }

  function renderWfBatchResult(res) {
    if (!res) return;
    const sumEl = document.getElementById("wf-batch-summary");
    const wrap = document.getElementById("wf-results-wrap");
    const tbody = document.getElementById("wf-results-tbody");
    const summaryText = formatBackendMsg(res.message_code, res.message_params, "");
    if (sumEl) sumEl.textContent = summaryText;
    wrap?.classList.remove("hidden");
    if (tbody) {
      tbody.innerHTML = (res.items || [])
        .map((it) => {
          const trace = (it.attempts || [])
            .map((a) => `${a.account_name || a.provider} (${wfTypeLabel(a.provider)}): ${wfAttemptStatusLabel(a.status)}${a.reason && a.reason !== "ok" ? ` [${a.reason}]` : ""}`)
            .join(" → ");
          const hitCell = it.ok
            ? `<strong>${esc(it.account_name || it.provider || "-")}</strong> <span class="wf-type-badge">${esc(wfTypeLabel(it.provider || ""))}</span>`
            : "-";
          const stBadge = it.ok
            ? `<span class="badge badge-ok">${esc(tr("status.success", "成功"))}</span>`
            : `<span class="badge badge-err">${esc(tr("status.failed", "失败"))}</span>`;
          return `<tr>
            <td class="small" style="word-break:break-all;">${esc(it.url)}</td>
            <td class="small">${hitCell}</td>
            <td>${stBadge}</td>
            <td>${esc(String(it.chars || 0))}</td>
            <td class="muted small" style="overflow-wrap:anywhere;">${esc(trace || it.error || "-")}</td>
          </tr>`;
        })
        .join("");
    }
  }

  function renderWfDynamicFields(type, existing = null) {
    const box = document.getElementById("wf-dynamic-fields");
    if (!box) return;
    const spec = WF_TYPE_DEFAULTS[type] || WF_TYPE_DEFAULTS.jina;
    const fields = spec.fields || [];
    const reqSet = new Set(spec.required || []);
    const defs = spec.defaults || {};
    const isEdit = !!existing;

    if (!fields.length) {
      box.innerHTML = `<div class="muted small wf-field-full">${esc(tr("wf.field.scrapling_note", "本地抓取与 HTML-to-Markdown 清洗，无需 API Key 或外部 Endpoint。"))}</div>`;
      return;
    }

    const parts = [];
    if (fields.includes("endpoint")) {
      const ph = type === "crawl4ai" ? tr("wf.field.crawl4ai_ph", "http://127.0.0.1:11235/crawl") : tr("wf.field.endpoint_ph", "https://api.firecrawl.dev/v1/scrape");
      const val = existing ? (existing.endpoint || "") : (defs.endpoint || "");
      parts.push(`<label class="field">
        <span>${esc(tr("wf.field.endpoint_req", "Endpoint URL（必填）"))}</span>
        <input type="url" id="wf-dyn-endpoint" value="${esc(val)}" placeholder="${esc(ph)}" ${reqSet.has("endpoint") ? "required" : ""} />
      </label>`);
    }
    if (fields.includes("base_url")) {
      const val = existing ? (existing.base_url || "") : (defs.base_url || "");
      parts.push(`<label class="field">
        <span>${esc(tr("wf.field.base_url_req", "Base URL（必填）"))}</span>
        <input type="url" id="wf-dyn-base-url" value="${esc(val)}" placeholder="${esc(defs.base_url || "https://")}" required />
      </label>`);
    }
    if (fields.includes("model")) {
      const val = existing ? (existing.model || "") : (defs.model || "");
      parts.push(`<label class="field">
        <span>${esc(tr("wf.field.model_req", "Model（必填）"))}</span>
        <input type="text" id="wf-dyn-model" value="${esc(val)}" placeholder="${esc(defs.model || "")}" required />
      </label>`);
    }
    if (fields.includes("api_key")) {
      const isReq = reqSet.has("api_key") && !(isEdit && existing.has_api_key);
      const lbl = isEdit && existing.has_api_key
        ? tr("wf.field.api_key_edit_hint", "API Key（留空保持原密钥不变）")
        : (reqSet.has("api_key")
            ? tr("wf.field.api_key_req", "API Key（必填）")
            : tr("wf.field.api_key_opt", "API Key（选填，支持无 Key 使用）"));
      const ph = isEdit && existing.has_api_key
        ? tr("wf.field.api_key_keep_ph", "已配置（留空保持不变）")
        : tr("wf.field.api_key_ph", "输入 API Key");
      const keyUrl = OFFICIAL_KEY_URLS[type] || "";
      const keyLinkHtml = keyUrl
        ? `<a id="wf-dyn-api-key-link" class="key-help-link" href="${esc(keyUrl)}" target="_blank" rel="noopener noreferrer">${esc(tr("wf.field.get_api_key", "获取 API Key ↗"))}</a>`
        : "";
      parts.push(`<div class="field">
        <div class="field-label-row">
          <label for="wf-dyn-api-key">${esc(lbl)}</label>
          ${keyLinkHtml}
        </div>
        <input type="password" id="wf-dyn-api-key" value="" placeholder="${esc(ph)}" autocomplete="off" ${isReq ? "required" : ""} />
      </div>`);
    }
    box.innerHTML = parts.join("");
    const urlInput = document.getElementById("wf-dyn-endpoint") || document.getElementById("wf-dyn-base-url");
    if (urlInput) {
      urlInput.addEventListener("input", () => updateWfApiKeyLinkVisibility(type));
    }
    updateWfApiKeyLinkVisibility(type);
  }

  function resetWfAccountForm() {
    wfEditingId = null;
    const typeSel = document.getElementById("wf-acc-type");
    const nameInp = document.getElementById("wf-acc-name");
    const enChk = document.getElementById("wf-acc-enabled");
    const titleEl = document.getElementById("wf-form-title");
    const subBtn = document.getElementById("btn-wf-acc-submit");
    const cancelBtn = document.getElementById("btn-wf-acc-cancel");
    const lockHint = document.getElementById("wf-type-locked-hint");
    if (typeSel) {
      typeSel.disabled = false;
      if (!typeSel.value) typeSel.value = "jina";
    }
    if (nameInp) nameInp.value = "";
    if (enChk) enChk.checked = true;
    if (titleEl) titleEl.textContent = tr("wf.acc.add_title", "添加 Fetch 账户");
    if (subBtn) subBtn.textContent = tr("wf.acc.add_btn", "添加账户");
    if (cancelBtn) cancelBtn.classList.add("hidden");
    if (lockHint) lockHint.classList.add("hidden");
    renderWfDynamicFields(typeSel ? typeSel.value : "jina", null);
  }

  function enterWfEditMode(acc) {
    wfEditingId = acc.id;
    const typeSel = document.getElementById("wf-acc-type");
    const nameInp = document.getElementById("wf-acc-name");
    const enChk = document.getElementById("wf-acc-enabled");
    const titleEl = document.getElementById("wf-form-title");
    const subBtn = document.getElementById("btn-wf-acc-submit");
    const cancelBtn = document.getElementById("btn-wf-acc-cancel");
    const lockHint = document.getElementById("wf-type-locked-hint");
    if (typeSel) {
      typeSel.value = acc.type;
      typeSel.disabled = true;
    }
    if (nameInp) nameInp.value = acc.name || "";
    if (enChk) enChk.checked = !!acc.enabled;
    if (titleEl) titleEl.textContent = tr("wf.acc.edit_title", "编辑 Fetch 账户");
    if (subBtn) subBtn.textContent = tr("wf.acc.save_btn", "保存修改");
    if (cancelBtn) cancelBtn.classList.remove("hidden");
    if (lockHint) lockHint.classList.remove("hidden");
    renderWfDynamicFields(acc.type, acc);
    document.getElementById("form-wf-account")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function buildWfAccountSummary(acc) {
    const bits = [];
    if (acc.endpoint) bits.push(acc.endpoint);
    if (acc.base_url) bits.push(acc.base_url);
    if (acc.model) bits.push(acc.model);
    if (acc.type === "scrapling") {
      bits.push(tr("wf.summary.local", "本地抓取/清洗"));
    } else if (acc.has_api_key) {
      bits.push(`${tr("wf.summary.key_set", "密钥已配置")} (${acc.api_key_masked})`);
    } else if (acc.type === "jina") {
      bits.push(tr("wf.summary.no_key", "无 Key 模式"));
    }
    return bits.join(" · ") || "-";
  }

  function renderWfAccountsTable(items) {
    const tbody = document.getElementById("wf-accounts-tbody");
    const cntEl = document.getElementById("wf-accounts-count");
    if (cntEl) {
      const enabledCount = items.filter((a) => a.enabled).length;
      cntEl.textContent = tr("wf.list.count_tpl", "共 {total} 个 · 已启用 {enabled} 个")
        .replace("{total}", String(items.length))
        .replace("{enabled}", String(enabledCount));
    }
    if (!tbody) return;
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(tr("wf.list.empty", "暂无 Fetch 账户，请先在上方添加"))}</td></tr>`;
      return;
    }
    tbody.innerHTML = items
      .map((acc, idx) => {
        const isFirst = idx === 0;
        const isLast = idx === items.length - 1;
        const stLabel = acc.enabled ? tr("status.enabled", "已启用") : tr("status.disabled", "已停用");
        const stCls = acc.enabled ? "btn-secondary" : "btn-primary";
        return `<tr class="wf-account-row" draggable="true" data-wf-id="${esc(acc.id)}">
          <td>
            <div class="wf-priority-cell">
              <span class="wf-drag-handle" title="${esc(tr("wf.drag_title", "拖拽调整优先级"))}" aria-hidden="true">⋮⋮</span>
              <span class="wf-order-badge">#${idx + 1}</span>
              <span class="wf-order-btns">
                <button type="button" class="btn btn-sm btn-secondary" data-wf-act="up" data-id="${esc(acc.id)}" title="${esc(tr("wf.btn.move_up", "上移"))}" aria-label="${esc(tr("wf.btn.move_up", "上移"))}" ${isFirst ? "disabled" : ""}>↑</button>
                <button type="button" class="btn btn-sm btn-secondary" data-wf-act="down" data-id="${esc(acc.id)}" title="${esc(tr("wf.btn.move_down", "下移"))}" aria-label="${esc(tr("wf.btn.move_down", "下移"))}" ${isLast ? "disabled" : ""}>↓</button>
              </span>
            </div>
          </td>
          <td><strong>${esc(acc.name)}</strong></td>
          <td><span class="wf-type-badge">${esc(wfTypeLabel(acc.type))}</span></td>
          <td><button type="button" class="btn btn-sm ${stCls}" data-wf-act="toggle" data-id="${esc(acc.id)}" data-enabled="${acc.enabled ? "1" : "0"}">${esc(stLabel)}</button></td>
          <td class="muted small wf-summary-cell">${esc(buildWfAccountSummary(acc))}</td>
          <td>
            <div class="actions-cell">
              <button type="button" class="btn btn-sm btn-secondary" data-wf-act="edit" data-id="${esc(acc.id)}">${esc(tr("wf.btn.edit", "编辑"))}</button>
              <button type="button" class="btn btn-sm btn-danger" data-wf-act="delete" data-id="${esc(acc.id)}" data-name="${esc(acc.name)}">${esc(tr("accounts.btn.delete", "删除"))}</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  async function loadWfAccounts() {
    const d = await api("/api/web-fetch/accounts");
    wfAccountsCache = d.items || [];
    renderWfAccountsTable(wfAccountsCache);
    if (!wfEditingId) {
      renderWfDynamicFields(document.getElementById("wf-acc-type")?.value || "jina", null);
    }
  }

  async function commitWfReorder(newOrderItems) {
    const prev = wfAccountsCache.slice();
    wfAccountsCache = newOrderItems;
    renderWfAccountsTable(wfAccountsCache);
    try {
      const res = await api("/api/web-fetch/accounts/reorder", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: newOrderItems.map((a) => a.id) }),
      });
      wfAccountsCache = res.items || newOrderItems;
      renderWfAccountsTable(wfAccountsCache);
      showToast(formatBackendMsg(res.message_code, res.message_params, "Order saved"));
    } catch (err) {
      wfAccountsCache = prev;
      renderWfAccountsTable(wfAccountsCache);
      showToast(err.message, "err");
    }
  }

  async function loadWfSyncPage() {
    const d = await api("/api/web-fetch/sync-settings");
    const s = d.settings || {};
    const minEl = document.getElementById("wf-cfg-min-chars");
    const toEl = document.getElementById("wf-cfg-timeout");
    if (minEl) minEl.value = s.min_chars ?? 120;
    if (toEl) toEl.value = s.timeout_seconds ?? 25;

    const chain = d.enabled_order || [];
    const chainEl = document.getElementById("wf-priority-chain");
    const alertEl = document.getElementById("wf-no-enabled-alert");
    const runBtn = document.getElementById("btn-wf-run");
    const hasEnabled = chain.length > 0;
    if (alertEl) alertEl.classList.toggle("hidden", hasEnabled);
    if (runBtn) {
      runBtn.disabled = !hasEnabled || wfBatchInFlight;
      runBtn.textContent = wfBatchInFlight ? tr("wf.running", "抓取中...") : tr("wf.run_btn", "批量抓取并落盘");
    }
    if (chainEl) {
      if (!hasEnabled) {
        chainEl.innerHTML = `<span class="muted small">${esc(tr("wf.sync.no_enabled", "当前没有已启用的 Fetch 账户"))}</span>`;
      } else {
        chainEl.innerHTML = chain
          .map(
            (item, idx) =>
              `<span class="wf-chain-chip"><span class="wf-order-badge">#${idx + 1}</span> <strong>${esc(item.name)}</strong> <span class="muted small">(${esc(wfTypeLabel(item.type))})</span></span>`
          )
          .join('<span class="wf-chain-arrow" aria-hidden="true">→</span>');
      }
    }
    if (wfLastBatchResult) {
      renderWfBatchResult(wfLastBatchResult);
    }
  }

  document.getElementById("wf-acc-type")?.addEventListener("change", (e) => {
    if (wfEditingId) return;
    renderWfDynamicFields(e.target.value, null);
  });

  document.getElementById("btn-wf-acc-cancel")?.addEventListener("click", () => {
    resetWfAccountForm();
  });

  document.getElementById("btn-wf-goto-accounts")?.addEventListener("click", () => {
    switchPage("accounts");
  });

  document.getElementById("form-wf-account")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const type = document.getElementById("wf-acc-type")?.value || "jina";
    const name = (document.getElementById("wf-acc-name")?.value || "").trim();
    const enabled = !!document.getElementById("wf-acc-enabled")?.checked;
    const spec = WF_TYPE_DEFAULTS[type] || { fields: [] };
    const payload = { name, enabled };
    if (!wfEditingId) payload.type = type;
    // 只提交当前类型声明的字段，绝不提交隐藏/残留字段
    if (spec.fields.includes("endpoint")) {
      payload.endpoint = (document.getElementById("wf-dyn-endpoint")?.value || "").trim();
    }
    if (spec.fields.includes("base_url")) {
      payload.base_url = (document.getElementById("wf-dyn-base-url")?.value || "").trim();
    }
    if (spec.fields.includes("model")) {
      payload.model = (document.getElementById("wf-dyn-model")?.value || "").trim();
    }
    if (spec.fields.includes("api_key")) {
      const k = (document.getElementById("wf-dyn-api-key")?.value || "").trim();
      if (k || !wfEditingId) payload.api_key = k;
    }
    try {
      const res = wfEditingId
        ? await api(`/api/web-fetch/accounts/${encodeURIComponent(wfEditingId)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          })
        : await api("/api/web-fetch/accounts", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
      showToast(formatBackendMsg(res.message_code, res.message_params, "Saved"));
      resetWfAccountForm();
      await loadWfAccounts();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  const wfTbody = document.getElementById("wf-accounts-tbody");
  wfTbody?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-wf-act]");
    if (!btn) return;
    const act = btn.dataset.wfAct;
    const id = btn.dataset.id;
    const idx = wfAccountsCache.findIndex((a) => a.id === id);
    if (idx < 0) return;

    if (act === "edit") {
      enterWfEditMode(wfAccountsCache[idx]);
    } else if (act === "toggle") {
      const nextEn = btn.dataset.enabled !== "1";
      try {
        const res = await api(`/api/web-fetch/accounts/${encodeURIComponent(id)}/toggle`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEn }),
        });
        showToast(formatBackendMsg(res.message_code, res.message_params, "Updated"));
        await loadWfAccounts();
      } catch (err) {
        showToast(err.message, "err");
      }
    } else if (act === "delete") {
      const name = btn.dataset.name || "";
      if (!confirm(tr("wf.confirm_delete", "确认删除 Fetch 账户「{name}」？").replace("{name}", name))) return;
      try {
        const res = await api(`/api/web-fetch/accounts/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast(formatBackendMsg(res.message_code, res.message_params, "Deleted"));
        if (wfEditingId === id) resetWfAccountForm();
        await loadWfAccounts();
      } catch (err) {
        showToast(err.message, "err");
      }
    } else if (act === "up" && idx > 0) {
      const next = wfAccountsCache.slice();
      [next[idx - 1], next[idx]] = [next[idx], next[idx - 1]];
      await commitWfReorder(next);
    } else if (act === "down" && idx < wfAccountsCache.length - 1) {
      const next = wfAccountsCache.slice();
      [next[idx], next[idx + 1]] = [next[idx + 1], next[idx]];
      await commitWfReorder(next);
    }
  });

  wfTbody?.addEventListener("dragstart", (e) => {
    const trEl = e.target.closest("tr[data-wf-id]");
    if (!trEl) return;
    wfDragSrcId = trEl.dataset.wfId;
    trEl.classList.add("wf-row-dragging");
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", wfDragSrcId);
    }
  });
  wfTbody?.addEventListener("dragover", (e) => {
    const trEl = e.target.closest("tr[data-wf-id]");
    if (!trEl || !wfDragSrcId) return;
    e.preventDefault();
    wfTbody.querySelectorAll(".wf-row-dragover").forEach((r) => r.classList.remove("wf-row-dragover"));
    if (trEl.dataset.wfId !== wfDragSrcId) trEl.classList.add("wf-row-dragover");
  });
  wfTbody?.addEventListener("drop", async (e) => {
    const trEl = e.target.closest("tr[data-wf-id]");
    wfTbody.querySelectorAll(".wf-row-dragover,.wf-row-dragging").forEach((r) => r.classList.remove("wf-row-dragover", "wf-row-dragging"));
    if (!trEl || !wfDragSrcId) return;
    e.preventDefault();
    const dstId = trEl.dataset.wfId;
    const srcIdx = wfAccountsCache.findIndex((a) => a.id === wfDragSrcId);
    const dstIdx = wfAccountsCache.findIndex((a) => a.id === dstId);
    wfDragSrcId = null;
    if (srcIdx < 0 || dstIdx < 0 || srcIdx === dstIdx) return;
    const next = wfAccountsCache.slice();
    const [moved] = next.splice(srcIdx, 1);
    next.splice(dstIdx, 0, moved);
    await commitWfReorder(next);
  });
  wfTbody?.addEventListener("dragend", () => {
    wfDragSrcId = null;
    wfTbody.querySelectorAll(".wf-row-dragover,.wf-row-dragging").forEach((r) => r.classList.remove("wf-row-dragover", "wf-row-dragging"));
  });

  document.getElementById("form-wf-sync-settings")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const minChars = Number(document.getElementById("wf-cfg-min-chars")?.value || 120);
    const timeoutSeconds = Number(document.getElementById("wf-cfg-timeout")?.value || 25);
    try {
      const res = await api("/api/web-fetch/sync-settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ min_chars: minChars, timeout_seconds: timeoutSeconds }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, "Saved"));
      await loadWfSyncPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("form-wf-batch")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const raw = (document.getElementById("wf-urls-input")?.value || "");
    const urls = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (!urls.length) {
      showToast(tr("msg.wf_urls_required", "请至少输入一个有效 URL"), "err");
      return;
    }
    const btn = document.getElementById("btn-wf-run");
    wfBatchInFlight = true;
    btn.disabled = true;
    btn.textContent = tr("wf.running", "抓取中...");
    try {
      const res = await api("/api/web-fetch/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ urls }),
      });
      wfLastBatchResult = res;
      renderWfBatchResult(res);
      const summaryText = formatBackendMsg(res.message_code, res.message_params, "");
      showToast(summaryText, res.failed > 0 && res.succeeded === 0 ? "err" : "ok");
      await loadOverview().catch(() => {});
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      wfBatchInFlight = false;
      btn.disabled = false;
      btn.textContent = tr("wf.run_btn", "批量抓取并落盘");
      loadWfSyncPage().catch(() => {});
    }
  });

  // ---------------- Fetch 书签导入与探活评估 ----------------
  const BM_PAGE_SIZE = 50;
  let bmCurrentJob = null;
  let bmItemsCache = [];
  let bmFilterStatus = "";
  let bmFilterDrift = false;
  let bmFilterFolder = "__ALL__";
  let bmFilterExisting = "";
  let bmFilterKeyword = "";
  let bmOffset = 0;
  let bmTotalFiltered = 0;
  let bmSelectedIds = new Set();
  let bmSelectionInitializedForJob = null;
  let bmPollTimer = null;
  let bmFloatDismissed = false;

  function bmProbeStatusLabel(status) {
    const map = {
      alive: tr("bm.st.alive", "存活"),
      redirect: tr("bm.st.redirect", "重定向"),
      blocked: tr("bm.st.blocked", "被拦截/需登录"),
      dead: tr("bm.st.dead", "失效"),
      pending: tr("bm.st.pending", "待探活"),
    };
    return map[status] || status || tr("bm.st.pending", "待探活");
  }

  function bmProbeBadgeHtml(status, httpCode = null) {
    const clsMap = {
      alive: "bm-badge-alive",
      redirect: "bm-badge-redirect",
      blocked: "bm-badge-blocked",
      dead: "bm-badge-dead",
      pending: "bm-badge-pending",
    };
    const cls = clsMap[status] || "bm-badge-pending";
    const codeSuffix = httpCode ? ` ${httpCode}` : "";
    return `<span class="bm-badge ${cls}">${esc(bmProbeStatusLabel(status))}${esc(codeSuffix)}</span>`;
  }

  function renderWfProbeBadges(meta) {
    if (!meta) return "";
    const parts = [];
    if (meta.probe_status) parts.push(bmProbeBadgeHtml(meta.probe_status, meta.probe_http_status));
    if (meta.title_drift) parts.push(`<span class="bm-badge bm-badge-drift">${esc(tr("bm.st.drift", "疑似变更"))}</span>`);
    if (meta.bookmark_only) parts.push(`<span class="badge badge-muted">${esc(tr("bm.meta_only_badge", "仅元数据"))}</span>`);
    if (meta.probe_changed && meta.prev_probe_status) {
      parts.push(`<span class="bm-badge bm-badge-changed">${esc(bmProbeStatusLabel(meta.prev_probe_status))} → ${esc(bmProbeStatusLabel(meta.probe_status))}</span>`);
    }
    return parts.join(" ");
  }

  function renderWfConvExtra(meta) {
    if (!meta) return "";
    const lines = [];
    if (meta.folder) lines.push(`<div class="muted small bm-meta-line">📁 ${esc(meta.folder)}${meta.bookmark_year ? ` · ${esc(meta.bookmark_year)}` : ""}</div>`);
    if (meta.final_url && meta.url && meta.final_url !== meta.url) {
      lines.push(`<div class="muted small bm-meta-line">↪ ${esc(meta.final_url)}</div>`);
    }
    if (meta.probe_checked_at) {
      lines.push(`<div class="muted small bm-meta-line">${esc(tr("bm.last_checked_tpl", "探活: {t}").replace("{t}", meta.probe_checked_at))}</div>`);
    }
    return lines.join("");
  }

  function renderWfConvBanner(meta) {
    if (!meta) return "";
    const parts = [];
    if (meta.probe_status) parts.push(bmProbeBadgeHtml(meta.probe_status, meta.probe_http_status));
    if (meta.title_drift) parts.push(`<span class="bm-badge bm-badge-drift">${esc(tr("bm.st.drift", "疑似变更"))}</span>`);
    if (meta.bookmark_only) parts.push(`<span class="badge badge-muted">${esc(tr("bm.meta_only_badge", "仅元数据"))}</span>`);
    if (meta.probe_changed && meta.prev_probe_status) {
      parts.push(`<span class="bm-badge bm-badge-changed">${esc(bmProbeStatusLabel(meta.prev_probe_status))} → ${esc(bmProbeStatusLabel(meta.probe_status))}</span>`);
    }
    const extra = [];
    if (meta.folder) extra.push(`<span>📁 ${esc(meta.folder)}</span>`);
    if (meta.bookmark_year) extra.push(`<span>${esc(meta.bookmark_year)}</span>`);
    if (meta.probe_checked_at) extra.push(`<span>${esc(tr("bm.last_checked_tpl", "探活: {t}").replace("{t}", meta.probe_checked_at))}</span>`);
    if (meta.final_url && meta.url && meta.final_url !== meta.url) {
      extra.push(`<span>${esc(tr("bm.final_url_lbl", "最终地址"))}: <a href="${esc(meta.final_url)}" target="_blank" rel="noopener noreferrer">${esc(meta.final_url)}</a></span>`);
    }
    if (!parts.length && !extra.length) return "";
    return `<div class="bm-detail-banner"><div class="bm-detail-badges">${parts.join(" ")}</div>${extra.length ? `<div class="bm-detail-meta small muted">${extra.join(" · ")}</div>` : ""}</div>`;
  }

  function updateBmSelectedLabel() {
    const el = document.getElementById("bm-selected-count");
    if (el) el.textContent = tr("bm.selected_tpl", "已勾选 {n} 条").replace("{n}", bmSelectedIds.size);
  }

  function renderBmSummaryPills(job) {
    const box = document.getElementById("bm-summary-pills");
    if (!box || !job) return;
    const st = job.stats || {};
    const pills = [
      { key: "all", label: tr("bm.sum.total", "总数"), count: st.total || 0, active: !bmFilterStatus && !bmFilterDrift, cls: "" },
      { key: "alive", label: tr("bm.st.alive", "存活"), count: st.alive || 0, active: bmFilterStatus === "alive" && !bmFilterDrift, cls: "bm-pill-alive" },
      { key: "redirect", label: tr("bm.st.redirect", "重定向"), count: st.redirect || 0, active: bmFilterStatus === "redirect" && !bmFilterDrift, cls: "bm-pill-redirect" },
      { key: "blocked", label: tr("bm.st.blocked", "被拦截/需登录"), count: st.blocked || 0, active: bmFilterStatus === "blocked" && !bmFilterDrift, cls: "bm-pill-blocked" },
      { key: "dead", label: tr("bm.st.dead", "失效"), count: st.dead || 0, active: bmFilterStatus === "dead" && !bmFilterDrift, cls: "bm-pill-dead" },
      { key: "drift", label: tr("bm.st.drift", "疑似变更"), count: st.title_drift || 0, active: bmFilterDrift, cls: "bm-pill-drift" },
    ];
    box.innerHTML = pills
      .map(
        (p) => `<button type="button" class="bm-pill ${p.cls} ${p.active ? "active" : ""}" data-bm-pill="${p.key}">
          <span>${esc(p.label)}</span><strong>${p.count}</strong>
        </button>`
      )
      .join("");
  }

  function renderBmParseMeta(job) {
    const box = document.getElementById("bm-parse-meta");
    if (!box || !job) return;
    box.classList.remove("hidden");
    const msg = tr("bm.parse_summary_tpl", "原始 {raw} 条 · 跳过非 HTTP {skip} 条 · 去重后 {uniq} 条 · 文件内重复 {dup} 条 · 已存在 {exist} 条 · 新增 {n} 条")
      .replace("{raw}", job.total_raw)
      .replace("{skip}", job.skipped_non_http)
      .replace("{uniq}", job.unique_count)
      .replace("{dup}", job.file_duplicates)
      .replace("{exist}", job.existing_duplicates)
      .replace("{n}", job.new_count);
    box.textContent = msg;
    const resumeBtn = document.getElementById("btn-bm-resume-preview");
    if (resumeBtn) resumeBtn.classList.remove("hidden");
  }

  function renderBmFolderOptions(job) {
    const sel = document.getElementById("bm-filter-folder");
    if (!sel || !job) return;
    const cur = bmFilterFolder;
    const opts = [`<option value="__ALL__">${esc(tr("bm.all_folders", "全部文件夹"))} (${job.unique_count})</option>`];
    (job.folders || []).forEach((f) => {
      const val = f.folder || "";
      const label = val || tr("bm.no_folder", "(未分类)");
      opts.push(`<option value="${esc(val)}">${esc(label)} (${f.count})</option>`);
    });
    sel.innerHTML = opts.join("");
    sel.value = [...sel.options].some((o) => o.value === cur) ? cur : "__ALL__";
    bmFilterFolder = sel.value;
  }

  function renderBmPreviewRows(items) {
    const tbody = document.getElementById("bm-preview-tbody");
    const pageCheck = document.getElementById("bm-check-page");
    if (!tbody) return;
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">${esc(tr("bm.empty_items", "当前筛选条件下没有书签"))}</td></tr>`;
      if (pageCheck) pageCheck.checked = false;
      return;
    }
    tbody.innerHTML = items
      .map((it) => {
        const checked = bmSelectedIds.has(it.id);
        const dupBadge = it.is_existing ? ` <span class="badge badge-muted">${esc(tr("bm.existing_dup", "已存在"))}</span>` : "";
        const driftHtml = it.title_drift && it.page_title
          ? `<div class="bm-sub-line bm-drift-line">⚠ ${esc(tr("bm.actual_title_lbl", "实际标题"))}: ${esc(it.page_title)}</div>`
          : "";
        const driftBadge = it.title_drift ? ` <span class="bm-badge bm-badge-drift">${esc(tr("bm.st.drift", "疑似变更"))}</span>` : "";
        const redirectHtml = it.probe_status === "redirect" && it.final_url && it.final_url !== it.url
          ? `<details class="bm-redirect-details"><summary>${esc(tr("bm.view_redirect", "查看新地址"))}</summary><div class="bm-redirect-url">${esc(it.final_url)}</div></details>`
          : "";
        const errHtml = it.probe_status === "dead" && it.probe_error
          ? `<div class="bm-sub-line muted">${esc(it.probe_error)}</div>`
          : "";
        return `
          <tr class="${it.is_existing ? "bm-row-existing" : ""}">
            <td><input type="checkbox" class="bm-row-cb" data-bm-id="${it.id}" ${checked ? "checked" : ""} /></td>
            <td>${bmProbeBadgeHtml(it.probe_status, it.probe_http_status)}${driftBadge}${errHtml}</td>
            <td class="bm-title-cell">
              <div class="bm-item-title">${esc(it.title || it.url)}${dupBadge}</div>
              <div class="muted small bm-item-domain">${esc(it.domain || "")}</div>
              ${redirectHtml}
              ${driftHtml}
            </td>
            <td class="small bm-folder-cell">${esc(it.folder || tr("bm.no_folder", "(未分类)"))}</td>
            <td class="small">${esc(it.add_year || "-")}</td>
          </tr>`;
      })
      .join("");
    if (pageCheck) {
      pageCheck.checked = items.length > 0 && items.every((it) => bmSelectedIds.has(it.id));
    }
    updateBmSelectedLabel();
  }

  function renderBmFloatProgress(job) {
    const el = document.getElementById("bm-progress-float");
    if (!el || !job) return;
    const isProbing = job.status === "probing";
    const isFetching = job.fetch_status === "running";
    if (bmFloatDismissed && !isProbing && !isFetching) {
      el.classList.add("hidden");
      return;
    }
    const st = job.stats || {};
    const total = isFetching ? (job.fetch_total || 0) : (st.total || job.unique_count || 0);
    const done = isFetching ? (job.fetch_done || 0) : (job.probed_count || 0);
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;

    el.classList.remove("hidden");
    const titleEl = document.getElementById("bm-pf-title");
    const barEl = document.getElementById("bm-pf-bar");
    const textEl = document.getElementById("bm-pf-text");
    const countsEl = document.getElementById("bm-pf-counts");
    const stopBtn = document.getElementById("btn-bm-pf-stop");

    if (isFetching) {
      titleEl.textContent = tr("bm.pf_fetching", "书签抓取队列");
      textEl.textContent = `${done} / ${total} (${pct}%) · OK ${job.fetch_ok || 0} · Fail ${job.fetch_failed || 0}`;
      countsEl.innerHTML = "";
    } else {
      titleEl.textContent = isProbing
        ? tr("bm.pf_probing", "书签探活进行中")
        : (job.status === "stopped" ? tr("bm.pf_stopped", "探活已停止") : tr("bm.pf_done", "探活完成"));
      textEl.textContent = `${done} / ${total} (${pct}%)`;
      countsEl.innerHTML = [
        `<span class="bm-badge bm-badge-alive">${esc(tr("bm.st.alive", "存活"))} ${st.alive || 0}</span>`,
        `<span class="bm-badge bm-badge-redirect">${esc(tr("bm.st.redirect", "重定向"))} ${st.redirect || 0}</span>`,
        `<span class="bm-badge bm-badge-blocked">${esc(tr("bm.st.blocked", "被拦截/需登录"))} ${st.blocked || 0}</span>`,
        `<span class="bm-badge bm-badge-dead">${esc(tr("bm.st.dead", "失效"))} ${st.dead || 0}</span>`,
      ].join(" ");
    }
    if (barEl) barEl.style.width = `${pct}%`;
    if (stopBtn) stopBtn.classList.toggle("hidden", !(isProbing || isFetching));
  }

  async function initDefaultSelectionForJob(job) {
    if (!job || bmSelectionInitializedForJob === job.id) return;
    if (job.status === "probed" || job.status === "stopped" || job.status === "committed") {
      try {
        const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(job.id)}/selectable-ids?mode=recommended`);
        bmSelectedIds = new Set(res.ids || []);
        bmSelectionInitializedForJob = job.id;
        updateBmSelectedLabel();
      } catch {}
    }
  }

  async function loadBmItems() {
    if (!bmCurrentJob) return;
    const params = new URLSearchParams({
      limit: String(BM_PAGE_SIZE),
      offset: String(bmOffset),
    });
    if (bmFilterStatus) params.set("status", bmFilterStatus);
    if (bmFilterDrift) params.set("drift", "true");
    if (bmFilterFolder && bmFilterFolder !== "__ALL__") params.set("folder", bmFilterFolder);
    if (bmFilterExisting) params.set("existing", bmFilterExisting);
    if (bmFilterKeyword.trim()) params.set("keyword", bmFilterKeyword.trim());

    const data = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(bmCurrentJob.id)}/items?${params.toString()}`);
    bmItemsCache = data.items || [];
    bmTotalFiltered = Number(data.total || 0);
    renderBmPreviewRows(bmItemsCache);
    const pager = document.getElementById("bm-pager-info");
    if (pager) {
      const start = bmTotalFiltered ? bmOffset + 1 : 0;
      const end = Math.min(bmOffset + bmItemsCache.length, bmTotalFiltered);
      pager.textContent = tr("bm.pager_tpl", "显示 {s}-{e} / 共 {t} 条").replace("{s}", start).replace("{e}", end).replace("{t}", bmTotalFiltered);
    }
    const prevBtn = document.getElementById("btn-bm-prev");
    const nextBtn = document.getElementById("btn-bm-next");
    if (prevBtn) prevBtn.disabled = bmOffset <= 0;
    if (nextBtn) nextBtn.disabled = (bmOffset + bmItemsCache.length) >= bmTotalFiltered;
  }

  async function applyBmJob(job, { showPreview = false, refreshItems = true } = {}) {
    if (!job) return;
    bmCurrentJob = job;
    renderBmParseMeta(job);
    renderBmSummaryPills(job);
    renderBmFolderOptions(job);
    renderBmFloatProgress(job);

    const previewSub = document.getElementById("bm-preview-subtitle");
    if (previewSub) {
      previewSub.textContent = `${job.filename || "bookmarks.html"} · ${tr("bm.probed_tpl", "已探活 {d}/{t}").replace("{d}", job.probed_count || 0).replace("{t}", job.unique_count || 0)}`;
    }
    const probing = job.status === "probing";
    document.getElementById("btn-bm-probe-start")?.classList.toggle("hidden", probing);
    document.getElementById("btn-bm-probe-stop")?.classList.toggle("hidden", !probing);
    if (showPreview) {
      document.getElementById("bm-preview-card")?.classList.remove("hidden");
    }

    await initDefaultSelectionForJob(job);
    if (refreshItems && !document.getElementById("bm-preview-card")?.classList.contains("hidden")) {
      await loadBmItems().catch(() => {});
    }

    if (probing || job.fetch_status === "running") {
      startBmPolling(job.id);
    } else {
      stopBmPolling();
    }
  }

  function stopBmPolling() {
    if (bmPollTimer) {
      clearInterval(bmPollTimer);
      bmPollTimer = null;
    }
  }

  function startBmPolling(jobId) {
    if (bmPollTimer) return;
    bmPollTimer = setInterval(async () => {
      try {
        const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(jobId)}`);
        const job = res.job;
        if (!job) {
          stopBmPolling();
          return;
        }
        const wasProbing = bmCurrentJob?.status === "probing";
        const wasFetching = bmCurrentJob?.fetch_status === "running";
        bmCurrentJob = job;
        renderBmParseMeta(job);
        renderBmSummaryPills(job);
        renderBmFolderOptions(job);
        renderBmFloatProgress(job);
        const previewSub = document.getElementById("bm-preview-subtitle");
        if (previewSub) {
          previewSub.textContent = `${job.filename || "bookmarks.html"} · ${tr("bm.probed_tpl", "已探活 {d}/{t}").replace("{d}", job.probed_count || 0).replace("{t}", job.unique_count || 0)}`;
        }
        document.getElementById("btn-bm-probe-start")?.classList.toggle("hidden", job.status === "probing");
        document.getElementById("btn-bm-probe-stop")?.classList.toggle("hidden", job.status !== "probing");

        if (!document.getElementById("bm-preview-card")?.classList.contains("hidden")) {
          await loadBmItems().catch(() => {});
        }
        if (wasProbing && job.status !== "probing") {
          bmSelectionInitializedForJob = null;
          await initDefaultSelectionForJob(job);
          if (!document.getElementById("bm-preview-card")?.classList.contains("hidden")) {
            await loadBmItems().catch(() => {});
          }
          showToast(tr("bm.probe_finished_toast", "书签探活已结束"));
        }
        if (wasFetching && job.fetch_status !== "running") {
          showToast(tr("bm.fetch_finished_toast", "书签抓取队列已完成"));
          loadOverview().catch(() => {});
        }
        if (job.status !== "probing" && job.fetch_status !== "running") {
          stopBmPolling();
        }
      } catch {
        stopBmPolling();
      }
    }, 1500);
  }

  async function restoreLatestBookmarkJob() {
    try {
      const res = await api("/api/web-fetch/bookmarks/jobs/latest", { skipAuthRedirect: true });
      if (res && res.job) {
        const active = res.job.status === "probing" || res.job.fetch_status === "running";
        await applyBmJob(res.job, { showPreview: false, refreshItems: false });
        if (!active) {
          document.getElementById("bm-progress-float")?.classList.add("hidden");
        }
      }
    } catch {}
  }

  document.getElementById("form-bm-upload")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const inp = document.getElementById("bm-file-input");
    const file = inp?.files?.[0];
    if (!file) {
      showToast(tr("bm.select_file_err", "请先选择书签 HTML 文件"), "err");
      return;
    }
    const conc = Number(document.getElementById("bm-concurrency")?.value || 10);
    const tout = Number(document.getElementById("bm-timeout")?.value || 8);
    const fd = new FormData();
    fd.append("file", file);
    fd.append("concurrency", String(conc));
    fd.append("timeout_seconds", String(tout));
    const btn = document.getElementById("btn-bm-parse");
    btn.disabled = true;
    try {
      const res = await api("/api/web-fetch/bookmarks/parse", { method: "POST", body: fd });
      bmFilterStatus = "";
      bmFilterDrift = false;
      bmFilterFolder = "__ALL__";
      bmFilterExisting = "";
      bmFilterKeyword = "";
      bmOffset = 0;
      bmSelectedIds = new Set();
      bmSelectionInitializedForJob = null;
      bmFloatDismissed = false;
      await applyBmJob(res.job, { showPreview: true, refreshItems: true });
      showToast(formatBackendMsg(res.message_code, res.message_params, tr("bm.parsed_toast", "书签解析完成")));
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-bm-resume-preview")?.addEventListener("click", async () => {
    if (!bmCurrentJob) await restoreLatestBookmarkJob();
    if (!bmCurrentJob) return;
    document.getElementById("bm-preview-card")?.classList.remove("hidden");
    await loadBmItems().catch(() => {});
  });

  document.getElementById("btn-bm-probe-start")?.addEventListener("click", async () => {
    if (!bmCurrentJob) return;
    const conc = Number(document.getElementById("bm-concurrency")?.value || 10);
    const tout = Number(document.getElementById("bm-timeout")?.value || 8);
    bmFloatDismissed = false;
    try {
      const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(bmCurrentJob.id)}/probe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ concurrency: conc, timeout_seconds: tout }),
      });
      await applyBmJob(res.job, { showPreview: true, refreshItems: false });
      showToast(tr("bm.probe_started_toast", "已启动全量探活"));
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  async function triggerBmStop() {
    if (!bmCurrentJob) return;
    try {
      const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(bmCurrentJob.id)}/stop`, { method: "POST" });
      await applyBmJob(res.job, { showPreview: false, refreshItems: true });
      showToast(tr("bm.stop_sent_toast", "已发送停止请求"));
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  document.getElementById("btn-bm-probe-stop")?.addEventListener("click", triggerBmStop);
  document.getElementById("btn-bm-pf-stop")?.addEventListener("click", triggerBmStop);
  document.getElementById("btn-bm-pf-close")?.addEventListener("click", () => {
    bmFloatDismissed = true;
    document.getElementById("bm-progress-float")?.classList.add("hidden");
  });
  document.getElementById("btn-bm-pf-open")?.addEventListener("click", async () => {
    if (currentPlatform !== "web_fetch") {
      document.querySelector('[data-enter-platform="web_fetch"]')?.click();
    }
    if (currentPage !== "sync") {
      document.querySelector('[data-page="sync"]')?.click();
    }
    if (bmCurrentJob) {
      document.getElementById("bm-preview-card")?.classList.remove("hidden");
      await loadBmItems().catch(() => {});
    }
  });

  document.getElementById("bm-summary-pills")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-bm-pill]");
    if (!btn) return;
    const key = btn.dataset.bmPill;
    if (key === "all") {
      bmFilterStatus = "";
      bmFilterDrift = false;
    } else if (key === "drift") {
      bmFilterStatus = "";
      bmFilterDrift = true;
    } else {
      bmFilterStatus = key;
      bmFilterDrift = false;
    }
    bmOffset = 0;
    renderBmSummaryPills(bmCurrentJob);
    loadBmItems().catch(() => {});
  });

  document.getElementById("bm-filter-folder")?.addEventListener("change", (e) => {
    bmFilterFolder = e.target.value;
    bmOffset = 0;
    loadBmItems().catch(() => {});
  });
  document.getElementById("bm-filter-existing")?.addEventListener("change", (e) => {
    bmFilterExisting = e.target.value;
    bmOffset = 0;
    loadBmItems().catch(() => {});
  });
  document.getElementById("btn-bm-search")?.addEventListener("click", () => {
    bmFilterKeyword = document.getElementById("bm-filter-keyword")?.value || "";
    bmOffset = 0;
    loadBmItems().catch(() => {});
  });
  document.getElementById("bm-filter-keyword")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      bmFilterKeyword = e.target.value || "";
      bmOffset = 0;
      loadBmItems().catch(() => {});
    }
  });

  document.getElementById("bm-preview-tbody")?.addEventListener("change", (e) => {
    const cb = e.target.closest(".bm-row-cb");
    if (!cb) return;
    const id = Number(cb.dataset.bmId);
    if (cb.checked) bmSelectedIds.add(id);
    else bmSelectedIds.delete(id);
    updateBmSelectedLabel();
  });

  document.getElementById("bm-check-page")?.addEventListener("change", (e) => {
    const checked = e.target.checked;
    bmItemsCache.forEach((it) => {
      if (checked) bmSelectedIds.add(it.id);
      else bmSelectedIds.delete(it.id);
    });
    renderBmPreviewRows(bmItemsCache);
  });

  document.getElementById("btn-bm-select-folder")?.addEventListener("click", () => {
    bmItemsCache.forEach((it) => {
      if (!it.is_existing) bmSelectedIds.add(it.id);
    });
    renderBmPreviewRows(bmItemsCache);
  });

  document.getElementById("btn-bm-deselect-folder")?.addEventListener("click", () => {
    bmItemsCache.forEach((it) => bmSelectedIds.delete(it.id));
    renderBmPreviewRows(bmItemsCache);
  });

  document.getElementById("btn-bm-select-recommended")?.addEventListener("click", async () => {
    if (!bmCurrentJob) return;
    try {
      const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(bmCurrentJob.id)}/selectable-ids?mode=recommended`);
      bmSelectedIds = new Set(res.ids || []);
      renderBmPreviewRows(bmItemsCache);
      showToast(tr("bm.selected_tpl", "已勾选 {n} 条").replace("{n}", bmSelectedIds.size));
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-bm-prev")?.addEventListener("click", () => {
    bmOffset = Math.max(0, bmOffset - BM_PAGE_SIZE);
    loadBmItems().catch(() => {});
  });
  document.getElementById("btn-bm-next")?.addEventListener("click", () => {
    if (bmOffset + BM_PAGE_SIZE < bmTotalFiltered) {
      bmOffset += BM_PAGE_SIZE;
      loadBmItems().catch(() => {});
    }
  });

  document.getElementById("btn-bm-commit")?.addEventListener("click", async () => {
    if (!bmCurrentJob) return;
    const saveMeta = Boolean(document.getElementById("bm-save-unselected")?.checked);
    const btn = document.getElementById("btn-bm-commit");
    btn.disabled = true;
    bmFloatDismissed = false;
    try {
      const res = await api(`/api/web-fetch/bookmarks/jobs/${encodeURIComponent(bmCurrentJob.id)}/commit`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          selected_ids: Array.from(bmSelectedIds),
          save_unselected_metadata: saveMeta,
        }),
      });
      await applyBmJob(res.job, { showPreview: true, refreshItems: true });
      showToast(formatBackendMsg(res.message_code, res.message_params, tr("bm.committed_toast", "导入已提交")));
      loadOverview().catch(() => {});
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // 浏览页单条 & 批量重新探活
  document.getElementById("btn-conv-reprobe-current")?.addEventListener("click", async () => {
    if (!activeConvId) return;
    const btn = document.getElementById("btn-conv-reprobe-current");
    btn.disabled = true;
    try {
      const res = await api("/api/web-fetch/reprobe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conv_ids: [activeConvId] }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, tr("bm.reprobe_done_toast", "重新探活完成")));
      await Promise.all([viewConversation(activeConvId), loadConversations({ reset: true })]);
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-conv-batch-reprobe")?.addEventListener("click", async () => {
    const ids = Array.from(convSelectedIds);
    if (!ids.length) {
      showToast(tr("bm.reprobe_select_err", "请先勾选要重新探活的条目"), "err");
      return;
    }
    const btn = document.getElementById("btn-conv-batch-reprobe");
    btn.disabled = true;
    try {
      const res = await api("/api/web-fetch/reprobe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conv_ids: ids }),
      });
      showToast(formatBackendMsg(res.message_code, res.message_params, tr("bm.reprobe_done_toast", "重新探活完成")));
      await loadConversations({ reset: true });
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // ==================== Files (MarkItDown) Platform ====================
  let filesAccountsCache = [];
  let filesEditingId = null;
  let filesPendingQueue = [];
  let filesActiveJobId = null;
  let filesLastJob = null;
  let filesPollTimer = null;

  function filesOutcomeLabel(outcome) {
    return tr(`files.outcome.${outcome}`, outcome || "-");
  }

  function filesStatusLabel(status) {
    return tr(`files.status.${status}`, status || "-");
  }

  function filesReasonText(it) {
    if (!it) return "";
    const rc = it.reason_code || it.error_code || "";
    if (rc === "file_already_exists") {
      const name = (it.existing && (it.existing.filename || it.existing.title)) || "";
      return tr("files.reason.already_exists", "内容哈希已存在，已有条目：{name}").replace("{name}", name);
    }
    if (rc === "file_previously_deleted") return tr("files.reason.previously_deleted", "该文件曾被删除，未自动复活，请点击「确认恢复」");
    if (rc === "file_pending_ocr") return tr("files.reason.pending_ocr", "图片 OCR 在第一版暂未启用，已标记待处理并保存原文件");
    if (rc === "file_pending_audio") return tr("files.reason.pending_audio", "音频转写在第一版暂未启用，已标记待处理并保存原文件");
    if (rc === "file_zip_path_traversal") return tr("files.reason.zip_traversal", "安全拒绝：ZIP 含路径穿越条目");
    if (rc === "file_zip_symlink_rejected") return tr("files.reason.zip_symlink", "安全拒绝：ZIP 含符号链接条目");
    if (rc === "file_zip_too_many_files") return tr("files.reason.zip_too_many", "安全拒绝：ZIP 文件数超过上限");
    if (rc === "file_zip_single_too_large") return tr("files.reason.zip_single_large", "安全拒绝：ZIP 单文件大小超过上限");
    if (rc === "file_zip_total_too_large") return tr("files.reason.zip_total_large", "安全拒绝：ZIP 解压总大小超过上限");
    if (rc === "file_zip_corrupt") return tr("files.reason.zip_corrupt", "ZIP 文件损坏无法读取");
    if (rc === "file_too_large") return tr("files.reason.too_large", "超过单文件上传大小上限");
    if (rc === "file_empty_text" || rc === "file_empty_content") return tr("files.reason.empty_text", "转换成功但未提取到文本（空文本）");
    if (rc === "file_zip_empty") return tr("files.reason.zip_empty", "ZIP 内没有可处理的文件");
    return it.error_message || it.message || "";
  }

  function renderFilesAccountsTable(items) {
    const tbody = document.getElementById("files-accounts-tbody");
    const cntEl = document.getElementById("files-accounts-count");
    if (cntEl) cntEl.textContent = `${items.length}`;
    if (!tbody) return;
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(tr("files.acc.empty", "暂无文件库实例，请先创建一个"))}</td></tr>`;
      return;
    }
    tbody.innerHTML = items
      .map((acc) => {
        const stCls = acc.enabled ? "btn-secondary" : "btn-danger";
        const stLbl = acc.enabled ? tr("wf.enabled.on", "已启用") : tr("wf.enabled.off", "已停用");
        return `<tr>
          <td><strong>${esc(acc.name)}</strong></td>
          <td class="muted small">${esc(acc.email || "-")}</td>
          <td><button type="button" class="btn btn-sm ${stCls}" data-files-acc-act="toggle" data-id="${acc.id}" data-enabled="${acc.enabled ? "1" : "0"}">${esc(stLbl)}</button></td>
          <td>${esc(acc.file_count ?? 0)}</td>
          <td class="muted small">${esc(acc.last_sync_at || "-")}</td>
          <td class="actions-cell">
            <button type="button" class="btn btn-sm btn-secondary" data-files-acc-act="edit" data-id="${acc.id}">${esc(tr("wf.btn.edit", "编辑"))}</button>
            <button type="button" class="btn btn-sm btn-danger" data-files-acc-act="delete" data-id="${acc.id}" data-name="${esc(acc.name)}">${esc(tr("accounts.btn.delete", "删除"))}</button>
          </td>
        </tr>`;
      })
      .join("");
  }

  async function loadFilesAccounts() {
    const data = await api("/api/files/accounts");
    filesAccountsCache = data.items || [];
    renderFilesAccountsTable(filesAccountsCache);
    populateFilesTargetSelect();
  }

  function resetFilesAccountForm() {
    filesEditingId = null;
    const nameInp = document.getElementById("files-acc-name");
    const emailInp = document.getElementById("files-acc-email");
    const titleEl = document.getElementById("files-form-title");
    const subBtn = document.getElementById("btn-files-acc-submit");
    const cancelBtn = document.getElementById("btn-files-acc-cancel");
    if (nameInp) nameInp.value = "";
    if (emailInp) emailInp.value = "";
    if (titleEl) titleEl.textContent = tr("files.acc.add_title", "创建文件库实例");
    if (subBtn) subBtn.textContent = tr("files.acc.add_btn", "添加文件库");
    if (cancelBtn) cancelBtn.classList.add("hidden");
  }

  function populateFilesTargetSelect() {
    const sel = document.getElementById("files-target-account");
    if (!sel) return;
    const prev = sel.value;
    if (!filesAccountsCache.length) {
      sel.innerHTML = `<option value="">${esc(tr("files.sync.no_lib", "请先在账户页创建至少一个文件库实例"))}</option>`;
      return;
    }
    sel.innerHTML = filesAccountsCache
      .map((a) => `<option value="${a.id}">${esc(a.name)} (${esc(a.file_count ?? 0)})</option>`)
      .join("");
    if (prev && filesAccountsCache.some((a) => String(a.id) === String(prev))) {
      sel.value = prev;
    }
  }

  function renderFilesPendingQueue() {
    const listEl = document.getElementById("files-selected-list");
    const startBtn = document.getElementById("btn-files-start-upload");
    const clearBtn = document.getElementById("btn-files-clear-queue");
    const hintEl = document.getElementById("files-upload-hint");
    if (!listEl || !startBtn) return;
    if (!filesPendingQueue.length) {
      listEl.classList.add("hidden");
      listEl.innerHTML = "";
      clearBtn?.classList.add("hidden");
      startBtn.disabled = true;
      if (hintEl) hintEl.textContent = "";
      return;
    }
    listEl.classList.remove("hidden");
    clearBtn?.classList.remove("hidden");
    const hasLib = filesAccountsCache.length > 0;
    startBtn.disabled = !hasLib;
    listEl.innerHTML = filesPendingQueue
      .map((f) => `<span class="files-chip" title="${esc(f.name)}">${esc(f.name)} · ${esc(fmtBytes(f.size))}</span>`)
      .join("");
    if (hintEl) {
      hintEl.textContent = tr("files.sync.selected_tpl", "已选择 {n} 个文件").replace("{n}", String(filesPendingQueue.length));
    }
  }

  function renderFilesJob(job) {
    const card = document.getElementById("files-job-status-card");
    if (!card || !job) return;
    filesLastJob = job;
    card.classList.remove("hidden");
    const status = job.status || "running";
    const badge = document.getElementById("files-job-badge");
    if (badge) {
      badge.className = `status-pill ${status}`;
      badge.textContent = tr(`files.job.status.${status}`, status);
    }
    const stopBtn = document.getElementById("btn-files-job-stop");
    if (stopBtn) {
      stopBtn.classList.toggle("hidden", status !== "running");
      stopBtn.disabled = Boolean(job.stop_requested);
      stopBtn.textContent = job.stop_requested ? tr("files.job.stopping", "正在停止...") : tr("files.job.stop_btn", "停止");
    }
    const total = Number(job.total_files || 0);
    const done = Number(job.processed_files || 0);
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : (status === "running" ? 0 : 100);
    const fill = document.getElementById("files-progress-fill");
    if (fill) fill.style.width = `${pct}%`;
    const progText = document.getElementById("files-progress-text");
    if (progText) {
      const curSuffix = job.current_file && status === "running" ? ` · ${job.current_file}` : "";
      progText.textContent = tr("files.job.progress_tpl", "进度 {done} / {total}（{pct}%）{cur}")
        .replace("{done}", String(done))
        .replace("{total}", String(total))
        .replace("{pct}", String(pct))
        .replace("{cur}", curSuffix);
    }
    const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = String(val ?? 0); };
    setTxt("files-cnt-added", job.added_count);
    setTxt("files-cnt-updated", job.updated_count);
    setTxt("files-cnt-skipped", job.skipped_count);
    setTxt("files-cnt-conflict", job.deleted_conflict_count);
    setTxt("files-cnt-failed", job.failed_count);

    const wrap = document.getElementById("files-results-wrap");
    const tbody = document.getElementById("files-results-tbody");
    const results = Array.isArray(job.results) ? job.results : [];
    if (wrap && tbody) {
      if (!results.length) {
        wrap.classList.add("hidden");
        tbody.innerHTML = "";
      } else {
        wrap.classList.remove("hidden");
        tbody.innerHTML = results
          .map((it) => {
            const outcome = it.outcome || "failed";
            const outCls = outcome === "added" || outcome === "updated" ? "success" : outcome === "deleted_conflict" ? "conflict" : outcome === "failed" ? "failed" : "";
            const cstat = it.conversion_status || "";
            const cstatCls = cstat === "success" ? "success" : cstat === "failed" ? "failed" : (cstat === "pending" || cstat === "empty") ? "pending" : "";
            const fname = it.from_zip ? `${it.from_zip} / ${it.filename}` : (it.filename || "-");
            const actions = [];
            const viewId = it.conversation_id || (it.existing && it.existing.id);
            if (viewId && outcome !== "deleted_conflict") {
              actions.push(`<button type="button" class="btn btn-sm btn-secondary" data-files-res-act="view" data-conv-id="${viewId}">${esc(tr("files.btn.view", "查看"))}</button>`);
            }
            if (outcome === "deleted_conflict") {
              if (it.existing_conv_id) {
                actions.push(`<button type="button" class="btn btn-sm btn-primary" data-files-res-act="restore" data-conv-id="${it.existing_conv_id}">${esc(tr("files.btn.restore", "确认恢复"))}</button>`);
              } else if (it.blocklist_id) {
                actions.push(`<button type="button" class="btn btn-sm btn-primary" data-files-res-act="revoke" data-blk-id="${it.blocklist_id}">${esc(tr("files.btn.restore", "确认恢复"))}</button>`);
              }
            }
            return `<tr>
              <td style="word-break:break-all;">${esc(fname)}</td>
              <td><span class="status-pill ${outCls}">${esc(filesOutcomeLabel(outcome))}</span></td>
              <td>${cstat ? `<span class="status-pill ${cstatCls}">${esc(filesStatusLabel(cstat))}</span>` : "-"}</td>
              <td class="muted small" style="word-break:break-word;">${esc(filesReasonText(it) || "-")}</td>
              <td class="actions-cell">${actions.join(" ") || "-"}</td>
            </tr>`;
          })
          .join("");
      }
    }
  }

  function stopFilesPolling() {
    if (filesPollTimer) {
      clearInterval(filesPollTimer);
      filesPollTimer = null;
    }
  }

  function startFilesPolling(jobId) {
    stopFilesPolling();
    filesActiveJobId = jobId;
    filesPollTimer = setInterval(async () => {
      try {
        const res = await api(`/api/files/jobs/${encodeURIComponent(jobId)}`);
        const job = res.job;
        if (!job) return;
        renderFilesJob(job);
        if (job.status !== "running") {
          stopFilesPolling();
          filesActiveJobId = null;
          loadFilesAccounts().catch(() => {});
          loadSyncPage().catch(() => {});
          loadOverview().catch(() => {});
        }
      } catch (_) {
        stopFilesPolling();
      }
    }, 800);
  }

  async function loadFilesSyncPage() {
    await loadFilesAccounts();
    try {
      const cfgData = await api("/api/files/settings");
      const s = cfgData.settings || {};
      const setVal = (id, v) => { const el = document.getElementById(id); if (el && v != null) el.value = String(v); };
      setVal("files-cfg-max-upload", s.max_upload_mb);
      setVal("files-cfg-zip-files", s.zip_max_files);
      setVal("files-cfg-zip-single", s.zip_max_single_mb);
      setVal("files-cfg-zip-total", s.zip_max_total_mb);
    } catch (_) {}
    renderFilesPendingQueue();
    try {
      const latest = await api("/api/files/jobs/latest");
      if (latest.job) {
        renderFilesJob(latest.job);
        if (latest.job.status === "running") {
          startFilesPolling(latest.job.id);
        }
      }
    } catch (_) {}
    await loadSyncHistoryOnly().catch(() => {});
  }

  async function loadSyncHistoryOnly() {
    try {
      const st = await api(`/api/sync/status?platform=${encodeURIComponent(currentPlatform)}`);
      const tbody = document.getElementById("sync-history-body");
      if (!tbody) return;
      const runs = st.history || st.runs || [];
      if (!runs.length) {
        tbody.innerHTML = `<tr><td colspan="12" class="empty-cell">${esc(tr("sync.history.empty", "暂无同步历史"))}</td></tr>`;
        return;
      }
      tbody.innerHTML = runs
        .map((r) => `<tr>
          <td>${r.id}</td>
          <td>${esc(r.account_name || "-")}</td>
          <td>${esc(r.trigger_type || "-")}</td>
          <td><span class="status-pill ${esc(r.status)}">${esc(r.status)}</span></td>
          <td class="muted small">${esc(r.started_at || "-")}</td>
          <td class="muted small">${esc(r.finished_at || "-")}</td>
          <td>${r.total_found ?? 0}</td>
          <td>${r.added_count ?? 0}</td>
          <td>${r.updated_count ?? 0}</td>
          <td>${r.unchanged_count ?? 0}</td>
          <td>${r.failed_count ?? 0}</td>
          <td class="muted small">${esc(r.error_message || "-")}</td>
        </tr>`)
        .join("");
    } catch (_) {}
  }

  document.getElementById("form-files-account")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = (document.getElementById("files-acc-name")?.value || "").trim();
    const email = (document.getElementById("files-acc-email")?.value || "").trim();
    if (!name) return;
    try {
      if (filesEditingId) {
        await api(`/api/files/accounts/${filesEditingId}`, {
          method: "PUT",
          body: JSON.stringify({ name, email }),
        });
        showToast(tr("files.msg.acc_updated", "已更新文件库：{name}").replace("{name}", name), "ok");
      } else {
        await api("/api/files/accounts", {
          method: "POST",
          body: JSON.stringify({ name, email, enabled: true }),
        });
        showToast(tr("files.msg.acc_created", "已创建文件库：{name}").replace("{name}", name), "ok");
      }
      resetFilesAccountForm();
      await loadFilesAccounts();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-files-acc-cancel")?.addEventListener("click", resetFilesAccountForm);

  document.getElementById("files-accounts-tbody")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-files-acc-act]");
    if (!btn) return;
    const act = btn.dataset.filesAccAct;
    const id = Number(btn.dataset.id);
    try {
      if (act === "toggle") {
        const nextEn = btn.dataset.enabled !== "1";
        await api(`/api/files/accounts/${id}`, {
          method: "PUT",
          body: JSON.stringify({ enabled: nextEn }),
        });
        await loadFilesAccounts();
      } else if (act === "edit") {
        const acc = filesAccountsCache.find((a) => a.id === id);
        if (!acc) return;
        filesEditingId = id;
        document.getElementById("files-acc-name").value = acc.name || "";
        document.getElementById("files-acc-email").value = acc.email || "";
        document.getElementById("files-form-title").textContent = tr("files.acc.edit_title", "编辑文件库实例");
        document.getElementById("btn-files-acc-submit").textContent = tr("files.acc.save_btn", "保存修改");
        document.getElementById("btn-files-acc-cancel").classList.remove("hidden");
      } else if (act === "delete") {
        const name = btn.dataset.name || String(id);
        if (!confirm(tr("files.msg.confirm_delete_lib", "确定删除文件库「{name}」及其所有条目吗？引用归零的原文件将被清理。").replace("{name}", name))) return;
        await api(`/api/files/accounts/${id}`, { method: "DELETE" });
        showToast(tr("files.msg.acc_deleted", "已删除文件库：{name}").replace("{name}", name), "ok");
        await loadFilesAccounts();
      }
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-files-goto-accounts")?.addEventListener("click", () => switchPage("accounts"));

  const filesDropzone = document.getElementById("files-dropzone");
  const filesInput = document.getElementById("files-upload-input");
  function appendFilesToQueue(fileList) {
    if (!fileList || !fileList.length) return;
    for (const f of Array.from(fileList)) {
      filesPendingQueue.push(f);
    }
    renderFilesPendingQueue();
  }
  filesDropzone?.addEventListener("click", () => filesInput?.click());
  filesDropzone?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      filesInput?.click();
    }
  });
  filesInput?.addEventListener("change", () => {
    appendFilesToQueue(filesInput.files);
    filesInput.value = "";
  });
  filesDropzone?.addEventListener("dragover", (e) => {
    e.preventDefault();
    filesDropzone.classList.add("dragover");
  });
  filesDropzone?.addEventListener("dragleave", () => filesDropzone.classList.remove("dragover"));
  filesDropzone?.addEventListener("drop", (e) => {
    e.preventDefault();
    filesDropzone.classList.remove("dragover");
    appendFilesToQueue(e.dataTransfer?.files);
  });

  document.getElementById("btn-files-clear-queue")?.addEventListener("click", () => {
    filesPendingQueue = [];
    renderFilesPendingQueue();
  });

  document.getElementById("btn-files-start-upload")?.addEventListener("click", async () => {
    const accId = Number(document.getElementById("files-target-account")?.value || 0);
    if (!accId || !filesPendingQueue.length) return;
    const btn = document.getElementById("btn-files-start-upload");
    btn.disabled = true;
    btn.textContent = tr("files.sync.uploading", "上传中...");
    try {
      const fd = new FormData();
      fd.append("account_id", String(accId));
      for (const f of filesPendingQueue) {
        fd.append("files", f, f.name);
      }
      const resp = await fetch("/api/files/upload", {
        method: "POST",
        body: fd,
        credentials: "same-origin",
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error((data.detail && data.detail.message) || data.detail || `HTTP ${resp.status}`);
      }
      filesPendingQueue = [];
      renderFilesPendingQueue();
      if (data.job) {
        renderFilesJob(data.job);
        if (data.job.status === "running") {
          startFilesPolling(data.job.id);
        } else {
          await loadFilesAccounts().catch(() => {});
          await loadSyncHistoryOnly().catch(() => {});
        }
      }
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.textContent = tr("files.sync.start_btn", "开始上传并转换");
      btn.disabled = !filesPendingQueue.length || !filesAccountsCache.length;
    }
  });

  document.getElementById("btn-files-job-stop")?.addEventListener("click", async () => {
    const jobId = filesActiveJobId || (filesLastJob && filesLastJob.id);
    if (!jobId) return;
    try {
      const res = await api(`/api/files/jobs/${encodeURIComponent(jobId)}/stop`, { method: "POST" });
      if (res.job) renderFilesJob(res.job);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("files-results-tbody")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-files-res-act]");
    if (!btn) return;
    const act = btn.dataset.filesResAct;
    try {
      if (act === "view") {
        const cid = Number(btn.dataset.convId);
        if (cid) {
          switchPage("conversations");
          setTimeout(() => viewConversation(cid).catch(() => {}), 200);
        }
      } else if (act === "restore") {
        const cid = Number(btn.dataset.convId);
        await api(`/api/files/items/${cid}/restore-deleted`, { method: "POST" });
        showToast(tr("files.msg.restored", "已确认恢复该文件"), "ok");
        btn.disabled = true;
      } else if (act === "revoke") {
        const blkId = Number(btn.dataset.blkId);
        await api("/api/files/blocklist/revoke", {
          method: "POST",
          body: JSON.stringify({ blocklist_id: blkId }),
        });
        showToast(tr("files.msg.restored", "已确认恢复该文件"), "ok");
        btn.disabled = true;
      }
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("form-files-settings")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/files/settings", {
        method: "PUT",
        body: JSON.stringify({
          max_upload_mb: Number(document.getElementById("files-cfg-max-upload")?.value || 50),
          zip_max_files: Number(document.getElementById("files-cfg-zip-files")?.value || 200),
          zip_max_single_mb: Number(document.getElementById("files-cfg-zip-single")?.value || 20),
          zip_max_total_mb: Number(document.getElementById("files-cfg-zip-total")?.value || 100),
        }),
      });
      showToast(tr("files.msg.settings_saved", "文件上传与安全配置已保存"), "ok");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // --- Thin Retrieval Layer ---
  let retrievalPollTimer = null;
  let retrievalLastQueryResult = null;
  let retrievalLastStatus = null;

  function retrievalErrText(code, fallback = "") {
    if (code === "retrieval_no_api_key") return tr("retrieval.err.no_api_key", fallback || code);
    if (code === "retrieval_invalid_api_key") return tr("retrieval.err.invalid_api_key", fallback || code);
    if (code === "retrieval_rate_limited") return tr("retrieval.err.rate_limited", fallback || code);
    if (code === "retrieval_rate_limit_aborted") return tr("retrieval.err.rate_limit_aborted", fallback || code);
    if (code === "retrieval_network_error") return tr("retrieval.err.network_error", fallback || code);
    return fallback || code || "";
  }

  function retrievalStatusBadgeClass(status) {
    if (status === "completed" || status === "complete" || status === "configured") return "ok";
    if (status === "running" || status === "waiting" || status === "partial" || status === "pending") return "pending";
    return "failed";
  }

  function renderRetrievalStatus(data) {
    retrievalLastStatus = data;
    const docsEl = document.getElementById("ret-stat-docs");
    const embEl = document.getElementById("ret-stat-embedded");
    const pendEl = document.getElementById("ret-stat-pending");
    const failEl = document.getElementById("ret-stat-failed");
    if (docsEl) docsEl.textContent = `${data.indexed_docs || 0} / ${data.total_docs || 0}`;
    if (embEl) embEl.textContent = String(data.embedded_chunks || 0);
    if (pendEl) pendEl.textContent = String(data.pending_chunks || 0);
    if (failEl) failEl.textContent = String(data.failed_chunks || 0);

    const cfg = data.config || {};
    const compBadge = document.getElementById("retrieval-completeness-badge");
    if (compBadge) {
      if (!cfg.has_api_key) {
        compBadge.className = "status-pill failed";
        compBadge.textContent = tr("retrieval.status.missing_key", "未配置 API Key");
      } else if (data.active_job) {
        const activeSt = data.active_job.status || "running";
        compBadge.className = "status-pill pending";
        compBadge.textContent = activeSt === "waiting"
          ? tr("retrieval.status.waiting", "等待重试")
          : tr("retrieval.status.running", "运行中");
      } else if (data.is_complete) {
        compBadge.className = "status-pill ok";
        compBadge.textContent = tr("retrieval.status.complete", "索引完整");
      } else {
        compBadge.className = "status-pill pending";
        compBadge.textContent = tr("retrieval.status.incomplete", "未完成");
      }
    }

    const cfgBadge = document.getElementById("ret-cfg-summary-badge");
    if (cfgBadge) {
      cfgBadge.className = `status-pill ${cfg.has_api_key ? "ok" : "failed"}`;
      cfgBadge.textContent = cfg.has_api_key
        ? `${tr("retrieval.status.configured", "已配置")} (${cfg.model || ""})`
        : tr("retrieval.status.missing_key", "未配置 API Key");
    }

    const details = document.getElementById("retrieval-config-details");
    if (details && !cfg.has_api_key && !details.dataset.userToggled) {
      details.open = true;
    }

    const modelInput = document.getElementById("ret-cfg-model");
    const dimInput = document.getElementById("ret-cfg-dim");
    const baseInput = document.getElementById("ret-cfg-base-url");
    const batchInput = document.getElementById("ret-cfg-batch-size");
    const intervalInput = document.getElementById("ret-cfg-min-interval");
    const maskEl = document.getElementById("ret-cfg-key-mask");
    if (modelInput && document.activeElement !== modelInput) modelInput.value = cfg.model || "gemini-embedding-001";
    if (dimInput && document.activeElement !== dimInput) dimInput.value = String(cfg.output_dim ?? 768);
    if (baseInput && document.activeElement !== baseInput) baseInput.value = cfg.base_url || "";
    if (batchInput && document.activeElement !== batchInput) batchInput.value = String(cfg.batch_size ?? 20);
    if (intervalInput && document.activeElement !== intervalInput) intervalInput.value = String(cfg.min_batch_interval_seconds ?? 20);
    if (maskEl) maskEl.textContent = cfg.has_api_key ? cfg.api_key_masked : tr("retrieval.cfg.no_key", "未配置");

    const stopBtn = document.getElementById("btn-retrieval-index-stop");
    const incBtn = document.getElementById("btn-retrieval-index-inc");
    const fullBtn = document.getElementById("btn-retrieval-index-full");
    const running = Boolean(data.active_job);
    if (stopBtn) stopBtn.disabled = !running;
    if (incBtn) incBtn.disabled = running;
    if (fullBtn) fullBtn.disabled = running;

    const job = data.active_job || data.latest_job;
    const jobBox = document.getElementById("retrieval-job-box");
    if (jobBox) {
      if (!job) {
        jobBox.classList.add("hidden");
      } else {
        jobBox.classList.remove("hidden");
        const jStatus = document.getElementById("ret-job-status");
        const jText = document.getElementById("ret-job-progress-text");
        const jDetail = document.getElementById("ret-job-detail");
        const jBar = document.getElementById("ret-job-progress-bar");
        const jErr = document.getElementById("ret-job-error");
        const st = job.status || "pending";
        if (jStatus) {
          jStatus.className = `status-pill ${retrievalStatusBadgeClass(st)}`;
          jStatus.textContent = tr(`retrieval.status.${st}`, st);
        }
        const total = Number(job.total_docs || 0);
        const done = Number(job.processed_docs || 0);
        const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : (st === "completed" ? 100 : 0);
        if (jBar) jBar.style.width = `${pct}%`;
        if (jText) {
          jText.textContent = tr("retrieval.job.progress", "文档 {done}/{total} · 已嵌 {emb} · 跳过 {skip} · 失败 {fail}")
            .replace("{done}", String(done))
            .replace("{total}", String(total))
            .replace("{emb}", String(job.embedded_chunks || 0))
            .replace("{skip}", String(job.skipped_chunks || 0))
            .replace("{fail}", String(job.failed_chunks || 0));
        }
        if (jDetail) jDetail.textContent = job.current_doc || "";
        if (jErr) {
          if (st === "waiting") {
            jErr.classList.remove("hidden");
            const retryAt = job.retry_after_at ? ` (${job.retry_after_at})` : "";
            const detail = job.error_message || retrievalErrText(job.error_code, "");
            jErr.textContent = tr("retrieval.job.waiting_retry", "限流退避等待中：{detail}{at}")
              .replace("{detail}", detail)
              .replace("{at}", retryAt);
          } else if (job.error_code || job.error_message) {
            jErr.classList.remove("hidden");
            jErr.textContent = `[${job.error_code || "error"}] ${retrievalErrText(job.error_code, job.error_message)}`;
          } else {
            jErr.classList.add("hidden");
            jErr.textContent = "";
          }
        }
      }
    }

    if (running) {
      if (!retrievalPollTimer) {
        retrievalPollTimer = setInterval(() => {
          if (currentPage === "retrieval") {
            loadRetrievalPage({ silent: true }).catch(() => {});
          } else {
            clearInterval(retrievalPollTimer);
            retrievalPollTimer = null;
          }
        }, 1500);
      }
    } else if (retrievalPollTimer) {
      clearInterval(retrievalPollTimer);
      retrievalPollTimer = null;
    }
  }

  async function loadRetrievalPage(opts = {}) {
    const data = await api("/api/retrieval/status");
    renderRetrievalStatus(data);
    if (!opts.silent && retrievalLastQueryResult) {
      renderRetrievalResults(retrievalLastQueryResult);
    }
  }

  function renderRetrievalResults(res) {
    retrievalLastQueryResult = res;
    const warnEl = document.getElementById("ret-query-warning");
    const metaEl = document.getElementById("ret-query-meta");
    const listEl = document.getElementById("ret-results-list");
    if (!listEl) return;

    if (warnEl) {
      if (res.degraded && res.warning_code) {
        warnEl.classList.remove("hidden");
        const reason = retrievalErrText(res.warning_code, res.warning_message);
        warnEl.textContent = tr("retrieval.results.degraded", "已降级为仅全文检索：{reason}").replace("{reason}", reason);
      } else {
        warnEl.classList.add("hidden");
        warnEl.textContent = "";
      }
    }
    if (metaEl) {
      metaEl.textContent = tr("retrieval.results.meta", "模式：{mode} · 耗时：{ms}ms · 返回 {total} 条（向量候选 {vec} / FTS 候选 {fts}）")
        .replace("{mode}", res.mode_used || res.mode_requested || "hybrid")
        .replace("{ms}", String(res.latency_ms ?? 0))
        .replace("{total}", String(res.total ?? 0))
        .replace("{vec}", String(res.vector_hit_count ?? 0))
        .replace("{fts}", String(res.fts_hit_count ?? 0));
    }

    const items = res.results || [];
    if (!items.length) {
      listEl.innerHTML = `<div class="empty-cell">${esc(tr("retrieval.results.none", "未命中相关片段"))}</div>`;
      return;
    }

    listEl.innerHTML = items
      .map((it) => {
        const plat = esc(it.platform || "");
        const platLabel = esc(tr(`platform.name.${it.platform}`, PLATFORM_NAMES[it.platform] || it.platform || "-"));
        const title = esc(it.title || it.cid || `#${it.conversation_id}`);
        const heading = it.heading ? `<span>${esc(it.heading)}</span>` : "";
        const chunkLbl = esc(tr("retrieval.results.chunk_label", "块 #{idx}").replace("{idx}", String(it.chunk_index ?? 0)));
        const scoreBadges = [
          `<span class="retrieval-score-chip">RRF ${Number(it.rrf_score ?? it.score ?? 0).toFixed(4)}</span>`,
        ];
        if (it.vector_score !== null && it.vector_score !== undefined) {
          scoreBadges.push(`<span class="retrieval-score-chip">VEC ${Number(it.vector_score).toFixed(3)} (#${it.vector_rank})</span>`);
        }
        if (it.fts_rank !== null && it.fts_rank !== undefined) {
          scoreBadges.push(`<span class="retrieval-score-chip">FTS #${it.fts_rank}</span>`);
        }
        const srcUrl = it.source_url || "";
        const srcHtml = srcUrl.startsWith("http://") || srcUrl.startsWith("https://")
          ? `<a class="retrieval-source-link" href="${esc(srcUrl)}" target="_blank" rel="noopener noreferrer">${esc(srcUrl)}</a>`
          : `<span>${esc(it.file_path || srcUrl)}</span>`;
        return `
          <article class="retrieval-result-item">
            <div class="retrieval-result-head">
              <div class="retrieval-result-title">
                <span class="platform-badge ${plat}">${platLabel}</span>
                ${title}
              </div>
              <div class="retrieval-score-badges">${scoreBadges.join("")}</div>
            </div>
            <div class="retrieval-result-meta">
              <span>${chunkLbl}</span>
              ${heading}
              ${srcHtml}
            </div>
            <pre class="retrieval-result-content">${esc(it.content || "")}</pre>
          </article>
        `;
      })
      .join("");
  }

  document.getElementById("retrieval-config-details")?.addEventListener("toggle", (e) => {
    e.currentTarget.dataset.userToggled = "1";
  });

  document.getElementById("btn-retrieval-refresh")?.addEventListener("click", () => {
    loadRetrievalPage().catch((err) => showToast(err.message, "err"));
  });

  document.getElementById("btn-retrieval-index-inc")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/retrieval/index/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "incremental", force_reembed: false }),
      });
      showToast(res.already_running ? tr("retrieval.msg.index_already_running", "已有索引任务正在运行") : tr("retrieval.msg.index_started", "索引任务已启动"), "ok");
      await loadRetrievalPage();
    } catch (err) {
      const code = err.code || "";
      showToast(retrievalErrText(code, err.message), "err");
    }
  });

  document.getElementById("btn-retrieval-index-full")?.addEventListener("click", async () => {
    if (!window.confirm(tr("retrieval.msg.confirm_full", "全量重建将重新计算全部文档块的嵌入向量，是否继续？"))) return;
    try {
      const res = await api("/api/retrieval/index/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "full", force_reembed: true }),
      });
      showToast(res.already_running ? tr("retrieval.msg.index_already_running", "已有索引任务正在运行") : tr("retrieval.msg.index_started", "索引任务已启动"), "ok");
      await loadRetrievalPage();
    } catch (err) {
      showToast(retrievalErrText(err.code || "", err.message), "err");
    }
  });

  document.getElementById("btn-retrieval-index-stop")?.addEventListener("click", async () => {
    try {
      await api("/api/retrieval/index/stop", { method: "POST" });
      showToast(tr("retrieval.msg.stop_requested", "已请求停止索引任务"), "ok");
      await loadRetrievalPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("form-retrieval-config")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fb = document.getElementById("ret-cfg-feedback");
    const apiKeyInput = document.getElementById("ret-cfg-api-key");
    const payload = {
      provider: document.getElementById("ret-cfg-provider")?.value || "gemini",
      model: (document.getElementById("ret-cfg-model")?.value || "").trim(),
      output_dim: Number(document.getElementById("ret-cfg-dim")?.value || 0),
      base_url: (document.getElementById("ret-cfg-base-url")?.value || "").trim(),
      batch_size: Number(document.getElementById("ret-cfg-batch-size")?.value || 20),
      min_batch_interval_seconds: Number(document.getElementById("ret-cfg-min-interval")?.value ?? 20),
    };
    const keyVal = (apiKeyInput?.value || "").trim();
    if (keyVal) payload.api_key = keyVal;
    try {
      await api("/api/retrieval/config", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      if (apiKeyInput) apiKeyInput.value = "";
      if (fb) fb.textContent = tr("retrieval.cfg.saved", "嵌入配置已保存");
      showToast(tr("retrieval.cfg.saved", "嵌入配置已保存"), "ok");
      await loadRetrievalPage();
    } catch (err) {
      if (fb) fb.textContent = err.message;
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-retrieval-test-cfg")?.addEventListener("click", async () => {
    const fb = document.getElementById("ret-cfg-feedback");
    try {
      const res = await api("/api/retrieval/config/test", { method: "POST" });
      const msg = tr("retrieval.cfg.test_ok", "连接测试成功（维度：{dim}）").replace("{dim}", String(res.dim || 0));
      if (fb) fb.textContent = msg;
      showToast(msg, "ok");
    } catch (err) {
      const msg = retrievalErrText(err.code || "", err.message);
      if (fb) fb.textContent = msg;
      showToast(msg, "err");
    }
  });

  document.getElementById("btn-retrieval-clear-key")?.addEventListener("click", async () => {
    if (!window.confirm(tr("retrieval.msg.confirm_clear_key", "确定清除已保存的 Gemini API Key？"))) return;
    try {
      await api("/api/retrieval/config/api-key", { method: "DELETE" });
      showToast(tr("retrieval.cfg.key_cleared", "API Key 已清除"), "ok");
      await loadRetrievalPage();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("form-retrieval-query")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = (document.getElementById("ret-query-input")?.value || "").trim();
    const mode = document.getElementById("ret-query-mode")?.value || "hybrid";
    const platform = document.getElementById("ret-query-platform")?.value || "";
    const topK = Number(document.getElementById("ret-query-topk")?.value || 5);
    const btn = document.getElementById("btn-retrieval-query");
    if (!q) return;
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/retrieval/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: q,
          mode,
          top_k: topK,
          platforms: platform ? [platform] : [],
        }),
      });
      renderRetrievalResults(res);
    } catch (err) {
      const msg = retrievalErrText(err.code || "", err.message);
      const warnEl = document.getElementById("ret-query-warning");
      if (warnEl) {
        warnEl.classList.remove("hidden");
        warnEl.textContent = msg;
      }
      showToast(msg, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  window.addEventListener("gsd:locale-change", () => {
    if (currentPage === "retrieval") {
      if (retrievalLastStatus) renderRetrievalStatus(retrievalLastStatus);
      if (retrievalLastQueryResult) renderRetrievalResults(retrievalLastQueryResult);
    }
    const runBtn = document.getElementById("btn-wf-run");
    if (runBtn) runBtn.textContent = wfBatchInFlight ? tr("wf.running", "抓取中...") : tr("wf.run_btn", "批量抓取并落盘");
    if (wfLastBatchResult) renderWfBatchResult(wfLastBatchResult);
    if (bmCurrentJob) {
      renderBmParseMeta(bmCurrentJob);
      renderBmSummaryPills(bmCurrentJob);
      renderBmFolderOptions(bmCurrentJob);
      renderBmFloatProgress(bmCurrentJob);
      renderBmPreviewRows(bmItemsCache);
    }
    if (currentPlatform === "web_fetch") {
      if (currentPage === "accounts") {
        const cur = wfEditingId ? wfAccountsCache.find((a) => a.id === wfEditingId) : null;
        renderWfDynamicFields(cur ? cur.type : (document.getElementById("wf-acc-type")?.value || "jina"), cur);
        renderWfAccountsTable(wfAccountsCache);
      } else if (currentPage === "sync") {
        loadWfSyncPage().catch(() => {});
      }
    } else if (currentPlatform === "files") {
      if (currentPage === "accounts") {
        renderFilesAccountsTable(filesAccountsCache);
      } else if (currentPage === "sync") {
        populateFilesTargetSelect();
        renderFilesPendingQueue();
        if (filesLastJob) renderFilesJob(filesLastJob);
      }
    }
  });

  // 初始化
  api("/api/version", { skipAuthRedirect: true })
    .then((v) => {
      const verEl = document.getElementById("app-version-label");
      if (verEl) verEl.textContent = tr("common.version_tpl", "版本 v{v}").replace("{v}", v.version);
    })
    .catch(() => {});
  checkAuthAndBoot().catch((err) => showToast(err.message, "err"));
  setTimeout(() => restoreLatestBookmarkJob().catch(() => {}), 800);
})();
