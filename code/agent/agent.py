"""Tool-calling allocation agent with deterministic assembly and validation."""
from __future__ import annotations

import json
import re

from . import llm, media
from .metrics import allocate, fundable
from .prompts import SYSTEM, SYSTEM_COMPACT, TOOLS
from .store import Store

MAX_STEPS = 8
MAX_TOOL_CHARS = 9000
UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}
ID_TABLES = {  # prefix -> (table, id column, date column)
    "ab-test_": ("ab_tests", "comparison_id", "reported_on"), "video-segment_": ("video_segment_metrics", "segment_report_id", "reported_on"),
    "ad-limit_": ("ad_limits", "limit_id", "reported_on"), "outcome-report_": ("outcome_reports", "report_id", "reported_on"),
    "secondary-report_": ("secondary_reports", "report_id", "reported_on"), "delivery_": ("delivery_report", "delivery_id", "delivery_date"),
    "scope_": ("case_scopes", "scope_id", None), "ad_": ("ads", "ad_id", None),
}


def dumps(x) -> str:
    return json.dumps(x, separators=(",", ":"), ensure_ascii=False)


def num(x):
    return int(x) if isinstance(x, float) and x.is_integer() else x


class Case:
    """Per-request state and the tool implementations."""

    def __init__(self, store: Store, req: dict):
        from .metrics import candidate_table
        self.store, self.req = store, req
        self.table = candidate_table(store, req)
        self.scopes = {s["scope_id"]: s for s in self.table["scopes"]}
        self.dids = [d for c in self.table["candidates"] for d in c["deliveries"]]
        self.baseline = allocate(self.table, req)

    def get_brief(self):
        return self.store.brief(self.req["campaign_id"]) or "no brief found"

    def get_candidates(self):
        sc = [{"id": s["scope_id"], "region": s["region"], "aud": s["audience"], "lang": s["language"], "os": s["os"],
               "age": s["age_band"], "pl": s["channel"], "el": bool(s["eligible"]), "cap": s["max_spend_usd"]}
              for s in self.table["scopes"]]
        rows = []
        for c in self.table["candidates"]:
            r = {"ad": c["ad_id"], "sc": c["scope_id"], "spend": c["spend_usd"], "out": c["qualifying_outcomes"],
                 "p": c["primary_value"], "ps": c["primary_status"], "s": c["secondary_value"], "ss": c["secondary_status"],
                 "n": c["numerator"], "d": c["denominator"], "ok": c["meets_limit"], "pend": c["pending_until"],
                 "dl": c["deliveries"], "dates": c["delivery_dates"][0] if len(set(c["delivery_dates"])) == 1 else c["delivery_dates"]}
            if c["ad_source"] != "campaign":
                r["src"] = "peer"
            if c["ad_limit"]:
                r["lim"] = [c["ad_limit"]["max_spend_usd"], c["ad_limit"]["limit_id"]]
            if c["future_limits"]:
                r["fut"] = c["future_limits"]
            rows.append(r)
        return {"objective": self.req["objective"], "scopes": sc, "cands": rows}

    def get_limits(self):
        as_of = self.req["as_of"]
        return [{"id": l["limit_id"], "sc": l["scope_id"], "ad": l["ad_id"], "max": l["max_spend_usd"],
                 "cap": l["remaining_capacity"], "eff": l["effective_on"], "rep": l["reported_on"], "reason": l["reason"],
                 "future": l["effective_on"] > as_of or l["reported_on"] > as_of} for l in self.table["limits"]]

    def delivery_result(self, did: str) -> dict:
        d = self.store.q("SELECT * FROM delivery_report WHERE delivery_id=?", did)
        if not d:
            return {"id": did}
        d, as_of = d[0], self.req["as_of"]
        o = [r for r in self.store.outcome_reports(did, as_of) if r["event"] == self.req["success_event"]]
        s = [r for r in self.store.secondary_reports(did, as_of) if r["metric"] == self.req["secondary_metric"]]
        out = o[-1]["count"] if o else None
        sec = s[-1] if s else None
        rate = round(100 * sec["numerator"] / sec["denominator"], 2) if sec and sec["numerator"] is not None and sec["denominator"] else None
        return {"id": did, "ad": d["ad_id"], "sc": d["scope_id"], "spend": d["spend_usd"], "date": d["delivery_date"],
                "out": out, "cost_per_outcome": round(d["spend_usd"] / out, 2) if out else None, "out_report": o[-1]["report_id"] if o else None,
                "sec": [sec["numerator"], sec["denominator"], rate, sec["settles_on"], sec["report_id"]] if sec else None}

    def get_ab_tests(self):
        rows = self.store.ab_tests_for_deliveries(self.dids, self.req["as_of"])
        out: dict = {}
        for r in rows:
            arm = out.setdefault(r["comparison_id"], {}).setdefault(r["arm_id"], {"deliveries": []})
            arm["deliveries"].append(self.delivery_result(r["delivery_id"]))
            arm.update(assignment=r["assignment_method"][:300], changed=r["changed_element"][:400], held=r["held_fixed"][:300])
        return out

    def get_video_segments(self, ad_ids=None):
        dids = [d for c in self.table["candidates"] if not ad_ids or c["ad_id"] in ad_ids for d in c["deliveries"]]
        owner = {d: (c["ad_id"], c["scope_id"]) for c in self.table["candidates"] for d in c["deliveries"]}
        rows = self.store.video_segments(dids, self.req["as_of"])
        return [{"id": r["segment_report_id"], "dl": r["delivery_id"], "ad": owner[r["delivery_id"]][0], "sc": owner[r["delivery_id"]][1],
                 "ms": [r["segment_start_ms"], r["segment_end_ms"]], "plays": [r["playbacks_at_start"], r["playbacks_at_end"]],
                 "cta": r["cta_clicks"]} for r in rows]

    def inspect_creative(self, ad_id: str):
        starts = sorted({s["ms"][0] for s in self.get_video_segments([ad_id])})
        return media.inspect_creative(self.store, ad_id, starts or None)

    def get_peer_ads(self):
        as_of, out = self.req["as_of"], []
        for ad in self.store.peer_ads(self.req["campaign_id"])[:8]:
            ds = []
            for d in self.store.peer_deliveries(ad["ad_id"], as_of)[:4]:
                o = [r for r in self.store.outcome_reports(d["delivery_id"], as_of) if r["stage"] == "outcome"][-1:]
                s = self.store.secondary_reports(d["delivery_id"], as_of)[-1:]
                ds.append({"id": d["delivery_id"], "where": [d["region"], d["audience"], d["channel"], d["language"]],
                           "spend": d["spend_usd"], "impr": d["impressions"], "clicks": d["clicks"],
                           "out": [[r["report_id"], r["event"], r["count"], (r["measurement_definition"] or "")[:160]] for r in o],
                           "sec": [[r["report_id"], r["metric"], r["numerator"], r["denominator"], r["window_days"]] for r in s]})
            out.append({"ad": ad["ad_id"], "brand": ad["brand"], "copy": ad["ad_copy"], "cta": ad["cta"], "deliveries": ds})
        return out

    def plan_allocation(self, exclude=None, min_outcomes=0, scope_ids=None):
        plan = sanitize_plan({"exclude": exclude, "min_outcomes": min_outcomes, "scope_ids": scope_ids}, self.scopes)
        a = allocate(self.table, self.req, **plan)
        return {"allocations": a["allocations"], "unallocated_budget_usd": a["unallocated_budget_usd"],
                "skipped": [f"{s['ad_id']}@{s['scope_id']}: {s['reason']}" for s in a["skipped"]]}

    def test_cost(self, per_arm_usd, arms, available, fees=0):
        cost = round(per_arm_usd * arms + (fees or 0), 2)
        return {"estimated_cost_usd": num(cost), "available_for_test_usd": num(available), "fits_budget": cost <= available,
                "shortfall_usd": num(round(max(cost - available, 0), 2))}

    def call(self, name: str, args: dict):
        if name not in {t["function"]["name"] for t in TOOLS}:
            return {"error": f"unknown tool {name}"}
        try:
            return getattr(self, name)(**(args or {}))
        except (TypeError, KeyError, ValueError) as e:
            return {"error": f"bad call: {e}"}


def sanitize_plan(plan, scopes: dict) -> dict:
    plan = plan if isinstance(plan, dict) else {}
    ex = [{"ad_id": e.get("ad_id") or None, "scope_id": e.get("scope_id") or None}
          for e in plan.get("exclude") or [] if isinstance(e, dict) and (e.get("ad_id") or e.get("scope_id"))]
    mo = plan.get("min_outcomes")
    sc = [s for s in plan.get("scope_ids") or [] if s in scopes]
    return {"exclude": ex, "min_outcomes": mo if isinstance(mo, int) and mo > 0 else 0, "scope_ids": sc or None}


def parse_json(text: str) -> dict | None:
    text = re.sub(r"```(?:json)?", "", text or "")
    i, j = text.find("{"), text.rfind("}")
    try:
        obj = json.loads(text[i:j + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def validate_allocation(case: Case, alloc: dict, min_outcomes: int) -> bool:
    """Funded rows must be fundable, within scope caps and ad limits, and sum with unallocated to budget."""
    cands = {(c["ad_id"], c["scope_id"]): c for c in case.table["candidates"]}
    used: dict = {}
    for a in alloc["allocations"]:
        key, amt = (a["ad_variant_id"], a["scope"]["scope_id"]), a["allocation_usd"]
        c = cands.get(key)
        if not c or not fundable(c, min_outcomes)[0] or amt <= 0:
            return False
        if c["ad_limit"] and c["ad_limit"]["max_spend_usd"] is not None and amt > c["ad_limit"]["max_spend_usd"] + 1e-6:
            return False
        used[key[1]] = used.get(key[1], 0) + amt
    caps_ok = all(u <= (case.scopes[s]["max_spend_usd"] if case.scopes[s]["max_spend_usd"] is not None else u) + 1e-6 for s, u in used.items())
    total = sum(a["allocation_usd"] for a in alloc["allocations"]) + alloc["unallocated_budget_usd"]
    return caps_ok and abs(total - float(case.req["budget_usd"])) < 0.01


def id_exists(case: Case, sid: str) -> bool:
    if sid == case.req["case_id"]:
        return True
    for prefix, (table, col, date) in ID_TABLES.items():
        if sid.startswith(prefix):
            sql, args = f"SELECT 1 FROM {table} WHERE {col}=?", [sid]
            if date:
                sql, args = sql + f" AND {date}<=?", args + [case.req["as_of"]]
            return bool(case.store.q(sql, *args))
    return False


def mmss(ms: int) -> str:
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}"


def clean_creatives(case: Case, items) -> list[dict]:
    out = []
    for r in items if isinstance(items, list) else []:
        if not isinstance(r, dict) or not r.get("element") or not r.get("proposed_change"):
            continue
        ad = r.get("ad_variant_id")
        if ad is not None and not case.store.ad(str(ad)):
            continue
        r = {k: v for k, v in r.items() if isinstance(v, (str, int, float, type(None)))}
        if r.get("source_id") and not id_exists(case, str(r["source_id"])):
            r.pop("source_id")
        if str(r.get("source_id", "")).startswith("video-segment"):
            # exact segment bounds from the record, not the model's paraphrase
            seg = case.store.q("SELECT segment_start_ms a, segment_end_ms b FROM video_segment_metrics WHERE segment_report_id=?", r["source_id"])[0]
            r["reference"] = f"{mmss(seg['a'])}–{mmss(seg['b'])}"
        out.append({"ad_variant_id": ad, **{k: v for k, v in r.items() if k != "ad_variant_id"}})
    return out


def clean_comparisons(case: Case, items) -> list[dict]:
    out = []
    for r in items if isinstance(items, list) else []:
        if not isinstance(r, dict) or r.get("status") not in ("analyzed", "proposed"):
            continue
        if any(not isinstance(r.get(k), list) for k in ("arms", "varied", "held_fixed")):
            continue
        if r["status"] == "analyzed":
            if not r.get("finding") or not id_exists(case, str(r.get("comparison_id"))):
                continue
            # arm ids come from the recorded test, not the model's labels
            r["arms"] = [a["arm_id"] for a in case.store.q("SELECT DISTINCT arm_id FROM ab_tests WHERE comparison_id=? ORDER BY arm_id", r["comparison_id"])]
        else:
            r["comparison_id"] = None
        q = case.req["question"]
        priced = re.search(r"per[- ]arm|each arm|fees?\b|price|cost", q, re.I)
        timed = re.search(r"deadline|in time|settle|before|\bby\b|within", q, re.I)
        for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline"):
            if k in r and (not priced and k != "fits_deadline" or not timed and k == "fits_deadline" or k.startswith("fits") and not isinstance(r[k], bool)):
                r.pop(k)
        out.append({k: v for k, v in r.items() if v is not None or k == "comparison_id"})
    return out


def decision_metrics(case: Case) -> list[dict]:
    req, out = case.req, []
    for c in case.table["candidates"]:
        if not c["eligible"] or c["ad_source"] != "campaign":
            continue
        p_ok = c["primary_status"] == "confirmed"
        out.append({
            "ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]},
            "spend_usd": c["spend_usd"], "qualifying_outcomes": c["qualifying_outcomes"],
            "primary": {"name": req["objective"], "value": c["primary_value"] if p_ok else None,
                        "unit": UNITS.get(req["objective"], "USD"), "status": c["primary_status"]},
            "secondary": {"name": req["secondary_metric"], "value": c["secondary_value"], "unit": "percent",
                          "numerator": c["numerator"], "denominator": c["denominator"], "status": c["secondary_status"], "operator": req["secondary_operator"],
                          "limit": num(float(req["secondary_limit_pct"])), "meets_limit": c["meets_limit"]}})
    return out


def evidence_refs(case: Case, funded: set, cited: list[dict], comparisons: list[dict]) -> list[dict]:
    req, st = case.req, case.store
    refs: dict[str, str] = {}
    refs[req["case_id"]] = (f"Budget ${num(float(req['budget_usd']))}, cutoff {req['as_of']}, objective {req['objective']}, "
                            f"secondary {req['secondary_metric']} {req['secondary_operator']} {num(float(req['secondary_limit_pct']))}%")
    for c in cited:
        if isinstance(c, dict) and c.get("source_id") and id_exists(case, str(c["source_id"])):
            refs.setdefault(str(c["source_id"]), str(c.get("detail", ""))[:300])
    for cmp in comparisons:
        if cmp.get("comparison_id"):
            refs.setdefault(cmp["comparison_id"], "Completed comparison used to explain the result")
    cands = [c for c in case.table["candidates"] if c["eligible"]]
    for s in case.table["scopes"]:
        if s["eligible"]:
            refs.setdefault(s["scope_id"], f"Eligible {s['region']} placement ({s['language']}, {s['os']}). Spend cap ${num(s['max_spend_usd'])}")
    cands.sort(key=lambda c: (c["ad_id"], c["scope_id"]) not in funded)
    for c in cands:
        where = f"{c['region']} ad {c['ad_id']}"
        for rid in c["report_ids"]:
            if rid in refs:
                continue
            if rid.startswith("outcome-report_"):
                r = st.q("SELECT * FROM outcome_reports WHERE report_id=?", rid)[0]
                refs[rid] = (f"{where}: {r['count']} qualifying outcomes" if r["count"] is not None and r["event"] == req["success_event"]
                             else f"{where}: {r['event']} {'count ' + str(r['count']) if r['count'] is not None else 'pending, settles ' + str(r['settles_on'])}")
            else:
                r = st.q("SELECT * FROM secondary_reports WHERE report_id=?", rid)[0]
                refs[rid] = (f"{where}: {r['metric']} {r['numerator']} of {r['denominator']} over {r['window_days']} days"
                             if r["numerator"] is not None else f"{where}: {r['metric']} pending, settles {r['settles_on']}")
    for c in cands:
        if (c["ad_id"], c["scope_id"]) in funded:
            for did, date in zip(c["deliveries"], c["delivery_dates"]):
                d = st.q("SELECT spend_usd FROM delivery_report WHERE delivery_id=?", did)[0]
                refs.setdefault(did, f"Ad {c['ad_id']} spent ${num(d['spend_usd'])} in {c['region']} on {date}")
        if c["ad_limit"]:
            refs.setdefault(c["ad_limit"]["limit_id"], f"Ad {c['ad_id']} in {c['region']}: ${num(c['ad_limit']['max_spend_usd'])} limit. {c['ad_limit']['reason']}"[:300])
    return [{"source_id": k, "detail": v} for k, v in list(refs.items())[:90]]


def template_rationale(case: Case, alloc: dict) -> str:
    req, n = case.req, len(alloc["allocations"])
    spent = sum(a["allocation_usd"] for a in alloc["allocations"])
    if not n:
        return (f"No ad is funded: none is eligible with confirmed results that meet {req['secondary_metric']} "
                f"{req['secondary_operator']} {num(float(req['secondary_limit_pct']))}%. The full ${num(alloc['unallocated_budget_usd'])} stays unallocated.")
    return (f"Fund {n} placement(s) for ${num(round(spent, 2))}, ranked by {req['objective']} among eligible ads whose confirmed "
            f"{req['secondary_metric']} meets {req['secondary_operator']} {num(float(req['secondary_limit_pct']))}%, within scope caps and ad limits. "
            f"${num(alloc['unallocated_budget_usd'])} stays unallocated because remaining options are capped, pending or fail the limit.")


def converse(case: Case, trace: list) -> dict | None:
    """Run the tool loop and return the parsed final JSON, or None."""
    req = case.req
    brief = {k: req[k] for k in ("case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd", "objective",
                                  "success_event", "outcome_value_usd", "incentive_cost_usd", "secondary_metric",
                                  "secondary_operator", "secondary_limit_pct") if req.get(k) not in (None, "")}
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": dumps(brief)}]
    retried = False
    for step in range(MAX_STEPS + 2):
        last = step >= MAX_STEPS
        if step == MAX_STEPS:
            msgs.append({"role": "user", "content": "Return the final JSON object now."})
        m = llm.chat(msgs, tools=None if last else TOOLS, json_mode=last)
        calls = m.get("tool_calls") or []
        msgs.append({k: v for k, v in {"role": "assistant", "content": m.get("content"), "tool_calls": calls or None}.items() if v is not None} | {"content": m.get("content") or ""})
        trace.append({"step": step, "content": m.get("content"), "tool_calls": [dict(name=c["function"]["name"], args=c["function"]["arguments"]) for c in calls]})
        if not calls:
            final = parse_json(m.get("content"))
            if final is None and not retried:
                retried = True
                msgs.append({"role": "user", "content": "That was not valid JSON. Return the corrected JSON object only."})
                continue
            return final
        for c in calls:
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
            except ValueError:
                args = {}
            res = dumps(case.call(c["function"]["name"], args))
            trace.append({"step": step, "tool": c["function"]["name"], "result": res[:MAX_TOOL_CHARS]})
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": res[:MAX_TOOL_CHARS]})
    return None


def compact_context(case: Case) -> dict:
    # pre-fetch every retrieval tool once so one LLM call sees all evidence
    req, cands = case.req, case.get_candidates()
    ads = {c["ad_id"] for c in case.table["candidates"] if c["ad_source"] == "campaign"}
    ctx = {"request": {k: req[k] for k in req if req[k] not in (None, "")},
           "brief": case.get_brief()[:1500], "metrics": cands, "baseline_plan": case.plan_allocation(),
           "limits": [l for l in case.get_limits() if not l["future"] or len(l["reason"]) > 60],
           "ads": {a: {k: (case.store.ad(a) or {}).get(k) for k in ("ad_copy", "cta", "media_path")} for a in sorted(ads)}}
    for k, fn in (("ab_tests", case.get_ab_tests), ("video_segments", case.get_video_segments)):
        if v := fn():
            ctx[k] = v
    if any(w in req["question"].lower() for w in ("peer", "competitor", "benchmark", "borrow")) or not ads:
        ctx["peer_ads"] = case.get_peer_ads()
    return ctx


CREATIVE_Q = re.compile(r"opening|image|video|timestamp|copy|still|visual|scene|frame|language|creative|headline|wording|sentence|shot|render|slot", re.I)


def converse_compact(case: Case, trace: list, vlm: bool = True) -> dict | None:
    """One JSON call; a second call only when the model asks to inspect creatives."""
    ctx = compact_context(case)
    trace.append({"step": 0, "tool": "prefetch", "result": list(ctx)})
    msgs = [{"role": "system", "content": SYSTEM_COMPACT}, {"role": "user", "content": dumps(ctx)}]
    final = parse_json(llm.chat(msgs, json_mode=True).get("content"))
    trace.append({"step": 1, "content": final})
    want = [a for a in (final or {}).get("inspect") or [] if isinstance(a, str) and a in ctx["ads"]]
    if CREATIVE_Q.search(case.req["question"]):
        # creative-dependent questions always get the ads they name or the funded ads inspected
        named = [a for a in ctx["ads"] if re.search(rf"\b{a}\b", case.req["question"])]
        want += named or [a["ad_variant_id"] for a in case.baseline["allocations"]]
    want = list(dict.fromkeys(want))[:3]
    if vlm and want:
        seen = {a: case.inspect_creative(a) for a in want}
        trace.append({"step": 2, "tool": "inspect_creative", "result": seen})
        msgs += [{"role": "assistant", "content": dumps(final)},
                 {"role": "user", "content": "Creative inspection:" + dumps(seen) + "\nReturn the final JSON object (inspect: [])."}]
        final = parse_json(llm.chat(msgs, json_mode=True).get("content")) or final
        trace.append({"step": 3, "content": final})
    return final


def run_case(store: Store, req: dict, offline: bool = False, mode: str = "compact", vlm: bool = True) -> tuple[dict, dict]:
    case, trace, note = Case(store, req), [], ""
    plan, final = {"exclude": [], "min_outcomes": 0, "scope_ids": None}, None
    if not offline:
        try:
            final = converse(case, trace) if mode == "loop" else converse_compact(case, trace, vlm)
        except llm.LLMError as e:
            note = f"llm error: {e}"
        if final is None and not note:
            note = "unparseable final answer"
    alloc = case.baseline
    if final:
        plan = sanitize_plan(final.get("plan"), case.scopes)
        cand = allocate(case.table, req, **plan)
        if validate_allocation(case, cand, plan["min_outcomes"]):
            alloc = cand
        else:
            plan, note = {"exclude": [], "min_outcomes": 0, "scope_ids": None}, "invalid llm plan; baseline used"
    creatives = clean_creatives(case, final.get("creative_recommendations")) if final else []
    comparisons = clean_comparisons(case, final.get("comparisons")) if final else []
    rationale = str(final.get("rationale") or "").strip() if final else ""
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in alloc["allocations"]}
    row = {
        "case_id": req["case_id"], "allocations_json": dumps(alloc["allocations"]),
        "unallocated_budget_usd": alloc["unallocated_budget_usd"], "decision_metrics_json": dumps(decision_metrics(case)),
        "creative_recommendations_json": dumps(creatives), "comparisons_json": dumps(comparisons),
        "evidence_refs_json": dumps(evidence_refs(case, funded, (final or {}).get("cited") or [], comparisons)),
        "rationale": rationale or template_rationale(case, alloc),
    }
    return row, {"case_id": req["case_id"], "offline": offline, "mode": mode, "vlm": vlm, "note": note, "plan": plan, "steps": trace}
