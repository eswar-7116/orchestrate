# Token usage and cost report

Run: 500 requests, 1s wall time. Counts include calls served from the local response cache, whose tokens were originally billed.

| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Est. cost |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Groq | openai/gpt-oss-120b | 48 | 48 | 94,566 | 70,439 | 165,005 | $0.0564 |
| **Total** | | 48 | | 94,566 | 70,439 | 165,005 | $0.0564 |

- Average tokens per request: 330 (189 input, 141 output)
- Average model calls per request: 0.10
- Estimated cost per request: $0.00011

Prices (USD per 1M tokens, input / output): openai/gpt-oss-120b 0.15 / 0.6; openai/gpt-oss-20b 0.075 / 0.3; qwen/qwen3.8-27b 0.29 / 0.59; qwen3.5:4b 0.0 / 0.0
