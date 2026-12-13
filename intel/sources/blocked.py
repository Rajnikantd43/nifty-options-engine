"""Sources that were examined in Phase 2 and must NOT be collected.

Each entry records what was checked, when, and why it failed. `build_sources`
refuses to construct any of these, even if a configuration enables it. Lifting
a block needs new evidence (e.g. written permission) and owner approval; it is
never done by changing a flag alone.
"""

CHECKED_ON = "2026-10-10"

BLOCKED = {
    "rbi_rss": {
        "urls": ["https://www.rbi.org.in/pressreleases_rss.xml",
                 "https://www.rbi.org.in/notifications_rss.xml"],
        "verdict": "BLOCKED_TERMS",
        "evidence": ("Feeds exist and are valid RSS, but the RBI website disclaimer states that "
                     "caching of the site or any of its contents is prohibited (All Rights Reserved). "
                     "Storing items in an append-only archive is caching. pubDate also carries no "
                     "time zone and items have no guid, so timestamps are not reliable."),
        "unblock_requires": "written permission from RBI for automated retrieval and storage",
    },
    "sebi_rss": {
        "urls": ["https://www.sebi.gov.in/sebirss.xml"],
        "verdict": "PERMISSION_REQUIRED",
        "evidence": ("Valid RSS 2.0 (30 items) but pubDate is date-only ('09 Oct, 2026 +0530'), so "
                     "no intraday availability time can be established. SEBI's website policy allows "
                     "reproduction only after permission is requested by e-mail, with attribution."),
        "unblock_requires": "permission e-mail from SEBI; time-of-day remains unavailable even then",
    },
    "pib_rss": {
        "urls": ["https://pib.gov.in/ViewRss.aspx"],
        "verdict": "BLOCKED_ACCESS",
        "evidence": "HTTP 403 to an automated client. Bot protection is not bypassed.",
        "unblock_requires": "an officially documented automated access route",
    },
    "usdinr": {
        "urls": ["GLOBAL_INDICATOR|USDINR", "NCD_FO (USDINR futures)"],
        # 2026-10-12 10:03 IST: ENTITLEMENT VERIFIED with one approved quote of the
        # monthly NCD_FO|1284 (USDINR FUT 28 OCT 26): price 96.04, last trade 15 s old,
        # volume 246,727, OI 1.71M. Still refused here only because no adapter exists yet.
        "verdict": "ENTITLED_ADAPTER_NOT_BUILT",
        "evidence": ("GLOBAL_INDICATOR|USDINR quote was rejected (HTTP 400). NCD_FO|1084 returned an "
                     "empty quote (price 0, 1980 timestamp); the master shows it is a WEEKLY contract "
                     "(16 Oct 2026) checked on a non-trading day. The monthly contract (28 Oct 2026, "
                     "found dynamically from the master) has not been tested."),
        "unblock_requires": "an adapter on the MCX pattern (dynamic monthly selection, rollover records)",
    },
    "brent_wti": {
        "urls": ["GLOBAL_INDICATOR|BZUSD", "GLOBAL_INDICATOR|CLUSD"],
        "verdict": "NOT_A_SUBSTITUTE",
        "evidence": ("Listed in the global master but untested; the GLOBAL_INDICATOR segment was "
                     "rejected for USDINR. Never used in place of MCX crude."),
        "unblock_requires": "an approved live check and a separate, clearly labelled source",
    },
}


class BlockedSourceError(RuntimeError):
    pass


def refuse(name: str):
    entry = BLOCKED[name]
    raise BlockedSourceError(f"{name} is {entry['verdict']}: {entry['unblock_requires']}")
