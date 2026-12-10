// 夜盘（v0.45.859）：正式交易时段之外的价——盘前 / 盘后的真实股票报价（Yahoo）、交易所夜盘 21:00–04:00 的真实成交
// （纳斯达克网站，v0.45.864），加上隔夜与周末的「美股合约」参考价（Hyperliquid xyz 市场 / Gate 合约）。数都由 /api/night 算好（口径见帮助页 #/help/night 与 alphabot/night.py），这里只排版。
// 续刷：每 `refresh_sec` 秒问一次本机服务；真正打不打外站由服务端的缓存与失败冷却决定。
import { api, h, num, isNum, panel, pref, setPref, fill, loading, timeAgo, signedPct, helpLink, table, usdShort } from "../lib.js";
import { lines, release } from "../charts.js";

export const PREF_KEY = "night.symbol";
const tone = (v) => (isNum(v) ? (v > 0 ? "up" : v < 0 ? "down" : "") : "");
const took = (age) => (isNum(age) ? `取于 ${timeAgo(age)}` : "没取到");     // 没有年龄 = 这次没取到、也没有上一份，不写「刚刚」
const SESSION_NOTE = {
  overnight: "现在是隔夜时段：美东 21:00–04:00 交易所有夜盘，「交易所夜盘」那一列是真实的股票成交（纳斯达克口径，量很小，看成交时刻）；「合约参考价」只作对照——它不是股价。",
  closed: "现在休市：没有任何股票成交，下面的「合约参考价」是这时唯一的参考——它不是股价，周末没有股价可贴，可能偏离。",
  pre: "现在是盘前：真实的股票报价看「盘前 / 盘后」那一列；合约参考价只作对照。",
  post: "现在是盘后：真实的股票报价看「盘前 / 盘后」那一列；合约参考价只作对照。",
  regular: "正股正在交易：以正股现价为准，合约价只是对照（「合约偏离现价」那一列）。",
};
function span(vals) {
  const v = vals.filter(isNum);
  if (!v.length) return {};
  const lo = Math.min(...v), hi = Math.max(...v), pad = Math.max((hi - lo) * 0.08, Math.abs(hi) * 0.001);
  const dp = hi < 20 ? 2 : hi < 200 ? 1 : 0, k = 10 ** dp;
  return { yMin: Math.floor((lo - pad) * k) / k, yMax: Math.ceil((hi + pad) * k) / k };
}

export async function renderNight(app, symbol, routeAlive) {
  const host = h("div", {});
  fill(app, host);
  const alive = () => routeAlive() && host.isConnected;
  let last = null, timer = null, seq = 0, busy = false;
  const charts = [];

  async function load(refresh, manual = false) {
    const mine = ++seq;
    clearTimeout(timer);
    busy = true;
    if (last && manual) draw(last);
    let r;
    try {
      r = await api(`/api/night?symbol=${encodeURIComponent(symbol)}${refresh ? "&refresh=1" : ""}`);
    } catch (e) {
      if (!alive() || mine !== seq) return;
      busy = false;
      again(last);
      if (last) { last = { ...last, _error: e.message }; draw(last); } else {
        fill(host, head(), h("div", { class: "empty err" }, `夜盘取不到：${e.message}`),
          h("p", { class: "c" }, h("button", { class: "btn", type: "button", onclick: () => { fill(host, loading()); load(true, true); } }, "重试")));
      }
      return;
    }
    if (!alive() || mine !== seq) return;
    busy = false;
    last = r;
    // 记成下次的默认：这只得真有数（有正式收盘或可用的合约）——服务端总会给选中的代码留一行，敲错的代码不该被记住
    if (r.available && r.rows?.some((x) => x.ticker === symbol && (isNum(x.close) || x.contract?.available))) setPref(PREF_KEY, symbol);
    draw(r);
    again(r);
  }

  function again(r) {
    const sec = isNum(r?.refresh_sec) ? r.refresh_sec : 60;
    timer = setTimeout(() => { if (alive()) load(false); }, sec * 1000);
  }

  function head() {
    return h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "夜盘", h("span", { class: "sub" }, "盘前 · 盘后 · 交易所夜盘 · 隔夜与周末的合约参考价")), helpLink("night")),
      h("div", { class: "controls" },
        h("button", { class: "btn", type: "button", disabled: busy, onclick: () => load(true, true) }, busy ? "刷新中…" : "刷新")));
  }

  function stockCell(x) {
    if (x.live) {
      return h("span", {}, h("b", { class: "num" }, num(x.live_price, 2)), " ",
        h("span", { class: `num ${tone(x.live_pct)}` }, signedPct(x.live_pct, 2)), h("span", { class: "sub" }, " 盘中"));
    }
    const e = x.ext;
    if (!e) return h("span", { class: "muted" }, "没有盘前 / 盘后成交");
    return h("span", { title: `${e.kind_zh}最近一笔 ${e.time_et} ET` }, h("b", { class: "num" }, num(e.price, 2)), " ",
      h("span", { class: `num ${tone(e.pct)}` }, signedPct(e.pct, 2)),
      h("span", { class: "sub" }, ` ${e.kind_zh} ${String(e.time_et).slice(5)}`));
  }

  function nightCell(x) {
    const n = x.night;
    if (!n) return h("span", { class: "muted" }, "—");
    if (!n.available) return h("span", { class: "muted" }, n.reason_zh);
    return h("span", { title: `纳斯达克 NLS Plus 口径的最近一笔，成交于 ${n.time_et} ET` }, h("b", { class: "num" }, num(n.price, 2)), " ",
      h("span", { class: `num ${tone(n.pct_close)}` }, signedPct(n.pct_close, 2)),
      h("span", { class: "sub" }, ` ${String(n.time_et).slice(11)}${n.age_min >= 30 ? `（${num(n.age_min, 0)} 分钟前）` : ""}`));
  }

  function contractCell(x) {
    const c = x.contract;
    if (!c.available) return h("span", { class: "muted", title: (c.rejected || []).map((j) => `${j.source_zh}：${j.reason_zh}`).join("；") }, `没有：${c.reason_zh}`);
    return h("span", { class: c.thin ? "muted" : "" }, h("b", { class: "num" }, num(c.price, 2)),
      h("span", { class: "sub" }, ` ${c.source_zh}${c.thin ? " · 成交很少" : ""}`));
  }

  function pctCell(x, key) {
    const c = x.contract;
    if (!c.available || !isNum(c[key])) return h("span", { class: "muted" }, "—");
    return h(key === "pct_ext" || key === "pct_night" ? "span" : "b", { class: `num ${c.thin ? "muted" : tone(c[key])}` }, signedPct(c[key], 2));
  }

  function otherCell(x) {
    const o = x.contract.available ? x.contract.other : null;
    if (!o) return h("span", { class: "muted" }, x.contract.available ? "只有一家" : "—");
    return h("span", { class: o.disagree ? "" : "muted", title: `${o.source_zh} ${num(o.price, 2)}（24 小时 ${usdShort(o.vol_usd)}）` },
      `${o.source_zh} ${signedPct(o.diff_pct, 2)}${o.disagree ? " ⚠ 相差偏大" : ""}`);
  }

  function draw(r) {
    charts.splice(0).forEach(release);
    if (!r.available) {
      const wait = isNum(r.retry_after_sec) ? `，约 ${num(Math.max(r.retry_after_sec, 1), 0)} 秒后再试` : "";
      fill(host, head(), panel(null, {}, h("div", { class: "empty" }, "夜盘现在取不到。"),
        h("p", { class: "callout warn" }, `原因：${r.reason_zh || r.reason || "未知"}${r.detail ? `（${r.detail}）` : ""}${wait}`)));
      return;
    }
    const scrollY = window.scrollY;
    const s = r.session, live = s.key === "regular", src = r.sources, ex = r.exchange;
    const sessPanel = panel(null, {},
      h("p", {}, "现在：", h("b", {}, s.label), `（美东 ${s.now_et}）`,
        s.next ? ` · 下一段：${s.next.label}，美东 ${s.next.at_et} 开始` : "",
        s.calendar !== "is_trading_day" ? " · 交易日历不可用，只按工作日判" : ""),
      h("p", { class: "callout" }, SESSION_NOTE[s.key]),
      ex?.state === "not_open_yet" ? h("p", { class: "small muted" }, `交易所夜盘美东 ${ex.open_et.slice(11)} 开（20:00–21:00 交易所停一小时），开了以后这里才有真实的股票成交。`) : null);

    const warns = [
      r._error ? `刚才这次刷新没成功（${r._error}），显示的是上一份。` : null,
      ...[["yahoo", "Yahoo 股票报价"], ["nasdaq", "交易所夜盘（纳斯达克）"], ["hyperliquid", "Hyperliquid 合约行情"], ["gate", "Gate 合约行情"]].map(([k, zh]) => {
        const f = src[k]?.failed;
        if (!f) return null;
        return isNum(src[k].age_sec) ? `${zh}刷新失败（${f.reason_zh || f.reason}），显示的是 ${timeAgo(src[k].age_sec)}取到的那一份。`
          : `${zh}没取到（${f.reason_zh || f.reason}${f.detail ? `：${f.detail}` : ""}）。`;
      }),
    ].filter(Boolean);

    const cols = [
      { label: "代码", render: (x) => h("span", {}, h("b", {}, x.ticker), x.focus ? h("span", { class: "sub" }, " 关注") : null) },
      { label: "上一个正式收盘", cls: "r", render: (x) => (isNum(x.close)
        ? h("span", {}, h("span", { class: "num" }, num(x.close, 2)), h("span", { class: "sub" }, ` ${String(x.close_date || "").slice(5)}`))
        : h("span", { class: "muted" }, x.quote_reason_zh || "—")) },
      { label: live ? "正股现价（Yahoo）" : "盘前 / 盘后最近一笔（Yahoo，对正式收盘）", cls: "r", render: stockCell },
      ex ? { label: "交易所夜盘最近一笔（纳斯达克，对正式收盘）", cls: "r", render: nightCell } : null,
      { label: "合约参考价", cls: "r", render: contractCell },
      live ? { label: "合约偏离现价", cls: "r", render: (x) => pctCell(x, "pct_live") }
        : { label: "合约对正式收盘", cls: "r", render: (x) => pctCell(x, "pct_close") },
      live ? null : { label: "合约对盘前 / 盘后最近一笔", cls: "r", render: (x) => pctCell(x, "pct_ext") },
      ex?.state === "ok" ? { label: "合约对交易所夜盘成交", cls: "r", render: (x) => pctCell(x, "pct_night") } : null,
      { label: "合约 24 小时成交额", cls: "r", render: (x) => (x.contract.available ? h("span", { class: x.contract.thin ? "muted" : "" }, usdShort(x.contract.vol_usd)) : h("span", { class: "muted" }, "—")) },
      { label: "另一家", cls: "r", render: otherCell },
    ].filter(Boolean);
    const sub = [`${r.rows.length} 只里 ${r.n_with_contract} 只有可用的合约`,
      ex?.state === "ok" ? `${ex.n_traded} 只今晚有交易所成交（${took(src.nasdaq?.age_sec)}）` : null,
      ex?.n_missing ? `纳斯达克这次有 ${ex.n_missing} 只没给` : null,
      ex?.n_unknown ? `${ex.n_unknown} 只纳斯达克认不出` : null,
      `股票报价${took(src.yahoo.age_sec)}`, `合约${took(src.hyperliquid.age_sec ?? src.gate.age_sec)}`,
      `每 ${num(r.refresh_sec, 0)} 秒自动刷新`].filter(Boolean).join(" · ");
    const tbl = table(cols, r.rows, { onRow: (x) => { if (x.ticker !== symbol) location.hash = `#/night/${encodeURIComponent(x.ticker)}`; },
      rowClass: (x) => (x.ticker === symbol ? "sel" : "") });

    const ch = r.chart;
    let chartPanel = null;
    if (ch) {
      const title = `${ch.symbol} 近 ${r.rules.chart_days} 天：正股（含盘前盘后）与合约`;
      if (!ch.points?.length) {
        chartPanel = panel(title, {}, h("div", { class: "empty" }, `没有走势：${ch.reason_zh || "没取到"}${ch.contract_reason_zh ? `（合约：${ch.contract_reason_zh}）` : ""}`));
      } else {
        const el = h("div", { class: "chart", role: "img", "aria-label": `${ch.symbol} 正股与合约的 15 分钟收盘走势` });
        const series = [];
        if (ch.n_stock) series.push({ name: "正股（Yahoo，04:00–20:00）", data: ch.points.map((p) => p.stock), width: 2.4 });
        if (ch.n_contract) series.push({ name: `合约参考价（${ch.source_zh}）`, data: ch.points.map((p) => p.contract), width: 1.2, dash: true });
        const notes = [
          ch.stock_failed ? `正股走势没取到（${ch.stock_failed.reason_zh || ch.stock_failed.reason}）。` : null,
          ch.contract_failed ? `合约走势没取到（${ch.contract_failed.reason_zh || ch.contract_failed.reason}）。` : null,
          ch.contract_reason_zh ? `这只没有可用的合约：${ch.contract_reason_zh}。` : null,
        ].filter(Boolean);
        const nightNote = isNum(ch.night_volume)
          ? `今晚纳斯达克 NLS Plus 口径的累计成交量约 ${num(ch.night_volume, 0)} 股（从哪一刻开始累计没核实；正股平时一天常是几百万到几亿股）。`
          : ch.night_volume_failed ? `今晚的交易所成交量没取到（${ch.night_volume_failed.reason_zh || ch.night_volume_failed.reason}）。` : null;
        chartPanel = panel(title, { sub: `${r.rules.chart_interval_min} 分钟收盘价 · 美东时间 · 最后一根可能还没收完` }, el,
          h("p", { class: "small muted" }, "实线 = 真实的股票成交（盘前 04:00 到盘后 20:00，Yahoo——它没有交易所夜盘，夜盘的最近一笔看上面表里那一列）；虚线 = 合约参考价（7×24 小时）。实线断开的地方是隔夜、周末或休市。",
            isNum(ch.close) ? `横虚线 = ${ch.close_date} 正式收盘 ${num(ch.close, 2)}。` : ""),
          nightNote ? h("p", { class: "small muted" }, nightNote) : null,
          notes.map((n) => h("p", { class: "callout warn" }, n)));
        requestAnimationFrame(() => {
          if (!el.isConnected || !series.length) return;
          charts.push(lines(el, { x: ch.points.map((p) => p.et), series,
            hmarks: isNum(ch.close) ? [{ value: ch.close, label: `正式收盘 ${num(ch.close, 2)}` }] : [], yFmt: (v) => num(v, 2),
            ...span([...ch.points.map((p) => p.stock), ...ch.points.map((p) => p.contract), ch.close]) }));
        });
      }
    }

    fill(host, head(), warns.map((w) => h("p", { class: "callout warn" }, w)), sessPanel,
      panel("名单", { sub }, tbl,
        h("p", { class: "small muted" }, "点一行看它的走势。涨跌都对「上一个正式收盘价」算（表里写着是哪一天的收盘）；",
          live ? "" : "「合约对盘前 / 盘后最近一笔」是另一个基准——新闻里说的「暗盘涨了多少」常常对的是它或周末的低位，数字会大很多。",
          `合约用 24 小时成交额大的那一家；成交额不到 ${usdShort(r.rules.thin_usd)} 的标灰，不到 ${usdShort(r.rules.dead_usd)} 或与股价相差超过 ${num(r.rules.band_pct, 0)}% 的不显示。`,
          `两家相差超过 ${num(r.rules.disagree_pct, 1)}% 会标出来。`)),
      chartPanel,
      panel("读这页之前", {}, h("ul", {}, r.caveats.map((c) => h("li", {}, c)))),
      h("p", { class: "callout" }, r.disclaimer));
    if (scrollY > 0) window.scrollTo(0, scrollY);
  }

  fill(host, head(), loading("取股票报价与合约行情…"));
  await load(false);
}
