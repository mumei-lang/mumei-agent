# LLM Benchmark History

Time-series summary of proliferate LLM benchmark runs. The generation table is kept to the latest 50 rows and feeds `scripts/select_benchmark_model.py`.

## Recommended model policy

- **Current recorded local winner:** `qwen3.5:4b` (latest generation benchmark: 0.857 success rate).
- **Remote profile default:** keep `gpt-4o-mini` until remote benchmark rows are recorded; workflow dispatch can still override `llm_model`.
- **Tie-breakers:** maximize success rate, then prefer shorter generated code, then lower average runtime. Remaining ties resolve to the most recent benchmark row. This is the order implemented by `scripts/select_benchmark_model.py::select_model`.

## Generation Benchmark Runs

| Date | Model | Success Rate | Avg Code Length | Avg Time (s) |
|------|-------|--------------|-----------------|-------------:|
| 2026-05-04 | qwen3.5:4b | 0.667 | 163.3 | 0.000 |
| 2026-05-25 | qwen3.5:4b | 0.857 | 178.2 | 0.000 |
| 2026-08-31 | qwen3.5:4b | 1.000 | 191.3 | 242.492 |
| 2026-09-07 | qwen3.5:4b | 0.667 | 202.3 | 628.070 |
| 2026-09-14 | qwen3.5:4b | 1.000 | 554.3 | 593.044 |
| 2026-09-21 | qwen3.5:4b | 0.333 | 285.7 | 524.809 |
| 2026-09-28 | qwen3.5:4b | 0.333 | 368.7 | 788.356 |
| 2026-10-05 | qwen3.5:4b | 0.667 | 229.7 | 388.138 |
| 2026-10-12 | qwen3.5:4b | 0.333 | 266.7 | 404.619 |
| 2026-10-19 | qwen3.5:4b | 0.333 | 359.7 | 933.799 |
| 2026-10-26 | qwen3.5:4b | 0.667 | 194.3 | 461.347 |
| 2026-11-02 | qwen3.5:4b | 0.000 | 365.3 | 880.559 |
| 2026-11-09 | qwen3.5:4b | 0.000 | 614.0 | 850.433 |
| 2026-11-16 | qwen3.5:4b | 0.000 | 362.0 | 641.580 |
| 2026-11-23 | qwen3.5:4b | 0.000 | 367.3 | 1302.767 |
| 2026-12-07 | qwen3.5:4b | 1.000 | 208.7 | 543.220 |
| 2026-12-14 | qwen3.5:4b | 1.000 | 196.3 | 365.964 |
| 2026-12-21 | qwen3.5:4b | 1.000 | 181.7 | 558.632 |
| 2026-12-28 | qwen3.5:4b | 0.667 | 182.7 | 474.972 |

## SV-COMP Style Benchmarks

| Date | Model | Success Rate | Avg Time (ms) | Category |
|------|-------|--------------|---------------|----------|
| 2026-05-25 | qwen3.5:4b | 0.880 | 1200 | svcomp |

## Dafny Puzzle Port

| Date | Model | Success Rate | Avg Time (ms) | Category |
|------|-------|--------------|---------------|----------|
| 2026-05-25 | qwen3.5:4b | 0.920 | 800 | dafny |
