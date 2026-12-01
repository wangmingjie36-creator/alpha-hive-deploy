// 到价提醒（v0.45.836）：「标的 → 水平」页底下一块。价格穿过你设的位置时，Alpha Bot 在本机弹一条 macOS 通知。
// 只提醒、不做决定；位置是设的那一刻的数（从 Zero Gamma / Major± 设的也不跟着水平变）。规则与检查都在服务端，这里只显示与提交。
import { api, h, num, money, isNum, panel, table, fill, errorBox } from "../lib.js";

const CHECK_REASON = {
  demo: "演示模式不检查提醒。",
  no_checker: "这个 Alpha Bot 没在检查提醒（用 --no-poll 起的，或检查线程没起来）。提醒存着，换一个正常起的 Alpha Bot 才会弹。",
  store_unreadable: "提醒文件读不了：这时不检查，也不会把文件当成空的。",
  session_closed: "现在不在常规交易时段，不检查；开盘后自动开始。",
};
const LAST_REASON = {
  no_active: "没有生效的提醒，没发请求",
  rate_limited: "Yahoo 限流，暂停",
  session_closed: "不在常规时段",
  store_unreadable: "提醒文件读不了",
};
const STATUS = { active: "等待中", fired: "已触发", cancelled: "已取消", expired: "已过期" };
const DIR = { above: "涨到", below: "跌到" };

function etStamp(d) {
  const ago = isNum(d.cache_age_sec) ? d.cache_age_sec : 0;
  const s = new Date(Date.now() - ago * 1000).toLocaleString("sv-SE", { timeZone: "America/New_York", hour12: false });
  return `${s.slice(5, 16)} 美东`;
}
const hhmm = (iso) => (iso || "").replace("T", " ").slice(5, 16);

export function alertsPanel(box, d, t, alive) {
  const v = d.views?.le_45dte || {};
  const zg = v.zero_gamma || {};
  const mj = v.majors || {};
  const when = etStamp(d);
  const quick = [
    ["zero_gamma", "Zero Gamma", zg.nearest],
    ["major_pos", "Major+", mj.net_major_pos_strike],
    ["major_neg", "Major−", mj.net_major_neg_strike],
  ].filter(([, , x]) => isNum(x));
  const msg = h("p", { class: "small muted" });
  const listBox = h("div", {}, h("div", { class: "empty" }, "读提醒中…"));
  const statusBox = h("div", {});

  let busy = false;      // 连点两下只提交一次（服务端也按同票同位置同方向去重）
  async function add(source, level, note) {
    if (busy) return;
    busy = true;
    msg.textContent = "提交中…";
    try {
      const a = await api("/api/alerts", { method: "POST", body: { ticker: t, level, source, note, ref_price: d.underlying_price } });
      msg.textContent = a.duplicate ? `已经有这条了：${t} ${DIR[a.direction]} ${num(a.level)}，没再加一条。`
        : `已设：${t} ${DIR[a.direction]} ${num(a.level)}（设的时候价 ${num(a.created_price)}，`
        + `${a.created_price_source === "yahoo_quote" ? "Yahoo 报价" : "页面上的价，报价接口没取到"}）。`;
    } catch (e) {
      msg.textContent = `没设上：${e.message}`;
    }
    busy = false;
    load();
  }

  const input = h("input", { class: "sel num", type: "number", step: "0.01", min: "0", placeholder: "价格", "aria-label": "提醒价格", style: { width: "110px" } });
  const manual = h("form", { class: "controls", onsubmit: (e) => { e.preventDefault(); const x = parseFloat(input.value); if (isNum(x)) add("manual", x, ""); } },
    input, h("button", { class: "btn", type: "submit" }, "设提醒"));
  const quickBtns = quick.map(([k, label, x]) => h("button", { class: "btn", type: "button", onclick: () => add(k, x, `≤45 天视图 · ${when} 现算`) },
    `${label} ${num(x)}`));
  const testBtn = h("button", { class: "btn", type: "button", onclick: async (e) => {
    e.target.disabled = true;
    try {
      const r = await api("/api/alerts/test-notify", { method: "POST" });
      msg.textContent = r.ok ? "测试通知已交给系统。没看到：查「系统设置 → 通知」里是否允许，以及勿扰 / 专注模式。"
        : `测试通知没发出去：${r.detail || "原因不明"}`;
    } catch (err) { msg.textContent = `测试通知出错：${err.message}`; }
    e.target.disabled = false;
  } }, "发一条测试通知");

  async function load() {
    let r;
    try { r = await api(`/api/alerts?ticker=${encodeURIComponent(t)}`); } catch (e) { if (alive()) fill(listBox, errorBox(e)); return; }
    if (!alive() || !box.isConnected) return;
    const ck = r.checker || {};
    const st = ck.status || {};
    const line = [];
    if (r.store_error) line.push(h("p", { class: "callout warn" }, `提醒文件读不了（${r.path}）：${r.store_error}。不会当成空的，也不会检查；修好或从备份恢复后自动恢复。`));
    if (ck.active) {
      const last = st.last_check_et ? `上次检查 ${hhmm(st.last_check_et)} 美东` : "还没检查过";
      const why = st.last_reason ? `（${LAST_REASON[st.last_reason] || st.last_reason}${isNum(st.retry_after_sec) ? `，约 ${num(st.retry_after_sec, 0)} 秒后再试` : ""}）` : "";
      const skipped = Object.entries(st.last_skipped || {});
      const trouble = (st.last_reason && st.last_reason !== "no_active") || skipped.length > 0;
      line.push(h("p", { class: trouble ? "callout warn" : "small muted" }, `正在检查：常规时段每 ${r.rules.check_every_sec} 秒看一次 Yahoo 报价。${last}${why}。`
        + (skipped.length ? `这一轮没判：${skipped.map(([k, x]) => `${k}（${r.reasons[x] || x}）`).join("、")}。` : "")
        + (st.notify_failures ? ` 弹通知失败过 ${st.notify_failures} 次，见下表。` : "")));
    } else {
      line.push(h("p", { class: ck.reason === "session_closed" ? "small muted" : "callout warn" }, CHECK_REASON[ck.reason] || `没在检查（${ck.reason}）`));
    }
    fill(statusBox, ...line);
    const rows = r.alerts || [];
    const others = (r.n_active_all || 0) - rows.filter((a) => a.status === "active").length;
    const cols = [
      { label: "状态", render: (a) => h("span", { class: `chip ${a.status === "fired" ? "warn" : ""}` }, STATUS[a.status] || a.status) },
      { label: "等", render: (a) => `${DIR[a.direction]} ${num(a.level)}`, cls: "num" },
      { label: "位置来源", render: (a) => (a.valid_through ? `${a.label} · 只在 ${a.valid_through} 这一场有效` : a.label) },
      { label: "设的时候", render: (a) => `${hhmm(a.created_at)} · 价 ${num(a.created_price)}`, cls: "num" },
      { label: "触发", render: (a) => (a.status === "fired"
        ? `${hhmm(a.fired_at)} · 价 ${num(a.fired_price)}${a.notified === false ? ` · 通知没弹出（${a.notify_error || "原因不明"}）`
          : a.notified == null ? " · 通知弹没弹不知道（改状态后、弹通知前进程可能中断了）" : ""}`
        : a.status === "cancelled" ? `取消于 ${hhmm(a.cancelled_at)}`
          : a.status === "expired" ? "那一场收盘前没碰到，已过期" : "—"), cls: "num" },
      { label: "", render: (a) => (a.status === "active" ? h("button", { class: "btn", type: "button", onclick: async (e) => {
        e.target.disabled = true;      // 连点两下第二下会回「没有这条生效的提醒」，把成功说成失败
        try { await api(`/api/alerts/${encodeURIComponent(a.id)}`, { method: "DELETE" }); } catch (e) { msg.textContent = `取消失败：${e.message}`; }
        load();
      } }, "取消") : "") },
    ];
    fill(listBox, rows.length ? table(cols, rows.slice().reverse()) : h("div", { class: "empty" }, "这只票还没有提醒。"),
      others > 0 ? h("p", { class: "small muted" }, `其他票还有 ${others} 条生效的提醒。`) : null);
  }

  fill(box, panel("到价提醒", {
    sub: `价格穿过你设的位置时，在这台 Mac 上弹一条通知（一次性：弹过就转成「已触发」）。现价 ${money(d.underlying_price)}`,
    right: testBtn,
  },
  h("div", { class: "controls" }, ...quickBtns, manual),
  msg, statusBox, listBox,
  h("details", { class: "small muted" }, h("summary", {}, "这个提醒怎么工作、有哪些限制"),
    h("ul", {},
      h("li", {}, "方向在设的时候按当时的价定：位置在价上就等涨到，在价下就等跌到；正好碰到也算。"),
      h("li", {}, "从 Zero Gamma / Major± 设的，存的是这次现算的值（≤45 天视图），之后水平怎么变它都不跟。想跟新值就取消、重设。"),
      h("li", {}, "从水平设的只在对应的那一场有效（盘中设 = 今天；收盘后设 = 下一个交易日），收盘前没碰到就转成「已过期」。隔天才碰到的记录就是「历史水平叠其后价格」，检验冻结前不提供。手填的价格不过期。"),
      h("li", {}, "只在常规交易时段检查，只认这一场的报价（开盘头几秒报价接口给的还是昨天的收盘，不算）。报价会晚几秒到十几秒。"),
      h("li", {}, "是定时看一眼，不是盯着每一笔：只看每一轮那一刻的价，两轮之间穿过去又回来的会错过。"),
      h("li", {}, "Alpha Bot 要开着才会检查；关了就不弹，开回来也不补弹错过的。两个 Alpha Bot 同时开着只弹一次。"),
      h("li", {}, "通知只在这台 Mac 上弹，不发手机、不发 Slack。系统设置里没允许通知、或开着勿扰 / 专注模式，通知会悄悄不见——所以触发记录在上表里另留一份。"),
      h("li", {}, "只是提醒，不是买卖建议；不下单、不改任何账本。")))));
  load();
}
