// CLAUDE PAPER DESK - in-page snapshot of the Upstox NIFTY chart (read-only).
// Run with the Claude-in-Chrome javascript tool on the tv.upstox.com chart tab.
// Uses only data already loaded in the chart; returns a compact summary (closed candles only).
// Prior-day reference = 13-Oct (store): H 22719.25, L 22288.45, last continuous 22699.55, official 15:25 close 22721.95 (unverified)
const PDC = 22721.95, LTP = 22699.55, PDH = 22719.25, PDL = 22288.45;
// Standard pivots from 13-Oct H/L/C (computed, not read from the chart)
const LEVELS = [['R2 pivot', 23007.35], ['R1 pivot', 22864.65], ['PDH', PDH], ['PDC', PDC], ['LTP 13-Oct', LTP], ['P pivot', 22576.55],
  ['S1 pivot', 22433.85], ['PDL', PDL], ['S2 pivot', 22145.75]];
const f = [...document.querySelectorAll('iframe')].find(x => { try { return x.contentWindow.tradingViewApi; } catch (e) { return false; } });
const chart = f.contentWindow.tradingViewApi.activeChart();
const d = await chart.exportData({ includeTime: true, includeSeries: true, includedStudies: 'all' });
const iso = t => new Date((t + 19800) * 1000).toISOString(), hm = t => iso(t).slice(11, 16);
const nowS = Date.now() / 1000;
const cols = d.schema.map(s => (s.type === 'time' ? 'time' : (s.sourceTitle || 'series') + '|' + (s.plotTitle || s.type)));
const ci = re => cols.findIndex(c => re.test(c));
const today = iso(nowS).slice(0, 10);
const rows = d.data.filter(r => r[0] + 300 <= nowS && hm(r[0]) >= '09:15' && hm(r[0]) <= '15:10' && iso(r[0]).slice(0, 10) === today);
const B = rows.map(r => ({ t: r[0], o: r[1], h: r[2], l: r[3], c: r[4], day: iso(r[0]).slice(0, 10), r }));
const T = B;
const r1 = x => Math.round(x * 10) / 10;
if (!T.length) { ({ now: hm(nowS), status: 'no closed candles today yet' }); } else {
const L = B.at(-1), c = B.map(b => b.c), n = B.length;
const ema = (xs, k) => { const a = 2 / (k + 1); let e = null; return xs.map(x => (e = e === null ? x : a * x + (1 - a) * e)); };
const rma = (xs, k) => { let e = null; return xs.map(x => (e = e === null ? x : (e * (k - 1) + x) / k)); };
const study = re => { const i = ci(re); return i < 0 ? null : L.r[i]; };
const studyPrev = re => { const i = ci(re); return i < 0 ? null : B.at(-2).r[i]; };
const tr = B.map((b, i) => (i ? Math.max(b.h - b.l, Math.abs(b.h - B[i - 1].c), Math.abs(b.l - B[i - 1].c)) : b.h - b.l));
const atr = rma(tr, 14).at(-1);
const hh = Math.max(...B.slice(-14).map(b => b.h)), ll = Math.min(...B.slice(-14).map(b => b.l));
const tp = B.map(b => (b.h + b.l + b.c) / 3), tpm = tp.slice(-20).reduce((s, x) => s + x, 0) / 20, md = tp.slice(-20).reduce((s, x) => s + Math.abs(x - tpm), 0) / 20;
const rets = c.slice(-31).map((x, i, a) => (i ? Math.log(x / a[i - 1]) : null)).slice(1), mu = rets.reduce((s, x) => s + x, 0) / rets.length;
const rv = Math.sqrt(rets.reduce((s, x) => s + (x - mu) ** 2, 0) / (rets.length - 1)) * Math.sqrt(72 * 252) * 100;
const stLine = study(/^SuperTrend.*\|SuperTrend$/);
const ind5 = { ema20: r1(study(/Exponential \(20/)), ema50: r1(study(/Exponential \(50/)), supertrend: r1(stLine), st_dir: stLine < L.c ? 'up' : 'down',
  rsi: r1(study(/Relative Strength.*\|Plot/)), macd_hist: r1(study(/MACD.*\|Histogram/)), macd_hist_prev: r1(studyPrev(/MACD.*\|Histogram/)), adx: r1(study(/\|ADX/)),
  bb: [r1(study(/Bollinger.*\|Lower/)), r1(study(/Bollinger.*\|Upper/))], atr: r1(atr), stoch_k: r1(hh > ll ? 100 * (L.c - ll) / (hh - ll) : 50),
  cci: r1(md ? (tp.at(-1) - tpm) / (0.015 * md) : 0), roc9: Math.round(10000 * (L.c / c.at(-10) - 1)) / 100, rv_pct: r1(rv) };
// 15m / 60m from the chart's 5m candles (60m has only ~3 sessions of history: indicative)
const res = m => { const o = new Map(); for (const b of B) { const mm = +hm(b.t).slice(0, 2) * 60 + +hm(b.t).slice(3) - 555, k = b.day + '-' + Math.floor(mm / m); const x = o.get(k); o.set(k, x ? { o: x.o, h: Math.max(x.h, b.h), l: Math.min(x.l, b.l), c: b.c } : { o: b.o, h: b.h, l: b.l, c: b.c }); } return [...o.values()]; };
const tfBias = bars => { const cc = bars.map(b => b.c), e9 = ema(cc, 9), e20 = ema(cc, 20), m = ema(cc, 12).map((x, i) => x - ema(cc, 26)[i]), s = ema(m, 9);
  const ch = cc.map((x, i) => (i ? x - cc[i - 1] : 0)), g = rma(ch.map(x => Math.max(x, 0)), 14).at(-1), lo = rma(ch.map(x => Math.max(-x, 0)), 14).at(-1), rsi = lo ? 100 - 100 / (1 + g / lo) : 100;
  const v = [cc.at(-1) > e20.at(-1), e20.at(-1) > e20.at(-4), e9.at(-1) > e20.at(-1), rsi > 50, m.at(-1) - s.at(-1) > 0]; const k = v.filter(Boolean).length;
  return `${k}/5 ${k >= 4 ? 'BULL' : k <= 1 ? 'BEAR' : 'MIXED'} (rsi ${r1(rsi)}, bars ${bars.length})`; };
// swings, structure, patterns on the last 150 closed 5m candles
const S = B.slice(-150), K = 3, piv = [];
for (let i = K; i < S.length - K; i++) { const w = S.slice(i - K, i + K + 1);
  if (S[i].h === Math.max(...w.map(b => b.h)) && S[i].h > S[i + 1].h) piv.push({ k: 'H', i, p: S[i].h, t: S[i].t });
  if (S[i].l === Math.min(...w.map(b => b.l)) && S[i].l < S[i + 1].l) piv.push({ k: 'L', i, p: S[i].l, t: S[i].t }); }
piv.sort((a, b) => a.i - b.i);
let lh = null, lL = null; const lab = piv.map(p => { let s; if (p.k === 'H') { s = lh === null ? 'H' : p.p > lh ? 'HH' : 'LH'; lh = p.p; } else { s = lL === null ? 'L' : p.p > lL ? 'HL' : 'LL'; lL = p.p; } return `${hm(p.t)} ${s} ${p.p}`; });
const Hs = piv.filter(p => p.k === 'H'), Ls = piv.filter(p => p.k === 'L'), m = S.length, tol = 0.6 * atr, ev = [];
const trend = Hs.length > 1 && Ls.length > 1 ? (Hs.at(-1).p < Hs.at(-2).p && Ls.at(-1).p < Ls.at(-2).p ? 'down' : Hs.at(-1).p > Hs.at(-2).p && Ls.at(-1).p > Ls.at(-2).p ? 'up' : 'mixed') : 'mixed';
for (let i = m - 3; i < m; i++) { const b = S[i], hi = Math.max(...S.slice(i - 20, i).map(x => x.h)), lo = Math.min(...S.slice(i - 20, i).map(x => x.l));
  if (b.c > hi || b.c < lo) ev.push(`${hm(b.t)} 20-candle range breakout ${b.c > hi ? 'UP' : 'DOWN'} [F1: 50.0% hit, +1.6 pts]`);
  const ph = Hs.filter(p => p.i + K < i).at(-1), pl = Ls.filter(p => p.i + K < i).at(-1);
  if (ph && b.h >= ph.p + 2 && b.c < ph.p) ev.push(`${hm(b.t)} sweep of swing high ${ph.p} [F1: tends to CONTINUE up, 47.8% reversal hit]`);
  if (pl && b.l <= pl.p - 2 && b.c > pl.p) ev.push(`${hm(b.t)} sweep of swing low ${pl.p} [F1: tends to CONTINUE down, 47.8% reversal hit]`);
  if (b.l > S[i - 2].h + 5) ev.push(`${hm(b.t)} new bullish FVG ${S[i - 2].h}-${b.l} [F1: 49.8%, +1.2 pts]`);
  if (b.h < S[i - 2].l - 5) ev.push(`${hm(b.t)} new bearish FVG ${b.h}-${S[i - 2].l} [F1: 49.8%, +1.2 pts]`);
  const sh = Hs.filter(p => p.i + K < i).at(-1), sl = Ls.filter(p => p.i + K < i).at(-1);
  if (sh && b.c > sh.p && S[i - 1].c <= sh.p) ev.push(`${hm(b.t)} ${trend === 'down' ? 'CHOCH' : 'BOS'} UP above ${sh.p} [not measured]`);
  if (sl && b.c < sl.p && S[i - 1].c >= sl.p) ev.push(`${hm(b.t)} ${trend === 'up' ? 'CHOCH' : 'BOS'} DOWN below ${sl.p} [not measured]`); }
for (const [kind, arr] of [['top', Hs.slice(-6)], ['bottom', Ls.slice(-6)]]) { if (arr.length < 2) continue; const eq = arr.filter(p => Math.abs(p.p - arr.at(-1).p) <= tol);
  if (eq.length >= 2 && eq.at(-1).i - eq[0].i >= 5) { const mid = S.slice(eq[0].i, eq.at(-1).i + 1), neck = kind === 'top' ? Math.min(...mid.map(b => b.l)) : Math.max(...mid.map(b => b.h));
    ev.push(`${eq.length >= 3 ? 'triple' : 'double'} ${kind} ~${arr.at(-1).p} (${(kind === 'top' ? L.c < neck : L.c > neck) ? 'confirmed' : 'forming'}, neckline ${neck}) [not measured]`); } }
const above = LEVELS.filter(x => x[1] > L.c).sort((a, b) => a[1] - b[1]).slice(0, 3).map(x => `${x[0]} ${x[1]} (+${r1(x[1] - L.c)})`);
const below = LEVELS.filter(x => x[1] < L.c).sort((a, b) => b[1] - a[1]).slice(0, 3).map(x => `${x[0]} ${x[1]} (-${r1(L.c - x[1])})`);
const hiB = T.reduce((a, b) => (b.h > a.h ? b : a)), loB = T.reduce((a, b) => (b.l < a.l ? b : a));
const OR = T.length >= 3 ? { h: Math.max(...T.slice(0, 3).map(b => b.h)), l: Math.min(...T.slice(0, 3).map(b => b.l)) } : null;
// The browser tool truncates long results (~1,300 chars): part A is returned now,
// part B is kept on the page; read it next with: JSON.stringify(window.__claudeSnapB)
const A = { now: hm(nowS), last: `${hm(L.t)} O${L.o} H${L.h} L${L.l} C${L.c}`, chg_vs_close: r1(L.c - PDC), chg_vs_ltp: r1(L.c - LTP),
  today: { open: T[0].o, gap_vs_close: r1(T[0].o - PDC), high: `${hiB.h}@${hm(hiB.t)}`, low: `${loB.l}@${hm(loB.t)}`, bars: T.length, OR: OR ? `${OR.l}-${OR.h} (${L.c > OR.h ? 'above' : L.c < OR.l ? 'below' : 'inside'})` : 'forming' },
  patterns: ev, above, below };
// 60m bias dropped: one session has too few hourly bars to mean anything; the daily bias comes from static_context.json.
// 15m bias is shown only once it has 9 bars (EMA9/EMA20 need warm-up); before that it is reported as n/a.
const n15 = res(15).length;
window.__claudeSnapB = { ind5m: ind5, mtf: { m5: tfBias(B), m15: n15 >= 9 ? tfBias(res(15)) : `n/a (warm-up, ${n15} 15m bars)`, daily: 'see static_context.json' }, structure: { trend, swings: lab.slice(-6) },
  last4: T.slice(-4).map(b => `${hm(b.t)} ${b.o}/${b.h}/${b.l}/${b.c}`) };
JSON.stringify(A);
}
