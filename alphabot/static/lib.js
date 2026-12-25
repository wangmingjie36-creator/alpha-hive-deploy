// 公共小工具：取数、格式化、DOM 构造（一律 textContent，不拼 innerHTML——原因串 / 代码来自外部数据）。

export async function api(path, opts = {}) {
  const init = { headers: { Accept: "application/json" }, ...opts };
  if (opts.body !== undefined) {
    init.method = opts.method || "PUT";
    init.headers = { ...init.headers, "Content-Type": "application/json", "X-AlphaBot": "1" };
    init.body = JSON.stringify(opts.body);
  } else if (opts.method && opts.method !== "GET") {
    init.headers = { ...init.headers, "X-AlphaBot": "1" };
  }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* 非 JSON 响应按错误处理 */ }
  if (!r.ok) {
    // 带上状态码与出错的参数名（400 回复里有就带）：调用方据此分「参数被拒」与「服务端 / 网络出错」
    const err = new Error((data && data.error) || `HTTP ${r.status}`);
    err.status = r.status;
    err.param = (data && data.param) || null;
    throw err;
  }
  return data;
}

// 一只票的页面还在用的请求共用一个取消信号，换到别的票时一起断开：浏览器到本机只有 6 条连接，开盘头二十分钟每条都要挂很久，
// 不断开的话连翻几只票，后面那只的 K 线请求发不出去（服务端那边照算，只是不再占连接）
let scope = null;                 // { t, ctl }
export function enterTicker(t) {
  if (scope && scope.t === t) return;
  if (scope) scope.ctl.abort();
  scope = { t, ctl: new AbortController() };
}
export const tickerSignal = (t) => (scope && scope.t === t ? scope.ctl.signal : undefined);

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

export const isNum = (v) => typeof v === "number" && Number.isFinite(v);

export function num(v, dp = 2) {
  if (!isNum(v)) return "—";
  return v.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
}
export const money = (v, dp = 2) => (isNum(v) ? (v < 0 ? "−$" : "$") + num(Math.abs(v), dp) : "—");
export function pct(v, dp = 1) {
  // v 为小数（0.123 → 12.3%）
  return isNum(v) ? `${(v * 100).toFixed(dp)}%` : "—";
}
export function pctPts(v, dp = 1) {
  // v 已是百分数（3.2 → 3.2%）
  return isNum(v) ? `${v.toFixed(dp)}%` : "—";
}
export function usdShort(v) {
  // GEX 类金额：$1.23B / $45.6M / $789K，带符号
  if (!isNum(v)) return "—";
  const a = Math.abs(v), s = v < 0 ? "−" : "";
  if (a >= 1e9) return `${s}$${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${s}$${(a / 1e6).toFixed(1)}M`;
  if (a >= 1e3) return `${s}$${(a / 1e3).toFixed(0)}K`;
  return `${s}$${a.toFixed(0)}`;
}
export const distPct = (level, spot) => (isNum(level) && isNum(spot) && spot > 0 ? (level / spot - 1) * 100 : null);
export function signedPct(v, dp = 1) {
  return isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(dp)}%` : "—";
}

export const SIGN_LABEL = { positive: "正 gamma", negative: "负 gamma", zero: "零" };
export const CURVE_LABEL = {
  crosses: "有过零点", all_positive: "全段为正", all_negative: "全段为负",
  insufficient_contracts: "合约不足",
};
export const ROUTE_LABEL = { base: "基线档 0.20Δ", far: "远档 0.10Δ", unavailable: "不可用" };
export const ROUTE_SHORT = { base: "base", far: "far", unavailable: "—" };
export const STRUCT_LABEL = {
  short_put: "卖 put", short_call: "卖 call", bull_put_spread: "牛市 put 价差",
  bear_call_spread: "熊市 call 价差", strangle: "宽跨", iron_condor: "铁鹰",
};
// 「不可报价」原因码 → 人话（v0.45.519）。键 = `sell_strike_candidates.structure_quote` 写出的原因码前缀（冒号前），
// 外加 alphabot/howto.py 的 `mid_unavailable`；tests/test_alphabot_unquotable.py 用静态扫描双向核对，漏登记会红。
// 查不到的码原样显示「未登记：…」，不静默吞成空白。
export const REASON_LABEL = {
  short_spread_too_wide: "点差过宽",
  quote_not_ok: "没有有效 bid",
  missing_leg: "缺合约",
  credit_ge_width: "报价疑似失真",
  non_positive_credit: "净权利金 ≤ 0",
  rung_unavailable: "路由判不可用",
  mid_unavailable: "中价不可得",
};
// 点差过宽是「流动性不够」、其余多半是「报价本身有问题」：两类着色不同
export const REASON_TONE = { short_spread_too_wide: "warn" };
const REASON_WHERE = {
  put: "put 侧", call: "call 侧", put_short: "put 短腿", put_wing: "put 保护腿",
  call_short: "call 短腿", call_wing: "call 保护腿", combined: "两翼合计",
};
export function reasonInfo(reason) {
  const raw = String(reason ?? "");
  const i = raw.indexOf(":");
  const code = i < 0 ? raw : raw.slice(0, i);
  const where = i < 0 ? "" : raw.slice(i + 1);
  const label = REASON_LABEL[code];
  return { raw, code, known: Boolean(label), tone: REASON_TONE[code] || "", where: REASON_WHERE[where] || "",
    text: label ? `${label}${REASON_WHERE[where] ? `（${REASON_WHERE[where]}）` : ""}` : `未登记：${raw || "—"}` };
}
// 口径常量（点差上限等）只从服务端取一次，不在前端抄字面量；取不到就返回 null，调用方省略「上限 x%」
let _methodCache = null;
export function methodRules() {
  if (!_methodCache) _methodCache = api("/api/method").catch(() => { _methodCache = null; return null; });
  return _methodCache;
}
export const TENOR_LABEL = { monthly: "月度 21–45 天", weekly: "周度 7–20 天" };
export const EARN_LABEL = { none: "无", after_expiry: "到期后", before_expiry: "到期前 ⚠", unknown: "未知" };
// 现拉期权链失败的原因码（`sell_strike_report.compute_live_detail` 的 `reason`）→ 人话。tests/test_yf_rate_limit_handling.py
// 静态核对：`yf_chain` 能返回的每个 `yf_*` 码与 CBOE 取数的几个码都登记在这里；查不到的原样显示，不吞成空白。
export const FETCH_REASON_LABEL = {
  stale_vintage: "CBOE 的文件还停在上一个交易日（盘中没更新）",
  vintage_mismatch: "取到的链不是要的那一天",
  payload_unavailable: "CBOE 取数失败（网络不通或文件不可达）",
  price_unavailable: "标的价取不到",
  yf_rate_limited: "Yahoo 正在限流：这只票的 CBOE 文件陈旧，要靠 Yahoo 备用源，但它现在被拒绝了",
  yf_queue_timeout: "这只票的 CBOE 文件陈旧，要靠 Yahoo 备用源，但排队超过 60 秒（本机自己给 Yahoo 限了速，一次要的太多；不是被拒绝）",
  yf_oi_stale: "Yahoo 的未平仓量（OI）这一场没发布，整份链拒收（帮助页有说明）",
  yf_oi_unjudgeable: "Yahoo 这条链最近成交的合约太少，判不了 OI 是否可靠，整份链拒收",
  yf_no_expiries: "Yahoo 没有这只票的期权到期日",
  yf_price_unavailable: "Yahoo 取不到这只票的现价",
  yf_no_contracts: "Yahoo 的链里没有可用合约",
};
export function fetchReasonText(reason, retryAfterSec) {
  const raw = String(reason ?? "");
  let text = FETCH_REASON_LABEL[raw];
  if (!text && raw.startsWith("yf_exception:")) text = `Yahoo 取数异常（${raw.slice("yf_exception:".length)}）`;
  if (!text) text = raw || "未知";
  if (raw === "yf_rate_limited" && isNum(retryAfterSec)) text += `；约 ${num(Math.max(retryAfterSec, 1), 0)} 秒后再试`;
  return text;
}
export const SOURCE_LABEL = {
  cboe_close: "收盘后快照", cboe_intraday: "盘中（15 分钟延迟）", cboe_stale_intraday: "收盘后仍是盘中文件",
  yfinance_intraday: "Yahoo 备用源（约 15 分钟延迟；CBOE 文件陈旧时才用，无交易所 Greeks）",
  demo: "演示数据",
};

// 跨式页盘中参考：当天水平用的是哪条链。服务进程是旧版本时没有这个值 ⇒ 空串，页面不写
export function levelsSourceText(src) {
  if (!src) return "";
  const name = SOURCE_LABEL[src] || src;
  return `水平来源：${String(src).startsWith("cboe_") ? "CBOE " : ""}${name}`;
}

// 水平与报价不是同一份数据时的那句话。水平可能来自 Yahoo 备用链；报价 v0.45.862 起可能来自纳斯达克备用源（quoteSrc）
export function payloadMismatchNote(levelsSrc, quoteSrc) {
  const lv = String(levelsSrc || "").startsWith("yfinance_") ? "Yahoo 备用链" : "CBOE 文件";
  if (quoteSrc === "nasdaq") return `注意：水平用的是${lv}，报价来自纳斯达克备用源，两者不是同一份数据。`;
  return lv === "Yahoo 备用链"
    ? "注意：水平用的是 Yahoo 备用链，报价来自 CBOE 文件，两者不是同一份数据。"
    : "注意：水平与报价来自不同时刻的两份 CBOE 文件。";
}

// 盘中快照 → pathSourceNote 要的点（「盘中」页用）。映射与服务端 price_intraday.chain_source / STALE_FILE_SOURCE 同一套
// （测试逐个取值对照）。快照原样带着 underlying_price_source，所以这页不依赖服务进程是不是新版本
export function snapshotSourcePoints(snaps) {
  return snaps.map((s) => {
    const raw = String(s.underlying_price_source || "");
    const source = raw === "demo" ? "demo" : ["cboe", "yfinance"].find((n) => raw.startsWith(`${n}_`)) || null;
    return { t: String(s.ts || "").slice(11, 16), source, ...(raw === "cboe_stale_intraday" ? { stale_file: true } : {}) };
  });
}

// 期权链来源说明（分钟图水平路径下、「盘中」页页头）。分钟图的点由服务端 price_intraday.level_path 给，
// 「盘中」页的点由上面 snapshotSourcePoints 给。没记的照说没记，不默认写成 CBOE
export function pathSourceNote(points) {
  // 一个点都没有 source 这个键 ⇒ 服务进程比页面旧（代码快进后没重启），不是快照没记。按键判、不按值判
  if (!points.some((p) => "source" in p)) return "Alpha Bot 服务还是旧版本，重启后这里会写期权链来源。";
  const NAMES = { cboe: "CBOE", yfinance: "Yahoo 备用源", demo: SOURCE_LABEL.demo };
  const counts = new Map();
  for (const p of points) { const k = NAMES[p.source] ? p.source : null; counts.set(k, (counts.get(k) || 0) + 1); }
  const part = (k, n) => (k ? `${n} 张 ${NAMES[k]}` : `${n} 张没记来源`);
  let text;
  if (counts.size === 1) text = `期权链来源：${NAMES[[...counts.keys()][0]] || "没记来源"}。`;
  else {       // 「没记来源」不算一个源：认得出的源不到两个就不说「不止一个」
    const several = [...counts.keys()].filter(Boolean).length > 1;
    text = `期权链来源${several ? "不止一个" : ""}：${[...counts].map(([k, n]) => part(k, n)).join("、")}。`;
  }
  if (counts.has("yfinance")) {
    if (counts.size > 1) {
      const runs = [];          // 连着用备用源的点并成一段 [首, 末]
      points.forEach((p, i) => {
        if (p.source !== "yfinance") return;
        if (i > 0 && points[i - 1].source === "yfinance") runs[runs.length - 1][1] = p.t;
        else runs.push([p.t, p.t]);
      });
      const shown = runs.slice(0, 4).map(([a, b]) => (a === b ? a : `${a}–${b}`)).join("、");
      text += `用 Yahoo 备用源的点在 ${shown}${runs.length > 4 ? ` 等共 ${runs.length} 段` : ""}。`;
    }
    text += "Yahoo 备用源只在 CBOE 文件陈旧时用，没有交易所 Greeks。";
    if (counts.has("cboe")) text += "两个源的 IV 来路也不同，换源处水平的跳动不一定是市场变化。";
  }
  const stale = points.filter((p) => p.stale_file).length;
  if (stale) text += `其中 ${stale} 张拍到的是收盘后仍是盘中版本的 CBOE 文件。`;
  return text;
}

export function signChip(sign) {
  if (sign === "positive") return h("span", { class: "chip pos" }, "正 gamma");
  if (sign === "negative") return h("span", { class: "chip neg" }, "负 gamma");
  if (sign === "zero") return h("span", { class: "chip" }, "零");
  return h("span", { class: "chip" }, "不可得");
}

export function timeAgo(sec) {
  if (!isNum(sec)) return "";
  if (sec < 60) return `${Math.round(sec)} 秒前`;
  return `${Math.round(sec / 60)} 分钟前`;
}

export function panel(title, opts = {}, ...body) {
  return h("section", { class: `panel ${opts.class || ""}` },
    (title || opts.right) ? h("div", { class: "panel-head" },
      h("div", {}, title ? h("h2", {}, title) : null, opts.sub ? h("div", { class: "small muted" }, opts.sub) : null),
      opts.right || null) : null,
    ...body);
}

export function seg(options, value, onChange, label) {
  const wrap = h("div", { class: "seg", role: "group", "aria-label": label || "" });
  for (const [v, text] of options) {
    wrap.append(h("button", {
      type: "button", "aria-pressed": String(v === value),
      onclick: () => { if (v !== value) onChange(v); },
    }, text));
  }
  return wrap;
}

export function table(cols, rows, opts = {}) {
  const thead = h("thead", {}, h("tr", {}, cols.map((c) => h("th", { class: c.cls || "", scope: "col" }, c.label))));
  const tbody = h("tbody");
  for (const r of rows) {
    const tr = h("tr", { class: opts.rowClass ? opts.rowClass(r) : "" });
    if (opts.onRow) { tr.classList.add("link"); tr.tabIndex = 0; tr.addEventListener("click", () => opts.onRow(r));
      tr.addEventListener("keydown", (e) => { if (e.key === "Enter") opts.onRow(r); }); }
    for (const c of cols) {
      const v = c.render(r);
      tr.append(v instanceof Node && v.tagName === "TD" ? v : h("td", { class: c.cls || "" }, v));
    }
    tbody.append(tr);
  }
  return h("div", { class: "table-wrap" }, h("table", { class: opts.class || "" }, thead, tbody));
}

export function downloadCSV(filename, cols, rows) {
  const esc = (s) => { const t = String(s ?? ""); return /[",\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t; };
  const lines = [cols.map((c) => esc(c.label)).join(",")];
  for (const r of rows) lines.push(cols.map((c) => esc(c.csv ? c.csv(r) : "")).join(","));
  const blob = new Blob(["﻿" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = h("a", { href: URL.createObjectURL(blob), download: filename });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

export function loading(text = "加载中…") { return h("div", { class: "empty" }, text); }
export function errorBox(e) { return h("div", { class: "empty err" }, `出错了：${e.message || e}`); }

const store = (() => { try { return window.localStorage; } catch { return null; } })();
// `allowed`：允许的取值。存着的不在里面（以后某版改过、删过选项名）就用缺省——桌面窗口自 v0.45.883 起一直留着这些选择，
// 一个认不出的旧值不能让页面每次打开都报错、窗口里又没处清
export function pref(key, fallback, allowed) {
  let v;
  try { v = store && store.getItem(`alphabot:${key}`); v = v === null || v === undefined ? fallback : JSON.parse(v); }
  catch { return fallback; }
  return allowed && !allowed.includes(v) ? fallback : v;
}
export function setPref(key, value) {
  try { store && store.setItem(`alphabot:${key}`, JSON.stringify(value)); } catch { /* 隐私模式等：只是不记住 */ }
}

// replaceChildren 会把 null 渲染成字面 "null"；条件渲染一律经这里
export function fill(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
}

// 各页的「怎么读这页」入口：id 必须是 pages/help.js SECTIONS 里登记过的（tests/test_alphabot.py 核对）
export const helpLink = (id) => h("a", { class: "help-link", href: `#/help/${id}` }, "怎么读这页 ?");

// 服务端文案沿用本地 markdown 报告的 **加粗** 记号；前端是纯文本，去掉记号
export const plain = (s) => String(s ?? "").replace(/\*\*/g, "");
