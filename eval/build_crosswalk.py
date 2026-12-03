#!/usr/bin/env python
"""
build_crosswalk.py -- per-season vaastav `element` <-> Understat `id` crosswalk.

WHY THIS EXISTS
---------------
Understat ids are stable across seasons; vaastav's `element` is not -- it is
reshuffled every summer, so element 234 is one player in one season and somebody
else the next (KNOWN_ISSUES #6). The legacy `player_id_crosswalk_final.csv`
bridged the two for 2025-26 only, by hand, and was frozen; since 2026-08-28 every
season -- 2025-26 included -- uses this builder's `crosswalk_<season>.csv`
(see eval/walkforward_season.py::crosswalk_for for the switch and its
verification). The vaastav side has to be rematched from scratch each season.

WITHOUT THIS the attacking-rate component has nothing to join on and every player
silently falls back to the position-average rate, which would gut the model while
erroring nowhere.

HOW IT MATCHES, AND WHY THAT ORDER
----------------------------------
1. Exact match on a normalised name (lowercased, accents stripped, punctuation
   removed). Cheap and unambiguous.
2. Fuzzy match on the remainder via rapidfuzz `token_set_ratio`, which handles
   FPL's full legal names against Understat's playing names ("Bruno Borges
   Fernandes" vs "Bruno Fernandes").
3. Every fuzzy candidate must clear a score floor AND win its Understat id
   outright -- an id is awarded to the single highest-scoring claimant and to
   nobody else.

THE DEFECT THIS GUARDS AGAINST (KNOWN_ISSUES #3)
------------------------------------------------
Fuzzy matching on this player pool collides on shared surname tokens. The 2025-26
build assigned ONE Understat id to two different real players -- Beto and Joao
Gomes, both of whose full legal names contain "Gomes" -- and it survived into a
file named "final". The same family of error produced duplicate "Gabriel" and
duplicate "Rayan" claims.

So a duplicate sweep over the output is not optional here; it is the check that
the 2025-26 build failed. `build()` raises if any Understat id is claimed twice.

Usage:
    uv run python eval/build_crosswalk.py --season 2023-24
"""

import argparse
import json
import re
import sys
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process

REPO = Path(__file__).resolve().parent.parent
HISTORY = REPO / "data" / "history"
ALL_SEASONS = HISTORY / "all_seasons_fixed.parquet"
UNDERSTAT = HISTORY / "understat_season_aggregates.parquet"

# Understat labels a season by its start year: "2023" == our "2023-24".
# Widened to 2026-27 on 2026-08-31 (the 2026-27 ingestion session).
SEASON_TO_US = {f"{y}-{str(y+1)[-2:]}": str(y) for y in range(2016, 2027)}


def _sources(season, us_season):
    """(vaastav-shaped path, aggregates path) for the season. The frozen archives
    are preferred verbatim; a season they do not contain (2026-27+) reads the
    *_with_{tag}.parquet files produced by this session's fetchers
    (eval/fetch_fpl_history.py --combine, eval/build_understat_aggregates.py
    --combine). Neither present -> raise; silently reading an empty season would
    produce an empty crosswalk and gut the rate join downstream."""
    tag = season.replace("-", "_")
    v_path = ALL_SEASONS
    if season not in set(pd.read_parquet(ALL_SEASONS, columns=["season"])["season"].unique()):
        v_path = HISTORY / f"all_seasons_with_{tag}.parquet"
        if not v_path.exists():
            raise FileNotFoundError(
                f"{season} is in neither {ALL_SEASONS.name} nor {v_path.name}. Run "
                f"eval/fetch_fpl_history.py --season {season} --gw <n> then --combine first.")
    u_path = UNDERSTAT
    if us_season not in set(pd.read_parquet(UNDERSTAT, columns=["understat_season"])
                            ["understat_season"].astype(str).unique()):
        u_path = HISTORY / f"understat_season_aggregates_with_{tag}.parquet"
        if not u_path.exists():
            raise FileNotFoundError(
                f"understat_season {us_season} is in neither {UNDERSTAT.name} nor "
                f"{u_path.name}. Run eval/build_understat_aggregates.py --season {season} "
                f"then --combine first.")
    return v_path, u_path

FUZZY_FLOOR = 88          # token_set_ratio below this is not trusted at all
FUZZY_MARGIN = 4          # best must beat runner-up by this to be unambiguous
# Relaxed floor/margin, permitted ONLY when the club agrees. Club agreement is the
# disambiguator the 2025-24 build used by hand to fix its six surname collisions;
# doing it in code is what lets "Carlos Henrique Casimiro" reach "Casemiro"
# without also letting "Gabriel Martinelli Silva" reach "Gabriel Magalhaes".
TEAM_FLOOR = 72
TEAM_MARGIN = 1

# Explicit club aliases, vaastav -> Understat. Hard-coded for the same reason
# assembly.py hard-codes its two: fuzzy-matching CLUB names does not work and
# fails silently. "Spurs" against "Tottenham" scores near zero, "Man Utd" against
# "Manchester United" and "Wolves" against "Wolverhampton Wanderers" fall below any
# usable threshold -- so club disambiguation was disabled league-wide for those
# three clubs while reporting nothing. Only clubs whose names actually differ need
# an entry; the rest match exactly.
CLUB_ALIASES = {
    "Man City": "Manchester City",
    "Man Utd": "Manchester United",
    "Spurs": "Tottenham",
    "Wolves": "Wolverhampton Wanderers",
    "Newcastle": "Newcastle United",
    "Nott'm Forest": "Nottingham Forest",
    "Sheffield Utd": "Sheffield United",
    "West Brom": "West Bromwich Albion",
    "Leeds": "Leeds",
    "Leicester": "Leicester",
    "Southampton": "Southampton",
    "Norwich": "Norwich",
    "Watford": "Watford",
    "Ipswich": "Ipswich",
}

# Hand-resolved matches, keyed by season then vaastav element. These exist because
# FPL carries full legal names where Understat carries playing names, and no string
# metric bridges "Jorge Luiz Frello Filho" -> "Jorginho" without also creating false
# positives. Each is justified by club + position + a minutes/goals profile from two
# independent sources, recorded in `match_evidence` so it is auditable.
#
# The uniqueness rule is NOT relaxed to accommodate these. Arsenal's three Gabriels
# are still refused by the automatic passes; Martinelli and Jesus appear here
# precisely because refusing them automatically is correct behaviour.
MANUAL = {
    "2023-24": {
        365: ("2496", "Rodri; Man City MID; 2931v2967 min, 8v8 G, 10v9 A"),
        182: ("11700", "Vitinho; Burnley DEF; 2311v2324 min, 0v0 G, 3v2 A"),
        12: ("7752", "Gabriel Martinelli; Arsenal; 2010v2056 min, 6v6 G, 5v4 A"),
        376: ("2248", "Casemiro; Man Utd MID; 1981v2006 min, 1v1 G, 3v2 A"),
        567: ("6382", "Pedro Neto; Wolves MID; 1516v1524 min, 2v2 G, 11v9 A"),
        8: ("5543", "Gabriel Jesus; Arsenal FWD; 1470v1496 min, 4v4 G, 7v5 A"),
        497: ("7430", "Emerson Royal; Spurs DEF; 1152v1145 min, 1v1 G, 0v0 A"),
        121: ("6030", "Zanka; Brentford DEF; 1086v1082 min, 1v1 G, 0v0 A"),
        691: ("9983", "Beto; Everton FWD; 943v898 min, 3v3 G, 0v0 A; id independently "
                      "confirmed by KNOWN_ISSUES #3"),
        9: ("1389", "Jorginho; Arsenal MID; 913v911 min, 0v0 G, 2v2 A"),
        5: ("5613", "Gabriel Magalhaes = Understat 'Gabriel'; Arsenal DEF; 3042v3042 "
                    "min. Single-token name shared by three Arsenal players, so the "
                    "guard refuses it automatically (correctly); pinned by hand, same "
                    "id the pre-guard fuzzy pass had found"),
    },
    # 2025-26 (added 2026-08-28, when the season was moved off the frozen legacy
    # `player_id_crosswalk_final.csv` onto this builder). Every entry below is a
    # case the automatic passes cannot or must not reach: single-token Understat
    # playing names (guarded, see _single_token_ok), first-name-form mismatches
    # ("Mathis Cherki" for Rayan Cherki; "Alejandro Jimenez" for Alex Jimenez
    # Sanchez -- token_set_ratio 67 against the 88 floor), and the Felipe/Morato
    # collision documented in KNOWN_ISSUES #3.
    "2025-26": {
        417: ("8094", "Rayan Cherki = Understat 'Mathis Cherki'; Man City MID; "
                      "1772v1792 min, 4v4 G, 12v12 A; first-name-form mismatch"),
        713: ("12168", "Alex Jimenez Sanchez = Understat 'Alejandro Jimenez'; "
                       "Bournemouth DEF; 2315v2354 min; first-name-form mismatch"),
        311: ("9983", "Beto; Everton FWD; same id as 2023-24 / 2024-25 and as "
                      "KNOWN_ISSUES #3; single-token name"),
        807: ("14395", "Rayan Vitor Simplicio Rocha = Understat 'Rayan'; "
                       "Bournemouth; single-token name -- the id the unguarded "
                       "fuzzy pass handed to Cherki"),
        19: ("7752", "Gabriel Martinelli; Arsenal; same id as 2023-24 / 2024-25; "
                     "one of Arsenal's three Gabriels"),
        511: ("13068", "Morato = Felipe Rodrigues da Silva; Nott'm Forest DEF; "
                       "same id as 2024-25; the automatic club+token pass hands "
                       "him Jota Silva's id (KNOWN_ISSUES #3) -- pinned by hand"),
        100: ("11504", "Junior Kroupi = Understat 'Eli Junior Kroupi'; Bournemouth "
                       "FWD; the only Kroupi in either source. Profile audit "
                       "disagrees on goals (17 vaastav v 13 Understat) and minutes "
                       "(1826 v 1708) beyond tolerance -- source-side discrepancy, "
                       "identity not in doubt; pinned so the audit does not drop him"),
    },
    # 2026-27 (added 2026-08-31, first live-season build; GW1 is the only final
    # gameweek, so every minutes profile below is GW1 FPL-API vs GW1 Understat).
    # All four are cases the automatic passes correctly refuse; the twelve
    # single-token names the guard DID admit were each verified by GW1 minutes
    # agreement (Logs/crosswalk_2026_27_log.md).
    "2026-27": {
        399: ("8094", "Rayan Cherki = Understat 'Mathis Cherki'; Man City MID; "
                      "27v25 min GW1; same id as the 2025-26 manual entry; "
                      "first-name-form mismatch (the Cherki case itself)"),
        248: ("9983", "Beto = Norberto Bercique Gomes Betuncal; Everton FWD; "
                      "11v7 min GW1; same id as 2023-24/2024-25/2025-26 and "
                      "KNOWN_ISSUES #3; single-token playing name scores below "
                      "every floor against his legal name"),
        592: ("10485", "Abdoul Ouattara = Understat 'Guemissongui Ouattara'; "
                       "Ipswich DEF; 10v8 min GW1; first-name-form mismatch; the "
                       "other Ouattara (Dango, Brentford, 68 min GW1) is correctly "
                       "claimed by element 95"),
        403: ("11735", "Savio Moreira de Oliveira = Understat 'Savio' (accented single "
                       "token); Man City GW1 -> Spurs from GW2 (window move), MID; "
                       "60v62 min GW3; Understat 2026 lists him at Tottenham with 1 "
                       "game / 62 min; the only element with real 2026-27 minutes left "
                       "without an id after the GW3 rebuild (2026-09-11)"),
        119: ("14854", "Joao Pedro Loureiro da Costa = Understat 'Costinha'; "
                       "Brighton DEF; 26v21 min GW1; the ONLY unclaimed Brighton "
                       "player in the GW1 Understat roster; 'Costinha' is the "
                       "diminutive of his surname 'da Costa'; single-token name, "
                       "guard refuses automatically (correctly)"),
        # Prompt U1 (12 Nov 2026). understat.com has served a maintenance page since
        # 3 Nov, so the 2026 listing on the volume is frozen at GW8 (80 matches) and
        # the GW9/GW10 debutants below are absent from it -- not a name problem (the
        # exact pass would take seven of the eight, Emegha scores 96.6). Four ids
        # come from our own prior-season files (exact-name matches in the 2024-25 /
        # 2025-26 crosswalks, minutes agreeing within a few dozen); two (Gboho,
        # Emegha) have Ligue 1 history only and were read from the Internet
        # Archive's copies of understat.com (MEDIUM confidence: the live site could
        # not be opened). If Understat later lists any of them under a different
        # id, _apply_manual raises MANUAL CONFLICT rather than overwrite.
        489: ("11003", "Ryan Yates; Nott'm Forest MID; Understat 2025: 22 games 550 min "
                       "0 G 2 A v FPL 2025-26 (element 522) 602 min 0 G 2 A; 2024: 1883 v "
                       "1901 min; exact-name match in the 2024-25 (449) and 2025-26 (522) "
                       "crosswalks; GW9 debutant (45+78 min) absent from the 2026 listing "
                       "frozen at GW8 by understat.com's outage (U1, 12 Nov 2026)"),
        630: ("8495", "Taylor Harwood-Bellis; Aston Villa DEF; Understat 2024 (Southampton): "
                      "34 games 2832 min 1 G v FPL 2024-25 (element 461) 2824 min 1 G, "
                      "exact-name match in the 2024-25 crosswalk; no 2025 season "
                      "(Championship); GW10 debutant (90 min) absent from the frozen 2026 "
                      "listing (U1, 12 Nov 2026)"),
        122: ("12759", "Yankuba Minteh; Brighton MID; Understat 2025: 34 games 2410 min 3 G "
                       "4 A v FPL 2025-26 (element 160) 2389 min 3 G; 2024: 1832 v 1831 min; "
                       "exact-name match in the 2024-25 (135) and 2025-26 (160) crosswalks; "
                       "GW10 debutant (8 min) absent from the frozen 2026 listing (U1)"),
        344: ("8000", "Ilia Gruev; Leeds MID; Understat 2025: 23 games 1310 min 0 G 3 A v FPL "
                      "2025-26 (element 356) 1318 min 0 G 4 A; exact-name match in the "
                      "2025-26 crosswalk; GW10 debutant (1 min) absent from the frozen 2026 "
                      "listing (U1, 12 Nov 2026)"),
        655: ("6874", "Yann Gboho; Coventry City MID; Ligue 1 history only (Toulouse 2024-25: "
                      "31 games 2363 min 5 G 4 A), so no EPL aggregate row; id read from the "
                      "Internet Archive's copies of understat.com team/Toulouse/2024 "
                      "(2025-05-27) and league/Ligue_1/2024 (2025-01-31) -- MEDIUM "
                      "confidence, understat.com unreachable on 12 Nov 2026; GW9 debutant "
                      "(71+72 min, 1 G) (U1)"),
        170: ("11817", "Emmanuel Emegha = Understat 'Emanuel Emegha'; Chelsea FWD; Ligue 1 "
                       "history only (Strasbourg 2024-25: 27 games 2331 min 14 G 3 A); id "
                       "read from the Internet Archive's copies of understat.com "
                       "player/11817 (2025-05-26), team/Strasbourg/2024 and "
                       "league/Ligue_1/2024 -- MEDIUM confidence, understat.com unreachable "
                       "on 12 Nov 2026; GW10 debutant (3 min) (U1)"),
        # F4 (24 Nov 2026, owner-approved): the two GW11 debutants absent from the 2026
        # listing that is still frozen at GW8 (X, eval/reports/x_crosswalk_drift.md). Both
        # ids come from our own prior-season crosswalks, same form as U1's four.
        2: ("5061", "Kepa Arrizabalaga = Understat 'Kepa'; Arsenal GK; Understat 2025 "
                    "(Arsenal): 1 game 90 min v FPL 2025-26 (element 2) 90 min; 2024 "
                    "(Bournemouth): 31 games 2790 v 2790 min (2024-25 element 152, pinned "
                    "there to 5061); the same id in the 2024-25 and 2025-26 crosswalks; "
                    "Chelsea 2018-22 under it too; GW11 debutant (20 min) absent from the "
                    "2026 listing frozen at GW8 by understat.com's outage (F4, 24 Nov 2026)"),
        416: ("7902", "Matthijs de Ligt; Man Utd DEF; Understat 2025: 13 games 1170 min 1 G "
                      "v FPL 2025-26 (element 436) 1170 min 1 G; 2024: 29 games 2141 v 2119 "
                      "min 2 v 2 G (element 593); exact-name match in the 2024-25 and "
                      "2025-26 crosswalks; GW11 debutant (90 min) absent from the frozen "
                      "2026 listing (F4, 24 Nov 2026)"),
        # D1 (3 Dec 2026, owner-approved): the GW12 debutant behind the 30 Nov ACTION
        # REQUIRED. Bundesliga history only (Paderborn's 2. Bundesliga is not covered),
        # so no EPL aggregate row; the id comes from the Internet Archive's copies of
        # understat.com, U1's method, as for Gboho and Emegha.
        632: ("13866", "Ilyas Ansah; Hull City FWD; Bundesliga history only (Union Berlin "
                       "2025-26), so no EPL aggregate row; id read from the Internet "
                       "Archive's copies of understat.com team/Union_Berlin/2025 "
                       "(2025-12-02: 12 games 870 min 4 G 1 A), getLeagueData/Bundesliga/2025 "
                       "(2026-02-08: 21 games 1415 min 5 G 1 A; the only Ansah/Ilyas of 466) "
                       "and player/13866 (2026-02-10, 'Ilyas Ansah | Union Berlin'); Union "
                       "Berlin -> Hull City announced 1 Sep 2026 (fc-union-berlin.de, "
                       "bundesliga.com), FPL rows from GW3 -- MEDIUM confidence, "
                       "understat.com unreachable on 3 Dec 2026; GW12 debutant (6 min) "
                       "absent from the 2026 listing frozen at GW8 (D1)"),
    },
    "2024-25": {
        9: ("7752", "Gabriel Martinelli; Arsenal MID; 2284v2310 min, 8v8 G, 4v4 A"),
        188: ("9451", "Chimuanya Ugochukwu; LOAN case -- vaastav lists the parent "
                      "club (Chelsea), Understat the loan club (Southampton), so club "
                      "filtering could not reach him; 1652v1689 min, 1v1 G, 1v1 A"),
        218: ("9983", "Beto; Everton FWD; 1521v1520 min, 8v8 G, 0v0 A; same id as "
                      "2023-24 and as KNOWN_ISSUES #3"),
        596: ("12766", "Jota Silva; Nott'm Forest MID; 835v799 min, 3v3 G, 2v1 A; this "
                       "id was previously mis-assigned to element 653 by the "
                       "club+token pass -- see the uniqueness note in build()"),
        7: ("1389", "Jorginho; Arsenal MID; 701v717 min, 0v0 G, 0v0 A"),
        2: ("5543", "Gabriel Jesus; Arsenal FWD; 600v581 min, 3v3 G, 2v0 A"),
        653: ("13068", "Morato = Felipe Rodrigues da Silva; Nott'm Forest DEF; "
                       "891v852 min, 0v0 G, 0v0 A. CORRECTION: previously left "
                       "unmatched on the reasoning that no plausible Understat entry "
                       "existed -- wrong, because the candidate list had been "
                       "distorted by the very mis-match being removed. Morato was "
                       "unclaimed all along."),
        3: ("5613", "Gabriel Magalhaes = Understat 'Gabriel'; Arsenal DEF; 2363 min; "
                    "single-token name shared by three Arsenal players -- guard "
                    "refuses it automatically; pinned, same id as before the guard"),
        152: ("5061", "Kepa Arrizabalaga = Understat 'Kepa'; 2790 min; LOAN case "
                      "(vaastav lists the parent club, Understat the loan club) so "
                      "the single-token guard's club check cannot corroborate; "
                      "pinned, same id as before the guard"),
    },
}
# 2025-26 Gabriel Magalhaes lives in the 2025-26 block above (element 5 -> 5613).
MANUAL["2025-26"][5] = ("5613", "Gabriel Magalhaes = Understat 'Gabriel'; Arsenal DEF; "
                                "2750v2748 min; single-token name shared by three "
                                "Arsenal players -- guard refuses it automatically; "
                                "pinned, same id as the legacy file")

# The ONE automatic match a MANUAL pin knowingly replaces: season -> {element: the
# wrong automatic id}. Morato (2025-26 element 511) is handed Jota Silva's id by the
# club+token pass (KNOWN_ISSUES #3) and the pin corrects it. Any OTHER disagreement
# between a pin and the automatic passes raises MANUAL CONFLICT in _apply_manual
# (Prompt U1): Understat re-listing a pinned player under a new id must stop the
# build loudly, never be overwritten in silence. Measured 12 Nov 2026 over all four
# seasons: this is the only pin that overrides an automatic match.
MANUAL_OVERRIDES = {
    "2025-26": {511: "12766"},
}

# Elements with real minutes that Understat has NOT listed yet (Prompt U1, 12 Nov
# 2026) -- an evidenced, DATED allowance, never a guess. Understat lists a player
# only after his first appearance in a league it covers; while understat.com is
# down (maintenance page since 3 Nov 2026) the 2026 listing on the volume is
# frozen at GW8, so a debutant with no earlier Understat history cannot be
# matched by anyone. The weekly runner's ACTION REQUIRED check and
# Tests/test_crosswalk_2026_27.py::test_coverage_of_playing_elements honour an
# entry here ONLY while `not_listed_allowance` says it is in force: it expires on
# its date (UTC) or as soon as `understat_restored` is true for the data dir --
# whichever comes first. After that the element must be matched like anyone else
# (the item and the test failure return by design).
#   season -> {element: (evidence, expires "YYYY-MM-DD")}
NOT_LISTED = {
    "2026-27": {
        645: ("Christos Mouzakitis; Hull City MID; 15 min (GW10); came from Olympiacos -- "
              "the Greek league is not covered by Understat -- so he has no Understat id "
              "anywhere; absent from every stored listing 2016-2026 (search 'mouzakitis': "
              "none); the 2026 EPL listing is frozen at GW8 by understat.com's outage, so "
              "he cannot be listed until it returns (U1, 12 Nov 2026)", "2027-01-31"),
        601: ("Luca Williams-Barnett; Spurs MID; 9 min (GW9 2 + GW10 7); Tottenham academy, "
              "never in a league Understat covers, so no Understat id anywhere; absent "
              "from every stored listing 2016-2026 (search 'williams barnett' / 'barnett': "
              "none); the 2026 EPL listing is frozen at GW8 by understat.com's outage "
              "(U1, 12 Nov 2026)", "2027-01-31"),
    },
}
# S1 (23 Nov 2026, owner-approved): both expiries moved from 2026-12-31 to 2027-01-31 -- understat.com still serves its
# maintenance page (the hourly back-check, 474 WAITING results to 23 Nov), so on 1 Jan the allowance would have turned both
# into an ACTION REQUIRED item and /health "degraded" for players no one can match yet.


def understat_restored(data_dir, season):
    """True once Understat serves the season again on this data dir. Two kinds of
    evidence, either suffices: the understat-back check's own markers (Prompt R2:
    data/live/understat_back_pings.json with an entry -- written once per
    re-ingested gameweek, never removed -- a REPLACED first line in
    UNDERSTAT_BACK.txt, or `understat_restored_at` in the latest ingest manifest),
    or the truth those markers follow: no fallback rows (match_id prefix 'fpl')
    left in the season's per-match file. A bare data dir with none of these says
    nothing, so False -- the dated allowance holds until its date."""
    data_dir = Path(data_dir)
    live = data_dir / "live"
    try:
        p = live / "understat_back_pings.json"
        if p.exists() and json.loads(p.read_text(encoding="utf-8")):
            return True
        s = live / "UNDERSTAT_BACK.txt"
        if s.exists() and s.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0] \
                .startswith("REPLACED"):
            return True
        m = live / "ingest_manifest_latest.json"
        if m.exists() and json.loads(m.read_text(encoding="utf-8")).get("understat_restored_at"):
            return True
    except (OSError, ValueError):
        pass
    pm = data_dir / "history" / f"understat_matches_{season.replace('-', '_')}.parquet"
    try:
        if pm.exists():
            ids = pd.read_parquet(pm, columns=["match_id"])["match_id"].astype(str)
            if not ids.str.startswith("fpl").any():       # understat_fallback.MATCH_PREFIX
                return True
    except (OSError, ValueError, KeyError):
        pass
    return False


def not_listed_allowance(season, data_dir=None, now=None):
    """{element: evidence} of the season's NOT_LISTED entries currently in force for
    `data_dir` (default: the repo's data/): none once `understat_restored`, and each
    entry only through its expiry date (UTC)."""
    data_dir = Path(data_dir) if data_dir is not None else REPO / "data"
    entries = NOT_LISTED.get(season, {})
    if not entries or understat_restored(data_dir, season):
        return {}
    today = (now or datetime.now(timezone.utc)).date()
    return {el: why for el, (why, expires) in entries.items()
            if today <= date.fromisoformat(expires)}


def _apply_manual(matched, season_manual, us, overrides=None):
    """Pin the season's MANUAL entries into `matched` (in place); returns
    {element: evidence}. It RAISES, and overwrites nothing, when (a) the pinned id
    was awarded automatically to ANOTHER element, or (b) the pinned ELEMENT was
    matched automatically to a DIFFERENT id -- Understat now lists the player under
    another id, or the pin is stale (Prompt U1) -- unless `overrides` names that
    exact automatic id as the known-wrong match the pin corrects (MANUAL_OVERRIDES).
    A silent overwrite is how KNOWN_ISSUES #3 happened; the weekly ingest step then
    exits non-zero and the status says why."""
    overrides = overrides or {}
    evidence = {}
    for el, (uid, why) in season_manual.items():
        prior = {e for e, (v0, _, _, _) in matched.items() if str(v0) == str(uid)}
        if prior - {el}:
            raise AssertionError(
                f"manual mapping element {el} -> understat {uid} collides with an "
                f"automatic match on element(s) {sorted(prior - {el})}. Resolve by "
                "hand before proceeding; a silent overwrite is how KNOWN_ISSUES #3 "
                "happened.")
        if el in matched and str(matched[el][0]) != str(uid) \
                and str(overrides.get(el)) != str(matched[el][0]):
            v0, name, kind, _ = matched[el]
            raise AssertionError(
                f"MANUAL CONFLICT: element {el} is pinned to understat {uid} but the "
                f"automatic '{kind}' pass matched it to {v0} ('{name}'). Understat may "
                "now list this player under a different id, or the pin is stale. Check "
                "both ids on understat.com and fix MANUAL by hand; the pin is NOT applied "
                "and nothing is overwritten.")
        row = us[us["id"].astype(str) == str(uid)]
        name = row["player_name"].iloc[0] if len(row) else "?"
        matched[el] = (row["id"].iloc[0] if len(row) else uid, name, "manual", 100.0)
        evidence[el] = why
    return evidence


def _norm(s):
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    if not isinstance(s, str):
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-zA-Z\s]", " ", s).lower()
    return re.sub(r"\s+", " ", s).strip()


def _team_map(v_teams, u_teams):
    """Map vaastav club names onto Understat's: explicit alias, then exact, then
    fuzzy as a last resort.

    RAISES if any club fails to resolve. An unmapped club does not break loudly on
    its own -- it just quietly switches off club disambiguation for that club's
    whole squad -- so the assertion is the only thing that makes the failure
    visible. Three clubs were silently unmapped before this existed.
    """
    u_by_norm = {_norm(u): u for u in u_teams}
    out, unmapped = {}, []
    for t in sorted(v_teams):
        alias = CLUB_ALIASES.get(t)
        if alias and _norm(alias) in u_by_norm:
            out[t] = u_by_norm[_norm(alias)]
            continue
        if _norm(t) in u_by_norm:
            out[t] = u_by_norm[_norm(t)]
            continue
        hit = process.extractOne(_norm(t), list(u_by_norm), scorer=fuzz.token_set_ratio)
        if hit and hit[1] >= 85:
            out[t] = u_by_norm[hit[0]]
        else:
            unmapped.append(t)
    if unmapped:
        raise AssertionError(
            "club(s) did not resolve to an Understat club: "
            f"{unmapped}. Add them to CLUB_ALIASES in eval/build_crosswalk.py. "
            "Leaving one unmapped silently disables club disambiguation for that "
            f"club's entire squad. Understat clubs available: {sorted(u_teams)}")
    return out


def _teams_agree(v_team, u_title, tmap):
    """Understat's team_title is comma-separated for a player who moved clubs."""
    if not isinstance(u_title, str) or v_team not in tmap:
        return False
    want = _norm(tmap[v_team])
    return any(_norm(p) == want for p in u_title.split(","))


# Post-build audit thresholds. A one-to-one WRONG match is invisible to the
# duplicate sweep -- the mapping is unique, it is just pointing at the wrong
# player -- so profile agreement is the only thing that can catch it. Two
# instances have now surfaced (Felipe/Jota in 2024-25 and again in the 2025-26
# canonical file) and BOTH were found by accident while chasing an unmatched
# player, never by a check on the matched ones.
#
# MINUTES: the tolerance scales, because 60 minutes apart is nothing on 2,500 and
# damning on 150. Below the floor, short-season and cameo players would trip
# constantly on noise.
AUDIT_MIN_FLOOR = 240       # minutes of absolute slack before proportional kicks in
AUDIT_MIN_FRAC = 0.35       # ...or 35% of the larger of the two, whichever is larger
# GOALS: an absolute margin of 3 tolerates definitional differences (own goals,
# disputed awards) without tolerating a different player.
AUDIT_GOAL_ABS = 3
AUDIT_MIN_MINUTES = 450     # only audit players with enough football to judge

# Prompt X (24 Nov 2026): the audit compares like with like while Understat's data
# stops before FPL's. understat.com has served a maintenance page since 3 Nov: the
# season aggregates the audit reads are frozen at Understat's last gameweek (GW8)
# and the per-match file carries FPL fallback rows (match_id prefix 'fpl') after
# it. Against FPL totals through GW11, regular starters drifted past the tolerance
# and were DROPPED as wrong matches -- 17 at the GW11 ingest (457 -> 440 ids, Dean
# Henderson: Understat 270 min, FPL 540), and the strict top-30 preflight refused
# every GW12 build (run 87). So while fallback rows exist, the FPL side of the
# audit is summed only through the last gameweek Understat itself has rows for --
# read from the per-match file, never hard-coded -- and the cap disappears by
# itself once Understat is back (no fallback rows left).
FALLBACK_MATCH_PREFIX = "fpl"   # understat_fallback.MATCH_PREFIX


def understat_last_gw(season, history=None):
    """The last gameweek Understat's own rows reach in the season's per-match file
    (data/history/understat_matches_<tag>.parquet) WHILE fallback rows stand in
    for later gameweeks; None when there are no fallback rows (Understat serves
    every gameweek -- compare full seasons), or the file is missing or unreadable
    (nothing says Understat stops early). 0 when every row is a fallback row."""
    h = Path(history) if history is not None else HISTORY
    pm = h / f"understat_matches_{season.replace('-', '_')}.parquet"
    try:
        if not pm.exists():
            return None
        m = pd.read_parquet(pm, columns=["match_id", "gw"])
    except (OSError, ValueError, KeyError):
        return None
    fallback = m["match_id"].astype(str).str.startswith(FALLBACK_MATCH_PREFIX)
    if not fallback.any():
        return None
    own = pd.to_numeric(m.loc[~fallback, "gw"], errors="coerce").dropna()
    return int(own.max()) if len(own) else 0


AUDIT_COLS = ["element", "name", "team", "minutes", "goals_v",
              "understat_id", "player_name", "team_title", "time", "goals"]


def _audit(cw, vp, us, tmap, verbose=True):
    """Profile-agreement audit. Returns the DataFrame of HARD disagreements
    (minutes or goals beyond tolerance) -- every one of them, never raising --
    so the caller can report them all and drop the pairs. Club disagreement only
    WARNS, because mid-season transfers produce genuine false positives
    (Ouattara, Ramsey, Garnacho, Nelson and Doak all legitimately show one club
    in vaastav and another in Understat).

    2026-08-28: this used to raise AssertionError with a table that referenced a
    `position` column `vp` does not carry, so on the first real disagreement it
    died with KeyError instead of reporting -- the safety net existed and could
    not speak. It found three bad pairs in 2025-26 (Cherki->'Rayan',
    Felipe->Jota Silva, Kroupi's minutes) and reported none of them.
    """
    d = (cw.merge(vp, on="element", how="inner")
           .merge(us[["id", "player_name", "team_title", "time", "goals"]],
                  left_on=cw["understat_id"].name, right_on="id", how="left",
                  suffixes=("", "_u")))
    # Understat stores every numeric column as a STRING (KNOWN_ISSUES #2), and the
    # comparisons below would silently do the wrong thing -- or here, raise --
    # without the cast.
    for c in ("time", "goals"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d[d["time"].notna() & (d["minutes"] >= AUDIT_MIN_MINUTES)]
    if not len(d):
        return d.reindex(columns=AUDIT_COLS)

    tol = np.maximum(AUDIT_MIN_FLOOR,
                     AUDIT_MIN_FRAC * np.maximum(d["minutes"], d["time"]))
    bad_min = (d["minutes"] - d["time"]).abs() > tol
    bad_goal = (d["goals_v"] - d["goals"]).abs() > AUDIT_GOAL_ABS
    bad_club = ~pd.Series(
        [_teams_agree(t, u, tmap) for t, u in zip(d["team"], d["team_title"])],
        index=d.index)

    if bad_club.any() and verbose:
        print(f"  [audit] {int(bad_club.sum())} pair(s) disagree on club -- usually a "
              "mid-season transfer, reported not enforced")

    hard = d.loc[bad_min | bad_goal, AUDIT_COLS].sort_values("minutes", ascending=False)
    if verbose:
        if len(hard):
            print(f"  [audit] {len(d)} pairs checked on minutes+goals; "
                  f"{len(hard)} HARD disagreement(s) -- the signature of a one-to-one "
                  "wrong match. These pairs are DROPPED (unmatched is acceptable, a "
                  "wrong id is not); pin the right id in MANUAL if the identity is known:")
            print(hard.to_string(index=False))
        else:
            print(f"  [audit] {len(d)} pairs checked on minutes+goals, all within tolerance")
    return hard


def _single_token_ok(cand_key, v_team, u_title, tmap, club_keys):
    """Guard for a SINGLE-TOKEN Understat playing name ("Rayan", "Beto",
    "Gabriel", "Rodri" ...). token_set_ratio scores such a name at 100 against
    ANY FPL full name containing that token, so on name alone "Rayan Cherki"
    (Man City) reached "Rayan" (Rayan Vitor, Bournemouth) -- a wrong id, which
    is worse than none because it imports another player's scoring rate.

    Corroboration chosen: CLUB agreement, plus the token must identify exactly
    one Understat player at that club. Club is the one field both sources carry
    for every player at every score level; position is not in `vp`, and a
    minutes profile is what the post-build audit already checks. Loanees whose
    club differs between sources (the Ugochukwu case) fall through to unmatched
    and are pinned in MANUAL -- acceptable; a wrong id is not.

    `club_keys`: normalised keys of EVERY Understat player at the FPL element's
    club (matched or not), so an already-claimed club-mate still counts against
    uniqueness (the KNOWN_ISSUES #3 lesson).
    """
    toks = cand_key.split()
    if len(toks) != 1:
        return True
    if not _teams_agree(v_team, u_title, tmap):
        return False
    tok = toks[0]
    return sum(1 for k in club_keys if tok in k.split()) == 1


def build(season, verbose=True):
    """Return (crosswalk DataFrame, stats dict). Raises on a duplicate claim."""
    us_season = SEASON_TO_US[season]
    v_path, u_path = _sources(season, us_season)
    if verbose and (v_path != ALL_SEASONS or u_path != UNDERSTAT):
        print(f"  sources: {v_path.name} + {u_path.name}")

    v = pd.read_parquet(v_path, columns=["season", "element", "name", "team",
                                         "minutes", "position", "goals_scored", "GW"])
    v = v[(v.season == season) & (v.position != "AM")]
    # One row per element, carrying total minutes so coverage can be weighted by
    # who actually matters rather than by raw headcount.
    vp = (v.groupby("element")
          .agg(name=("name", "first"), team=("team", "first"),
               minutes=("minutes", "sum"), goals_v=("goals_scored", "sum"))
          .reset_index())
    vp["key"] = vp["name"].map(_norm)

    us = pd.read_parquet(u_path)
    us = us[us.understat_season.astype(str) == us_season].copy()
    us["key"] = us["player_name"].map(_norm)
    us = us.drop_duplicates("id")

    # ---- pass 1: exact ----
    exact = vp.merge(us[["id", "player_name", "key"]], on="key", how="inner")
    exact = exact.drop_duplicates("element").drop_duplicates("id")
    matched = {r.element: (r.id, r.player_name, "exact", 100.0)
               for r in exact.itertuples()}
    claimed = {r.id for r in exact.itertuples()}

    # ---- pass 2: fuzzy on the remainder ----
    rem_v = vp[~vp.element.isin(matched)]
    rem_u = us[~us.id.isin(claimed)]
    choices = rem_u["key"].tolist()
    u_ids = rem_u["id"].tolist()
    u_names = rem_u["player_name"].tolist()

    tmap = _team_map(set(vp.team.dropna()), sorted(set(us.team_title.dropna()
                                                       .str.split(",").explode())))
    if verbose:
        print(f"  club map built for {len(tmap)} clubs")
    u_titles = rem_u["team_title"].tolist()
    # Full-season club-mate view, used by the discriminating-token pass below so
    # that ALREADY-MATCHED club-mates still count against a token's uniqueness.
    us_keys = us["key"].tolist()
    us_ids_all = us["id"].tolist()
    us_titles_all = us["team_title"].tolist()

    proposals = []
    for r in rem_v.itertuples():
        if not r.key or not choices:
            continue
        top = process.extract(r.key, choices, scorer=fuzz.token_set_ratio, limit=5)
        # Single-token Understat names need corroboration (see _single_token_ok);
        # an uncorroborated one is removed from the candidate list BEFORE the
        # floor/margin logic so it can neither win nor block the runner-up.
        club_keys = [k for i, k in enumerate(us_keys)
                     if _teams_agree(r.team, us_titles_all[i], tmap)]
        top = [t for t in top
               if _single_token_ok(t[0], r.team, u_titles[t[2]], tmap, club_keys)]
        if not top:
            continue
        best_s, runner = top[0][1], (top[1][1] if len(top) > 1 else 0.0)
        j, kind = None, None

        if best_s >= FUZZY_FLOOR and (best_s - runner) >= FUZZY_MARGIN:
            j, kind = top[0][2], "fuzzy"
        else:
            # Ambiguous on name alone. Allow the club to break the tie, but only
            # if EXACTLY ONE plausible candidate plays for the right club --
            # otherwise this reintroduces the very collision it is meant to fix.
            same = [t for t in top
                    if t[1] >= TEAM_FLOOR and _teams_agree(r.team, u_titles[t[2]], tmap)]
            if len(same) == 1 and same[0][1] - max(
                    [t[1] for t in top if t[2] != same[0][2]] or [0]) >= -100:
                others = [t for t in same[1:]]
                if not others:
                    j, kind = same[0][2], "fuzzy+club"
        if j is None:
            # Last resort: a DISCRIMINATING TOKEN within the club. FPL carries
            # full legal names ("Carlos Henrique Casimiro", "Gabriel Martinelli
            # Silva") where Understat carries playing names, so token_set_ratio
            # over the whole string is diluted by the extra tokens.
            #
            # A token qualifies only if it identifies exactly ONE Understat player
            # at that club. That uniqueness requirement is what keeps Arsenal's
            # three Gabriels apart: "gabriel" maps to three players and is
            # rejected, while "martinelli" maps to one and is accepted.
            #
            # Uniqueness is tested against EVERY club-mate in the season, not just
            # the unclaimed ones. Testing only the unclaimed pool is a real defect:
            # it let Felipe Rodrigues da Silva (Forest DEF, 0G) claim Jota Silva
            # (Forest MID, 3G) because the other "Silva" at the club had already
            # been matched and was therefore invisible to the check. "silva" is not
            # a discriminating token in that squad, and the test must be able to
            # see that. A wrong id is worse than a null -- it imports another
            # player's scoring rate rather than falling back to a position prior.
            v_toks = [t for t in r.key.split() if len(t) >= 4]
            all_mates = [(i, k) for i, k in enumerate(us_keys)
                         if _teams_agree(r.team, us_titles_all[i], tmap)]
            shared = [i for i, k in all_mates
                      if any(fuzz.ratio(a, b) >= 85
                             for a in v_toks for b in k.split() if len(b) >= 4)]
            if len(shared) == 1:
                uid = us_ids_all[shared[0]]
                if uid not in claimed and uid in set(u_ids):
                    j, kind = u_ids.index(uid), "club+token"
        if j is None:
            # Dropped rather than guessed -- a wrong id is worse than a null,
            # because the null falls back to a position prior while a wrong id
            # silently imports another player's scoring rate.
            continue
        proposals.append({"element": r.element, "id": u_ids[j],
                          "player_name": u_names[j],
                          "score": best_s, "kind": kind, "minutes": r.minutes})

    # An Understat id goes to its single best claimant, never to two.
    if proposals:
        pr = pd.DataFrame(proposals).sort_values(["id", "score", "minutes"],
                                                 ascending=[True, False, False])
        pr = pr.drop_duplicates("id", keep="first").drop_duplicates("element",
                                                                   keep="first")
        for r in pr.itertuples():
            matched[r.element] = (r.id, r.player_name, r.kind, float(r.score))

    # Hand pins last; a conflict with an automatic match RAISES (never overwrites).
    evidence = _apply_manual(matched, MANUAL.get(season, {}), us,
                             overrides=MANUAL_OVERRIDES.get(season, {}))

    cw = pd.DataFrame([
        {"season": season, "element": e, "understat_id": v0,
         "matched_name": n, "match_type": t, "match_score": s,
         "match_evidence": evidence.get(e, "")}
        for e, (v0, n, t, s) in matched.items()]).sort_values("element")

    # ---- the sweep that the 2025-26 build failed ----
    dup = cw[cw.duplicated("understat_id", keep=False)]
    if len(dup):
        raise AssertionError(
            "duplicate understat_id claimed by more than one element "
            f"(KNOWN_ISSUES #3):\n{dup.to_string(index=False)}")
    assert cw.element.is_unique, "an element was matched twice"

    # Like with like (Prompt X): while Understat's data stops before FPL's, the FPL
    # side of the audit counts only the gameweeks Understat's own rows reach.
    audit_gw = understat_last_gw(season)
    vp_audit = vp
    if audit_gw is not None:
        capped = (v[pd.to_numeric(v["GW"], errors="coerce") <= audit_gw]
                  .groupby("element")
                  .agg(minutes=("minutes", "sum"), goals_v=("goals_scored", "sum")))
        vp_audit = vp[["element", "name", "team"]].merge(
            capped, left_on="element", right_index=True, how="left").fillna(
            {"minutes": 0, "goals_v": 0})
        if verbose:
            print(f"  [audit] Understat's own rows stop at GW{audit_gw} (fallback rows "
                  f"after it): FPL minutes/goals compared through GW{audit_gw} only")
    hard = _audit(cw, vp_audit, us, tmap, verbose=verbose)
    # A pair the audit rejects is dropped, never kept: the element falls back to
    # the position prior, which is the lesser error. MANUAL entries are exempt --
    # they carry their own evidence (Kroupi's source-side goals discrepancy).
    manual_els = set(MANUAL.get(season, {}))
    drop = [e for e in hard["element"].tolist() if e not in manual_els]
    if drop and verbose:
        print(f"  [audit] dropped {len(drop)} audited-out pair(s): elements {drop}")
    cw = cw[~cw.element.isin(drop)].copy()

    cov = vp.merge(cw[["element", "understat_id"]], on="element", how="left")
    got = cov.understat_id.notna()
    stats = {
        "season": season, "understat_season": us_season,
        "vaastav_elements": len(vp), "understat_players": len(us),
        "matched": int(got.sum()),
        "matched_exact": int((cw.match_type == "exact").sum()),
        "matched_fuzzy": int((cw.match_type == "fuzzy").sum()),
        "matched_fuzzy_club": int((cw.match_type == "fuzzy+club").sum()),
        "matched_club_token": int((cw.match_type == "club+token").sum()),
        "matched_manual": int((cw.match_type == "manual").sum()),
        "audit_hard_disagreements": int(len(hard)),
        "audit_dropped": int(len(drop)),
        "audit_through_gw": audit_gw,
        "pct_elements": round(100 * got.mean(), 1),
        # The number that matters: unmatched players are overwhelmingly zero-minute
        # squad filler Understat never tracked, so headcount understates coverage.
        "pct_minutes_covered": round(
            100 * cov.loc[got, "minutes"].sum() / max(cov.minutes.sum(), 1), 1),
        "unmatched_with_450plus_min": int(
            ((~got) & (cov.minutes >= 450)).sum()),
    }
    if verbose:
        for k, val in stats.items():
            print(f"  {k:<28} {val}")
        big = cov[(~got) & (cov.minutes >= 450)].sort_values("minutes",
                                                            ascending=False)
        if len(big):
            print("\n  unmatched players with 450+ minutes (these DO cost accuracy):")
            print(big[["element", "name", "team", "minutes"]].head(15)
                  .to_string(index=False))
    return cw, stats


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    print(f"building crosswalk for {args.season} ...")
    cw, stats = build(args.season)
    out = Path(args.out) if args.out else (
        HISTORY / f"crosswalk_{args.season.replace('-', '_')}.csv")
    cw.to_csv(out, index=False)
    print(f"\nwrote {out}  ({len(cw)} rows)")


if __name__ == "__main__":
    main()
