// Alpha Bot 前端入口：hash 路由 + 顶栏（搜索 / 交易时段）+ 各页面。
import { api, h, errorBox, loading, pref, setPref, fill } from "./lib.js";
import { disposeAll } from "./charts.js";
import { renderOverview } from "./pages/overview.js";
import { renderTicker } from "./pages/ticker.js";
import { renderIntraday } from "./pages/intraday.js";
import { renderLedger } from "./pages/ledger.js";
import { renderStraddle } from "./pages/straddle.js";
import { renderHedge } from "./pages/hedge.js";
import { renderWheel } from "./pages/wheel.js";
import { renderCompare } from "./pages/compare.js";
import { renderSectors } from "./pages/sectors.js";
import { renderFutures } from "./pages/futures.js";
import { renderDarkpool, PREF_KEY as DARKPOOL_PREF } from "./pages/darkpool.js";
import { renderNight, PREF_KEY as NIGHT_PREF } from "./pages/night.js";
import { renderDeep } from "./pages/deep.js";
import { renderWheelScreen } from "./pages/wheel_screen.js";
import { renderResults } from "./pages/results.js";
import { renderMethod } from "./pages/method.js";
import { renderHelp } from "./pages/help.js";
import { initChat } from "./chat.js";

export const state = { meta: null };
const app = document.getElementById("app");

export async function refreshMeta() {
  state.meta = await api("/api/meta");
  const s = state.meta.session || {};
  const sess = document.getElementById("session");
  fill(sess, 
    h("span", { class: `dot ${s.live ? "on" : ""}`, "aria-hidden": "true" }),
    h("span", {}, s.live ? "美股盘中" : (s.trading_day ? "今日已收盘 / 未开盘" : "非交易日")),
    h("span", { class: "num" }, (s.now_et || "").slice(11, 16) + " ET"),
  );
  document.getElementById("demo-banner").hidden = !state.meta.demo;
  // v0.45.713：启动时代理探活失败 ⇒ yfinance 直连（常被 Yahoo 限流），横幅讲明原因与修法
  const ob = state.meta.outbound;
  const obBanner = document.getElementById("outbound-banner");
  if (!restarting) {
    obBanner.hidden = !(ob && ob.mode === "unchanged");
    // 代理是启动时探的：代理起来之后重启一次就走上了 ⇒ 这条横幅也给重启按钮
    fill(obBanner, ...(obBanner.hidden ? [] : [`未走代理 · ${ob.detail}`, restartButton(state.meta)]));
  }
  // v0.45.726：磁盘上的代码比正在跑的新 ⇒ 横幅（生产代码目录每个扫描日自动快进；没重启的进程新旧混用）。
  // v0.45.730：服务端根本没报 code ⇒ 它比这个页面旧（726 前起的进程）——页面文件每次现读磁盘、磁盘只往前走，
  // 页面认得 code 而服务不报只可能是服务旧 ⇒ 同样挂横幅（此前这里只在页脚写「版本未知」，偏偏是该重启的时候）
  const serverOlder = !Object.prototype.hasOwnProperty.call(state.meta, "code");
  const cv = state.meta.code;
  const cvBanner = document.getElementById("code-banner");
  if (!restarting) {
    cvBanner.hidden = !(serverOlder || (cv && cv.stale === true));
    // 「服务比页面旧」那种服务不认识重启接口（can_restart 也不会报）⇒ 没有按钮，只能停止后重开
    fill(cvBanner, ...(cvBanner.hidden ? [] : [serverOlder ? OLDER_SERVER_BANNER : codeBannerText(cv, state.meta),
      serverOlder ? null : restartButton(state.meta)]));
    cvBanner.title = cvBanner.hidden || serverOlder ? "" : (cv.on_disk_subject || "");
  }
  const dl = document.getElementById("ticker-list");
  fill(dl, ...[...(state.meta.watchlist?.tickers || []), ...Object.values(state.meta.watchlist?.index_labels || {})]
    .map((t) => h("option", { value: t })));
  fill(document.getElementById("foot"),
    h("span", {}, `Alpha Bot ${state.meta.version} · `, codeLabel(cv), autostartLabel(state.meta),
      " · 本机运行，只读卖权账本、财报跨式账本与对冲账本 · 以下为公开信息研究与情景推演，不构成投资建议。"),
    h("span", {}, state.meta.can_restart ? h("button", { class: "link-btn", type: "button", onclick: restartServer }, "重启服务") : null,
      state.meta.can_restart && state.meta.can_shutdown ? " · " : null,
      state.meta.can_shutdown ? h("button", { class: "link-btn", type: "button", onclick: stopServer }, "停止服务") : null),
  );
  return state.meta;
}

// 页脚的代码版本（v0.45.726）：正在跑的提交 + 启动时刻；判不了照实写——判不了 ≠ 没更新
function codeLabel(cv) {
  if (!cv) return "代码版本：服务端没报（它比这个页面旧，见顶部横幅）";
  if (!cv.running) return h("span", { title: cv.reason || "" }, "代码版本判不了");
  const t = new Date(cv.started_at || "");
  const when = isNaN(t) ? "" : `，${t.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false })} 启动`;
  return h("span", { title: cv.running_subject || "" }, `代码 ${cv.running}${when}`,
    cv.available ? null : `（有没有更新判不了：${cv.reason || "原因未知"}）`);
}

// 开盘前自动启动（v0.45.844）：装没装、这个进程是不是它起的、上一次结局失败没有。服务端没报这个键（旧进程）⇒ 不写
// （「服务比页面旧」另有横幅）；演示模式不写
export function autostartLabel(meta) {
  const a = meta?.autostart;
  if (!a || meta.demo) return null;
  const last = a.last || null;
  const tip = last ? `上一次核对：${last.at_et || "—"} ${last.outcome || ""} ${last.detail || ""}` : "还没有核对记录";
  let text;
  if (a.installed === false) text = "开盘前自动启动：没装（盘中快照只在 Alpha Bot 开着时拍，见帮助）";
  else if (a.installed !== true) text = "开盘前自动启动：装没装判不了";
  else if (last && last.failed) text = `开盘前自动启动：上一次失败（${last.outcome}）`;
  else text = a.origin ? "开盘前自动启动：已装，这次就是它起的（关窗不停）" : "开盘前自动启动：已装";
  return h("span", { title: tip }, " · ", text);
}

// 没重启的服务是新旧混用：页面文件刷新就是新的、部分功能第一次用到时才载入（也是新的），其余仍是启动时的旧代码
// （v0.45.730 更正：726 的横幅说新代码要重启后才生效，实际一部分新代码已经在用）
const RESTART_HOWTO = "新旧混用可能出错——请重启：页脚「停止服务」后，再双击 Alpha Bot.app 或重新运行启动命令";
const RESTART_CLICK = "新旧混用可能出错——点右边的「重启」（窗口不用关，几秒钟）";
const OLDER_SERVER_BANNER = "服务比页面旧 · 这个 Alpha Bot 进程是在代码更新之前启动的（还不会报代码版本），"
  + `页面已是新的、服务还是旧的，${RESTART_HOWTO}`;

function codeBannerText(cv, meta) {
  const n = Number.isInteger(cv.behind) && cv.behind > 0 ? `新了 ${cv.behind} 个提交` : "与正在运行的不同";
  return `代码已更新 · 磁盘上的代码${n}（运行中 ${cv.running} → 磁盘 ${cv.on_disk}）。`
    + `服务还在跑启动时的代码，刷新后的页面和部分功能会读到新代码，${meta?.can_restart ? RESTART_CLICK : RESTART_HOWTO}`;
}

// 原地重启（v0.45.845）：服务收尾后在同一个进程里重新载入磁盘上的代码，监听端口不放开 ⇒ 窗口不会被关。
// 进程号不变，认「已经是新进程」靠 /api/ping 的 boot 变了。重启期间不让每分钟那次 refreshMeta 把横幅改回去
let restarting = false;
export const RESTART_WAIT_SEC = 120;
function restartButton(meta) {
  return meta?.can_restart ? h("button", { class: "link-btn banner-btn", type: "button", onclick: restartServer }, "重启") : null;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function restartServer() {
  if (restarting) return;
  if (!confirm("重启 Alpha Bot 服务、载入磁盘上的代码？\n\n窗口不用关，通常几秒钟。正在拍的那张盘中快照会先写完（最多等 30 秒）；"
    + "盯盘和成交活跃度的上一拍对照会从头来。")) return;
  const before = state.meta?.boot;
  restarting = true;
  const banner = document.getElementById("code-banner");
  try { await api("/api/restart", { method: "POST" }); }
  catch (e) { restarting = false; alert(`重启没发起：${e.message}`); return; }
  document.getElementById("outbound-banner").hidden = true;      // 上面还挂着一个「重启」按钮，收起来
  banner.hidden = false; banner.title = "";
  fill(banner, "正在重启 · 服务在重新载入代码，好了页面会自己刷新……");
  // 按时刻截止、每次询问自带 5 秒时限：重启那几秒端口有人听没人答，不设时限的话一次询问就能一直挂着，
  // 新进程要是卡在启动途中，「没等到」永远不会出现
  const deadline = Date.now() + RESTART_WAIT_SEC * 1000;
  while (Date.now() < deadline) {
    await sleep(1000);
    try {
      const p = await api("/api/ping", { signal: AbortSignal.timeout(5000) });
      if (p.boot && p.boot !== before) { location.reload(); return; }
    } catch (e) { /* 新进程还没开始接请求：接着等 */ }
  }
  restarting = false;
  // 用弹窗而不是横幅：横幅每分钟会被 refreshMeta 按实际状态重写，这句话留不住
  alert(`重启没等到：等了 ${RESTART_WAIT_SEC} 秒服务还没以新进程应答。\n看日志 ~/Library/Logs/Alpha Bot/server.log，`
    + "或页脚「停止服务」后重新打开 Alpha Bot。");
  refreshMeta().catch(() => {});                 // 把收起来的横幅按实际状态放回去
}

async function stopServer() {
  if (!confirm("停止 Alpha Bot 本机服务？盘中定时快照也会一起停。")) return;
  try { await api("/api/shutdown", { method: "POST" }); }
  catch (e) { alert(`停止失败：${e.message}`); return; }
  // 服务已停：别再轮询 / 路由，否则之后同端口再起服务时，这个旧页面会把顶栏、页脚又填回来
  clearInterval(metaTimer);
  window.removeEventListener("hashchange", route);
  seq++;
  disposeAll();
  fill(app, h("div", { class: "panel stopped" },
    h("h2", {}, "服务已停止"),
    h("p", {}, "可以关掉这个页面。再次使用：双击 Alpha Bot.app，或在终端运行 make -C ~/alpha-hive-prod alphabot。")));
  fill(document.getElementById("foot"));
  fill(document.getElementById("session"));
}

export function tickers() { return state.meta?.watchlist?.tickers || []; }
// 代码规范化：指数的展示名（SPX / ^SPX / $SPX）→ CBOE 文件名；映射表只取 /api/meta 的 index_labels（同服务端 INDEX_ALIASES）。
// 搜索框和路由都经它：#/t/SPX 与 #/t/_SPX 是同一页，侧栏高亮 / 自选判断只认一种写法
export function canonTicker(raw) {
  const s = String(raw || "").trim().toUpperCase();
  const byLabel = Object.fromEntries(Object.entries(state.meta?.watchlist?.index_labels || {}).map(([k, v]) => [v, k]));
  return byLabel[s.replace(/^[\^$]/, "")] || s;
}
export function go(hash) { if (location.hash !== hash) location.hash = hash; else route(); }
// 规范化重定向（缺代码 / 小写 / 指数展示名 → 规范写法）：替换当前历史项而不是新增一项，
// 否则「后退」会回到别名地址、又被重定向回来，退不出去（二次检查 #1）
function redirect(hash) { if (location.hash !== hash) location.replace(hash); else route(); }

document.getElementById("search").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = document.getElementById("search-input");
  const t = canonTicker(input.value);
  if (!/^[A-Z_][A-Z0-9.\-]{0,9}$/.test(t)) { input.setCustomValidity("代码格式不对"); input.reportValidity(); return; }
  input.setCustomValidity(""); input.value = "";
  const onIntraday = location.hash.startsWith("#/intraday");
  go(onIntraday ? `#/intraday/${t}` : `#/t/${t}/levels`);
});
document.getElementById("search-input").addEventListener("input", (e) => e.target.setCustomValidity(""));

let seq = 0;
async function route() {
  const my = ++seq;
  disposeAll();
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  const [page = "overview", a, b] = parts;
  const navKey = { t: "ticker" }[page] || page;
  document.querySelectorAll(".nav a").forEach((el) => {
    if (el.dataset.nav === navKey) el.setAttribute("aria-current", "page"); else el.removeAttribute("aria-current");
  });
  fill(app, loading());
  const alive = () => my === seq;
  try {
    if (!state.meta) await refreshMeta();
    if (page === "overview") await renderOverview(app, alive);
    else if (page === "t") {
      const t = a ? canonTicker(a) : pref("lastTicker", tickers()[0] || "NVDA");
      if (!a || t !== a) { redirect(`#/t/${encodeURIComponent(t)}/${b || "levels"}`); return; }
      setPref("lastTicker", t);
      await renderTicker(app, t, b || "levels", alive);
    } else if (page === "intraday") {
      const focus = state.meta.settings?.focus || [];
      const t = a ? canonTicker(a) : (focus[0] || pref("lastTicker", "NVDA"));
      if (!a || t !== a) { redirect(`#/intraday/${encodeURIComponent(t)}`); return; }
      await renderIntraday(app, t, alive);
    } else if (page === "ledger") await renderLedger(app, alive);
    else if (page === "straddle") await renderStraddle(app, alive);
    else if (page === "hedge") await renderHedge(app, alive);
    else if (page === "wheel") await (a === "screen" ? renderWheelScreen(app, alive) : renderWheel(app, alive));
    else if (page === "deep") {
      // 扫描侧的代码写法（BRK-B），不走 canonTicker（那是 CBOE / 指数的写法）；缺代码 ⇒ 上次看的那只
      const dt = String(a || pref("lastTicker", "NVDA")).toUpperCase().replace(".", "-");
      if (a !== dt) { redirect(`#/deep/${encodeURIComponent(dt)}`); return; }
      await renderDeep(app, dt, alive);
    }
    else if (page === "compare") await renderCompare(app, a ? a.toUpperCase() : null, alive);
    else if (page === "sectors") await renderSectors(app, alive);
    else if (page === "futures") await renderFutures(app, alive);
    else if (page === "darkpool") {
      // FINRA 周数据的写法（BRK.B）；Yahoo / 日数据的写法由服务端换。缺代码 ⇒ 上次在这页看的那只
      // 没给代码时借「上次看的标的」，但那可能是指数代码——FINRA 没有指数，不是普通股票代码的就退到 NVDA；地址里明写的坏代码照样报错
      const norm = (v) => String(v || "").trim().toUpperCase().replace(/[-/]/g, ".");
      const remembered = norm(pref(DARKPOOL_PREF, pref("lastTicker", "NVDA")));
      const ds = a ? norm(a) : (/^[A-Z]{1,6}(\.[A-Z]{1,2})?$/.test(remembered) ? remembered : "NVDA");
      if (a !== ds) { redirect(`#/darkpool/${encodeURIComponent(ds)}`); return; }
      await renderDarkpool(app, ds, alive);
    }
    else if (page === "night") {
      // 扫描名单的写法（BRK-B）。缺代码 ⇒ 上次在这页看的那只；只借本页自己记的（别页记的可能是指数代码）
      const norm = (v) => String(v || "").trim().toUpperCase().replace(/[./]/g, "-");
      const remembered = norm(pref(NIGHT_PREF, "NVDA"));
      const ns = a ? norm(a) : (/^[A-Z]{1,6}(-[A-Z]{1,2})?$/.test(remembered) ? remembered : "NVDA");
      if (a !== ns) { redirect(`#/night/${encodeURIComponent(ns)}`); return; }
      await renderNight(app, ns, alive);
    }
    else if (page === "results") await renderResults(app, a, alive);
    else if (page === "method") await renderMethod(app, alive);
    else if (page === "help") await renderHelp(app, a, alive);
    else fill(app, h("div", { class: "empty" }, "没有这个页面。"), h("p", { class: "c" }, h("a", { href: "#/" }, "回总览")));
  } catch (e) {
    console.error(e);
    if (alive()) fill(app, errorBox(e));
  }
  if (alive()) app.focus({ preventScroll: true });
}

window.addEventListener("hashchange", route);
const metaTimer = setInterval(() => { refreshMeta().catch(() => {}); }, 60000);
initChat();
route();
