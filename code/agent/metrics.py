"""Deterministic metric tables and budget allocation used as agent tools."""
from __future__ import annotations

import math

from .store import Store

OPS = {"<=": lambda v, l: v <= l, "<": lambda v, l: v < l, ">=": lambda v, l: v >= l, ">": lambda v, l: v > l}


def _f(x):
    return float(x) if x not in (None, "") else None


def latest(reports: list[dict], key: str, value) -> dict | None:
    # latest visible report for an event/metric wins (signed reviews replace snapshots)
    rows = [r for r in reports if r[key] == value]
    return rows[-1] if rows else None


def effective_limit(limits: list[dict], as_of: str) -> dict | None:
    rows = [l for l in limits if l["effective_on"] <= as_of and l["reported_on"] <= as_of]
    return rows[-1] if rows else None


def candidate_table(store: Store, req: dict) -> dict:
    """Pool each (ad, scope) pair's deliveries into primary/secondary metrics at as_of."""
    as_of, event, metric = req["as_of"], req["success_event"], req["secondary_metric"]
    op, limit = req["secondary_operator"], float(req["secondary_limit_pct"])
    value, incentive = _f(req.get("outcome_value_usd")), _f(req.get("incentive_cost_usd")) or 0.0
    scopes = {s["scope_id"]: s for s in store.case_scopes(req["case_id"])}
    deliveries = store.deliveries_for_scopes(list(scopes), as_of)
    all_limits = store.ad_limits(list(scopes), as_of)

    groups: dict[tuple, list[dict]] = {}
    for d in deliveries:
        groups.setdefault((d["ad_id"], d["scope_id"]), []).append(d)

    rows = []
    for (ad_id, scope_id), ds in groups.items():
        spend, outcomes, num, den = 0.0, 0, 0, 0
        p_status, s_status, refs, pending_on = "confirmed", "confirmed", [], []
        for d in ds:
            spend += d["spend_usd"]
            o = latest(store.outcome_reports(d["delivery_id"], as_of), "event", event)
            if o is None:
                p_status = "unavailable"
            elif o["count"] is None:
                p_status = "pending" if p_status != "unavailable" else p_status
                pending_on.append(o["settles_on"])
            else:
                outcomes += o["count"]
            if o:
                refs.append(o["report_id"])
            s = latest(store.secondary_reports(d["delivery_id"], as_of), "metric", metric)
            if s is None:
                s_status = "unavailable"
            elif s["numerator"] is None:
                s_status = "pending" if s_status != "unavailable" else s_status
                pending_on.append(s["settles_on"])
            elif not s["denominator"]:
                s_status = "unavailable"
            else:
                num += s["numerator"]
                den += s["denominator"]
            if s:
                refs.append(s["report_id"])
        scope = scopes[scope_id]
        lim_rows = [l for l in all_limits if l["scope_id"] == scope_id and l["ad_id"] == ad_id]
        lim = effective_limit(lim_rows, as_of)

        primary = None
        if p_status == "confirmed":
            if req["objective"] == "net_value" and value is not None:
                primary = round(outcomes * (value - incentive) - spend, 2)
            elif req["objective"] == "max_confirmed_outcomes":
                primary = outcomes
            else:
                primary = round(spend / outcomes, 2) if outcomes else None
                if not outcomes:
                    p_status = "unavailable"
        rate = round(100 * num / den, 2) if s_status == "confirmed" and den else None
        meets = OPS[op](rate, limit) if rate is not None else None
        rows.append({
            "ad_id": ad_id, "scope_id": scope_id, "region": scope["region"], "audience": scope["audience"],
            "language": scope["language"], "os": scope["os"], "age_band": scope["age_band"],
            "eligible": bool(scope["eligible"]), "scope_cap": scope["max_spend_usd"],
            "ad_source": ds[0]["ad_source"], "deliveries": [d["delivery_id"] for d in ds],
            "delivery_dates": [d["delivery_date"] for d in ds],
            "impressions": sum(d["impressions"] for d in ds), "clicks": sum(d["clicks"] for d in ds),
            "spend_usd": round(spend, 2), "qualifying_outcomes": outcomes if p_status == "confirmed" else None,
            "primary_value": primary, "primary_status": p_status,
            "cost_per_outcome": round(spend / outcomes, 2) if outcomes and p_status == "confirmed" else None,
            "value_per_dollar": round(primary / spend, 2) if req["objective"] == "net_value" and primary is not None and spend else None,
            "secondary_value": rate, "secondary_status": s_status, "numerator": num if rate is not None else None,
            "denominator": den if rate is not None else None, "meets_limit": meets, "pending_until": max(pending_on) if pending_on else None,
            "ad_limit": {k: lim[k] for k in ("limit_id", "max_spend_usd", "remaining_capacity", "reason")} if lim else None,
            "future_limits": [l["limit_id"] for l in lim_rows if l["effective_on"] > as_of],
            "report_ids": refs,
        })
    return {"scopes": list(scopes.values()), "candidates": rows, "limits": all_limits}


def rank_key(c: dict, objective: str):
    if objective == "net_value":
        return -(c["value_per_dollar"] or -math.inf)
    return c["cost_per_outcome"] if c["cost_per_outcome"] is not None else math.inf


def fundable(c: dict, min_outcomes: int = 0) -> tuple[bool, str]:
    if c["ad_source"] != "campaign":
        return False, "peer ad"
    if not c["eligible"]:
        return False, "scope not eligible"
    if c["primary_status"] != "confirmed" or c["primary_value"] is None:
        return False, f"primary {c['primary_status']}"
    if c["secondary_status"] != "confirmed":
        return False, f"secondary {c['secondary_status']}"
    if not c["meets_limit"]:
        return False, "fails secondary limit"
    if (c["qualifying_outcomes"] or 0) < min_outcomes:
        return False, f"fewer than {min_outcomes} outcomes"
    if c["ad_limit"] and c["ad_limit"]["max_spend_usd"] == 0:
        return False, "ad limit is $0"
    if c["scope_cap"] == 0:
        return False, "scope cap is $0"
    return True, "ok"


def allocate(table: dict, req: dict, exclude: list[dict] | None = None, min_outcomes: int = 0,
             scope_ids: list[str] | None = None, budget: float | None = None) -> dict:
    """Greedy fill: best-ranked fundable pair first, bounded by ad limit, shared scope cap and budget."""
    budget = float(req["budget_usd"]) if budget is None else budget
    excl = {(e.get("ad_id"), e.get("scope_id")) for e in exclude or []}
    pool, skipped = [], []
    for c in table["candidates"]:
        ok, why = fundable(c, min_outcomes)
        if (c["ad_id"], c["scope_id"]) in excl or (None, c["scope_id"]) in excl or (c["ad_id"], None) in excl:
            ok, why = False, "excluded by agent"
        if scope_ids and c["scope_id"] not in scope_ids:
            ok, why = False, "scope not requested"
        (pool if ok else skipped).append(c if ok else {"ad_id": c["ad_id"], "scope_id": c["scope_id"], "reason": why})
    pool.sort(key=lambda c: (rank_key(c, req["objective"]), c["scope_id"], c["ad_id"]))
    room = {s["scope_id"]: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf) for s in table["scopes"]}
    left, out = budget, []
    for c in pool:
        cap = room[c["scope_id"]]
        if c["ad_limit"] and c["ad_limit"]["max_spend_usd"] is not None:
            cap = min(cap, c["ad_limit"]["max_spend_usd"])
        amt = math.floor(min(cap, left) * 100) / 100
        if amt <= 0:
            continue
        out.append({"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]}, "allocation_usd": _num(amt)})
        room[c["scope_id"]] -= amt
        left -= amt
    return {"allocations": out, "unallocated_budget_usd": _num(round(left, 2)), "skipped": skipped,
            "ranking": [(c["ad_id"], c["scope_id"], rank_key(c, req["objective"])) for c in pool]}


def _num(x: float):
    return int(x) if float(x).is_integer() else round(x, 2)
