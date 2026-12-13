// Read-only option-chain extraction for the Upstox Pro option-chain tab.
// Run with mcp__claude-in-chrome__javascript_tool on the pro.upstox.com/option-chain tab.
// Does not click, type or change anything on the page.
//
// Why: get_page_text was blocked by Chrome on pro.upstox.com during the 26 Oct session.
// This DOM read works on the same tab. Column order is taken from the page:
//   call row:  Volume | IV | Vega | Gamma | Theta | Delta | OI(chg) | OI(lakhs) | OI(chg%) | Bid | Ask | LTP | LTP(chg%)
//   put row:   LTP | LTP(chg%) | Ask | Bid | OI(lakhs) | OI(chg%) | OI(chg) | Delta | Theta | Gamma | Vega | IV | Volume
// Rows 0-19 are calls and rows 20-39 are puts, both in strike order (22,300 to 23,250 on 26 Oct).
// Check the timestamp and the spot against the market clock: outside market hours the values are the last session's.
(() => {
  const c = s => (s || '').replace(/\s+/g, ' ').trim().replace(/ (Cr|L|%)/g, '$1');
  const strikes = [...document.querySelectorAll('*')]
    .filter(e => e.children.length === 0)
    .map(e => (e.innerText || '').trim())
    .filter(t => /^2[0-9],\d{3}$/.test(t));
  const rows = [...document.querySelectorAll('tr')]
    .map(r => c(r.innerText))
    .filter(t => /Cr|\bL\b/.test(t) || /%/.test(t));
  const txt = document.body.innerText;
  const spot = (txt.match(/NIFTY 50\n([\d,\.]+)/) || [])[1];
  const vix = (txt.match(/India VIX\s*\n?\s*([\d\.]+)/) || [])[1];
  const mp = (txt.match(/Max pain:\s*\n?\s*([\d,\.]+)/) || [])[1];
  const exp = (txt.match(/NIFTY 50[\s\S]*?Exp\. ([^\n]+)/) || [])[1];
  const chain = strikes.slice(0, 20).map((k, i) => ({ strike: k, call: rows[i], put: rows[20 + i] }));
  return JSON.stringify({ time: new Date().toISOString(), spot, vix, maxPain: mp, expiry: exp, rowCount: rows.length, chain });
})()
