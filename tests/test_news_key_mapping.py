"""Company-news instrument keys must name the companies they claim to.

Regression for the 2026-10-10 data correction: `NSE_EQ|INE040H01021` (Suzlon
Energy) had been configured as HDFC Bank. Expected identities were verified
against the Upstox public NSE master (sha256 4060b51af0ff9b92..., 2026-10-10).
"""

import gzip
import json
from pathlib import Path

import pytest

from app.config.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
SUZLON = "NSE_EQ|INE040H01021"
# key -> (trading_symbol, master name, ISIN), as listed in the Upstox NSE master.
VERIFIED = {
    "NSE_EQ|INE002A01018": ("RELIANCE", "RELIANCE INDUSTRIES LTD", "INE002A01018"),
    "NSE_EQ|INE040A01034": ("HDFCBANK", "HDFC BANK LTD", "INE040A01034"),
}
STORED_MASTER = Path(r"C:\NiftyData\intel\_masters\NSE.json.gz")


def engine_keys():
    return load_settings().news.instrument_keys


def test_engine_news_keys_are_reliance_and_hdfc_bank_not_suzlon():
    keys = engine_keys()
    assert SUZLON not in keys
    assert set(keys) == set(VERIFIED)
    for key in keys:
        assert key == f"NSE_EQ|{VERIFIED[key][2]}"           # key embeds the ISIN


def test_env_template_and_any_active_override_do_not_use_the_suzlon_key():
    for path in (ROOT / ".env.example", ROOT / ".env"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("NEWS_INSTRUMENT_KEYS"):
                assert SUZLON not in line, f"{path.name} still maps the Suzlon key"   # value not printed


def test_intel_universe_agrees_with_the_verified_identities():
    universe = json.loads((ROOT / "intel" / "news_universe.json").read_text(encoding="utf-8"))
    by_key = {c["instrument_key"]: c for c in universe["companies"]}
    for key, (symbol, _, isin) in VERIFIED.items():
        assert by_key[key]["symbol"] == symbol and by_key[key]["isin"] == isin
    assert SUZLON not in by_key


def test_configured_keys_match_a_stored_upstox_master_when_available():
    if not STORED_MASTER.exists():
        pytest.skip("no stored NSE master on this machine (downloaded by the intel collector)")
    rows = json.loads(gzip.decompress(STORED_MASTER.read_bytes()))
    master = {r["instrument_key"]: r for r in rows if r.get("segment") == "NSE_EQ"}
    for key in engine_keys():
        symbol, name, isin = VERIFIED[key]
        row = master[key]
        assert (row["trading_symbol"], row["name"], row["isin"]) == (symbol, name, isin)
    assert master[SUZLON]["trading_symbol"] == "SUZLON"
