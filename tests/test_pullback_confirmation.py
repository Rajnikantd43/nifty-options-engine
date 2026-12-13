from datetime import datetime, timedelta, timezone
from research.pullback_confirmation import screen


def fixture():
    start = datetime(2026, 10, 13, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    bars = [dict(start=start+timedelta(minutes=5*i), received_at=start+timedelta(minutes=5*(i+1), seconds=2),
                 open=c, high=c+1, low=c-1, close=c, closed=True)
            for i,c in enumerate([100,104,108,112,110,108,113])]
    return bars, bars[-1]["received_at"]


def test_confirmation_and_mirror():
    bars, now = fixture()
    assert screen(bars, now)["direction"] == "CALL"
    for b in bars:
        b.update(open=300-b["open"], close=300-b["close"], high=300-b["low"], low=300-b["high"])
    assert screen(bars, now)["direction"] == "PUT"


def test_no_future_receipt_or_stale_confirmation():
    bars, now = fixture()
    assert screen(bars, now-timedelta(seconds=1)) is None
    assert screen(bars, now+timedelta(minutes=2)) is None


def test_gap_and_unconfirmed_pullback():
    bars, now = fixture()
    bars[2]["start"] += timedelta(minutes=1)
    assert screen(bars, now) is None
    bars, now = fixture()
    bars[-1].update(open=109, high=110, low=108, close=109)
    assert screen(bars, now) is None
