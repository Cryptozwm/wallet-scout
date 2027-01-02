importScripts("lib/ca.js");

const DEFAULT_SERVER = "http://127.0.0.1:8787";
const LOOKUP_TTL = 60 * 1000;
const TOKEN_TTL = 30 * 1000;
const lookupCache = new Map();
const tokenCache = new Map();

const MENU_ID = "wl-lookup-address";

async function getPanelMode() {
  const s = await chrome.storage.local.get({ panelMode: "side" });
  return s.panelMode === "float" ? "float" : "side";
}
async function applyActionBehavior() {
  const mode = await getPanelMode();
  await chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: mode !== "float" }).catch(() => {});
  return mode;
}

chrome.runtime.onInstalled.addListener(() => {
  applyActionBehavior();
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: MENU_ID, title: "在钱包库查这个地址", contexts: ["selection", "link"] }, () => void chrome.runtime.lastError);
  });
  chrome.tabs.query({ url: SITE_TABS }).then((tabs) => { for (const t of tabs) inject(t.id).catch(() => {}); }).catch(() => {});
  chrome.tabs.query({ url: LOCAL_TABS }).then((tabs) => {
    for (const t of tabs) chrome.scripting.executeScript({ target: { tabId: t.id }, files: ["content/bridge.js"] }).catch(() => {});
  }).catch(() => {});
});

const CONTENT_FILES = ["lib/ca.js", "content/badges.js", "content/float.js"];
async function inject(tabId) {
  await chrome.scripting.executeScript({ target: { tabId }, files: CONTENT_FILES });
  return { ok: true };
}
chrome.runtime.onStartup.addListener(() => {
  applyActionBehavior();
});

let panelModeNow = "side";
applyActionBehavior().then((m) => { panelModeNow = m; }).catch(() => {});

const SITE_URL = /^https:\/\/(?:www\.)?(?:gmgn|debot|ave)\.ai\//;
chrome.action.onClicked.addListener((tab) => {
  const site = tab && tab.id != null && SITE_URL.test(tab.url || "");
  if (panelModeNow === "float" && site) {
    chrome.tabs.sendMessage(tab.id, { type: "wl-float-toggle" }).catch(() => {});
    return;
  }
  if (tab && tab.windowId != null) chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => {});
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || !changes.panelMode) return;
  applyActionBehavior();
  const mode = changes.panelMode.newValue === "float" ? "float" : "side";
  panelModeNow = mode;
  chrome.tabs.query({ url: SITE_TABS }).then((tabs) => {
    for (const t of tabs) chrome.tabs.sendMessage(t.id, { type: "wl-float-mode", mode }).catch(() => {});
  }).catch(() => {});
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== MENU_ID) return;
  if (tab && tab.windowId != null) chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => {});
  const text = String(info.selectionText || "");
  let address = WLCA.findAddress(text);
  let chain = "";
  if (!address && info.linkUrl) {
    const w = WLCA.parseWallet(info.linkUrl);
    if (w) ({ address, chain } = w);
    else if (!WLCA.parse(info.linkUrl)) address = WLCA.findAddress(info.linkUrl);
  }
  chrome.storage.session.set({ pendingLookup: { address, chain, raw: (text || info.linkUrl || "").slice(0, 200), at: Date.now() } });
});

async function settings() {
  const s = await chrome.storage.local.get({ server: DEFAULT_SERVER, badges: true });
  return { ...s, server: String(s.server || DEFAULT_SERVER).replace(/\/+$/, "") };
}

async function post(path, body, missing = "本机服务还没加载插件接口（要重启本机服务）") {
  const { server } = await settings();
  let resp;
  try {
    resp = await fetch(server + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch (_) {
    throw new Error(`连不到本机服务（${server}）：钱包侦查服务器没开？`);
  }
  const data = await resp.json().catch(() => ({}));
  if (resp.status === 404) throw new Error(missing);
  if (!resp.ok || data.ok === false) throw new Error(data.error || `本机服务回 HTTP ${resp.status}`);
  return data;
}

function sweep(map, ttl) {
  if (map.size < 5000) return;
  const now = Date.now();
  for (const [key, item] of map) if (now - item.at > ttl) map.delete(key);
}

async function lookup({ chain, ca, addresses, fresh = false }) {
  const now = Date.now();
  const items = {};
  const need = [];
  for (const raw of addresses || []) {
    const address = WLCA.norm(raw);
    if (!WLCA.FULL.test(address)) continue;
    const hit = fresh ? null : lookupCache.get(`${chain}|${ca}|${address}`);
    if (hit && now - hit.at < LOOKUP_TTL) {
      if (hit.value) items[address] = hit.value;
    } else need.push(address);
  }
  for (let i = 0; i < need.length; i += 300) {
    const chunk = need.slice(i, i + 300);
    const data = await post("/api/ext/lookup", { chain, ca, addresses: chunk });
    for (const address of chunk) {
      const value = (data.items || {})[address] || null;
      lookupCache.set(`${chain}|${ca}|${address}`, { at: Date.now(), value });
      if (value) items[address] = value;
    }
  }
  sweep(lookupCache, LOOKUP_TTL);
  return { ok: true, items };
}

function token({ chain, ca, holders = true, refresh = false, fresh = false, addresses }) {
  const key = `${chain}|${ca}|${holders ? 1 : 0}`;
  const hit = tokenCache.get(key);
  if (!refresh && !fresh && hit && Date.now() - hit.at < TOKEN_TTL) return hit.promise;
  const promise = post("/api/ext/token", { chain, ca, holders, refresh, addresses: addresses || [] });
  tokenCache.set(key, { at: Date.now(), promise });
  promise.then((data) => {
    for (const [address, value] of Object.entries(data.wallets || {})) lookupCache.set(`${chain}|${ca}|${address}`, { at: Date.now(), value });
    for (const h of data.holders || []) if (!h.hit) lookupCache.set(`${chain}|${ca}|${h.address}`, { at: Date.now(), value: null });
  }, () => tokenCache.delete(key));
  return promise;
}

const sentNames = new Map();
let namesOffUntil = 0;
async function saveSiteNames(msg) {
  if (!msg || !msg.names || Date.now() < namesOffUntil) return;
  const fresh = {};
  for (const [raw, name] of Object.entries(msg.names)) {
    const address = WLCA.norm(raw);
    if (address && name && sentNames.get(address) !== name) fresh[address] = name;
  }
  const list = Object.entries(fresh);
  for (let i = 0; i < list.length; i += 150) {
    const part = Object.fromEntries(list.slice(i, i + 150));
    try {
      const data = await post("/api/ext/names", { chain: msg.chain, ca: msg.ca || "", src: msg.src || "", names: part });
      for (const [a, n] of Object.entries(part)) sentNames.set(a, n);
      for (const address of Object.keys(data.saved || {})) {
        for (const key of [...lookupCache.keys()]) if (key.endsWith(`|${address}`)) lookupCache.delete(key);
      }
      if (Object.keys(data.saved || {}).length) tokenCache.clear();
    } catch (_) {
      namesOffUntil = Date.now() + 10 * 60 * 1000;
      return;
    }
  }
  if (sentNames.size > 20000) for (const k of [...sentNames.keys()].slice(0, 5000)) sentNames.delete(k);
}

const LOCAL_TABS = ["http://127.0.0.1/*", "http://localhost/*"];
const SITE_TABS = ["https://gmgn.ai/*", "https://www.gmgn.ai/*", "https://debot.ai/*", "https://www.debot.ai/*", "https://ave.ai/*", "https://www.ave.ai/*"];
async function mark(msg) {
  const address = WLCA.norm(msg.address);
  const path = msg.type === "wl-star" ? "/api/ext/star" : "/api/ext/tag";
  const body = { chain: msg.chain, ca: msg.ca || "", address, on: msg.on !== false, ...(msg.type === "wl-tag" ? { label: msg.label } : {}) };
  const data = await post(path, body, "本机服务还没加载卡片标记功能（要重启本机服务才有）");
  for (const key of [...lookupCache.keys()]) if (key.endsWith(`|${address}`)) lookupCache.delete(key);
  if (msg.ca) lookupCache.set(`${msg.chain}|${msg.ca}|${address}`, { at: Date.now(), value: data.item || null });
  tokenCache.clear();
  const note = { type: "wl-wallet-changed", address, chain: msg.chain, ca: msg.ca || "", item: data.item || null, from: msg.from || "" };
  chrome.runtime.sendMessage(note).catch(() => {});
  const tabs = await chrome.tabs.query({ url: SITE_TABS }).catch(() => []);
  for (const t of tabs) chrome.tabs.sendMessage(t.id, note).catch(() => {});
  return data;
}

async function platMatch(msg) {
  const body = { ca: String(msg.ca || ""), chain: String(msg.chain || ""), symbol: String(msg.symbol || "").slice(0, 40) };
  if (msg.fomoList) body.fomoList = msg.fomoList;
  if (msg.pumpList) body.pumpList = msg.pumpList;
  const data = await post("/api/match/platform-users", body, "本机服务没有平台比对接口");
  lookupCache.clear(); tokenCache.clear();
  const tabs = await chrome.tabs.query({ url: SITE_TABS }).catch(() => []);
  for (const t of tabs) chrome.tabs.sendMessage(t.id, { type: "wl-refresh" }).catch(() => {});
  const rows = Array.isArray(data.rows) ? data.rows : [];
  const matched = { fomo: rows.filter((r) => r && r.fomoHandle).map((r) => r.address), pump: rows.filter((r) => r && r.pumpName).map((r) => r.address) };
  return { ok: true, status: data.status || {}, library: data.library || null, snapshot: data.snapshotLocal || "", matched };
}

const PUMP_TABS = ["https://pump.fun/*", "https://www.pump.fun/*"];
async function waitTabLoaded(tabId, ms = 30000, site = /^https:\/\/(www\.)?pump\.fun\//, name = "pump.fun") {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const t = await chrome.tabs.get(tabId).catch(() => null);
    if (!t) throw new Error(`${name} 分页被关掉了`);
    if (t.status === "complete" && site.test(t.url || "")) return t;
    await new Promise((r) => setTimeout(r, 400));
  }
  throw new Error(`${name} 页 ${Math.round(ms / 1000)} 秒还没载完`);
}
async function pumpTableInPage(ca, cutoff, visibleRetry) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const ROW = 'tr[data-testid="coin-holders-row"]';
  const $ = (s) => document.querySelector(s);
  const press = (el) => {
    const o = { bubbles: true, cancelable: true, button: 0, view: window };
    const p = { ...o, pointerId: 1, pointerType: "mouse", isPrimary: true };
    el.dispatchEvent(new PointerEvent("pointerdown", { ...p, buttons: 1 }));
    el.dispatchEvent(new MouseEvent("mousedown", { ...o, buttons: 1 }));
    el.dispatchEvent(new PointerEvent("pointerup", p));
    el.dispatchEvent(new MouseEvent("mouseup", o));
    el.dispatchEvent(new MouseEvent("click", o));
  };
  const rowData = (el) => {
    const fk = el && Object.keys(el).find((k) => k.startsWith("__reactFiber$"));
    let f = fk ? el[fk] : null;
    for (let d = 0; f && d < 8; d += 1, f = f.return) {
      const r = f.memoizedProps && f.memoizedProps.row;
      if (r && typeof r === "object" && "amountHeld" in r) return r;
    }
    return null;
  };
  const blocked = () => /just a moment|verify you are human|验证您是人类|验证您是真人|请稍候|请稍候/i.test(document.title || "")
    || Boolean($("#challenge-form, #cf-challenge-running, iframe[src*='challenges.cloudflare.com']"));
  const onCoin = () => location.pathname.toLowerCase().includes(String(ca).toLowerCase());
  const tabs = () => [...document.querySelectorAll('[data-testid="coin-terminal-tables"] button[aria-selected]')];
  const holdersTab = () => tabs().find((b) => /^(持有者|持有人|holders)/i.test(b.textContent.trim()));
  const scopeBtn = () => $('[data-testid="holders-scope"]');
  const scopeKey = () => {
    const t = ((scopeBtn() || {}).textContent || "").trim();
    return /pump\.fun/i.test(t) ? "pump_fun" : /全部|all\b/i.test(t) ? "all" : /关注|关注|follow/i.test(t) ? "following" : /交易者|trader/i.test(t) ? "top_traders" : "";
  };
  const expected = () => { const m = ((scopeBtn() || {}).textContent || "").match(/\(([\d,]+)\)/); return scopeKey() === "pump_fun" && m ? Math.min(50, Number(m[1].replace(/,/g, "")) || 0) : 0; };
  const settle = async () => {
    let n = -1, same = 0;
    for (let i = 0; i < 40; i += 1) {
      await sleep(400);
      const m = [...document.querySelectorAll(ROW)].filter((el) => rowData(el)).length;
      same = m === n ? same + 1 : 0; n = m;
      const want = expected();
      if (want && m >= want && same >= 1) break;
      if (same >= (want ? 15 : 5)) break;
    }
  };
  const read = () => [...document.querySelectorAll(ROW)].map(rowData).filter((r) => r && r.username);
  const live = () => [...document.querySelectorAll(ROW)].some((el) => rowData(el));
  const setScope = async (key) => {
    if (scopeKey() === key) return true;
    const b = scopeBtn();
    if (!b) return false;
    const opt = () => $(`[data-testid="holders-scope-option-${key}"]`);
    const firstData = rowData($(ROW));
    press(b);
    for (let i = 0; i < 10 && !opt(); i += 1) await sleep(200);
    if (!opt()) { b.click(); for (let i = 0; i < 10 && !opt(); i += 1) await sleep(200); }
    if (!opt()) return false;
    press(opt());
    for (let i = 0; i < 25 && scopeKey() !== key; i += 1) await sleep(200);
    for (let i = 0; i < 25 && firstData && rowData($(ROW)) === firstData; i += 1) await sleep(200);
    await settle();
    return scopeKey() === key;
  };

  const start = Date.now(), end = start + 25000;
  let tabBefore = null;
  for (;;) {
    if (blocked()) return { ok: false, challenge: true };
    if (!onCoin()) return { ok: false, error: "pump.fun 页换到别的币了" };
    if (scopeBtn() && (live() || /\(0\)/.test(scopeBtn().textContent))) break;
    const asked = performance.getEntriesByType("resource").some((e) => /\/mint-positions\//.test(e.name));
    if ((document.hidden || !asked) && !visibleRetry && Date.now() - start > 8000) return { ok: false, needVisible: true };
    const h = holdersTab();
    if (h && h.getAttribute("aria-selected") !== "true" && !tabBefore) {
      tabBefore = tabs().find((b) => b.getAttribute("aria-selected") === "true") || h;
      press(h);
    }
    if (Date.now() > end) {
      const st = performance.getEntriesByType("resource").filter((e) => /\/mint-positions\//.test(e.name)).map((e) => e.responseStatus || 0);
      const why = st.length ? `网站自己读了 ${st.length} 次持有人，回 ${[...new Set(st)].join("／")}` : "网站还没去读持有人";
      return { ok: false, error: `pump.fun 页上 25 秒还没出现「持有者」表格（${why}${document.hidden ? "；这页在背景" : ""}）`, hidden: document.hidden, statuses: st };
    }
    await sleep(500);
  }
  await settle();

  const startScope = scopeKey();
  const got = new Map();
  const take = (rows) => { for (const r of rows) if (!got.has(r.username)) got.set(r.username, r); };
  let pumpRows = [];
  if (await setScope("pump_fun")) { pumpRows = read(); take(pumpRows); } else take(read());
  const minAmt = pumpRows.length ? Math.min(...pumpRows.map((r) => Number(r.amountHeld) || 0)) : 0;
  let more = cutoff > 0 && pumpRows.length >= 40 && minAmt >= cutoff, usedAll = false;
  if (more && await setScope("all")) { take(read()); usedAll = true; more = false; }

  if (startScope && scopeKey() !== startScope) await setScope(startScope);
  if (tabBefore && tabBefore !== holdersTab()) press(tabBefore);

  const num = (v) => { const x = Number(v); return v == null || v === "" || !Number.isFinite(x) ? null : x; };
  const positions = [...got.values()].map((r) => {
    const amt = Number(r.amountHeld) || 0, avg = num(r.avgEntryUsdPerToken), pnl = r.pnl || {};
    return { userName: String(r.username).slice(0, 80), xUsername: r.xUsername || null, isVerified: Boolean(r.flags && r.flags.isVerified),
      amountHeld: amt, pnlUsd: num(pnl.totalUsd), realizedPnlUsd: num(pnl.realizedUsd), costBasisUsd: avg == null ? null : avg * amt };
  });
  return { ok: true, at: Date.now(), positions, pages: usedAll ? 2 : 1, more, via: "table", scopes: usedAll ? "pump_fun+all" : "pump_fun" };
}
async function pumpGrab(msg) {
  const ca = String(msg.ca || "").trim();
  if (!/^(0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$/.test(ca)) throw new Error("CA 格式不对");
  const tabs = await chrome.tabs.query({ url: PUMP_TABS }).catch(() => []);
  const same = (u) => { const m = String(u || "").match(/\/coin\/([^/?#]+)/); return Boolean(m) && m[1].toLowerCase() === ca.toLowerCase(); };
  let tab = tabs.find((t) => same(t.url)) || null;
  let opened = false;
  if (!tab) {
    tab = await chrome.tabs.create({ url: `https://pump.fun/coin/${encodeURIComponent(ca)}`, active: false });
    opened = true;
  }
  try {
    await waitTabLoaded(tab.id);
    if (opened) await new Promise((r) => setTimeout(r, 1500));
    const run = async (visibleRetry = false) => {
      const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, world: "MAIN", func: pumpTableInPage, args: [ca, Number(msg.cutoff) || 0, visibleRetry] });
      return res && res.result;
    };
    let r = await run();
    if (r && r.needVisible) {
      const [prev] = await chrome.tabs.query({ active: true, windowId: tab.windowId }).catch(() => []);
      await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
      try {
        r = await run(true);
      } finally {
        if (prev && prev.id !== tab.id) await chrome.tabs.update(prev.id, { active: true }).catch(() => {});
      }
    }
    if (!r) throw new Error("pump.fun 页没回应");
    if (r.challenge) {
      opened = false;
      await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
      await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
      return { ok: false, challenge: true, error: "pump.fun 要先过人机验证：已切到 pump.fun 页，验证完回来再按一次「抓名字」" };
    }
    if (!r.ok) return { ok: false, error: r.error || "读 pump.fun 持有人失败" };
    return { ok: true, ca, at: r.at, positions: r.positions, pages: r.pages, more: r.more, via: r.via, scopes: r.scopes, borrowed: !opened };
  } finally {
    if (opened) chrome.tabs.remove(tab.id).catch(() => {});
  }
}

const FOMO_TABS = ["https://fomo.family/*", "https://www.fomo.family/*"];
const FOMO_NET = { bsc: { slug: "bnb", nid: 56 }, sol: { slug: "solana", nid: 1399811149 }, xlayer: { slug: "xlayer", nid: 196 }, robinhood: { slug: "robinhood", nid: 4663 } };
async function fomoFetchInPage(ca, nid) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const token = () => {
    try {
      let t = JSON.parse(localStorage.getItem("privy:token") || "null");
      for (let i = 0; !t && i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (/^privy:[^:]+:token$/.test(k || "")) t = JSON.parse(localStorage.getItem(k) || "null");
      }
      return t;
    } catch (_) { return null; }
  };
  for (let k = 0; k < 3; k += 1) {
    if (k) await sleep(2500);
    const t = token();
    if (!t) { if (k < 2) continue; return { ok: false, login: true }; }
    let r;
    try {
      r = await fetch("https://prod-api.fomo.family/hodlers/top?tokens=" + encodeURIComponent(JSON.stringify([{ address: ca, networkId: nid }])), {
        headers: { Accept: "application/json", "X-Supported-Chains": nid === 56 ? "solana,base,bnb" : "1,56,143,196,4663,5042,8453,1399811149", Authorization: "Bearer " + t } });
    } catch (_) { if (k < 2) continue; return { ok: false, error: "连不上 FOMO" }; }
    if (r.status === 401) { if (k < 2) continue; return { ok: false, login: true }; }
    if (r.status === 403) return { ok: false, refused: true };
    if (r.status === 429) return { ok: false, error: "FOMO 叫我们慢一点（HTTP 429）：等一两分钟再按" };
    if (!r.ok) return { ok: false, error: `FOMO 回 HTTP ${r.status}` };
    let j;
    try { j = await r.json(); } catch (_) { return { ok: false, refused: true }; }
    const d = (j.responseObject || [])[0] || {};
    return { ok: true, list: { ca: nid === 1399811149 ? ca : ca.toLowerCase(), networkId: nid, at: Date.now(), total: d.totalHolders,
      holders: (d.topHolders || []).map((x) => ({ handle: x.user && x.user.userHandle, followers: x.user && x.user.followers, amount: +x.humanAmount, pnl: x.pnl })) } };
  }
  return { ok: false, error: "读 FOMO 持有人失败" };
}
async function fomoGrabBg(msg) {
  const ca = String(msg.ca || "").trim();
  const net = FOMO_NET[String(msg.chain || "")];
  if (!net) throw new Error("只能抓 BSC、Solana、X Layer、Robinhood 的 FOMO 名字");
  if (!(net.nid === 1399811149 ? /^[1-9A-HJ-NP-Za-km-z]{32,44}$/ : /^0x[0-9a-fA-F]{40}$/).test(ca)) throw new Error("CA 格式不对");
  const tabs = await chrome.tabs.query({ url: FOMO_TABS }).catch(() => []);
  const same = (u) => String(u || "").toLowerCase().includes(`/tokens/${net.slug}/${ca.toLowerCase()}`);
  let tab = tabs.find((t) => same(t.url)) || tabs.find((t) => t.status === "complete") || null;
  let opened = false;
  if (!tab) {
    tab = await chrome.tabs.create({ url: `https://fomo.family/tokens/${net.slug}/${encodeURIComponent(ca)}`, active: false });
    opened = true;
  }
  try {
    await waitTabLoaded(tab.id, 30000, /^https:\/\/(www\.)?fomo\.family\//, "FOMO");
    if (opened) await new Promise((r) => setTimeout(r, 2500));
    const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: fomoFetchInPage, args: [ca, net.nid] });
    const r = res && res.result;
    if (!r) throw new Error("FOMO 页没回应");
    if (r.login || r.refused) {
      opened = false;
      await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
      await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
      return { ok: false, login: Boolean(r.login), refused: Boolean(r.refused),
        error: r.login ? "FOMO 没登录（或登录过期）：已切到 FOMO 页，登录后回来再按一次" : "FOMO 拒绝这次读取（HTTP 403）：已切到 FOMO 页，确认有登录、过完验证再按一次" };
    }
    if (!r.ok) return { ok: false, error: r.error || "读 FOMO 持有人失败" };
    return { ok: true, ca, list: r.list, borrowed: !opened };
  } finally {
    if (opened) chrome.tabs.remove(tab.id).catch(() => {});
  }
}

async function fomoBoardInPage() {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const token = () => {
    try {
      let t = JSON.parse(localStorage.getItem("privy:token") || "null");
      for (let i = 0; !t && i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (/^privy:[^:]+:token$/.test(k || "")) t = JSON.parse(localStorage.getItem(k) || "null");
      }
      return t;
    } catch (_) { return null; }
  };
  const want = { "24h": /^pnl_?24h$/i, "7d": /^pnl_?7d$/i, "30d": /^pnl_?30d$/i, all: /^(pnl_?(all|alltime|total)|total_?pnl(_?usd)?)$/i };
  const users = new Map(), periods = {}, skipped = [], pnlKeys = {};
  let why = "";
  const P = ["24h", "7d", "30d", "all"];
  for (let i = 0; i < P.length; i += 1) {
    const p = P[i];
    if (i) await sleep(1200);
    let r = null;
    for (let k = 0; k < 3; k += 1) {
      if (k) await sleep(2500);
      const t = token();
      if (!t) { r = { status: 401 }; continue; }
      try {
        r = await fetch(`https://prod-api.fomo.family/v2/leaderboard${p === "all" ? "" : `/${p}`}?tradeType=spot`, {
          headers: { Accept: "application/json", "X-Supported-Chains": "1,56,143,196,4663,5042,8453,1399811149", Authorization: "Bearer " + t } });
      } catch (_) { r = null; continue; }
      if (r.status !== 401) break;
    }
    if (!r) { skipped.push(`${p} 连不上`); continue; }
    if (r.status === 401) { if (!users.size) return { ok: false, login: true }; why = "FOMO 登录过期"; break; }
    if (r.status === 403) { if (!users.size) return { ok: false, refused: true }; why = "FOMO 拒绝（HTTP 403）"; break; }
    if (r.status === 429) { why = "FOMO 叫我们慢一点（HTTP 429）"; break; }
    if (!r.ok) { skipped.push(`${p} HTTP ${r.status}`); continue; }
    let j;
    try { j = await r.json(); } catch (_) { skipped.push(`${p} 回的不是 JSON`); continue; }
    const list = j && j.responseObject && Array.isArray(j.responseObject.leaderboard) ? j.responseObject.leaderboard : null;
    if (!list) { skipped.push(`${p} 没有名单`); continue; }
    periods[p] = list.length;
    list.forEach((x, idx) => {
      const hd = x && typeof x.userHandle === "string" ? x.userHandle.trim().slice(0, 40) : "";
      if (!hd) return;
      const key = hd.toLowerCase();
      const tw = x.twitter && typeof x.twitter === "object" ? x.twitter.username || x.twitter.handle || x.twitter.screenName || "" : "";
      const u = users.get(key) || { h: hd, n: String(x.displayName || "").slice(0, 40), f: Number(x.followers) || 0, v: !!x.verified, x: String(tw).slice(0, 20),
        ranks: {}, pnl: {}, pk: {}, hold: [] };
      u.ranks[p] = idx + 1;
      const keys = Object.keys(x).filter((kk) => /pnl/i.test(kk) && typeof x[kk] === "number");
      if (!idx) pnlKeys[p] = Object.keys(x).filter((kk) => /pnl|profit/i.test(kk)).slice(0, 12);
      const pk = keys.find((kk) => want[p].test(kk)) || keys.find((kk) => /^pnl_?(usd|value)?$/i.test(kk));
      if (pk) { u.pnl[p] = Math.round(x[pk]); u.pk[p] = pk; }
      if (!u.hold.length && Array.isArray(x.topHoldings)) {
        u.hold = x.topHoldings.slice(0, 5).filter((t) => t && typeof t.tokenAddress === "string" && typeof t.humanAmount === "number" && t.humanAmount > 0)
          .map((t) => [t.tokenAddress.slice(0, 64), Number(t.networkId) || 0, t.humanAmount]);
      }
      users.set(key, u);
    });
  }
  if (!users.size) return { ok: false, error: `没读到 FOMO 排行榜${[why, ...skipped].filter(Boolean).length ? `（${[why, ...skipped].filter(Boolean).join("、")}）` : ""}` };
  return { ok: true, why: [why, ...skipped].filter(Boolean).join("、"),
    board: { kind: "fomo-board", v: 2, at: Date.now(), tradeType: "spot", periods, pnlKeys, users: [...users.values()] } };
}
async function fomoBoardBg() {
  const tabs = await chrome.tabs.query({ url: FOMO_TABS }).catch(() => []);
  let tab = tabs.find((t) => t.status === "complete") || tabs[0] || null;
  let opened = false;
  if (!tab) {
    tab = await chrome.tabs.create({ url: "https://fomo.family/", active: false });
    opened = true;
  }
  try {
    await waitTabLoaded(tab.id, 30000, /^https:\/\/(www\.)?fomo\.family\//, "FOMO");
    if (opened) await new Promise((r) => setTimeout(r, 2500));
    const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: fomoBoardInPage });
    const r = res && res.result;
    if (!r) throw new Error("FOMO 页没回应");
    if (r.login || r.refused) {
      opened = false;
      await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
      await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
      return { ok: false, login: Boolean(r.login), refused: Boolean(r.refused),
        error: r.login ? "FOMO 没登录（或登录过期）：已切到 FOMO 页，登录后回来再按一次" : "FOMO 拒绝这次读取（HTTP 403）：已切到 FOMO 页，确认有登录、过完验证再按一次" };
    }
    if (!r.ok) return { ok: false, error: r.error || "读 FOMO 排行榜失败" };
    return { ok: true, board: r.board, why: r.why || "", borrowed: !opened };
  } finally {
    if (opened) chrome.tabs.remove(tab.id).catch(() => {});
  }
}

const FOMO_SITE = /^https:\/\/(www\.)?fomo\.family\//;
const FOMO_HOT_PAGE = "https://fomo.family/tokens/bnb/0x0c6302401aa5325c2e36f170f52c00b1d220b405";
async function fomoHotListInPage() {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const T = (e) => ((e && e.textContent) || "").trim();
  const LIST = ["热门", "热门", "最多人持有", "已毕业", "已毕业", "内盘", "内盘", "Hot", "Trending"];
  const HOT = ["热门", "热门", "Hot", "Trending"];
  const NAV = ["代币", "代币", "Tokens"];
  const seen = (e) => e.getClientRects().length > 0;
  const clickable = () => [...document.querySelectorAll("button,[role=tab],[role=button],a")].filter(seen);
  const tabs = () => clickable().filter((b) => LIST.includes(T(b)));
  const isOn = (b) => b.getAttribute("aria-selected") === "true" || b.dataset.state === "active" || b.classList.contains("bg-bg-tertiary-solid");
  const panelOf = (b) => {
    let p = b;
    for (let i = 0; p && i < 15 && p.querySelectorAll('a[href*="/tokens/"]').length < 3; i++) p = p.parentElement;
    return p;
  };
  const token = () => {
    try {
      let t = JSON.parse(localStorage.getItem("privy:token") || "null");
      for (let i = 0; !t && i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (/^privy:[^:]+:token$/.test(k || "")) t = JSON.parse(localStorage.getItem(k) || "null");
      }
      return t;
    } catch (_) { return null; }
  };
  const box = document.createElement("div");
  box.style.cssText = "position:fixed;z-index:2147483647;right:16px;bottom:16px;max-width:360px;padding:10px 14px;border-radius:8px;"
    + "background:#16191d;color:#e8eaed;font:13px/1.55 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.45)";
  const say = (s) => { box.textContent = "钱包库插件：" + s; };
  say("读 FOMO 热门清单中，这页先别关");
  document.body.appendChild(box);
  try {
    if (!tabs().length) {
      const nav = clickable().find((b) => NAV.includes(T(b)) && !(b.tagName === "A" && /^https?:/i.test(b.getAttribute("href") || "") && !(b.getAttribute("href") || "").includes(location.host)));
      if (nav) {
        nav.click();
        for (let i = 0; i < 24 && !tabs().length; i++) await sleep(250);
      }
    }
    if (!tabs().length) {
      say("找不到左边的代币清单：请在左边点「代币 → 热门」，看到清单就会自己接着读（90 秒内）");
      for (let i = 0; i < 180 && !tabs().length; i++) await sleep(500);
      if (!tabs().length) return { ok: false, noList: true };
      await sleep(800);
    }
    let hot = tabs().find((b) => HOT.includes(T(b)));
    if (hot && !isOn(hot)) {
      const before = new Set([...(panelOf(hot) || document).querySelectorAll('a[href*="/tokens/"]')].map((a) => a.getAttribute("href")));
      hot.click();
      for (let i = 0; i < 24; i++) {
        await sleep(250);
        const h2 = tabs().find((b) => HOT.includes(T(b)));
        const now = [...(panelOf(h2 || hot) || document).querySelectorAll('a[href*="/tokens/"]')].map((a) => a.getAttribute("href"));
        if (h2 && isOn(h2) && now.length >= 3 && now.some((x) => !before.has(x))) break;
      }
      await sleep(400);
    }
    const links = () => { const t = tabs(); const p = t.length && panelOf(t[0]); return p ? p.querySelectorAll('a[href*="/tokens/"]').length : 0; };
    for (let i = 0; i < 24 && links() < 3; i++) await sleep(250);
    const ts = tabs();
    const on = ts.find(isOn);
    const panel = panelOf(ts.find((b) => HOT.includes(T(b))) || ts[0]);
    if (!panel) return { ok: false, error: "FOMO 左边的代币清单是空的" };
    const scroller = [...panel.querySelectorAll("*")].find((x) => x.scrollHeight > x.clientHeight + 50 && /auto|scroll/.test(getComputedStyle(x).overflowY));
    const chainOf = { bnb: "bsc", solana: "sol", xlayer: "xlayer" };
    const got = new Map();
    const grab = () => {
      for (const a of panel.querySelectorAll('a[href*="/tokens/"]')) {
        const m = (a.getAttribute("href") || "").match(/\/tokens\/(bnb|solana|xlayer)\/([0-9a-zA-Z]{32,44})(?:[/?#]|$)/);
        if (!m) continue;
        const ca = m[1] === "solana" ? m[2] : m[2].toLowerCase();
        if (got.has(m[1] + ca)) continue;
        const leaf = [...a.querySelectorAll("*")].find((e) => !e.children.length && e.textContent.trim() && !/^[$▲▼+\-]/.test(e.textContent.trim()));
        got.set(m[1] + ca, { chain: chainOf[m[1]], ca, raw: m[2], symbol: (leaf ? leaf.textContent.trim() : "").slice(0, 40) });
      }
    };
    grab();
    if (scroller) {
      const top = scroller.scrollTop;
      for (let y = 0, i = 0; y < scroller.scrollHeight && i < 40; y += Math.max(200, scroller.clientHeight * 0.7), i++) {
        scroller.scrollTop = y;
        await sleep(200);
        grab();
      }
      scroller.scrollTop = top;
    }
    return { ok: true, tab: on ? T(on) : "", tokens: [...got.values()], login: Boolean(token()) };
  } finally {
    box.remove();
  }
}
async function fomoHotHoldersInPage(list, from, total) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const token = () => {
    try {
      let t = JSON.parse(localStorage.getItem("privy:token") || "null");
      for (let i = 0; !t && i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (/^privy:[^:]+:token$/.test(k || "")) t = JSON.parse(localStorage.getItem(k) || "null");
      }
      return t;
    } catch (_) { return null; }
  };
  const nids = { bsc: 56, sol: 1399811149, xlayer: 196, robinhood: 4663 };
  let box = document.getElementById("wl-ext-hot-box");
  if (!box) {
    box = document.createElement("div");
    box.id = "wl-ext-hot-box";
    box.style.cssText = "position:fixed;z-index:2147483647;right:16px;bottom:16px;max-width:360px;padding:10px 14px;border-radius:8px;"
      + "background:#16191d;color:#e8eaed;font:13px/1.55 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.45)";
    document.body.appendChild(box);
  }
  const hs = {};
  let stop = "", login = false;
  try {
    for (let i = 0; i < list.length; i++) {
      const x = list[i];
      box.textContent = "钱包库插件：抓每颗币的 FOMO 持有人 " + (from + i + 1) + "/" + total + "（这页先别关）";
      if (from + i) await sleep(1500);
      let r = null;
      for (let k = 0; k < 2; k++) {
        if (k) await sleep(2500);
        const t = token();
        if (!t) { r = { status: 401 }; continue; }
        try {
          r = await fetch("https://prod-api.fomo.family/hodlers/top?tokens=" + encodeURIComponent(JSON.stringify([{ address: x.raw || x.ca, networkId: nids[x.chain] }])), {
            headers: { Accept: "application/json", "X-Supported-Chains": nids[x.chain] === 56 ? "solana,base,bnb" : "1,56,143,196,4663,5042,8453,1399811149", Authorization: "Bearer " + t } });
        } catch (_) { r = null; break; }
        if (r.status !== 401) break;
      }
      if (!r) continue;
      if (r.status === 401) { login = true; stop = "FOMO 登录过期"; break; }
      if (r.status === 429 || r.status === 403) { stop = "FOMO 回 HTTP " + r.status; break; }
      if (!r.ok) continue;
      let j;
      try { j = await r.json(); } catch (_) { continue; }
      const d = (j && j.responseObject || [])[0] || {};
      hs[x.chain + ":" + x.ca] = { at: Date.now(), total: d.totalHolders,
        list: (d.topHolders || []).map((h) => [h.user && h.user.userHandle, +h.humanAmount, h.user && h.user.followers, h.pnl]).filter((u) => u[0] && u[1] > 0) };
    }
  } finally {
    if (stop || from + list.length >= total) box.remove();
  }
  const tk = token();
  if (typeof tk === "string" && tk.length > 20 && JSON.stringify(hs).includes(tk)) return { ok: false, error: "结果里出现登录凭证，已停止" };
  return { ok: true, hs, stop, login };
}
async function fomoHotBg(msg, sender) {
  const id = String(msg.id || "").slice(0, 80);
  const home = sender && sender.tab ? sender.tab : null;
  const progress = (p) => { if (home) chrome.tabs.sendMessage(home.id, { type: "wl-fomo-hot-progress", id, ...p }).catch(() => {}); };
  const front = async (t) => {
    await chrome.tabs.update(t.id, { active: true }).catch(() => {});
    await chrome.windows.update(t.windowId, { focused: true }).catch(() => {});
  };
  const tabs = await chrome.tabs.query({ url: FOMO_TABS }).catch(() => []);
  let tab = tabs.find((t) => t.status === "complete") || tabs[0] || null;
  let opened = false, keep = false, back = false;
  if (!tab) {
    tab = await chrome.tabs.create({ url: FOMO_HOT_PAGE, active: true, ...(home ? { windowId: home.windowId, index: home.index + 1 } : {}) });
    opened = true;
  } else {
    await front(tab);
  }
  try {
    progress({ step: "list" });
    await waitTabLoaded(tab.id, 30000, FOMO_SITE, "FOMO");
    if (opened) await new Promise((r) => setTimeout(r, 2500));
    let r = null;
    for (let k = 0; k < 2 && !r; k += 1) {
      try {
        const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: fomoHotListInPage });
        r = res && res.result;
      } catch (_) { r = null; }
      if (!r && !k) {
        await new Promise((ok) => setTimeout(ok, 1000));
        await waitTabLoaded(tab.id, 30000, FOMO_SITE, "FOMO");
        await new Promise((ok) => setTimeout(ok, 1500));
      }
    }
    if (!r) throw new Error("FOMO 页没回应");
    if (r.noList) {
      keep = true;
      return { ok: false, error: "FOMO 页 90 秒内没看到左边的代币清单：已留在 FOMO 页，左边点「代币 → 热门」后回来再按一次" };
    }
    if (!r.ok) return { ok: false, error: r.error || "读 FOMO 热门清单失败" };
    if (!r.tokens.length) return { ok: false, error: "FOMO 左边的代币清单是空的" };
    if (home) { await front(home); back = true; }
    const hot = { kind: "fomo-hot", v: 2, via: "ext", at: Date.now(), tab: r.tab, tokens: r.tokens.map((x) => ({ chain: x.chain, ca: x.ca, symbol: x.symbol })) };
    const list = r.tokens.slice(0, 80);
    const hs = {};
    let why = r.login ? "" : "没登录 FOMO，这次只抓清单";
    for (let i = 0; r.login && i < list.length; i += 8) {
      progress({ step: "holders", done: i, total: list.length });
      let h = null;
      try {
        const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: fomoHotHoldersInPage, args: [list.slice(i, i + 8), i, list.length] });
        h = res && res.result;
      } catch (_) { h = null; }
      if (!h) { why = "FOMO 页没回应，持有人抓到一半"; break; }
      if (!h.ok) { why = h.error || "持有人没抓完"; break; }
      Object.assign(hs, h.hs || {});
      if (h.stop) { why = `${h.stop}，持有人抓到第 ${i + Object.keys(h.hs || {}).length} 颗先停`; break; }
    }
    if (Object.keys(hs).length) hot.holders = hs;
    progress({ step: "done", done: list.length, total: list.length });
    return { ok: true, hot, got: Object.keys(hs).length, total: r.login ? list.length : 0, why, borrowed: !opened };
  } finally {
    if (!keep && !back && home) await front(home);
    if (opened && !keep) chrome.tabs.remove(tab.id).catch(() => {});
  }
}

const PUMP_HOT_ALARM = "wl-pump-hot";
function ensurePumpAlarm() {
  chrome.alarms.get(PUMP_HOT_ALARM).then((a) => { if (!a) chrome.alarms.create(PUMP_HOT_ALARM, { periodInMinutes: 0.5 }); }).catch(() => {});
}
ensurePumpAlarm();
chrome.runtime.onInstalled.addListener(ensurePumpAlarm);
chrome.runtime.onStartup.addListener(ensurePumpAlarm);
async function pumpHotInPage(chains, query) {
  const CAIP = { solana: "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp", bsc: "eip155:56", xlayer: "eip155:196", robinhood: "eip155:4663" };
  const q = query || {};
  const boards = {};
  for (const chain of chains) {
    if (!CAIP[chain]) continue;
    const params = new URLSearchParams({ window: q.window || "1h", hot: q.hot || "label", limit: String(q.limit || 150), chains: CAIP[chain] });
    let status = 0, text = "";
    try {
      const r = await fetch(`https://frontend-api-v3.pump.fun/coins/boards/trending?${params}`, { headers: { Accept: "application/json" } });
      status = r.status; text = await r.text();
    } catch (_) { status = 0; }
    if (status === 403) return { ok: false, challenge: true };
    if (status < 200 || status >= 300) return { ok: false, error: status ? `pump.fun 热门回 HTTP ${status}` : "连不上 pump.fun" };
    let j = null;
    try { j = JSON.parse(text); } catch (_) { return { ok: false, challenge: true }; }
    const now = Number(j && j.as_of_ms) || Date.now();
    const coins = Array.isArray(j && j.coins) ? j.coins.filter((c) => c && typeof c === "object" && c.mint).slice(0, 200) : [];
    boards[chain] = { serverTs: now, entries: coins.map((c) => {
      let created = Number(c.created_timestamp) || 0;
      if (created > 1e9 && created < 1e12) created *= 1000;
      const athRaw = c.ath_market_cap != null ? c.ath_market_cap : c.usd_market_cap;
      const ath = athRaw == null ? NaN : Number(athRaw);
      return { m: String(c.mint), t: c.symbol == null ? null : String(c.symbol), i: c.image_uri == null ? null : String(c.image_uri),
               age: created > 1e12 ? Math.max(0, Math.round((now - created) / 1000)) : null, ath: Number.isFinite(ath) ? ath : null,
               pl: c.platform || c.launchpad || c.protocol || null, lp: c.launchpad || null };
    }) };
  }
  return { ok: true, boards };
}
let pumpHotBusy = false;
async function pumpHotTick() {
  if (pumpHotBusy) return;
  let want;
  try { want = await post("/api/ext/pump-hot-want", {}); } catch (_) { return; }
  if (!want || !want.want) return;
  pumpHotBusy = true;
  let tab = null, opened = false;
  try {
    const tabs = await chrome.tabs.query({ url: PUMP_TABS }).catch(() => []);
    tab = tabs.find((t) => t.status === "complete") || null;
    if (!tab) { tab = await chrome.tabs.create({ url: "https://pump.fun/", active: false }); opened = true; }
    await waitTabLoaded(tab.id);
    if (opened) await new Promise((r) => setTimeout(r, 1500));
    const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: pumpHotInPage, args: [want.chains || [], want.query || {}] });
    const r = res && res.result;
    if (!r || !r.ok) {
      if (r && r.challenge) {
        opened = false;
        await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
        await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
      }
      await post("/api/ext/pump-hot", { error: r && r.challenge ? "pump.fun 要先过人机验证：已在 Chrome 切到 pump.fun 页，验证完再挖一次" : (r && r.error) || "pump.fun 页没回应" }).catch(() => {});
      return;
    }
    for (const [chain, b] of Object.entries(r.boards)) await post("/api/ext/pump-hot", { chain, serverTs: b.serverTs, entries: b.entries });
  } catch (err) {
    await post("/api/ext/pump-hot", { error: String((err && err.message) || err).slice(0, 150) }).catch(() => {});
  } finally {
    if (opened && tab) chrome.tabs.remove(tab.id).catch(() => {});
    pumpHotBusy = false;
  }
}
chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name === PUMP_HOT_ALARM) { pumpHotTick(); selfUpdateBg(); } });

async function selfUpdateBg() {
  try {
    if (pumpHotBusy) return;
    const running = chrome.runtime.getManifest().version;
    const disk = (await (await fetch(chrome.runtime.getURL("manifest.json"), { cache: "no-store" })).json()).version;
    if (!disk || disk === running) return;
    const { selfReload } = await chrome.storage.local.get({ selfReload: null });
    if (selfReload && selfReload.v === disk && Date.now() - selfReload.at < 10 * 60 * 1000) return;
    await chrome.storage.local.set({ selfReload: { v: disk, from: running, at: Date.now(), by: "bg" } });
    chrome.runtime.reload();
  } catch (_) {  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  const run = async () => {
    switch (msg && msg.type) {
      case "wl-settings": return { ok: true, ...(await settings()) };
      case "wl-lookup": return lookup(msg);
      case "wl-token": return token(msg);
      case "wl-signals": return post("/api/ext/signals", { hours: msg.hours || 6, chain: msg.chain || "" });
      case "wl-tag":
      case "wl-star": return mark(msg);
      case "wl-wallet-changed": return { ok: true };
      case "wl-inject": return inject(Number(msg.tabId));
      case "wl-whoami": return { ok: true, tabId: sender.tab ? sender.tab.id : null };
      case "wl-ping": {
        const { server } = await settings();
        const resp = await fetch(`${server}/api/ext/ping`).catch(() => null);
        if (!resp) throw new Error(`连不到本机服务（${server}）`);
        if (resp.status === 404) throw new Error("本机服务还没加载插件接口（要重启本机服务）");
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) throw new Error(data.error || `HTTP ${resp.status}`);
        return data;
      }
      case "wl-page":
        if (sender.tab) chrome.runtime.sendMessage({ type: "wl-page-changed", tabId: sender.tab.id, chain: msg.chain, ca: msg.ca }).catch(() => {});
        return { ok: true };
      case "wl-site-names":
        if (sender.tab) chrome.runtime.sendMessage({ ...msg, tabId: sender.tab.id }).catch(() => {});
        saveSiteNames(msg);
        return { ok: true };
      case "wl-clear-cache":
        lookupCache.clear(); tokenCache.clear();
        return { ok: true };
      case "wl-plat-match": return platMatch(msg);
      case "wl-pump-grab": return pumpGrab(msg);
      case "wl-fomo-grab": return fomoGrabBg(msg);
      case "wl-fomo-board": return fomoBoardBg();
      case "wl-fomo-hot": return fomoHotBg(msg, sender);
      default:
        return { ok: false, error: "不认得的消息" };
    }
  };
  run().then(reply, (err) => reply({ ok: false, error: String((err && err.message) || err) }));
  return true;
});
