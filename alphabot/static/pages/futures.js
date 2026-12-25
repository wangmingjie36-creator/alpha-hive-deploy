// 期指（v0.45.856）：美股股指期货报价 + 选中那只这一场的分钟走势 + 相对现货的升贴水 + VIX 月度期货 + 原油 / 黄金 / 10 年美债。
// 数都由 /api/futures 算好（口径见帮助页 #/help/futures 与 alphabot/futures.py），这里只排版。
// 续刷：每 `refresh_sec` 秒问一次本机服务；真正打不打 Yahoo / CBOE 由服务端的缓存与失败冷却决定（请求量的硬上限在那边）。
import { api, h, num, isNum, panel, seg, pref, setPref, fill, loading, timeAgo, signedPct, helpLink, table } from "../lib.js";
import { lines, release } from "../charts.js";

const PREF_KEY = "futures.key";
const tone = (v) => (isNum(v) ? (v > 0 ? "up" : v < 0 ? "down" : "") : "");
const signed = (v, dp = 2) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${num(Math.abs(v), dp)}` : "—");
const hm = (iso) => (iso ? String(iso).replace("T", " ").slice(5, 16) : "—");
// 纵轴把参考线也包进来：自动缩放只看数据，参考线（现货收盘时的期货价 / VIX 现货）落在范围外就被裁掉、看不见
function span(vals, dp) {
  const v = vals.filter(isNum);
  if (!v.length) return {};
  const lo = Math.min(...v), hi = Math.max(...v), pad = Math.max((hi - lo) * 0.08, Math.abs(hi) * 0.0005), k = 10 ** dp;
  return { yMin: Math.floor((lo - pad) * k) / k, yMax: Math.ceil((hi + pad) * k) / k };
}
const STATE_ZH = { REGULAR: "盘中", PRE: "盘前", PREPRE: "盘前", POST: "盘后", POSTPOST: "已收盘", CLOSED: "已收盘" };

export async function renderFutures(app, routeAlive) {
  const host = h("div", {});
  fill(app, host);
  const alive = () => routeAlive() && host.isConnected;
  let key = pref(PREF_KEY, "ES", ["ES", "NQ", "YM", "RTY"]);
  let last = null, timer = null, seq = 0, busy = false;
  const charts = [];

  async function load(refresh, manual = false) {
    const mine = ++seq;
    clearTimeout(timer);
    busy = true;
    if (last && manual) draw(last);
    let r;
    try {
      r = await api(`/api/futures?key=${encodeURIComponent(key)}${refresh ? "&refresh=1" : ""}`);
    } catch (e) {
      if (!alive() || mine !== seq) return;
      busy = false;
      again(last);
      if (last) { last = { ...last, _error: e.message }; draw(last); } else {
        fill(host, head(null), h("div", { class: "empty err" }, `期指取不到：${e.message}`),
          h("p", { class: "c" }, h("button", { class: "btn", type: "button", onclick: () => { fill(host, loading()); load(true, true); } }, "重试")));
      }
      return;
    }
    if (!alive() || mine !== seq) return;
    busy = false;
    last = r;
    draw(r);
    again(r);
  }

  function again(r) {
    const sec = r?.available && isNum(r.refresh_sec) ? r.refresh_sec : 60;
    timer = setTimeout(() => { if (alive()) load(false); }, sec * 1000);
  }

  function pick(k) {
    if (k === key) return;
    key = k; setPref(PREF_KEY, k);
    load(false, true);
  }

  function head(r) {
    const opts = (r?.rules?.index_futures || []).map((f) => [f.key, f.key]);
    return h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "期指", h("span", { class: "sub" }, "美股股指期货 · VIX 期货")), helpLink("futures")),
      h("div", { class: "controls" },
        opts.length ? seg(opts, key, pick, "走势图看哪只") : null,
        h("button", { class: "btn", type: "button", disabled: busy, onclick: () => load(true, true) }, busy ? "刷新中…" : "刷新")));
  }

  function basisCell(row, r) {
    const b = row.basis || {};
    if (!isNum(b.basis)) return h("span", { class: "muted", title: b.reason_zh || "" }, b.reason_zh ? `没有：${b.reason_zh}` : "—");
    const when = b.mode === "live" ? `${hm(b.et)} 那一分钟` : `现货 ${b.cash_date} 收盘那一刻`;
    return h("span", { title: `期货 ${num(b.fut_price, 2)} − 指数 ${num(b.cash_price ?? b.cash_close, 2)}（${when}）` },
      h("b", { class: "num" }, signed(b.basis, 2)), " 点",
      h("span", { class: "sub" }, ` ${signed(b.basis_pct, 3)}% · ${b.mode === "live" ? `盘中 ${hm(b.et).slice(6)}` : "收盘时"}`));
  }

  function impliedCell(row, r) {
    if (r.session?.live) {
      return h("span", { class: "muted" }, "现货在交易，看左边");
    }
    const ic = row.implied_cash || {};
    if (!isNum(ic.change_pct)) return h("span", { class: "muted" }, "—");
    return h("span", { title: `期货现价 − 收盘基差 = ${num(ic.price, 2)}，对现货收盘 ${num(row.basis?.cash_close, 2)}` },
      h("b", { class: `num ${tone(ic.change_pct)}` }, signedPct(ic.change_pct, 2)),
      h("span", { class: "sub" }, ` ≈ ${num(ic.price, 2)}`));
  }

  function draw(r) {
    charts.splice(0).forEach(release);
    if (!r.available) {
      const wait = isNum(r.retry_after_sec) ? `，约 ${num(Math.max(r.retry_after_sec, 1), 0)} 秒后再试` : "";
      fill(host, head(r), panel(null, {}, h("div", { class: "empty" }, "期指现在取不到。"),
        h("p", { class: "callout warn" }, `原因：${r.reason_zh || r.reason || "未知"}${r.detail ? `（${r.detail}）` : ""}${wait}`)));
      return;
    }
    const scrollY = window.scrollY;
    const q = r.quotes || {};
    const live = !!r.session?.live;

    const idxTable = table([
      { label: "品种", render: (x) => h("span", {}, h("b", {}, x.key), ` ${x.name}`,
        h("span", { class: "sub" }, x.quote.contract ? ` ${x.quote.contract}`
          + (x.quote.expiry ? ` · ${x.quote.expiry} 到期（${x.quote.days_to_expiry} 天）` : "")
          + ({ expiry: "（Yahoo 这次没写合约月份，按到期日推的）", last_seen: "（Yahoo 这次没写合约月份，沿用上次那张）" }[x.quote.contract_from] || "") : "")) },
      { label: "现价", cls: "r", render: (x) => h("b", { class: "num" }, num(x.quote.price, 2)) },
      { label: "涨跌（对 Yahoo 昨收）", cls: "r", render: (x) => h("span", { class: `num ${tone(x.quote.change)}` },
        `${signed(x.quote.change, 2)}（${signedPct(x.quote.change_pct, 2)}）`) },
      { label: "最后成交", cls: "r", render: (x) => h("span", {}, hm(x.quote.last_trade_et),
        h("span", { class: "sub" }, x.quote.live ? ` · ${timeAgo(x.quote.lag_sec)}` : " · 休市 / 暂停")) },
      { label: "现货指数", cls: "r", render: (x) => h("span", {}, `${x.cash_name} ${num(x.cash_quote.price, 2)} `,
        h("span", { class: tone(x.cash_quote.change) }, signedPct(x.cash_quote.change_pct, 2)),
        h("span", { class: "sub" }, ` ${STATE_ZH[x.cash_quote.state] || x.cash_quote.state || ""}`)) },
      { label: "升贴水（期货 − 现货）", cls: "r", render: (x) => basisCell(x, r) },
      { label: live ? "隐含现货" : "隐含现货涨跌（按收盘基差）", cls: "r", render: (x) => impliedCell(x, r) },
    ], r.index, { onRow: (x) => pick(x.key), rowClass: (x) => (x.selected ? "sel" : "") });

    const sess = r.session || {};
    const sub = [sess.trading_day ? `现货${live ? "交易中" : "休市"}（${sess.date_et} ${sess.open}–${sess.close} ET）` : `现货今天（${sess.date_et}）不开盘`,
      `报价取于 ${timeAgo(q.age_sec) || "刚刚"}`, `每 ${num(r.refresh_sec, 0)} 秒自动刷新`].join(" · ");

    // 走势图
    const ch = r.chart;
    let chartPanel;
    if (!ch || !ch.points?.length) {
      chartPanel = panel(`${key} 这一场的分钟走势`, {}, h("div", { class: "empty" }, `这一场的走势画不出来${ch?.reason ? `：${r.rules.reasons[ch.reason] || ch.reason}` : ""}。`));
    } else {
      const el = h("div", { class: "chart", role: "img", "aria-label": `${key} 期货 ${ch.contract} 这一场的 1 分钟收盘走势` });
      const csub = [`${ch.contract} · 从 ${hm(ch.session_start_et)} ET 开始（CME 一场从美东 ${r.rules.session_open_et} 起）`,
        "1 分钟收盘价，约晚 10 分钟", ch.dropped_forming ? `没收完的 ${ch.dropped_forming} 根不画` : null].filter(Boolean).join(" · ");
      chartPanel = panel(`${key} 这一场的分钟走势`, { sub: csub }, el,
        ch.ref ? h("p", { class: "small muted" }, `虚线 = 现货 ${ch.ref.cash_date} 收盘那一刻（${hm(ch.ref.fut_et)} 那根）的期货价 ${num(ch.ref.price, 2)}：`
          + "期货在线上方 ≈ 现货按收盘基差折算是涨的。") : null);
      requestAnimationFrame(() => {
        if (!el.isConnected) return;
        charts.push(lines(el, { x: ch.points.map((p) => p.et.slice(5)), series: [{ name: key, data: ch.points.map((p) => p.close) }],
          hmarks: ch.ref ? [{ value: ch.ref.price, label: `现货收盘时 ${num(ch.ref.price, 2)}` }] : [], yFmt: (v) => num(v, 2),
          ...span([...ch.points.map((p) => p.close), ch.ref?.price], 0) }));
      });
    }

    // VIX 期货
    const v = r.vix || {};
    let vixPanel;
    if (v.reason) {
      vixPanel = panel("VIX 期货", {}, h("p", { class: "callout warn" }, `VIX 期货没取到：${v.reason_zh || v.reason}`),
        isNum(v.spot?.price) ? h("p", {}, `VIX 现货 ${num(v.spot.price, 2)}（${hm(v.spot.last_trade_et)} ET）`) : null);
    } else {
      const t = v.term || {}, read = r.vix_reads?.[t.shape];
      const el = h("div", { class: "chart short", role: "img", "aria-label": "VIX 月度期货曲线" });
      const pts = v.rows.map((x) => (isNum(x.last) ? x.last : x.prev_settle));
      vixPanel = panel("VIX 期货（月度合约）", { sub: `CBOE 延迟报价 · 更新于 ${hm(v.updated_et)} ET · 取于 ${timeAgo(v.age_sec) || "刚刚"}` },
        h("p", {}, `VIX 现货 ${num(v.spot?.price, 2)}`, h("span", { class: "sub" }, `（${hm(v.spot?.last_trade_et)} ET）`),
          isNum(t.m1_minus_spot) ? ` · 近月 ${t.m1_symbol} ${num(t.m1, 2)}${t.m1_basis === "prev_settle" ? "（上一结算，今天没成交）" : ""}，比现货 ${signed(t.m1_minus_spot, 2)}` : "",
          isNum(t.m2_vs_m1_pct) ? ` · 次月 ${t.m2_symbol} 比近月 ${signedPct(t.m2_vs_m1_pct, 2)}` : ""),
        read ? h("p", { class: "callout" }, h("b", {}, read.zh), `（次月与近月相差 ${t.flat_band_pct}% 以内算持平）：${read.read}`) : null,
        el,
        table([
          { label: "合约", render: (x) => x.symbol },
          { label: "到期", render: (x) => x.expiry },
          { label: "最新", cls: "r", render: (x) => (isNum(x.last) ? num(x.last, 2) : h("span", { class: "muted" }, "今天没成交")) },
          { label: "上一结算", cls: "r", render: (x) => num(x.prev_settle, 4) },
          { label: "涨跌", cls: "r", render: (x) => h("span", { class: tone(x.change) }, signed(x.change, 2)) },
          { label: "成交量", cls: "r", render: (x) => num(x.volume, 0) },
          { label: "昨未平仓", cls: "r", render: (x) => num(x.prev_oi, 0) },
        ], v.rows),
        v.n_weekly_skipped ? h("p", { class: "small muted" }, `另有 ${v.n_weekly_skipped} 个周度合约没列（几乎没成交）。`) : null);
      requestAnimationFrame(() => {
        if (!el.isConnected) return;
        charts.push(lines(el, { x: v.rows.map((x) => x.expiry.slice(2, 7)), series: [{ name: "VIX 期货", data: pts, symbol: true }],
          hmarks: isNum(v.spot?.price) ? [{ value: v.spot.price, label: `现货 ${num(v.spot.price, 2)}` }] : [], yFmt: (y) => num(y, 1),
          ...span([...pts, v.spot?.price], 1) }));
      });
    }

    const othersPanel = panel("其他期货", {}, table([
      { label: "品种", render: (x) => h("span", {}, h("b", {}, x.key), ` ${x.name}`,
        h("span", { class: "sub" }, x.quote.contract ? ` ${x.quote.contract}${x.quote.expiry ? ` · ${x.quote.expiry} 到期` : ""}` : "")) },
      { label: "现价", cls: "r", render: (x) => h("span", {}, h("b", { class: "num" }, num(x.quote.price, x.key === "ZN" ? 4 : 2)), h("span", { class: "sub" }, ` ${x.unit}`)) },
      { label: "涨跌（对 Yahoo 昨收）", cls: "r", render: (x) => h("span", { class: `num ${tone(x.quote.change)}` }, signedPct(x.quote.change_pct, 2)) },
      { label: "最后成交", cls: "r", render: (x) => h("span", {}, hm(x.quote.last_trade_et), h("span", { class: "sub" }, x.quote.live ? ` · ${timeAgo(x.quote.lag_sec)}` : " · 休市 / 暂停")) },
    ], r.others));

    const warns = [
      r._error ? `刚才这次刷新没成功（${r._error}），显示的是上一份。` : null,
      q.refresh_failed ? `报价刷新失败（${q.refresh_failed.reason_zh || q.refresh_failed.reason}），显示的是 ${timeAgo(q.age_sec)}取到的那一份。` : null,
      r.bars_failed?.length ? `分钟线没取到：${r.bars_failed.map((b) => `${b.symbol}（${b.reason_zh || b.reason}）`).join("、")}——相关的升贴水 / 走势暂时没有。` : null,
    ].filter(Boolean);

    fill(host, head(r),
      warns.map((w) => h("p", { class: "callout warn" }, w)),
      panel("股指期货", { sub }, idxTable,
        h("p", { class: "small muted" }, "点一行看它的走势。升贴水用同一个美东分钟的两根 1 分钟线相减（期货报价晚约 10 分钟，直接拿两份报价相减会错开十分钟）：",
          live ? "现货盘中取两边都有的最近一分钟；" : "现货收盘后冻结在收盘那一刻（指数 16:00 那根 vs 期货 15:59 那根的收盘）；",
          "升贴水里含持有成本（利息减股息），离到期越远越大，换月那天会跳。",
          live ? "" : "「隐含现货涨跌」= (期货现价 − 收盘基差) ÷ 现货收盘 − 1，假定隔夜基差不变，只是折算、不是报价。")),
      chartPanel, vixPanel, othersPanel,
      h("p", { class: "callout" }, r.disclaimer));
    if (scrollY > 0) window.scrollTo(0, scrollY);
  }

  fill(host, head(null), loading("取期指报价与分钟线…（每天第一次要取几对分钟线算收盘基差，约半分钟）"));
  await load(false);
}
