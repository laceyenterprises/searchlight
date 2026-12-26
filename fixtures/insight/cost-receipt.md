# Cost receipt for study

Grading and rubric only. Collection excluded.

Reference model `reference`. Both list-price columns are estimates for the recorded tokens. Billed shows incremental per-call charges where the billing basis establishes them. Amortized figures are estimates from the kernel or supplied plan attribution.

| Work | Role | Class | Model | Calls | Input / output | Cache read / write | Billed | Amortized estimate | List equivalent estimate | Reference estimate |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| grading | judge | fixture | production | 1 | 1,000,000 / 200,000 | 200,000 / 300,000 | $0.000000 | not available | $3.500000 | $11.200000 |
| **Total** |  |  |  | 1 | 1,000,000 / 200,000 | 200,000 / 300,000 | $0.000000 | not available | $3.500000 | $11.200000 |

Grading and rubric list equivalent estimate is 31.2% of the reference estimate.

## Rates used

Rates in USD per million tokens. Input includes cache tokens. Cache writes show reported counts only.

- `reference` (published_list_price, 2026-01-01) input 8, output 10, cache read 8 (input rate fallback), cache write 12 (5m cache-write rate (TTL assumed)). https://example.com
- `production` (published_list_price, 2026-01-01) input 2, output 6, cache read 0.5 (published cache-read rate), cache write 4 (published cache-write rate). https://example.com
