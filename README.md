# Punk Runtime Performance Tester

Run the Python 3 driver on Linux with C3 and unpacked SDL3 C3 bindings.
Each input can be a Git checkout or an exported Punk source directory. Git revision and local change information appear in the report when available.

```sh
python3 run.py ../punk --case 5.5.1 --output single.html
python3 run.py --compare ../punk ../punk --case 5.5.1 --output compare.html
```

Supply `--c3c /path/to/c3c` to select the compiler and `--sdl-bindings /path/to/unpacked/sdl3.c3l` to override the bindings in the single or candidate checkout. Both builds use those same inputs with the engine's headless staging helper and `-O2`. Comparison checkout order is baseline followed by candidate. Repeating the path exercises the same-checkout control. Omit `--case` to run all manifests. Repeat `--case` to run multiple individual cases.

Manifests in `cases/` identify each workload by performance book section number. Each process warms up, then collects individual execution times from Punk's monotonic clock inside the fixture. Execution budgets use the nearest-rank p98 of the Punk workload. The HTML case details and JSON results include this timing. A budget miss appears in the report. Build failures, fixture validation failures, and missing samples fail the command.

Reports embed their own plots and raw samples. Comparison mode alternates execution order across process pairs. The empirical CDFs use individual execution times.

The report summary scores each timing workload at the nearest-rank p90. In comparison mode, light green marks a candidate score more than 5% lower than baseline, and light red marks a score more than 5% higher. In single mode, light red marks a failed runtime budget. Select a column header to sort ascending and select it again to sort descending. Score columns sort elapsed times and ratios in separate groups. Select a summary row to open its results and use **Back to top** to return to the summary.

Punk-to-native C3 comparisons divide Punk elapsed time by native C3 elapsed time for equivalent work. The score is the p90 of the paired ratios. Below 1.00× means Punk is faster, and 1.00× indicates parity.

## Confidence intervals and regression limits

Both comparison reports show the confidence interval for the p90 score change, calculated as `100 × (candidate p90 / baseline p90 − 1)`. Each of 4,000 bootstrap resamples draws whole baseline/candidate batch pairs and recomputes both p90 scores. This preserves the pairing and the timing variation within each batch. Confidence intervals are approximate and require at least two pairs.

```sh
python3 run.py --compare ../baseline ../candidate --case 4.1.1 \
  --jobs 1 --batches 200 --regression-limit 15 --json-output results.json
```

`--batches N` overrides the manifest batch count for each selected case. In comparison mode this means N batches per checkout, forming N pairs. Use it on its own to collect exactly that many pairs. With `--regression-limit PERCENT`, the runner starts at the manifest count or the override and adds pairs to reach 200, 400, and 800 as needed, skipping totals at or below the starting count.

| Confidence interval relative to the limit | Result |
|---|---|
| Lower bound above the limit | Report a regression and stop sampling the case. |
| Upper bound at or below the limit | Report within limit and stop sampling the case. |
| Overlap or unavailable interval | Continue to the next total, or report inconclusive at the last total. |

The runner adjusts each interval for the maximum number of planned checks to target 95% confidence across those checks for a single case. A fixed-count comparison reports a 95% interval. HTML shows the decision and batch totals. JSON also records the confidence level, bounds, and result at each stage. The regression limit is reported independently of the existing p98 runtime budget and leaves the command's exit behavior unchanged.

Drawing related tests include the final frame captured after timing, and comparison reports show both frames and a pixel diff. Gray marks exact matches, blue marks RGB differences within the configured tolerance, and red marks differences above it.

Build, sampling, and report-writing progress goes to standard error as the run proceeds. Standard output contains the path to the generated report.

For optimization cycles, use `--compare BASELINE CANDIDATE --json-output results.json`.
JSON contains per-case p90 scores, change percentages and confidence intervals, budget status, and timing and profiling metrics.
Drawing workloads still execute, with screenshot capture disabled in JSON mode.


Use `--jobs N` to measure independent cases concurrently during optimization screening. A comparison builds each checkout once and stages the two builds concurrently. Sampling starts after both builds finish. Each case keeps its baseline and candidate batches serial and alternates their order. The runner writes one report in case order and records the effective worker count.

```sh
python3 run.py --compare ../baseline ../candidate --jobs 4 --json-output results.json
```

Use `--jobs 1` (the default) for final performance comparisons, since cases running concurrently can contend for CPU time, cache, and memory bandwidth.
