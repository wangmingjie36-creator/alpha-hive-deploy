// 标的 · 账户（v0.45.867）：OCC 按账户类型（客户 / 自营 / 做市商）的每日期权成交量。
// 数都由 /api/occ-volume 算好（口径见帮助页 #/help/occ）；本页只排版。请求量的上限、间隔、冷却都在服务端，本页不定时续刷。
import { api, tickerSignal, h, num, isNum, panel, table, downloadCSV, fill, loading } from "../lib.js";
import { columns } from "../charts.js";

const pctFmt = (v) => (isNum(v) ? `${num(v, 1)}%` : "—");
const qty = (v) => (isNum(v) ? num(v, 0) : "—");
// v0.45.868：当天有没有到期的期权（服务端查 Alpha Bot 的期权链存档；null = 判不了）
// v0.45.869 起服务端先查每日扫描记录、判不了再查期权链存档；每天用了哪个在 expiry_info.source（scan / archive / null）
function unknownWhy(ei) {
  if (!ei.first_scan && !ei.first_archive) return "这只票不在每日扫描名单里，也没有期权链存档——存档只有进过「盘中」关注列表的票才有";
  return "那几天之前的扫描记录与期权链存档都没列到当天";
}
function srcNote(ei) {
  const v = Object.values(ei.source || {});
  const n = (k) => v.filter((x) => x === k).length;
  const parts = [n("scan") ? `${n("scan")} 天按每日扫描记录` : "", n("archive") ? `${n("archive")} 天按期权链存档` : ""].filter(Boolean);
  return parts.length ? ` 到期日来源：${parts.join("，")}（都只用这一天之前最近一份，不按星期猜）。` : "";
}
// v0.45.870：有到期再分主 / 次（服务端按同一份记录里「同一周 OI 最大那批」判；type_key = major / minor / none / expiry（主次不明）/ null）
const EXP = { major: "主到期日", minor: "次到期日", none: "没到期的日子", expiry: "有到期但主次判不了的日子", null: "判不了" };
const expCell = (x) => ({ major: "主到期", minor: "次到期", none: "没有", expiry: "有（主次判不了）" }[x.type_key] || "—");
const TONE = { major: "strong", minor: "mid", none: "soft" };

// 柱色图例与分组中位数：某类一天都没有（只在周五到期的票没有次到期）就不提它
function legend(be) {
  const parts = [["major", "亮柱 = 主到期"], ["minor", "次亮 = 次到期"], ["no_expiry", "灰柱 = 没到期"]]
    .filter(([k]) => (be[k]?.n ?? 0) > 0).map(([, t]) => t);
  return `${parts.join("，")}${parts.length ? "，" : ""}暗柱 = 判不了。`;
}
function groups(be) {
  return [["major", "主到期"], ["minor", "次到期"], ["no_expiry", "没到期"]]
    .filter(([k]) => (be[k]?.n ?? 0) > 0)
    .map(([k, t]) => `${t} ${num(be[k].n, 0)} 天 ${pctFmt(be[k].median_firm_share_pct)}`).join("，") || "—";
}

export async function occ(body, d, t, routeAlive, force, round = 1) {
  const alive = () => routeAlive() && body.isConnected;
  if (round === 1) fill(body, loading("取 OCC 按账户类型的成交量…（第一次打开某只票要分几批补最近二十个交易日，每批约二十秒）"));
  let r;
  try {
    r = await api(`/api/occ-volume/${encodeURIComponent(t)}${force && round === 1 ? "?refresh=1" : ""}`, { signal: tickerSignal(t) });
  } catch (e) {
    if (!alive()) return;
    if (round === 1) fill(body, h("div", { class: "empty err" }, `账户页取不到：${e.message}`));
    return;
  }
  if (!alive()) return;
  // 只有「这一批到了上限、还缺」才自动续补；出错 / 冷却 / 没公布都不续（续补也只到服务端的上限，出错即停在服务端）
  const more = r.stopped?.reason === "budget" && (r.missing || []).length && round < (r.rules?.page_auto_rounds ?? 0);
  const R = r.rules || {};
  const A = R.accounts || {};
  const src = h("p", { class: "small muted" }, "来源：OCC（期权清算公司）公开的按账户类型成交量，照它官网 ",
    h("a", { href: R.doc_url, target: "_blank", rel: "noopener noreferrer" }, "Batch Processing 说明页 ↗"), " 的示例写法取。");
  const how = panel("怎么读", {}, h("ul", {}, (R.caveats || []).map((c) => h("li", {}, c))), src);
  const ana = panel("怎么分析", { sub: "按顺序做；例子是 2026-11-13 ~ 12-11 的实测，只是描述、没有检验" },
    h("ol", {}, (R.analysis || []).map((c) => h("li", {}, c))));

  if (!r.available) {
    const why = r.stopped?.reason_zh || r.reason_zh || r.reason || "没有数";
    fill(body, h("p", { class: "callout" }, r.disclaimer), panel(`${t} 期权成交 · 按账户类型`, {},
      h("p", { class: "callout warn" }, `取不到：${why}${r.stopped?.detail ? `（${r.stopped.detail}）` : ""}`)), how, ana);
    return;
  }

  const rows = r.rows || [];
  const s = r.summary || {};
  const last = s.latest || {};
  const kpi = (k, v, sub) => h("div", { class: "kpi" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v),
    sub ? h("div", { class: "small muted" }, sub) : null);
  const kpis = h("div", { class: "kpis" },
    kpi("最新一天", last.date || "—", r.pending?.length ? `${r.pending.join("、")} OCC 还没公布` : null),
    kpi(`${A.customer || "客户"} / ${A.firm || "自营"} / ${A.market_maker || "做市商"}`,
      `${qty(last.customer)} / ${qty(last.firm)} / ${qty(last.market_maker)}`, "单位：张；每张成交记两次"),
    kpi("自营占「客户 + 自营」", pctFmt(last.firm_share_pct), [
      `近 ${num(s.n_days, 0)} 天中位数 ${pctFmt(s.median_firm_share_pct)}`,
      isNum(last.type_median_share_pct) ? `；此前${EXP[String(last.type_key)]}的 ${last.type_basis_days} 天中位数 ${pctFmt(last.type_median_share_pct)}`
        : last.type_key ? `；这一天是${EXP[last.type_key]}，此前同类不足 ${R.type_median_min_days ?? "—"} 天、不比` : "",
    ].join("")),
    kpi("自营量 ÷ 此前中位数", isNum(last.firm_vs_median) ? `${num(last.firm_vs_median, 2)} 倍` : "—",
      last.median_basis_days ? `对比此前 ${last.median_basis_days} 天` : "前序不足，不算"));

  const chartEl = h("div", { class: "chart short" });
  const cols = [
    { label: "日期", render: (x) => x.date, csv: (x) => x.date },
    { label: A.customer || "客户", cls: "r", render: (x) => qty(x.customer), csv: (x) => x.customer },
    { label: A.firm || "自营", cls: "r", render: (x) => qty(x.firm), csv: (x) => x.firm },
    { label: A.market_maker || "做市商", cls: "r", render: (x) => qty(x.market_maker), csv: (x) => x.market_maker },
    { label: "三列合计", cls: "r", render: (x) => qty(x.total), csv: (x) => x.total },
    { label: "当天到期", render: (x) => expCell(x), csv: (x) => (x.type_key ? expCell(x) : "") },
    { label: "自营占比", cls: "r", render: (x) => pctFmt(x.firm_share_pct), csv: (x) => x.firm_share_pct },
    { label: "此前同类日中位数", cls: "r", render: (x) => pctFmt(x.type_median_share_pct), csv: (x) => x.type_median_share_pct },
    { label: "自营 ÷ 此前中位数", cls: "r", render: (x) => (isNum(x.firm_vs_median) ? `${num(x.firm_vs_median, 2)} 倍` : "—"),
      csv: (x) => x.firm_vs_median },
  ];
  const newest = [...rows].reverse();
  const st = r.stopped;
  const be = s.by_expiry || {};
  const ei = r.expiry_info || {};
  const notes = [
    st && !more ? h("p", { class: "callout warn" }, `这次没补全：${st.reason_zh}${st.detail ? `（${st.detail}）` : ""}`
      + (isNum(st.retry_after_sec) ? `；约 ${Math.ceil(st.retry_after_sec / 60)} 分钟内不再请求` : "")) : null,
    r.missing?.length ? h("p", { class: "small muted" }, more ? `还缺 ${r.missing.length} 天，正在接着补（第 ${round + 1} 批）…`
      : `还缺 ${r.missing.length} 天，过一会儿点「重新拉取」再补。`) : null,
    r.empty_days?.length ? h("p", { class: "small muted" }, `OCC 没有数的日子：${r.empty_days.join("、")}`) : null,
    ...(r.notes || []).map((n) => h("p", { class: "small muted" }, n)),
  ];
  fill(body,
    h("p", { class: "callout" }, r.disclaimer),
    panel(`${t} 期权成交 · 按账户类型`, {
      sub: `OCC · ${r.window?.start || ""} – ${r.window?.end || ""} · 这次发了 ${num(r.requests, 0)} 个请求`,
      right: h("button", { class: "btn", type: "button", onclick: () => downloadCSV(`${t}_OCC账户类型_${last.date || ""}.csv`, cols, rows) }, "导出 CSV"),
    },
    notes, kpis,
    h("h3", {}, "自营占「客户 + 自营」的比例（%）"), chartEl,
    h("p", { class: "small muted" }, legend(be),
      `近 ${num(s.n_days, 0)} 天的自营占比中位数：`, groups(be),
      be.tier_unknown ? `；另有 ${be.tier_unknown} 天有到期但主次判不了（那份记录里 OI 读不出）` : "",
      be.unknown ? `；${be.unknown} 天判不了有没有到期（${unknownWhy(ei)}）。` : "。",
      srcNote(ei)),
    h("p", { class: "small muted" }, "主到期 = 那一周里未平仓最多的那批到期（通常是周五的标准周度 / 月度；节假日那周可能是周四），",
      "次到期 = 同一周里另外加挂的周度（如周一、周三）。按前一天记录里的未平仓比出来，不按星期猜。"),
    table(cols, newest, { class: "flow" })),
    ana, how);
  columns(chartEl, { x: rows.map((x) => x.date.slice(5)), values: rows.map((x) => x.firm_share_pct), fmt: (v) => pctFmt(v), diverging: false,
    tone: rows.map((x) => TONE[x.type_key] || "none") });
  if (more) await occ(body, d, t, routeAlive, false, round + 1);
}
