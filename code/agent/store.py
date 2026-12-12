"""Read-only dataset access; report queries are filtered to the as_of cutoff."""
from __future__ import annotations

import csv
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path

DATASET = Path(__file__).resolve().parents[2] / "dataset"
DBS = [
    "ab_tests", "ad_limits", "ads", "case_scopes", "delivery_report",
    "outcome_reports", "secondary_reports", "video_segment_metrics",
]


class Store:
    def __init__(self, dataset: Path = DATASET):
        self.dataset = Path(dataset)
        self.con = sqlite3.connect(":memory:", check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        for name in DBS:
            self.con.execute(f"ATTACH DATABASE ? AS {name}", (str(self.dataset / f"{name}.sqlite"),))

    # basics
    def q(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def requests(self, filename: str) -> list[dict]:
        with open(self.dataset / filename, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    @lru_cache(maxsize=None)
    def brief_index(self) -> dict[str, Path]:
        out = {}
        for p in (self.dataset / "campaign_briefs").glob("*.md"):
            text = p.read_text(encoding="utf-8")
            for line in text.splitlines():
                if "Campaign ID" in line and "`" in line:
                    out[line.split("`")[1]] = p
        return out

    def brief(self, campaign_id: str) -> str:
        p = self.brief_index().get(campaign_id)
        return p.read_text(encoding="utf-8") if p else ""

    # scopes
    def case_scopes(self, case_id: str) -> list[dict]:
        return self.q("SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", case_id)

    def scope(self, scope_id: str) -> dict | None:
        r = self.q("SELECT * FROM case_scopes WHERE scope_id=?", scope_id)
        return r[0] if r else None

    def ad(self, ad_id: str) -> dict | None:
        r = self.q("SELECT * FROM ads WHERE ad_id=?", ad_id)
        return r[0] if r else None

    def deliveries_for_scopes(self, scope_ids: list[str], as_of: str) -> list[dict]:
        if not scope_ids:
            return []
        ph = ",".join("?" * len(scope_ids))
        return self.q(
            f"SELECT d.*, a.ad_source, a.brand FROM delivery_report d LEFT JOIN ads a USING(ad_id) "
            f"WHERE d.scope_id IN ({ph}) AND d.delivery_date <= ? ORDER BY d.scope_id, d.ad_id, d.delivery_date",
            *scope_ids, as_of,
        )

    # reports
    def outcome_reports(self, delivery_id: str, as_of: str) -> list[dict]:
        return self.q(
            "SELECT * FROM outcome_reports WHERE delivery_id=? AND reported_on<=? ORDER BY reported_on",
            delivery_id, as_of,
        )

    def secondary_reports(self, delivery_id: str, as_of: str) -> list[dict]:
        return self.q(
            "SELECT * FROM secondary_reports WHERE delivery_id=? AND reported_on<=? ORDER BY reported_on",
            delivery_id, as_of,
        )

    def future_secondary(self, delivery_id: str, as_of: str) -> list[dict]:
        # evaluator-only: audits leakage past the cutoff
        return self.q(
            "SELECT * FROM secondary_reports WHERE delivery_id=? AND reported_on>?", delivery_id, as_of
        )

    def ad_limits(self, scope_ids: list[str], as_of: str) -> list[dict]:
        if not scope_ids:
            return []
        ph = ",".join("?" * len(scope_ids))
        return self.q(
            f"SELECT * FROM ad_limits WHERE scope_id IN ({ph}) ORDER BY scope_id, ad_id, effective_on, limit_id",
            *scope_ids,
        )

    def ab_tests_for_deliveries(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        if not delivery_ids:
            return []
        ph = ",".join("?" * len(delivery_ids))
        return self.q(
            f"SELECT * FROM ab_tests WHERE comparison_id IN "
            f"(SELECT comparison_id FROM ab_tests WHERE delivery_id IN ({ph})) "
            f"AND reported_on<=? ORDER BY comparison_id, arm_id, delivery_id",
            *delivery_ids, as_of,
        )

    def video_segments(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        if not delivery_ids:
            return []
        ph = ",".join("?" * len(delivery_ids))
        return self.q(
            f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({ph}) AND reported_on<=? "
            f"ORDER BY delivery_id, segment_start_ms",
            *delivery_ids, as_of,
        )

    def peer_ads(self, campaign_id: str) -> list[dict]:
        return self.q("SELECT * FROM ads WHERE campaign_id=? AND ad_source='peer'", campaign_id)

    def peer_deliveries(self, ad_id: str, as_of: str) -> list[dict]:
        return self.q(
            "SELECT d.*, s.country, s.region, s.audience, s.platform, s.channel, s.os, s.language, s.age_band "
            "FROM delivery_report d LEFT JOIN case_scopes s USING(scope_id) WHERE d.ad_id=? AND d.delivery_date<=?",
            ad_id, as_of,
        )
