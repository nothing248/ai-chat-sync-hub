/**
 * 前端国际化（i18n）语言包模块。
 * - 默认语言：zh-CN
 * - 支持语言：zh-CN（简体中文）、en-US（English）
 * - 自动应用：data-i18n / data-i18n-title / data-i18n-placeholder
 */
(() => {
  const STORAGE_KEY = "gsd_locale";
  const DEFAULT_LOCALE = "zh-CN";

  const LOCALES = {
    "zh-CN": {
      "brand.sub": "多平台会话同步看板",
      "nav.overview": "总览",
      "nav.search": "全局搜索",
      "nav.group.online": "在线平台",
      "nav.group.local_agent": "本地 Agent",
      "nav.settings": "设置",
      "nav.help": "帮助",
      "nav.cli_hosts": "SSH 主机",
      "nav.storage": "存储与备份",
      "nav.trash": "回收站",
      "nav.notify": "消息推送",
      "nav.logs": "运行日志",
      "nav.guide": "使用引导",
      "nav.privacy": "隐私说明",
      "topbar.account": "账号菜单",
      "topbar.admin": "本地管理员",
      "topbar.logout": "退出登录",
      "page.overview": "总览",
      "page.accounts": "账号管理",
      "page.sync": "同步管理",
      "page.conversations": "会话浏览",
      "page.storage": "存储与备份",
      "page.trash": "回收站",
      "page.notify": "消息推送",
      "page.cookie-guide": "使用引导",
      "page.logs": "运行日志",
      "page.search": "全局搜索",
      "page.cli": "SSH 主机",
      "page.privacy": "隐私说明",
      "status.idle": "空闲",
      "status.running": "同步中",
      "ws.tab.accounts": "账号",
      "ws.tab.sync": "同步",
      "ws.tab.conversations": "会话浏览",
      "ws.action.sync_platform": "同步本平台",
      "overview.stat.accounts": "账号数（启用 / 有效）",
      "overview.stat.conversations": "会话总数",
      "overview.stat.conversations_sub": "本地台账已收录",
      "overview.stat.today": "今日新增 / 变更",
      "overview.stat.today_sub": "按 UTC 日期统计",
      "overview.stat.errors": "异常数",
      "overview.stat.errors_sub": "失效账号 + 今日失败任务",
      "overview.recent.title": "最近同步结果",
      "overview.action.sync_all": "同步全部",
      "overview.action.view_all": "查看全部",
      "lang.card.title": "界面语言",
      "lang.card.desc": "即时切换看板显示语言（保存于本地浏览器）",
      "lang.label": "显示语言",
      "lang.switched": "已切换为简体中文",
      "storage.title": "存储根目录配置",
      "storage.export_zip": "打包导出 ZIP",
      "storage.save_path": "保存路径",
      "storage.tree_title": "目录结构预览",
      "schedule.global.title": "每日定时计划（全局默认）",
      "schedule.global.desc": "未单独配置的账号将继承此默认值；单账号独立开关请在各平台「同步」页设置",
      "schedule.global.enable": "全局默认启用每日自动同步",
      "schedule.global.time": "全局默认执行时间（服务器本地时间 24 小时制）",
      "schedule.global.save": "保存全局默认",
      "schedule.platform.title": "本平台账号定时计划",
      "sync.history.title": "同步历史",
      "backup.title": "全部数据备份与恢复",
      "accounts.add.title": "新增账号",
      "accounts.add.btn": "添加账号",
      "accounts.list.title": "账号列表",
    },
    "en-US": {
      "brand.sub": "Multi-Platform Sync Hub",
      "nav.overview": "Overview",
      "nav.search": "Global Search",
      "nav.group.online": "Online Platforms",
      "nav.group.local_agent": "Local Agents",
      "nav.settings": "Settings",
      "nav.help": "Help",
      "nav.cli_hosts": "SSH Hosts",
      "nav.storage": "Storage & Backup",
      "nav.trash": "Trash",
      "nav.notify": "Notifications",
      "nav.logs": "Logs",
      "nav.guide": "Guide",
      "nav.privacy": "Privacy",
      "topbar.account": "Account Menu",
      "topbar.admin": "Local Admin",
      "topbar.logout": "Sign Out",
      "page.overview": "Overview",
      "page.accounts": "Accounts",
      "page.sync": "Sync",
      "page.conversations": "Conversations",
      "page.storage": "Storage & Backup",
      "page.trash": "Trash",
      "page.notify": "Notifications",
      "page.cookie-guide": "Guide",
      "page.logs": "Logs",
      "page.search": "Global Search",
      "page.cli": "SSH Hosts",
      "page.privacy": "Privacy",
      "status.idle": "Idle",
      "status.running": "Syncing",
      "ws.tab.accounts": "Accounts",
      "ws.tab.sync": "Sync",
      "ws.tab.conversations": "Conversations",
      "ws.action.sync_platform": "Sync Platform",
      "overview.stat.accounts": "Accounts (Enabled / Valid)",
      "overview.stat.conversations": "Conversations",
      "overview.stat.conversations_sub": "Indexed locally",
      "overview.stat.today": "Today Added / Updated",
      "overview.stat.today_sub": "Based on UTC date",
      "overview.stat.errors": "Errors",
      "overview.stat.errors_sub": "Invalid accounts + failed runs",
      "overview.recent.title": "Recent Sync Runs",
      "overview.action.sync_all": "Sync All",
      "overview.action.view_all": "View All",
      "lang.card.title": "Language",
      "lang.card.desc": "Switch dashboard display language (saved locally in browser)",
      "lang.label": "Display Language",
      "lang.switched": "Switched to English",
      "storage.title": "Storage Root Configuration",
      "storage.export_zip": "Export ZIP",
      "storage.save_path": "Save Path",
      "storage.tree_title": "Directory Preview",
      "schedule.global.title": "Daily Schedule (Global Default)",
      "schedule.global.desc": "Accounts without overrides inherit this default; configure per-account schedules in each platform's Sync tab",
      "schedule.global.enable": "Enable daily auto-sync by default",
      "schedule.global.time": "Default run time (server local time, 24h)",
      "schedule.global.save": "Save Default",
      "schedule.platform.title": "Platform Account Schedules",
      "sync.history.title": "Sync History",
      "backup.title": "Full Backup & Restore",
      "accounts.add.title": "Add Account",
      "accounts.add.btn": "Add Account",
      "accounts.list.title": "Accounts",
    },
  };

  function getLang() {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved && LOCALES[saved]) return saved;
    } catch (_) {}
    return DEFAULT_LOCALE;
  }

  function t(key, fallback = "") {
    const lang = getLang();
    const dict = LOCALES[lang] || LOCALES[DEFAULT_LOCALE];
    if (dict && Object.prototype.hasOwnProperty.call(dict, key)) return dict[key];
    const base = LOCALES[DEFAULT_LOCALE];
    if (base && Object.prototype.hasOwnProperty.call(base, key)) return base[key];
    return fallback || key;
  }

  function applyI18n(root = document) {
    root.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (key) el.textContent = t(key, el.textContent);
    });
    root.querySelectorAll("[data-i18n-title]").forEach((el) => {
      const key = el.getAttribute("data-i18n-title");
      if (key) el.setAttribute("title", t(key, el.getAttribute("title") || ""));
    });
    root.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      const key = el.getAttribute("data-i18n-placeholder");
      if (key) el.setAttribute("placeholder", t(key, el.getAttribute("placeholder") || ""));
    });
    document.documentElement.lang = getLang();
    const sel = document.getElementById("lang-select");
    if (sel && sel.value !== getLang()) sel.value = getLang();
  }

  function setLang(lang) {
    const target = LOCALES[lang] ? lang : DEFAULT_LOCALE;
    try {
      localStorage.setItem(STORAGE_KEY, target);
    } catch (_) {}
    applyI18n(document);
    window.dispatchEvent(new CustomEvent("gsd:locale-change", { detail: { locale: target } }));
    return target;
  }

  window.gsdI18n = {
    locales: Object.keys(LOCALES),
    getLang,
    setLang,
    t,
    applyI18n,
    dict: LOCALES,
  };
})();
