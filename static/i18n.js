/**
 * 前端轻量国际化（i18n）语言包预留模块。
 * - 默认语言：zh-CN（与现有界面文案 100% 一致）
 * - 预留语言：en-US（核心导航、顶部栏、工作区与状态文案）
 * - 扩展方式：在 LOCALES 中新增键并在 DOM 元素标记 data-i18n="<key>" 即可。
 */
(() => {
  const STORAGE_KEY = "gsd_locale";
  const DEFAULT_LOCALE = "zh-CN";

  const LOCALES = {
    "zh-CN": {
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
      "status.idle": "空闲",
      "status.running": "同步中",
      "ws.tab.accounts": "账号",
      "ws.tab.sync": "同步",
      "ws.tab.conversations": "会话浏览",
      "ws.action.sync_platform": "同步本平台",
      "overview.action.sync_all": "同步全部",
    },
    "en-US": {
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
      "status.idle": "Idle",
      "status.running": "Syncing",
      "ws.tab.accounts": "Accounts",
      "ws.tab.sync": "Sync",
      "ws.tab.conversations": "Conversations",
      "ws.action.sync_platform": "Sync Platform",
      "overview.action.sync_all": "Sync All",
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
    document.documentElement.lang = getLang();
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
  };
})();
