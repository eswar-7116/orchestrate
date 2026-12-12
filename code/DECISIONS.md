# Decisions

## Design calls
- **Hybrid, code decides money.** Allocation, eligibility, as_of filtering and metrics are deterministic (`metrics.py`); the LLM only writes creatives, comparisons and rationale. Baseline matched 37/37 sample allocations offline.
- **Single-pass compact mode.** Code prefetches all evidence, one LLM call per case. The multi-turn tool loop (`--mode loop`) used ~9k tokens/case and hit Groq's 8k TPM limit; compact uses ~5k.
- **Guardrails after the LLM.** Plans are sanitized, invalid IDs dropped, analyzed-test arms taken from records, any failure falls back to the baseline.
- **Model rotation on 429.** gpt-oss-120b with gpt-oss-20b fallback; disk cache makes reruns free and reproducible.

## VLM ablation (37 sample cases)
| version | allocation match | PASS/WARN/FAIL | tokens/req | cost/req | wall |
|---|---|---|---|---|---|
| no VLM | 37/37 | 37/0/0 | 4,953 | $0.00135 | 64s* |
| VLM (local qwen3.5:4b) | 37/37 | 36/1/0 | 7,625 | $0.00165 | 1506s |

*mostly cache hits. VLM changed 0 allocations and 0 creative recommendations, so it is **off by default** (`--vlm` to enable).

## Where it breaks and how I'd fix it
- **Rate limits:** 8k TPM caps throughput; fix with a paid tier or batching.
- **Free-text intent:** questions asking unusual deliverables may be missed by the "asks" checklist; fix with a classifier pass and per-ask validators.
- **Creative claims:** without vision, visual claims rely on copy and segment metadata; a stronger VLM with timestamp-grounded checks would help.
- **Rules drift:** greedy fill assumes linear cost per outcome; diminishing returns would need a curve-aware optimizer.

## Full run (500 requests)
Groq's free tier caps each model at 200k tokens/day; the run needs ~2.5M. The client now detects the daily-quota 429 and falls back to the deterministic baseline instead of retrying for hours. Result: 500/500 rows, 48 LLM-assisted, 452 baseline; evaluator 48 PASS, 452 WARN (fallback), 0 FAIL, every rule check 100%. Rerunning with a paid key upgrades the 452 without code changes (cached answers reused).
