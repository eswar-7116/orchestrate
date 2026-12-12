"""Run the allocation agent over a requests CSV and write output.csv, traces and the usage report."""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent import llm  # noqa: E402
from agent.agent import run_case  # noqa: E402
from agent.store import DATASET, Store  # noqa: E402

PRICES = {  # USD per 1M tokens (input, output), Groq list prices
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "qwen/qwen3.8-27b": (0.29, 0.59),
    "qwen3.5:4b": (0.0, 0.0),  # local Ollama
}


def write_usage_report(path: Path, n_requests: int, elapsed: float):
    rows, tot = [], [0, 0, 0, 0.0]
    for model, u in sorted(llm.USAGE.models.items()):
        pin, pout = PRICES.get(model, (0.0, 0.0))
        cost = u["prompt_tokens"] * pin / 1e6 + u["completion_tokens"] * pout / 1e6
        rows.append(f"| Groq | {model} | {u['calls']} | {u['cache_hits']} | {u['prompt_tokens']:,} | {u['completion_tokens']:,} | "
                    f"{u['prompt_tokens'] + u['completion_tokens']:,} | ${cost:.4f} |")
        tot = [tot[0] + u["calls"], tot[1] + u["prompt_tokens"], tot[2] + u["completion_tokens"], tot[3] + cost]
    n = max(n_requests, 1)
    text = "\n".join([
        "# Token usage and cost report", "",
        f"Run: {n_requests} requests, {elapsed:.0f}s wall time. Counts include calls served from the local response cache, whose tokens were originally billed.", "",
        "| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Est. cost |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |", *rows,
        f"| **Total** | | {tot[0]} | | {tot[1]:,} | {tot[2]:,} | {tot[1] + tot[2]:,} | ${tot[3]:.4f} |", "",
        f"- Average tokens per request: {(tot[1] + tot[2]) / n:,.0f} ({tot[1] / n:,.0f} input, {tot[2] / n:,.0f} output)",
        f"- Average model calls per request: {tot[0] / n:.2f}",
        f"- Estimated cost per request: ${tot[3] / n:.5f}", "",
        "Prices (USD per 1M tokens, input / output): " + "; ".join(f"{m} {a} / {b}" for m, (a, b) in PRICES.items()), ""])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=str(DATASET / "marketing_requests.csv"))
    ap.add_argument("--output", default=str(ROOT.parent / "output.csv"))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--cases", help="comma-separated case ids")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--mode", choices=["compact", "loop"], default="compact")
    ap.add_argument("--no-vlm", action="store_true", help="disable creative inspection by the vision model")
    ap.add_argument("--offline", action="store_true", help="skip LLM calls and write the baseline allocation")
    a = ap.parse_args()

    store = Store()
    with open(a.input, newline="", encoding="utf-8") as fh:
        reqs = list(csv.DictReader(fh))
    if a.cases:
        want = set(a.cases.split(","))
        reqs = [r for r in reqs if r["case_id"] in want]
    reqs = reqs[:a.limit] if a.limit else reqs
    offline = a.offline or not llm.available() and not llm.CACHE_DIR.exists()
    if offline and not a.offline:
        print("OPENAI_API_KEY not set: running offline baseline", file=sys.stderr)

    traces = ROOT / "traces"
    traces.mkdir(exist_ok=True)
    t0 = time.time()

    def work(req):
        row, trace = run_case(store, req, offline, a.mode, not a.no_vlm)
        (traces / f"{req['case_id']}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8")
        return row

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        rows = list(ex.map(work, reqs))
    with open(DATASET / "output.csv", newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh))
    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    if not offline:
        write_usage_report(ROOT / "evaluation" / "usage_report.md", len(rows), time.time() - t0)
    print(f"wrote {len(rows)} rows to {out}")


if __name__ == "__main__":
    main()
