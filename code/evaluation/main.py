"""Plan evaluator: schema, evidence, reasoning and decision checks per case (stdlib only)."""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.metrics import candidate_table, fundable  # noqa: E402
from agent.store import Store  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in HEADER if c.endswith("_json")]
STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
TOL = 0.011
PREFIX = re.compile(r"^(case|scope|delivery|outcome-report|secondary-report|ab-test|ad-limit|ad|video-segment|campaign)_\d+$")
ORDER = {"pass": 0, "na": 0, "warn": 1, "fail": 2}


def num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def close(a, b) -> bool:
    return a is None and b is None or num(a) and num(b) and abs(a - b) <= TOL


class Result:
    def __init__(self):
        self.items: list[tuple[str, str, str]] = []
        self.job = None  # deferred judge call

    def add(self, check: str, status: str, note: str = ""):
        self.items.append((check, status, note))

    def verdict(self) -> str:
        worst = max((ORDER[s] for _, s, _ in self.items), default=0)
        return ["PASS", "WARN", "FAIL"][worst]

    def notes(self) -> str:
        bad = [f"{c}: {n}" for c, s, n in self.items if s in ("fail", "warn") and n]
        return "; ".join(bad)[:400] or "all checks passed"


def gate(res: Result, check: str, problems: list[str], warns: list[str] | None = None):
    # fail on any problem, warn on soft issues, else pass
    if problems:
        res.add(check, "fail", "; ".join(problems[:4]))
    elif warns:
        res.add(check, "warn", "; ".join(warns[:4]))
    else:
        res.add(check, "pass")


# ---------- schema ----------
def parse_row(row: dict, res: Result) -> dict | None:
    problems, parsed = [], {}
    for col in JSON_COLS:
        try:
            v = json.loads(row.get(col) or "")
        except ValueError:
            problems.append(f"{col} not valid JSON")
            continue
        if not isinstance(v, list) or not all(isinstance(o, dict) for o in v):
            problems.append(f"{col} not a list of objects")
            continue
        parsed[col] = v
    try:
        parsed["unalloc"] = float(row.get("unallocated_budget_usd", ""))
    except ValueError:
        problems.append("unallocated_budget_usd not numeric")
    if not (row.get("rationale") or "").strip():
        problems.append("empty rationale")
    for a in parsed.get("allocations_json", []):
        sc = a.get("scope")
        if not (isinstance(a.get("ad_variant_id"), str) and isinstance(sc, dict) and isinstance(sc.get("scope_id"), str)
                and num(a.get("allocation_usd"))):
            problems.append("allocation missing ad_variant_id/scope.scope_id/allocation_usd")
            break
    for m in parsed.get("decision_metrics_json", []):
        p, s, sc = m.get("primary"), m.get("secondary"), m.get("scope")
        ok = isinstance(m.get("ad_variant_id"), str) and isinstance(sc, dict) and isinstance(sc.get("scope_id"), str)
        ok = ok and isinstance(p, dict) and isinstance(s, dict)
        ok = ok and all(k in p for k in ("name", "value", "unit", "status")) and p["status"] in STATUSES
        ok = ok and all(k in s for k in ("name", "value", "unit", "status", "operator", "limit", "meets_limit")) and s["status"] in STATUSES
        if not ok:
            problems.append("decision_metrics entry missing required keys or bad status")
            break
    for c in parsed.get("creative_recommendations_json", []):
        if not (isinstance(c.get("ad_variant_id", 0), (str, type(None))) and "ad_variant_id" in c
                and isinstance(c.get("element"), str) and isinstance(c.get("proposed_change"), str)):
            problems.append("creative recommendation missing ad_variant_id/element/proposed_change")
            break
    for c in parsed.get("comparisons_json", []):
        need = ["status", "comparison_id", "arms", "varied", "held_fixed"]
        need.append("finding" if c.get("status") == "analyzed" else "decision_rule")
        lists_ok = all(isinstance(c.get(k), list) and c[k] and all(isinstance(x, str) for x in c[k])
                       for k in ("arms", "varied", "held_fixed"))
        if c.get("status") not in ("analyzed", "proposed") or any(k not in c for k in need) or not lists_ok:
            problems.append("comparison missing required keys or non-string lists")
            break
    for e in parsed.get("evidence_refs_json", []):
        if not (isinstance(e.get("source_id"), str) and isinstance(e.get("detail"), str)):
            problems.append("evidence ref missing source_id/detail")
            break
    gate(res, "schema", problems)
    return None if problems else parsed


# ---------- context ----------
class Ctx:
    def __init__(self, store: Store, req: dict):
        self.store, self.req = store, req
        self.as_of, self.campaign = req["as_of"], req["campaign_id"]
        self.budget = float(req["budget_usd"])
        self.table = candidate_table(store, req)
        self.scopes = {s["scope_id"]: s for s in self.table["scopes"]}
        self.cands = {(c["ad_id"], c["scope_id"]): c for c in self.table["candidates"]}
        self.ads = {a["ad_id"]: a for a in store.q("SELECT * FROM ads WHERE campaign_id=?", self.campaign)}
        self.deliveries = {d["delivery_id"]: d for d in store.q("SELECT * FROM delivery_report")
                           if d["scope_id"] in self.scopes or d["ad_id"] in self.ads}
        self.peer_scopes = {d["scope_id"] for d in self.deliveries.values() if d["scope_id"] not in self.scopes}

    def row(self, table: str, col: str, val: str) -> list[dict]:
        return self.store.q(f"SELECT * FROM {table} WHERE {col}=?", val)


def check_source(ctx: Ctx, sid: str) -> str | None:
    """Return a problem string for an invalid citation, else None."""
    if not PREFIX.match(sid):
        return f"{sid} unknown id format"
    kind = sid.rsplit("_", 1)[0]
    a = ctx.as_of
    if kind == "case":
        return None if sid == ctx.req["case_id"] else f"{sid} is another case"
    if kind == "campaign":
        return None if sid == ctx.campaign else f"{sid} is another campaign"
    if kind == "scope":
        s = ctx.row("case_scopes", "scope_id", sid)
        if not s:
            return f"{sid} not found"
        return None if sid in ctx.scopes or sid in ctx.peer_scopes else f"{sid} outside this case"
    if kind == "ad":
        r = ctx.row("ads", "ad_id", sid)
        return f"{sid} not found" if not r else None if r[0]["campaign_id"] == ctx.campaign else f"{sid} other campaign"
    if kind == "delivery":
        d = ctx.row("delivery_report", "delivery_id", sid)
        if not d:
            return f"{sid} not found"
        if sid not in ctx.deliveries:
            return f"{sid} outside this case"
        return f"{sid} after as_of" if d[0]["delivery_date"] > a else None
    if kind == "ad-limit":
        r = ctx.row("ad_limits", "limit_id", sid)
        if not r:
            return f"{sid} not found"
        if r[0]["scope_id"] not in ctx.scopes:
            return f"{sid} outside this case"
        return f"{sid} reported after as_of" if r[0]["reported_on"] > a else None
    if kind == "ab-test":
        rows = ctx.row("ab_tests", "comparison_id", sid)
        if not rows:
            return f"{sid} not found"
        if any(r["delivery_id"] not in ctx.deliveries for r in rows):
            return f"{sid} outside this case"
        return f"{sid} reported after as_of" if any(r["reported_on"] > a for r in rows) else None
    table, col, dcol = {
        "outcome-report": ("outcome_reports", "report_id", "reported_on"),
        "secondary-report": ("secondary_reports", "report_id", "reported_on"),
        "video-segment": ("video_segment_metrics", "segment_report_id", "reported_on"),
    }[kind]
    r = ctx.row(table, col, sid)
    if not r:
        return f"{sid} not found"
    if r[0]["delivery_id"] not in ctx.deliveries:
        return f"{sid} outside this case"
    return f"{sid} reported after as_of" if r[0][dcol] > a else None


def check_evidence(ctx: Ctx, p: dict, res: Result):
    refs = [e["source_id"] for e in p["evidence_refs_json"]]
    problems = [m for m in map(lambda s: check_source(ctx, s), dict.fromkeys(refs)) if m]
    warns = []
    if not refs and (p["allocations_json"] or p["decision_metrics_json"]):
        warns.append("no evidence refs")
    cited = set(refs)
    for al in p["allocations_json"]:
        c = ctx.cands.get((al["ad_variant_id"], al["scope"]["scope_id"]))
        if c and not cited & set(c["report_ids"]):
            warns.append(f"no report cited for {c['ad_id']}/{c['scope_id']}")
            break
    leak = [m for m in problems if "after as_of" in m]
    gate(res, "evidence_leakage", leak)
    gate(res, "evidence_refs", [m for m in problems if m not in leak], warns)


def check_trace(traces: Path | None, case_id: str, res: Result):
    if traces is None:
        return res.add("trace", "na")
    f = traces / f"{case_id}.json"
    if not f.exists():
        return res.add("trace", "warn", "no trace file")
    try:
        t = json.load(open(f, encoding="utf-8"))
    except ValueError:
        return res.add("trace", "fail", "trace not valid JSON")
    # retrieval tools recorded by the agent: prefetch keys (compact) or tool names (loop)
    got = {k for st in t.get("steps", []) for k in ([st.get("tool")] + (st.get("result") if st.get("tool") == "prefetch" else []))}
    need = [("brief", {"brief", "get_brief"}), ("candidate metrics", {"metrics", "get_candidates"})]
    miss = [n for n, ks in need if not got & ks]
    gate(res, "trace", [f"trace lacks {m}" for m in miss], [f"agent note: {t['note']}"] if t.get("note") else [])


# ---------- reasoning ----------
def check_metrics(ctx: Ctx, p: dict, res: Result):
    req, problems, warns = ctx.req, [], []
    for m in p["decision_metrics_json"]:
        key = (m["ad_variant_id"], m["scope"]["scope_id"])
        c = ctx.cands.get(key)
        if not c:
            problems.append(f"{key[0]}/{key[1]} has no delivery evidence")
            continue
        pr, se, tag = m["primary"], m["secondary"], f"{key[0]}/{key[1]}"
        exp_p = c["primary_value"] if c["primary_status"] == "confirmed" else None
        if pr["status"] != c["primary_status"]:
            (problems if "confirmed" in (pr["status"], c["primary_status"]) else warns).append(
                f"{tag} primary status {pr['status']} vs {c['primary_status']}")
        elif pr["status"] == "confirmed" and not close(pr["value"], exp_p):
            problems.append(f"{tag} primary {pr['value']} vs {exp_p}")
        if se["status"] != c["secondary_status"]:
            (problems if "confirmed" in (se["status"], c["secondary_status"]) else warns).append(
                f"{tag} secondary status {se['status']} vs {c['secondary_status']}")
        elif se["status"] == "confirmed":
            if not close(se["value"], c["secondary_value"]):
                problems.append(f"{tag} secondary {se['value']} vs {c['secondary_value']}")
            if se["meets_limit"] is not c["meets_limit"]:
                problems.append(f"{tag} meets_limit {se['meets_limit']} vs {c['meets_limit']}")
        elif se["meets_limit"] is not None:
            problems.append(f"{tag} meets_limit must be null when {se['status']}")
        if se["operator"] != req["secondary_operator"] or not close(se["limit"], float(req["secondary_limit_pct"])):
            problems.append(f"{tag} secondary limit {se['operator']}{se['limit']} vs {req['secondary_operator']}{req['secondary_limit_pct']}")
        for k, ck in (("spend_usd", "spend_usd"), ("qualifying_outcomes", "qualifying_outcomes")):
            if k in m and c[ck] is not None and not close(m[k], c[ck]):
                problems.append(f"{tag} {k} {m[k]} vs {c[ck]}")
    have = {(m["ad_variant_id"], m["scope"]["scope_id"]) for m in p["decision_metrics_json"]}
    miss = [f"{a['ad_variant_id']}/{a['scope']['scope_id']}" for a in p["allocations_json"]
            if (a["ad_variant_id"], a["scope"]["scope_id"]) not in have]
    if miss:
        warns.append(f"allocation without metrics: {miss[0]}")
    gate(res, "metrics", problems, warns)


def check_comparisons(ctx: Ctx, p: dict, res: Result):
    problems, warns = [], []
    for c in p["comparisons_json"]:
        if c["status"] == "analyzed":
            cid = c["comparison_id"]
            rows = ctx.row("ab_tests", "comparison_id", cid) if isinstance(cid, str) else []
            if not rows:
                problems.append(f"analyzed comparison {cid} not in dataset")
                continue
            if any(r["reported_on"] > ctx.as_of for r in rows) or any(r["delivery_id"] not in ctx.deliveries for r in rows):
                problems.append(f"{cid} not visible/in scope")
            bad = set(c["arms"]) - {r["arm_id"] for r in rows}
            if bad:
                problems.append(f"{cid} unknown arms {sorted(bad)}")
            if not any(ch.isdigit() for ch in c.get("finding", "")):
                warns.append(f"{cid} finding has no numbers")
        else:
            if c["comparison_id"] is not None:
                problems.append("proposed comparison_id must be null")
            if len(c["arms"]) < 2:
                problems.append("proposed test needs two arms")
            if not str(c.get("decision_rule", "")).strip():
                problems.append("proposed test has empty decision_rule")
    gate(res, "comparisons", problems, warns)
    probs = []
    for c in p["comparisons_json"]:
        if "estimated_cost_usd" not in c:
            continue
        cost, avail = c["estimated_cost_usd"], c.get("available_for_test_usd")
        if not num(cost) or not num(avail) or not isinstance(c.get("fits_budget"), bool):
            probs.append("test cost fields not numeric/bool")
            continue
        if not close(avail, round(ctx.budget - sum(a["allocation_usd"] for a in p["allocations_json"]), 2)):
            probs.append(f"available_for_test_usd {avail} != budget minus rollout")
        if c["fits_budget"] != (cost <= avail + 1e-9):
            probs.append(f"fits_budget {c['fits_budget']} inconsistent with {cost} vs {avail}")
        if "fits_deadline" in c and not isinstance(c["fits_deadline"], bool):
            probs.append("fits_deadline not bool")
    gate(res, "test_budget", probs)
    ads = []
    for r in p["creative_recommendations_json"]:
        a = r.get("ad_variant_id")
        if a is not None and a not in ctx.ads:
            ads.append(f"creative targets {a} not in campaign")
    gate(res, "creative_refs", ads)


# ---------- decision ----------
def check_allocation(ctx: Ctx, p: dict, res: Result):
    problems, per_scope, per_pair = [], defaultdict(float), defaultdict(float)
    for al in p["allocations_json"]:
        key, amt = (al["ad_variant_id"], al["scope"]["scope_id"]), al["allocation_usd"]
        if amt < 0:
            problems.append(f"negative allocation {key}")
        c = ctx.cands.get(key)
        if not c:
            problems.append(f"{key[0]}/{key[1]} not a case candidate")
            continue
        ok, why = fundable(c)
        if not ok:
            problems.append(f"{key[0]}/{key[1]} not fundable: {why}")
        per_scope[key[1]] += amt
        per_pair[key] += amt
    for key, tot in per_pair.items():
        lim = ctx.cands[key]["ad_limit"] if key in ctx.cands else None
        if lim and lim["max_spend_usd"] is not None and tot > lim["max_spend_usd"] + 1e-6:
            problems.append(f"{key[0]}/{key[1]} {tot} exceeds ad limit {lim['max_spend_usd']}")
    for sid, tot in per_scope.items():
        cap = ctx.scopes[sid]["max_spend_usd"]
        if cap is not None and tot > cap + 1e-6:
            problems.append(f"{sid} {tot} exceeds scope cap {cap}")
    total = sum(per_pair.values())
    if p["unalloc"] < -1e-6:
        problems.append("negative unallocated")
    if abs(total + p["unalloc"] - ctx.budget) > TOL:
        problems.append(f"allocated {total:g} + unallocated {p['unalloc']:g} != budget {ctx.budget:g}")
    gate(res, "allocation", problems)


def check_expected(p: dict, exp: dict | None, res: Result):
    if exp is None:
        return res.add("expected", "na")
    try:
        want = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in json.loads(exp["allocations_json"])}
        want_un = float(exp["unallocated_budget_usd"])
    except (ValueError, KeyError, TypeError):
        return res.add("expected", "na", "unusable expected row")
    got = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in p["allocations_json"]}
    ok = got.keys() == want.keys() and all(close(got[k], want[k]) for k in want) and close(p["unalloc"], want_un)
    gate(res, "expected", [] if ok else [f"allocation differs from expected: got {got} unalloc {p['unalloc']:g}, want {want} unalloc {want_un:g}"])


# ---------- judge ----------
def judge(ctx: Ctx, row: dict, p: dict) -> tuple[str, str]:
    # local judge by default: a different model from the agent, no Groq quota
    key = os.environ.get("JUDGE_API_KEY", "ollama")
    base = os.environ.get("JUDGE_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    model = os.environ.get("JUDGE_MODEL", "qwen3.5:4b")
    facts = [{k: c[k] for k in ("ad_id", "scope_id", "region", "audience", "cost_per_outcome", "primary_value",
                                "primary_status", "secondary_value", "secondary_status", "meets_limit", "eligible")}
             for c in ctx.table["candidates"]][:30]
    prompt = (
        "Grade a marketing budget plan against evidence. Score 1-5 each: rationale (follows client question, budget, "
        "secondary limit), creative (claims supported by cited evidence, not invented), comparisons (test findings/design "
        "faithful to data and the question; 5 if none are needed and none are claimed). Reply with JSON only: "
        '{"rationale":n,"creative":n,"comparisons":n,"note":"<=20 words"}.\n'
        f"QUESTION: {row['question']}\nEVIDENCE: {json.dumps(facts)}\nPLAN: rationale={row['rationale']}\n"
        f"creative={row['creative_recommendations_json']}\ncomparisons={row['comparisons_json']}\n"
        f"allocations={row['allocations_json']}")
    body = json.dumps({"model": model, "temperature": 0, "messages": [{"role": "user", "content": prompt}], "reasoning_effort": "none", "response_format": {"type": "json_object"}}).encode()
    for attempt in range(4):
        req = urllib.request.Request(f"{base}/chat/completions", body,
                                     {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                text = json.load(r)["choices"][0]["message"]["content"]
            s = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
            scores = [int(s[k]) for k in ("rationale", "creative", "comparisons")]
            return ("warn" if min(scores) <= 2 else "pass"), f"judge {scores} {s.get('note', '')}"
        except Exception as e:  # noqa: BLE001
            time.sleep(2 ** attempt)
            err = str(e)[:80]
    return "na", f"judge error {err}"


# ---------- driver ----------
def evaluate(store, req, row, expected, traces, use_judge) -> Result:
    res = Result()
    if row is None:
        res.add("schema", "fail", "case missing from output")
        return res
    p = parse_row(row, res)
    check_trace(traces, req["case_id"], res)
    if p is None:
        return res
    ctx = Ctx(store, req)
    check_evidence(ctx, p, res)
    check_metrics(ctx, p, res)
    check_comparisons(ctx, p, res)
    check_allocation(ctx, p, res)
    check_expected(p, expected, res)
    if use_judge:
        res.job = (ctx, {**row, "question": req["question"]}, p)
    return res


def load_output(path: Path) -> tuple[list[str], dict, Counter]:
    with open(path, newline="", encoding="utf-8") as fh:
        rd = csv.DictReader(fh)
        header, rows, counts = rd.fieldnames or [], {}, Counter()
        for r in rd:
            counts[r["case_id"]] += 1
            rows[r["case_id"]] = r
    return header, rows, counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--requests", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--traces", default=None)
    ap.add_argument("--report", default="evaluation.md")
    ap.add_argument("--expected", default=None)
    ap.add_argument("--judge", action="store_true")
    a = ap.parse_args()

    store = Store()
    reqs = list(csv.DictReader(open(a.requests, newline="", encoding="utf-8")))
    header, rows, counts = load_output(Path(a.output))
    expected = load_output(Path(a.expected))[1] if a.expected else {}
    traces = Path(a.traces) if a.traces and Path(a.traces).is_dir() and any(Path(a.traces).glob("*.json")) else None

    def run(req):
        return evaluate(store, req, rows.get(req["case_id"]), expected.get(req["case_id"]) if a.expected else None, traces, a.judge)

    results = [run(r) for r in reqs]  # sqlite is single-threaded; only judge calls run in parallel
    jobs = [r for r in results if r.job]
    with ThreadPoolExecutor(int(os.environ.get("JUDGE_WORKERS", 1))) as ex:
        for r, (st, note) in zip(jobs, ex.map(lambda r: judge(*r.job), jobs)):
            r.add("judge", st, note)

    glob = Result()
    if header != HEADER:
        glob.add("header", "fail", f"header is {header}")
    dups = [c for c, n in counts.items() if n > 1]
    extra = sorted(set(rows) - {r["case_id"] for r in reqs})
    if dups or extra:
        glob.add("coverage", "fail", f"duplicates {dups[:3]} extra {extra[:3]}")

    verdicts = Counter(r.verdict() for r in results)
    stats: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        for c, s, _ in r.items:
            stats[c][s] += 1
    lines = ["# Evaluation", "", f"Requests: {len(reqs)}; output rows: {len(rows)}; judge: {'on' if a.judge else 'off'}; "
             f"traces: {'checked' if traces else 'not available'}.", ""]
    lines += [f"Global: {c} {s.upper()} {n}" for c, s, n in glob.items] or ["Global: header and case coverage OK."]
    lines += ["", "## Verdict summary", "", "| verdict | cases |", "| --- | --- |"]
    lines += [f"| {v} | {verdicts.get(v, 0)} |" for v in ("PASS", "WARN", "FAIL")]
    lines += ["", "## Check pass rates", "", "| check | pass | warn | fail | n/a | pass rate |", "| --- | --- | --- | --- | --- | --- |"]
    for c, n in stats.items():
        tot = n["pass"] + n["warn"] + n["fail"]
        rate = f"{100 * n['pass'] / tot:.1f}%" if tot else "-"
        lines.append(f"| {c} | {n['pass']} | {n['warn']} | {n['fail']} | {n['na']} | {rate} |")
    lines += ["", "## Per-case verdicts", "", "| case_id | verdict | notes |", "| --- | --- | --- |"]
    for req, r in zip(reqs, results):
        lines.append(f"| {req['case_id']} | {r.verdict()} | {r.notes().replace('|', '/')} |")
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"cases={len(reqs)} PASS={verdicts['PASS']} WARN={verdicts['WARN']} FAIL={verdicts['FAIL']}")
    for c, n in stats.items():
        print(f"  {c}: pass {n['pass']} warn {n['warn']} fail {n['fail']} na {n['na']}")
    sys.exit(1 if verdicts["FAIL"] or glob.items else 0)


if __name__ == "__main__":
    main()
