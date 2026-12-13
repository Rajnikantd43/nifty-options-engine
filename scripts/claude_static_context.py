"""Static daily context for the CLAUDE PAPER DESK, computed once per session.

Reads the NIFTY 5-minute history under C:/NiftyData/history/index, builds daily bars
(open = first bar, high/low = session extremes, close = last bar incl. the 15:25 bar),
and writes data/<day>/static_context.json with EMA20/50, RSI14, ADX14, ATR14 and
SuperTrend(10,3) as of the last session before <day>.

    .venv\\Scripts\\python.exe scripts\\claude_static_context.py 2026-10-14
"""

import csv
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
HISTORY = Path("C:/NiftyData/history/index")


def _add_bars(days, path, before_day, skip_days=(), only_day=None):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            start = datetime.fromisoformat(row["timestamp"]).replace(tzinfo=None)
            day = start.strftime("%Y-%m-%d")
            if day >= before_day or day in skip_days or (only_day and day != only_day):
                continue
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            if day not in days:
                days[day] = [o, h, l, c]
            else:
                d = days[day]
                d[1], d[2], d[3] = max(d[1], h), min(d[2], l), c


def load_daily(before_day):
    """Daily OHLC for sessions strictly before before_day.

    The history files end at 12-Oct; later sessions come from the app's candle store
    (data/<day>/candles_5m.csv) and are used only where the history has no bars.
    """
    days = {}
    for path in sorted(HISTORY.glob("NIFTY_5m_*.csv")):
        _add_bars(days, path, before_day)
    covered = set(days)
    # Each store folder holds a run of sessions, so take only that folder's own date.
    store = data_root()
    for path in sorted(store.glob("*/candles_5m.csv")):
        _add_bars(days, path, before_day, skip_days=covered, only_day=path.parent.name)
    return [(day, *days[day]) for day in sorted(days)]


def ema(values, k):
    a = 2 / (k + 1)
    out, e = [], None
    for v in values:
        e = v if e is None else a * v + (1 - a) * e
        out.append(e)
    return out


def wilder(values, n):
    out, e = [], None
    for v in values:
        e = v if e is None else (e * (n - 1) + v) / n
        out.append(e)
    return out


def indicators(bars):
    closes = [b[4] for b in bars]
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    tr = [highs[0] - lows[0]] + [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                                     abs(lows[i] - closes[i - 1])) for i in range(1, len(bars))]
    atr = wilder(tr, 14)
    gains = [0.0] + [max(closes[i] - closes[i - 1], 0) for i in range(1, len(bars))]
    losses = [0.0] + [max(closes[i - 1] - closes[i], 0) for i in range(1, len(bars))]
    ag, al = wilder(gains, 14), wilder(losses, 14)
    rsi = [100 - 100 / (1 + g / l) if l else 100.0 for g, l in zip(ag, al)]
    plus_dm = [0.0] + [max(highs[i] - highs[i - 1], 0) if highs[i] - highs[i - 1] > lows[i - 1] - lows[i] else 0.0
                       for i in range(1, len(bars))]
    minus_dm = [0.0] + [max(lows[i - 1] - lows[i], 0) if lows[i - 1] - lows[i] > highs[i] - highs[i - 1] else 0.0
                        for i in range(1, len(bars))]
    sp, sm = wilder(plus_dm, 14), wilder(minus_dm, 14)
    dx = [100 * abs(100 * a / t - 100 * b / t) / (100 * a / t + 100 * b / t) if t and (a + b) else 0.0
          for a, b, t in zip(sp, sm, atr)]
    adx = wilder(dx, 14)

    final_up, final_dn, direction = None, None, 1
    st_dir_up = []
    for i in range(len(bars)):
        hl2 = (highs[i] + lows[i]) / 2
        up, dn = hl2 - 3 * atr[i], hl2 + 3 * atr[i]
        if i:
            up = up if up > final_up or closes[i - 1] < final_up else final_up
            dn = dn if dn < final_dn or closes[i - 1] > final_dn else final_dn
            direction = -1 if closes[i] > final_dn else (1 if closes[i] < final_up else direction)
        final_up, final_dn = up, dn
        st_dir_up.append(direction == -1)
    st_line = final_dn if st_dir_up[-1] else final_up
    last = bars[-1][0]
    return {
        "as_of_session": last,
        "close": round(closes[-1], 2),
        "ema20": round(ema(closes, 20)[-1], 2),
        "ema50": round(ema(closes, 50)[-1], 2),
        "rsi14": round(rsi[-1], 1),
        "adx14": round(adx[-1], 1),
        "atr14": round(atr[-1], 1),
        "supertrend_10_3": round(st_line, 2),
        "supertrend_dir": "up" if st_dir_up[-1] else "down",
        "daily_bias": "BULL" if (closes[-1] > ema(closes, 20)[-1] and ema(closes, 20)[-1] > ema(closes, 50)[-1]
                                 and st_dir_up[-1]) else
        ("BEAR" if (closes[-1] < ema(closes, 20)[-1] and ema(closes, 20)[-1] < ema(closes, 50)[-1]
                    and not st_dir_up[-1]) else "MIXED"),
        "sessions_used": len(bars),
    }


def main(argv):
    day = argv[1]
    bars = load_daily(day)
    if len(bars) < 60:
        raise SystemExit(f"not enough daily history before {day}: {len(bars)} sessions")
    context = indicators(bars)
    out = data_root() / day / "static_context.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(context, indent=1), encoding="utf-8")
    print(json.dumps(context))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
