# Token usage and cost report

Run: 37 requests, 1925s wall time. Counts include calls served from the local response cache, whose tokens were originally billed.

| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Est. cost |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Groq | openai/gpt-oss-120b | 33 | 0 | 117,024 | 47,289 | 164,313 | $0.0459 |
| **Total** | | 33 | | 117,024 | 47,289 | 164,313 | $0.0459 |

- Average tokens per request: 4,441 (3,163 input, 1,278 output)
- Average model calls per request: 0.89
- Estimated cost per request: $0.00124

Prices (USD per 1M tokens, input / output): openai/gpt-oss-120b 0.15 / 0.6; qwen/qwen3.8-27b 0.29 / 0.59
