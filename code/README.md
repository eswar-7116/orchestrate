# Campaign budget agent

Recommends which ads to fund, where, and how much for each marketing request, with creative edits, A/B findings or test proposals, cited evidence and a rationale. See `DECISIONS.md` for design calls, measured trade-offs and known failure modes.

## Setup

Python 3.10+ (stdlib only), `ffmpeg` on PATH, a Groq API key, and optionally Ollama for local vision and judging.

```bash
cp code/.env.example .env      # set OPENAI_API_KEY (Groq); .env is read from the repo root
ollama pull qwen3.5:4b         # local VLM + evaluator judge
```

## Run

```bash
python3 code/main.py                                   # 500 scored requests -> ./output.csv, traces, usage report
python3 code/main.py --input dataset/sample_marketing_requests.csv --output /tmp/sample.csv
python3 code/main.py --offline                         # deterministic baseline only, no LLM
python3 code/main.py --vlm                             # add local vision inspection (off by default)
python3 code/main.py --mode loop                       # multi-turn tool-calling loop instead of single pass

python3 code/evaluation/main.py --requests dataset/marketing_requests.csv --output output.csv \
  --traces code/traces --report code/evaluation/evaluation.md [--judge]
python3 code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output /tmp/sample.csv \
  --traces code/traces --report /tmp/sample_eval.md --expected dataset/sample_output.csv
```

## Layout

| Path | Role |
| --- | --- |
| `agent/store.py` | SQLite + brief access; every report query is cut off at `as_of` |
| `agent/metrics.py` | Per (ad, scope) pooled metrics, statuses, limit checks, greedy allocator |
| `agent/agent.py` | Retrieval tools, LLM step, plan validation, output assembly, fallbacks |
| `agent/media.py` | Ad copy + ffmpeg frames described by a local VLM |
| `agent/llm.py` | OpenAI-compatible client: cache, retries, model rotation on 429, usage |
| `agent/prompts.py` | System prompts and tool schemas |
| `evaluation/main.py` | Evaluator: schema, evidence, reasoning, decision checks + optional LLM judge |
| `traces/` | One agent trace per scored case |

## How it works

1. **Retrieve.** Request → case scopes → deliveries (≤ `as_of`) → latest visible outcome and secondary reports per delivery, effective ad limits, A/B tests, video segments, ad copy, and peer ads when the question asks for a benchmark.
2. **Compute.** Each (ad, scope) gets spend, qualifying outcomes, the primary metric (cost per outcome, outcome count or net value), the secondary rate with counts, statuses (`confirmed`/`pending`/`unavailable`) and a limit check.
3. **Baseline allocation.** Fundable pairs (campaign ad, eligible scope, confirmed primary, confirmed secondary that meets the limit, non-zero caps) are ranked by the primary metric and filled greedily within the ad limit, the shared scope cap and the budget. The rest stays unallocated.
4. **LLM step.** One JSON call (Groq `gpt-oss-120b`) sees the compact evidence and the baseline. It may only *constrain* the plan (exclusions, minimum outcomes, named markets), and it writes the creative recommendations, comparisons, citations and rationale. It can request creative inspection, which is also triggered automatically when the question depends on creative detail.
5. **Validate.** Code recomputes the allocation from the LLM's constraints and rejects any plan that breaks eligibility, caps, limits or the budget. It normalizes arm IDs and segment timestamps from records, drops uncited cost or deadline fields, and keeps only evidence IDs visible at `as_of`. Any failure falls back to the baseline.

## Comparisons

Completed A/B tests come from `ab_tests` with both arms' delivery results. A specific element gets credit only when the test isolates it. Proposed tests name the arms, what varies, what is held fixed and a decision rule on both metrics. Test cost (arms × per-arm price + fees) is compared with the budget left after the rollout.

## Reproducibility

Temperature 0, and every LLM response is cached in `code/.cache/` by request hash, so reruns are deterministic. Groq may still return different text for an uncached call, and model rotation under rate limits can serve a request from `gpt-oss-20b` (recorded in the usage report). Allocations are deterministic given the LLM's constraints.
