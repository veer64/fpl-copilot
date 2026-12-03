"""Prompt D1 (3 Dec 2026, owner-approved): one crosswalk pin.

Ilyas Ansah (FPL element 632, Hull City FWD) made his 2026-27 debut in GW12 (6 min) and has no Understat id: the 2026 EPL
listing on the volume has been frozen at GW8 since understat.com went into maintenance (3 Nov), and his earlier football
was in the Bundesliga, which our EPL-only aggregates do not hold. The GW12 ingest therefore raised ACTION REQUIRED and
/health has been "degraded" since 30 Nov 18:30Z. His Understat id, 13866, comes from the Internet Archive's copies of
understat.com (three captures, consistent id, name, club and growing minutes; U1's method), so it is pinned in
MANUAL["2026-27"] with MEDIUM confidence, as U1 pinned Gboho and Emegha. Nothing else changes: NOT_LISTED stays {645, 601}.
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "eval"))

import build_crosswalk as bc  # noqa: E402

NEEDED = [REPO / "data" / "history" / "all_seasons_with_2026_27.parquet",
          REPO / "data" / "history" / "understat_season_aggregates_with_2026_27.parquet"]


def test_p1_the_pin_is_in_manual_with_its_evidence():
    uid, why = bc.MANUAL["2026-27"][632]
    assert uid == "13866"
    for word in ("Ilyas Ansah", "Hull City", "Union Berlin", "MEDIUM", "2025-12-02", "2026-02-08", "2026-02-10"):
        assert word in why, f"the pin's evidence does not say {word!r}"
    assert len(why) > 80


def test_p1b_the_allowance_list_is_unchanged():
    assert set(bc.NOT_LISTED["2026-27"]) == {645, 601}
    assert 632 not in bc.NOT_LISTED["2026-27"]


@pytest.mark.skipif(not all(p.exists() for p in NEEDED), reason="2026-27 combined ingestion files not on disk")
def test_p2_the_build_carries_it_as_manual():
    cw, _stats = bc.build("2026-27", verbose=False)
    row = cw[cw["element"] == 632]
    assert len(row) == 1, "element 632 missing from the build"
    assert str(row["understat_id"].iloc[0]) == "13866" and row["match_type"].iloc[0] == "manual"
    assert "Ilyas Ansah" in row["match_evidence"].iloc[0]
    assert not cw.duplicated("understat_id").any()
