"""Read-only adapters over the repository's existing deterministic evaluators.

This module does not implement a second strategy engine. S1 signals/exits come
from research.screen; historical option pricing comes from research.option_sim.
All file access is bounded to preregistered windows and the history tree is never
written.
"""

from contextlib import contextmanager
import csv
from datetime import date, datetime, time, timedelta
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys

from research.download_history import HISTORY_DIR, in_session
from research.evaluate import block_bootstrap
from research.lab.contracts import BacktestResult, DataAvailability, Hypothesis
from research.lab.orchestrator import ResearchExecutionAdapter

S1_IS_START = "2022-01-03"
S1_IS_END = "2024-12-31"
OPTION_IS_START = "2024-10-01"
OPTION_IS_END = "2026-01-31"
OPTION_DATA_CUTOFF = "2026-10-06"
FINAL_HOLDOUT_START = "2026-10-12"
S1_STRATEGY_VERSION = "S1-screen-round1-registered-2026-10-09"
S1_RULE = "docs/STRATEGY_LAB.md section 4 S1; existing screen.s1; IS only"
S1_COSTS = "index proxy: 4 points round-trip friction + 5 index points/hour decay"
OPTION_COSTS = "option_sim: actual expired 5m OHLC close prints; modeled half-spread max(0.05,0.25%); current configured charges"
OPTION_EXECUTION_QUALIFICATION = "not historical bid/ask; option P&L is modeled, not executable-quote verified"
NEIGHBORS = ((0.45, 1.8), (0.45, 2.2), (0.55, 1.8), (0.55, 2.2))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bounded_index(name: str, cutoff: str):
    """Read one symbol through cutoff only, applying the shared regular-session rule."""
    folder = HISTORY_DIR / "index"
    grouped: dict[str, dict[str, tuple]] = {}
    quality = {"files": [], "rows_read": 0, "rows_used": 0, "invalid_rows": 0,
               "duplicate_timestamps": 0, "wrong_timezone_rows": 0, "sessions": {}}
    for path in sorted(folder.glob(f"{name}_5m_*.csv")):
        month = path.stem.rsplit("_", 1)[-1]
        if month > cutoff[:7]:
            continue
        quality["files"].append({"path": str(path), "sha256": _sha256(path)})
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            required = {"timestamp", "open", "high", "low", "close"}
            if not required.issubset(reader.fieldnames or ()):
                raise ValueError(f"{path.name}: required OHLC columns missing")
            for row in reader:
                quality["rows_read"] += 1
                try:
                    stamp = datetime.fromisoformat(row["timestamp"])
                    day = stamp.date().isoformat()
                    if day > cutoff or not in_session(row["timestamp"]):
                        continue
                    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(hours=5, minutes=30):
                        quality["wrong_timezone_rows"] += 1
                        quality["invalid_rows"] += 1
                        continue
                    values = tuple(float(row[key]) for key in ("open", "high", "low", "close"))
                    if any(not math.isfinite(value) or value <= 0 for value in values):
                        raise ValueError("invalid OHLC number")
                    opening, high, low, close = values
                    if high < max(opening, low, close) or low > min(opening, high, close):
                        raise ValueError("inconsistent OHLC")
                except (KeyError, TypeError, ValueError, OverflowError):
                    quality["invalid_rows"] += 1
                    continue
                bars = grouped.setdefault(day, {})
                if row["timestamp"] in bars:
                    quality["duplicate_timestamps"] += 1
                    continue
                bars[row["timestamp"]] = (row["timestamp"], *values)
                quality["rows_used"] += 1
    by_day = {day: [bars[key] for key in sorted(bars)] for day, bars in sorted(grouped.items())}
    expected = [f"{(datetime.combine(date(2000,1,1), time(9,15)) + timedelta(minutes=5*i)):%H:%M}"
                for i in range(75)]
    incomplete = 0
    for day, bars in by_day.items():
        actual = {row[0][11:16] for row in bars}
        missing = [clock for clock in expected if clock not in actual]
        if missing:
            incomplete += 1
        quality["sessions"][day] = {"bars": len(bars), "missing_regular_slots": missing}
    quality["session_count"] = len(by_day)
    quality["sessions_with_missing_slots"] = incomplete
    quality["first_exchange_timestamp"] = next((v[0] for day in by_day.values() for v in day), None)
    quality["last_exchange_timestamp"] = next((v[0] for day in reversed(list(by_day.values())) for v in reversed(day)), None)
    quality["collection_timestamp"] = None  # CSV schema stores exchange stamp, not collection time.
    return by_day, quality


@contextmanager
def _bounded_screen_days(cutoff: str):
    """Call the existing screen.build_days with a bounded local CSV loader."""
    from research import screen

    original_loader = screen.load_index
    original_skips = dict(screen.SKIPS)
    qualities = {}

    def loader(name):
        result, quality = _bounded_index(name, cutoff)
        qualities[name] = quality
        return result

    screen.SKIPS.clear()
    screen.load_index = loader
    try:
        yield screen, screen.build_days(), qualities
    finally:
        screen.load_index = original_loader
        screen.SKIPS.clear()
        screen.SKIPS.update(original_skips)


def _mean(values):
    return sum(values) / len(values) if values else None


def _ci(trades, field):
    if not trades:
        return {"mean": None, "low": None, "high": None, "weeks": 0, "n": 0, "status": "NO_TRADES"}
    mean, low, high, weeks, n, status = block_bootstrap(trades, value=field, day="day")
    return {"mean": mean, "low": low, "high": high, "weeks": weeks, "n": n, "status": status}


def _coverage(day, trade):
    start = datetime.fromisoformat(next(bar[0] for bar in day.bars if bar[0][11:16] == trade["time"]))
    end = datetime.fromisoformat(next(bar[0] for bar in day.bars if bar[0][11:16] == trade["exit_time"]))
    expected = int((end - start).total_seconds() // 300)
    available = {bar[0] for bar in day.bars if start < datetime.fromisoformat(bar[0]) <= end}
    return sum(1 for index in range(1, expected + 1)
               if (start + timedelta(minutes=5 * index)).isoformat() in available), expected


class S1HistoricalAdapter(ResearchExecutionAdapter):
    """One read-only S1 IS cycle over local Upstox history and stored option candles."""

    def __init__(self):
        self._days = None
        self._qualities = None
        self._trades = None
        self._universe = None
        self._sensitivity = None
        self._stress = None
        self._option = None
        self._settings_fee_assumptions = {}
        self._unit_tests_passed = False
        self._evidence_refs = []
        self.execution_trace = []

    def validate_implementation(self, hypothesis: Hypothesis) -> bool:
        from research import screen

        self.execution_trace.append("implementation")
        if hypothesis.strategy_id != "S1" or hypothesis.strategy_version != S1_STRATEGY_VERSION:
            return False
        if screen.STRATEGIES.get("S1") is not screen.s1:
            return False
        if (screen.FRICTION_POINTS, screen.DECAY_POINTS_PER_HOUR, screen.EXIT_BAR) != (4.0, 5.0, "15:10"):
            return False
        return True

    def run_unit_tests(self, hypothesis: Hypothesis) -> bool:
        self.execution_trace.append("unit_test")
        from research import screen
        from research.screen import Day
        clocks = ("09:15", "09:20", "09:25", "09:30", "09:35", "09:40",
                  "09:45", "09:50", "15:10")
        bars = []
        for index, clock in enumerate(clocks):
            opening, high, low, close = ((100, 102, 98, 100) if index < 6 else
                                          (102, 110, 101, 109) if index == 6 else
                                          (109, 111, 99, 105) if index == 7 else
                                          (105, 106, 104, 105))
            bars.append((f"2026-10-12T{clock}:00+05:30", opening, high, low, close))
        day = Day("2026-10-12", bars, [1.0] * len(bars), [100.0] * len(bars), 90.0, 20.0, None)
        old_skips = dict(screen.SKIPS)
        try:
            screen.SKIPS.clear()
            trade = screen.s1(day)
            fixture_passed = bool(
                trade and trade["time"] == "09:45" and trade["how"] == "STOP"
                and trade["exit_time"] == "09:50")
        finally:
            screen.SKIPS.clear()
            screen.SKIPS.update(old_skips)
        command = [sys.executable, "-m", "pytest", "-q", "tests/test_research.py",
                   "tests/test_codex_research.py", "tests/test_frozen_s3.py"]
        try:
            completed = subprocess.run(command, cwd=Path(__file__).resolve().parents[2],
                                       capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            self._unit_test_report = {"status": "FAILED", "error_type": type(error).__name__}
            return False
        self._unit_test_report = {"status": "PASSED" if completed.returncode == 0 else "FAILED",
                                  "returncode": completed.returncode,
                                  "s1_stop_first_fixture_passed": fixture_passed,
                                  "output_tail": completed.stdout[-4000:],
                                  "error_tail": completed.stderr[-2000:]}
        self._unit_tests_passed = fixture_passed and completed.returncode == 0
        return self._unit_tests_passed

    def backtest(self, hypothesis: Hypothesis) -> BacktestResult:
        self.execution_trace.append("backtest")
        from research import screen

        with _bounded_screen_days(S1_IS_END) as (screen_module, days, qualities):
            selected_days = [day for day in days if S1_IS_START <= day.date <= S1_IS_END]
            day_by_date = {day.date: day for day in selected_days}
            self._days, self._qualities = selected_days, qualities
            self._trades = [trade for trade in (screen.s1(day) for day in selected_days) if trade]
            self._universe = {
                "days_considered": len(selected_days),
                "days_with_signal": len(self._trades),
                "signals_without_trade_or_no_signal": len(selected_days) - len(self._trades),
                "screen_skips": dict(screen.SKIPS),
            }
            self._coverage = [
                {"day": trade["day"], "observed_slots": _coverage(day_by_date[trade["day"]], trade)[0],
                 "expected_slots": _coverage(day_by_date[trade["day"]], trade)[1]}
                for trade in self._trades
            ]
            complete = sum(row["observed_slots"] == row["expected_slots"] for row in self._coverage)
            base_net = _ci(self._trades, "net")
            base_r = _ci(self._trades, "R")
            base_trades = list(self._trades)
            self._baseline = self._hold_to_close_baseline(day_by_date, base_trades)
            self._adversarial = self._adversarial_breakdown(day_by_date, base_trades, base_net)

            original_friction = screen.FRICTION_POINTS
            try:
                screen.FRICTION_POINTS = 2 * original_friction
                self._stress = [trade for trade in (screen.s1(day) for day in selected_days) if trade]
            finally:
                screen.FRICTION_POINTS = original_friction

            self._sensitivity = []
            for stop_cap, target_multiple in NEIGHBORS:
                rows = [trade for trade in
                        (screen.s1(day, stop_cap_fraction=stop_cap, target_multiple=target_multiple)
                         for day in selected_days) if trade]
                self._sensitivity.append({"stop_cap_fraction": stop_cap,
                                          "target_multiple": target_multiple,
                                          "n": len(rows), "mean_net": _mean([r["net"] for r in rows]),
                                          "mean_R": _mean([r["R"] for r in rows]),
                                          "interpretation": "diagnostic neighbor only; no selection or promotion"})
            self._adversarial["parameter_perturbations"] = self._sensitivity
            self._adversarial["doubled_friction_mean_net"] = _mean([trade["net"] for trade in self._stress])

        input_files = [Path(item["path"]) for q in qualities.values() for item in q["files"]]
        input_files.append(HISTORY_DIR / "screens" / "S1_optwindow.csv")
        for path in input_files:
            self._evidence_refs.append({"path": str(path), "sha256": _sha256(path)})

        self._option = self._price_options()
        from research import screen, option_sim, manifest, download_history, evaluate
        constants = {"friction_points": screen.FRICTION_POINTS,
                     "decay_points_per_hour": screen.DECAY_POINTS_PER_HOUR,
                     "exit_bar": screen.EXIT_BAR, "min_bars": 70}
        source_files = (Path(screen.__file__), Path(option_sim.__file__), Path(manifest.__file__),
                        Path(download_history.__file__), Path(evaluate.__file__), Path(__file__).resolve(),
                        Path(__import__("app.positions.charges", fromlist=["x"]).__file__))
        for path in source_files:
            self._evidence_refs.append({"path": str(path), "sha256": _sha256(path)})
        assessment_path = HISTORY_DIR / "assessments" / f"{screen.STAGE}.json"
        assessment = json.loads(assessment_path.read_text(encoding="utf-8")) if assessment_path.exists() else {}
        self._registered_is_assessment = assessment.get("entries", {}).get("S1")
        self._registered_is_pass = bool((self._registered_is_assessment or {}).get("passed"))
        if assessment_path.exists():
            self._evidence_refs.append({"path": str(assessment_path), "sha256": _sha256(assessment_path)})
        fingerprint_input = {"stage": screen.STAGE, "strategy": "S1", "window": [S1_IS_START, S1_IS_END],
                             "rule": S1_RULE, "constants": constants,
                             "fee_assumptions": self._settings_fee_assumptions,
                             "bounded_evidence_files": sorted(self._evidence_refs, key=lambda item: item["path"])}
        current_fp = hashlib.sha256(json.dumps(fingerprint_input, sort_keys=True,
                                               separators=(",", ":")).encode()).hexdigest()
        self._fingerprint = current_fp
        # No OOS computation is attempted. Existing S1 assessment is FAIL, and
        # invoking the general manifest hash would read files beyond the cutoff.
        self._oos_allowed = False
        net_ci = base_net
        r_ci = base_r
        path_fraction = complete / len(self._trades) if self._trades else None
        return BacktestResult(
            dataset="nifty_vix_5m_provider_historical", data_availability=DataAvailability.PROVIDER_HISTORICAL,
            training_period=f"{S1_IS_START}..{S1_IS_END} (previously exposed IS)",
            validation_period="not run; historical exposure is recorded in STRATEGY_LAB",
            test_period=f"{FINAL_HOLDOUT_START} onward; NOT EXECUTED or accessed",
            sample_size=len(self._trades), independent_weeks=net_ci["weeks"],
            metrics={"mean_net": net_ci["mean"], "confidence_interval_low": net_ci["low"],
                     "confidence_interval_high": net_ci["high"], "mean_R": r_ci["mean"],
                     "R_ci_low": r_ci["low"], "R_ci_high": r_ci["high"],
                     "total_net_points": sum(t["net"] for t in self._trades),
                     "profit_factor": self._profit_factor(self._trades),
                     "max_drawdown_points": self._drawdown(self._trades),
                     "win_rate": (sum(t["net"] > 0 for t in self._trades) / len(self._trades)
                                  if self._trades else None)},
            cost_sensitivity={"base_mean_net": net_ci["mean"],
                              "doubled_friction_mean_net": _mean([t["net"] for t in self._stress]),
                              "doubled_friction_trade_count": len(self._stress)},
            complete_path_fraction=path_fraction, code_version=screen.S1_RULE if hasattr(screen, "S1_RULE") else S1_RULE,
            input_fingerprint=current_fp, tests_passed=self._unit_tests_passed,
            limitations=("historical period previously exposed; IS result is reproduction, not holdout",
                         "screen data is underlying OHLC, not options execution quotes",
                         "existing screen simulation skips over missing intermediate bars; path coverage audited separately",
                         "option estimates use modelled spread and constant current fees, not historical bid/ask"),
            baseline_metrics={"same_signal_hold_to_15_10_mean_net": self._baseline["mean_net"],
                              "same_signal_hold_to_15_10_n": self._baseline["n"]},
            oos_gate_passed=self._oos_allowed, final_holdout_locked=False,
            final_holdout_access_count=0, independent_review_passed=False,
            multiple_testing_reviewed=False,
        )

    def stress_test(self, hypothesis: Hypothesis, result: BacktestResult) -> bool:
        self.execution_trace.append("stress_test")
        doubled = result.cost_sensitivity.get("doubled_friction_mean_net")
        self._stress_result = {"status": "PASS" if doubled is not None and doubled > 0 else "FAIL",
                               "base_mean_net": result.metrics.get("mean_net"),
                               "doubled_friction_mean_net": doubled,
                               "parameter_neighbors": self._sensitivity,
                               "option_pricing": self._option,
                               "path_coverage": {"fraction": result.complete_path_fraction,
                                                 "trade_details": self._coverage},
                               "data_quality": self._qualities,
                               "input_files": self._evidence_refs,
                               "adversarial_review": self._adversarial,
                               "unit_test_report": getattr(self, "_unit_test_report", {}),
                               "existing_oos_gate_passed": self._oos_allowed,
                               "registered_screen_round1_s1_pass": self._registered_is_pass,
                               "oos_attempted": False,
                               "fingerprint_scope": "bounded inputs actually used; no post-cutoff bars read",
                               "option_fee_assumptions": self._settings_fee_assumptions}
        return self._stress_result["status"] == "PASS"

    def _price_options(self):
        """Reprice registered round-2 S1 option-window rows with the existing pricer."""
        import csv
        from app.config.settings import load_settings
        from research import option_sim

        source = HISTORY_DIR / "screens" / "S1_optwindow.csv"
        with source.open("r", newline="", encoding="utf-8-sig") as stream:
            trades = [row for row in csv.DictReader(stream)
                      if OPTION_IS_START <= row["day"] <= OPTION_IS_END]
        settings = load_settings()
        priced, skipped = [], {}
        option_files = set()
        for trade in trades:
            expiry = option_sim.expiry_for(trade["day"])
            if expiry is None:
                skipped["no expiry"] = skipped.get("no expiry", 0) + 1
                continue
            strike = int(round(float(trade["entry"]) / 50.0) * 50)
            kind = "CE" if trade["direction"] == "LONG" else "PE"
            option_files.add(HISTORY_DIR / "options" / expiry / "contracts.json")
            option_files.add(HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv")
            result, reason = option_sim.price_trade(trade, "BUY", settings)
            if result is None:
                skipped[reason or "unpriced"] = skipped.get(reason or "unpriced", 0) + 1
            else:
                priced.append(result)
        for path in sorted(option_files):
            self._evidence_refs.append({"path": str(path),
                                        "sha256": _sha256(path) if path.exists() else None,
                                        "availability": "PRESENT" if path.exists() else "MISSING"})
        expiries = HISTORY_DIR / "options" / "expiries.json"
        self._evidence_refs.append({"path": str(expiries), "sha256": _sha256(expiries)})
        risk = settings.risk
        self._settings_fee_assumptions = {
            name: getattr(risk, name) for name in (
                "charges_enabled", "brokerage_per_order", "exchange_txn_percent",
                "sebi_fee_percent", "gst_percent", "stt_sell_percent", "stamp_duty_buy_percent")
        }
        values = [row["net"] for row in priced]
        net_ci = _ci(priced, "net") if priced else {"mean": None, "low": None, "high": None, "weeks": 0, "n": 0, "status": "NO_TRADES"}
        return {"status": "MODELED_OHLC_ONLY" if priced else "UNVERIFIED_UNAVAILABLE",
                "signals_in_registered_option_window": len(trades), "priced": len(priced),
                "unpriced_by_reason": skipped, "total_net_rupees": sum(values) if values else None,
                "mean_net_rupees": _mean(values), "profitable_claim_status": "UNVERIFIED",
            "mean_net_rupees_weekly_block_ci": net_ci,
                "execution_quote_available": False,
                "qualification": OPTION_EXECUTION_QUALIFICATION,
                "source": "provider historical expired-option 5m OHLC closes",
                "cost_model": OPTION_COSTS}

    def _adversarial_breakdown(self, days_by_date, trades, net_ci):
        long = [trade for trade in trades if trade["direction"] == "LONG"]
        short = [trade for trade in trades if trade["direction"] == "SHORT"]
        net_values = [float(trade["net"]) for trade in trades]
        positive = sorted((value for value in net_values if value > 0), reverse=True)
        total_positive = sum(positive)
        top_five_share = sum(positive[:5]) / total_positive if total_positive > 0 else None
        exits = {}
        for trade in trades:
            exits[trade["how"]] = exits.get(trade["how"], 0) + 1

        def bucket_stats(rows):
            return {"n": len(rows), "mean_net": _mean([float(row["net"]) for row in rows]),
                    "win_rate": (sum(float(row["net"]) > 0 for row in rows) / len(rows) if rows else None)}

        buckets = {"direction": {"LONG": bucket_stats(long), "SHORT": bucket_stats(short)},
                   "time_of_entry": {}, "gap": {}, "prior_volatility_proxy": {}}
        for trade in trades:
            day = days_by_date[trade["day"]]
            minute = int(trade["time"][:2]) * 60 + int(trade["time"][3:])
            time_bucket = "OPEN_TO_10_15" if minute < 615 else "10_15_TO_11_30" if minute < 690 else "11_30_TO_13_30" if minute < 810 else "13_30_TO_CLOSE"
            gap = day.bars[0][1] / day.prev_close - 1 if day.prev_close else None
            gap_bucket = ("UNKNOWN" if gap is None else "FLAT" if abs(gap) < 0.002 else
                          ("UP" if gap > 0 else "DOWN") + ("_LARGE" if abs(gap) >= 0.006 else "_SMALL"))
            volatility_bucket = "PRIOR_REALIZED_GE_VIX" if day.cheap is True else "PRIOR_REALIZED_LT_VIX" if day.cheap is False else "UNKNOWN"
            for group, key in (("time_of_entry", time_bucket), ("gap", gap_bucket),
                               ("prior_volatility_proxy", volatility_bucket)):
                buckets[group].setdefault(key, []).append(trade)
        for group in ("time_of_entry", "gap", "prior_volatility_proxy"):
            buckets[group] = {key: bucket_stats(rows) for key, rows in sorted(buckets[group].items())}
        return {
            "profit_concentration": {"top_5_positive_trades_share_of_gross_winners": top_five_share,
                                     "positive_trade_count": len(positive),
                                     "largest_five_positive_net_points": positive[:5]},
            "after_cost_expectancy": {"mean_net_points": net_ci["mean"],
                                      "weekly_block_95pct_low": net_ci["low"],
                                      "weekly_block_95pct_high": net_ci["high"],
                                      "weeks": net_ci["weeks"], "trades": net_ci["n"]},
            "exit_modes": exits,
            "regime_time_breakdowns": buckets,
            "stop_fill_assessment": "underlying OHLC stop model with adverse gap-to-open rule; not executable option stop fills",
            "future_data_assessment": "S1 entry uses closed opening/range bars; screen.simulate starts at the next bar; no OOS bars loaded by bounded loader",
            "simple_baseline": self._baseline,
            "economic_meaning": "compare net point expectancy and option modeled P&L only; not a profitability claim",
            "multiple_testing": "historical strategy search is extensive; S1 was previously tested and this is a reproduction, not independent confirmation",
            "test_sample_assessment": ("below 80 trades or 30 entry weeks" if net_ci["n"] < 80 or net_ci["weeks"] < 30 else "sample floors met; historical exposure still prevents independent confirmation"),
        }

    @staticmethod
    def _hold_to_close_baseline(days_by_date, trades):
        from research.screen import DECAY_POINTS_PER_HOUR, EXIT_BAR, FRICTION_POINTS
        rows = []
        for trade in trades:
            day = days_by_date[trade["day"]]
            entry = next((bar for bar in day.bars if bar[0][11:16] == trade["time"]), None)
            exit_bar = next((bar for bar in day.bars if bar[0][11:16] == EXIT_BAR), None)
            if entry is None or exit_bar is None:
                continue
            direction = 1 if trade["direction"] == "LONG" else -1
            hours = (datetime.fromisoformat(exit_bar[0]) - datetime.fromisoformat(entry[0])).total_seconds() / 3600
            rows.append(direction * (exit_bar[4] - entry[4]) - FRICTION_POINTS - DECAY_POINTS_PER_HOUR * hours)
        return {"n": len(rows), "mean_net": _mean(rows), "total_net": sum(rows)}

    @staticmethod
    def _profit_factor(trades):
        wins = sum(t["net"] for t in trades if t["net"] > 0)
        losses = -sum(t["net"] for t in trades if t["net"] < 0)
        return wins / losses if losses else None

    @staticmethod
    def _drawdown(trades):
        daily = {}
        for trade in trades:
            daily[trade["day"]] = daily.get(trade["day"], 0.0) + trade["net"]
        running = peak = worst = 0.0
        for day in sorted(daily):
            running += daily[day]
            peak = max(peak, running)
            worst = min(worst, running - peak)
        return worst

    def report_sections(self):
        return {"data_quality": self._qualities, "signal_universe": self._universe,
                "trades": self._trades, "same_signal_baseline": self._baseline,
                "parameter_sensitivity": self._sensitivity, "option_repricing": self._option,
                "stress": self._stress_result, "evidence_files": self._evidence_refs,
                "adversarial_review": self._adversarial,
                "unit_test_report": getattr(self, "_unit_test_report", {}),
                "oos_gate_passed": self._oos_allowed,
                "registered_screen_round1_s1_assessment": self._registered_is_assessment,
                "limitations": ["No OOS run was attempted: registered S1 IS verdict is FAIL.",
                                "Historical option output is modelled from OHLC, not historical bid/ask.",
                                "The 2026-10-12 forward holdout is not accessed by this adapter."]}
