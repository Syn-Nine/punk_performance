#!/usr/bin/env python3
"""Run Punk runtime benchmarks and write a standalone HTML report."""

import argparse
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from html import escape
import json
import math
from pathlib import Path
import platform
import random
import re
import shutil
from statistics import fmean
import subprocess
import sys
import tempfile

from screenshots import image_report, read_sdl_bmp


ROOT = Path(__file__).resolve().parent
HARNESS = Path("test/perf/runtime/harness.py")
COLORS = ("#005e83", "#a54019")
SUMMARY_HIGHLIGHT_PERCENT = 5
ADAPTIVE_BATCH_COUNTS = (200, 400, 800)
BOOTSTRAP_RESAMPLES = 4000
RATIO_SCORES = {
    "vm_c3_ratio": ("execution_seconds", "c3_seconds", "VM / direct C3 runtime"),
    "punk_native_ratio": ("execution_seconds", "native_call_seconds", "Scripted Punk / native call runtime"),
    "alternating_single_ratio": ("execution_seconds", "single_target_seconds", "Alternating / single target runtime"),
}
NATIVE_CALL_TIMINGS = {
    "typed_seconds": "Typed int argument",
    "uniform_seconds": "Uniform runtime types",
    "one_arg_seconds": "One scalar argument",
    "two_args_seconds": "Two scalar arguments",
    "four_scalar_args_seconds": "Four scalar arguments",
    "value_assignment_seconds": "Value return and assignment",
    "local_ref_seconds": "Local scalar reference",
    "list_element_ref_seconds": "List element reference",
    "forwarded_ref_seconds": "Forwarded pre-bound reference",
    "detached_write_seconds": "Writes to detached lists",
    "int_result_seconds": "Integer result",
    "float_result_seconds": "Float result",
    "existing_short_seconds": "Existing 16-byte string",
    "existing_long_seconds": "Existing 512-byte string",
    "fresh_short_seconds": "New 16-byte string",
    "list_8_seconds": "8-element list result",
    "list_32_seconds": "32-element list result",
    "list_128_seconds": "128-element list result",
    "object_8_seconds": "8-field object result",
    "object_32_seconds": "32-field object result",
    "list_overwrite_seconds": "Overwrite list result",
    "list_retain_seconds": "Retain list results",
    "object_overwrite_seconds": "Overwrite object result",
}
METRICS = {
    **{(key, "p90"): f"p90 {label.lower()} (ms)" for key, label in NATIVE_CALL_TIMINGS.items()},
    ("ns_per_call", "mean"): "Mean time per call (ns)",
    ("execution_seconds", "p90"): "p90 execution time (ms)",
    ("c3_seconds", "p90"): "p90 direct C3 loop (ms)",
    ("native_call_seconds", "p90"): "p90 native call loop (ms)",
    ("single_target_seconds", "p90"): "p90 single native target loop (ms)",
    **{(key, "p90"): f"p90 paired {label} ratio" for key, (_, _, label) in RATIO_SCORES.items()},
    ("control_seconds", "p90"): "p90 precomputed control (ms)",
    ("renderer_flush_seconds", "p90"): "p90 renderer submission and flush (ms)",
    ("presentation_seconds", "p90"): "p90 presentation (ms)",
    ("one_call_seconds", "p90"): "p90 update, 1 call per entity (ms)",
    ("four_calls_seconds", "p90"): "p90 update, 4 calls per entity (ms)",
    ("reference_seconds", "p90"): "p90 reference writes (ms)",
    ("small_copy_seconds", "p90"): "p90 small value assignment (ms)",
    ("small_reference_seconds", "p90"): "p90 small reference binding (ms)",
    ("large_reference_seconds", "p90"): "p90 large reference binding (ms)",
    ("short_assignment_seconds", "p90"): "p90 short string assignment (ms)",
    ("short_mutation_seconds", "p90"): "p90 first mutation of short strings (ms)",
    ("long_mutation_seconds", "p90"): "p90 first mutation of long strings (ms)",
}
EXTRA_TIMINGS = {
    **NATIVE_CALL_TIMINGS,
    "c3_seconds": "Direct C3 loop",
    "native_call_seconds": "Native call loop",
    "single_target_seconds": "Single native target loop",
    "control_seconds": "Precomputed control",
    "renderer_flush_seconds": "Renderer submission and flush",
    "presentation_seconds": "Presentation",
    "one_call_seconds": "Update with 1 call per entity",
    "four_calls_seconds": "Update with 4 calls per entity",
    "reference_seconds": "Reference writes",
    "small_copy_seconds": "Small value assignment",
    "small_reference_seconds": "Small reference binding",
    "large_reference_seconds": "Large reference binding",
    "short_assignment_seconds": "Short string assignment",
    "short_mutation_seconds": "First mutation of short strings",
    "long_mutation_seconds": "First mutation of long strings",
}
ALLOCATION_METRICS = {
    "small_copy_allocations": "Small value assignment",
    "large_copy_allocations": "Large value assignment",
    "small_reference_allocations": "Small reference binding",
    "large_reference_allocations": "Large reference binding",
    "first_write_allocations": "First writes with live copies",
    "detached_write_allocations": "Writes to detached lists",
    "list_8_allocations": "8-element list result",
    "list_32_allocations": "32-element list result",
    "list_128_allocations": "128-element list result",
    "object_8_allocations": "8-field object result",
    "object_32_allocations": "32-field object result",
    "object_128_allocations": "128-field object result",
}
PEAK_LIVE_METRICS = {
    "list_overwrite_peak_bytes": "Overwrite list result",
    "list_retain_peak_bytes": "Retain list results",
    "object_overwrite_peak_bytes": "Overwrite object result",
    "object_retain_peak_bytes": "Retain object results",
}
PROFILE_SERIES = {
    "allocation_counts": ("allocation_metrics", "--allocation-series", ALLOCATION_METRICS),
    "peak_live_bytes": ("peak_live_metrics", "--peak-live-series", PEAK_LIVE_METRICS),
}


def command(args, timeout=60):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ValueError(f"{Path(args[0]).name}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def progress(message):
    print(message, file=sys.stderr, flush=True)


def source_metadata(path):
    metadata = {"path": str(path), "revision": None, "modified_build_inputs": None}
    git = ["git", "-C", str(path)]
    try:
        root = command([*git, "rev-parse", "--show-toplevel"], timeout=5)
        # A source export can be stored inside an unrelated Git repository.
        if Path(root).resolve() != path:
            return metadata
        metadata["revision"] = command([*git, "rev-parse", "HEAD"], timeout=5)
        metadata["modified_build_inputs"] = bool(command([
            *git, "status", "--porcelain", "--untracked-files=all",
            "--", "src", "test", "examples", "project.json", "scripts/verify.py",
        ], timeout=5))
    except (OSError, ValueError, subprocess.SubprocessError):
        # Git metadata is informational. Build and sample the source either way.
        pass
    return metadata


def load_case(case_id):
    path = ROOT / "cases" / f"{case_id}.json"
    case = json.loads(path.read_text(encoding="utf-8"))
    if case["id"] != case_id or not case["section_path"]:
        raise ValueError(f"invalid case identity in {path}")
    counts = case["sampling"]
    for name, value, minimum in (
        ("calls_per_execution", case["calls_per_execution"], 1),
        ("batches", counts["batches"], 2),
        ("warmup_executions", counts["warmup_executions"], 0),
        ("executions_per_batch", counts["executions_per_batch"], 1),
    ):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} must be an integer of at least {minimum}")
    if (case["budget_statistic"] not in ("p90", "p98", "max") or
            not math.isfinite(case["max_execution_seconds"]) or case["max_execution_seconds"] <= 0):
        raise ValueError("a positive finite execution budget and a p90, p98, or max statistic are required")
    metric_keys = {(metric["id"], metric["summary"]) for metric in case["metrics"]}
    for field, keys, reserved in (
        ("timing_labels", {key for key, summary in metric_keys if summary == "p90"}, EXTRA_TIMINGS.keys() | {"execution_seconds"}),
        ("allocation_labels", set(case.get("allocation_metrics", [])), ALLOCATION_METRICS),
    ):
        labels = case.get(field, {})
        if not isinstance(labels, dict) or any(
            key not in keys or key in reserved or not isinstance(label, str) or not label.strip()
            for key, label in labels.items()
        ):
            raise ValueError(f"invalid {field} in {path}")
    custom_timings = {(key, "p90") for key in case.get("timing_labels", {})}
    if not metric_keys or metric_keys - (METRICS.keys() | custom_timings):
        raise ValueError(f"unsupported metrics in {path}")
    metric_ids = {metric["id"] for metric in case["metrics"]}
    score_metric = case.get("score_metric", "execution_seconds")
    selected_ratios = metric_ids & RATIO_SCORES.keys()
    if score_metric in RATIO_SCORES:
        numerator, denominator, _ = RATIO_SCORES[score_metric]
        if selected_ratios != {score_metric} or not {numerator, denominator} <= metric_ids:
            raise ValueError(f"ratio scoring requires its ratio and both timing metrics in {path}")
    elif score_metric != "execution_seconds" or selected_ratios:
        raise ValueError(f"unsupported score metric in {path}")
    for field, _, supported in PROFILE_SERIES.values():
        custom = case.get("allocation_labels", {}) if field == "allocation_metrics" else {}
        if any(key not in supported and key not in custom for key in case.get(field, [])):
            raise ValueError(f"unsupported {field} in {path}")
    observation_labels = case.get("observation_labels", {})
    if not isinstance(observation_labels, dict) or any(
        not re.fullmatch(r"[a-z][a-z0-9_]*", key) or not isinstance(label, str) or not label.strip()
        for key, label in observation_labels.items()
    ) or (observation_labels and "drawing" in case):
        raise ValueError(f"invalid observation_labels in {path}")
    if "drawing" in case:
        tolerance = case["drawing"]["diff_tolerance"]
        if type(tolerance) is not int or not 0 <= tolerance <= 255:
            raise ValueError(f"drawing diff tolerance must be an integer from 0 to 255 in {path}")
    return case


def measure(executables, harness, case, staging, *, capture_images=True, regression_limit=None):
    sampling = case["sampling"]
    count = sampling["executions_per_batch"]
    targets = [sampling["batches"]]
    if regression_limit is not None:
        targets.extend(count for count in ADAPTIVE_BATCH_COUNTS if count > targets[0])
    look = 0
    comparison = None
    history = []
    fixture = (ROOT / case["fixture"]).resolve()
    runs = [[] for _ in executables]
    extra = {
        metric["id"]: [[] for _ in executables]
        for metric in case["metrics"] if metric["id"] in EXTRA_TIMINGS or metric["id"] in case.get("timing_labels", {})
    }
    drawing = "drawing" in case
    screenshots = [None] * len(executables) if drawing else []
    sample_commands = [
        [sys.executable, str(harness), "sample", "--executable", executable,
         "--fixture", str(fixture), "--warmup", str(sampling["warmup_executions"]),
         "--executions", str(count)]
        for executable in executables
    ]
    observations = {key: [[] for _ in executables] for key in case.get("observation_labels", {})}
    progress(f"Running {case['id']} {case['title']}")
    for batch in range(targets[-1]):
        order = range(len(executables))
        if batch % 2:
            order = reversed(order)
        for index in order:
            args = sample_commands[index].copy()
            screenshot = None
            if drawing:
                args.append("--drawing")
                if capture_images and batch + 1 == targets[look]:
                    screenshot = staging / f'{case["id"]}-{index}.bmp'
                    args.extend(["--screenshot", str(screenshot)])
            elif list(extra) == ["control_seconds"]:
                args.append("--control")
            else:
                for key in extra:
                    args.extend(["--timing", key])
            for key in observations:
                args.extend(["--observation", key])
            result = json.loads(command(args))
            if result["calls_per_execution"] != case["calls_per_execution"]:
                raise ValueError(f"invalid sample data for case {case['id']}, batch {batch + 1}")
            timings = [(runs[index], result["seconds"])]
            timings.extend((series[index], result["extra_seconds"][key]) for key, series in extra.items())
            for series, seconds in timings:
                if len(seconds) != count or any(not math.isfinite(x) or x <= 0 for x in seconds):
                    raise ValueError(f"invalid timing data for case {case['id']}, batch {batch + 1}")
                series.append(seconds)
            for key, runs_for_key in observations.items():
                values = result["observations"][key]
                if len(values) != count or any(type(x) not in (int, float) or not math.isfinite(x) for x in values):
                    raise ValueError(f"invalid observation for case {case['id']}: {key}")
                runs_for_key[index].extend(values)
            if screenshot is not None:
                screenshots[index] = read_sdl_bmp(screenshot)
        if len(runs) == 2 and batch + 1 == targets[look]:
            comparison = compare_p90(score_batches(case, runs, extra), regression_limit, len(targets))
            history.append(comparison)
            if comparison["status"] != "inconclusive" or look + 1 == len(targets):
                break
            look += 1
            progress(f"  {case['id']} interval overlaps the limit or is unavailable. "
                     f"Extending to {targets[look]} paired batches.")
    if comparison is not None:
        comparison = {**comparison, "sampling_history": history}
        if regression_limit is not None:
            progress(f"  {case['id']} {comparison['status']} after {comparison['paired_batches']} paired batches")
    profiles = {
        output: {key: [] for key in case.get(field, [])}
        for output, (field, _, _) in PROFILE_SERIES.items()
    }
    if any(profiles.values()):
        progress(f"  {case['id']} profiling heap usage separately")
        profile_flags = [
            flag for output, (_, option, _) in PROFILE_SERIES.items()
            for key in profiles[output] for flag in (option, key)
        ]
        for args in sample_commands:
            profile = json.loads(command(args + profile_flags))
            if profile["calls_per_execution"] != case["calls_per_execution"]:
                raise ValueError(f"incorrect operation count for {case['id']} heap profile")
            for output, metrics in profiles.items():
                for key, runs_for_key in metrics.items():
                    values = profile[output][key]
                    if len(values) != count or any(type(value) is not int or value < 0 for value in values):
                        raise ValueError(f"invalid {output} data for case {case['id']}: {key}")
                    runs_for_key.append(values)
    if observations:
        profiles["observations"] = observations
    return runs, extra, screenshots, profiles, comparison


def percentile90(values):
    return sorted(values)[math.ceil(0.90 * len(values)) - 1]


def percentile98(values):
    return sorted(values)[math.ceil(0.98 * len(values)) - 1]


def weighted_p90(batches):
    """Find the pooled nearest-rank p90 with integer multiplicities for its batches."""
    ordered = [sorted(batch) for batch in batches]
    values = sorted({value for batch in batches for value in batch})
    rank = math.ceil(0.90 * sum(map(len, batches)))

    @lru_cache(maxsize=512)
    def hits(index):
        return tuple(bisect_right(batch, values[index]) for batch in ordered)

    def quantile(weights):
        low, high = 0, len(values) - 1
        while low < high:
            middle = (low + high) // 2
            if sum(weight * hit for weight, hit in zip(weights, hits(middle))) >= rank:
                high = middle
            else:
                low = middle + 1
        return values[low]

    return quantile


def compare_p90(scoring_runs, limit=None, looks=1):
    before, after = scoring_runs
    count = len(before)
    baseline, candidate = map(percentile90, flatten_batches(scoring_runs))
    # Allow for repeated looks at the same case. Coverage is approximate for bootstrap intervals.
    tail = 0.05 / (2 * looks)
    interval = None
    if count >= 2:
        before_p90 = weighted_p90(before)
        after_p90 = weighted_p90(after)
        rng = random.Random(1)
        changes = []
        for _ in range(BOOTSTRAP_RESAMPLES):
            weights = [0] * count
            for index in rng.choices(range(count), k=count):
                weights[index] += 1
            changes.append(100 * (after_p90(weights) / before_p90(weights) - 1))
        changes.sort()
        last = len(changes) - 1
        interval = {
            "confidence_level": 1 - 2 * tail,
            "lower": changes[math.floor(tail * last)],
            "upper": changes[math.ceil((1 - tail) * last)],
        }
    status = None
    if limit is not None:
        status = "inconclusive"
        if interval is not None:
            if interval["lower"] > limit:
                status = "regression"
            elif interval["upper"] <= limit:
                status = "within limit"
    return {
        "p90_change_percent": 100 * (candidate / baseline - 1),
        "p90_change_ci_percent": interval,
        "paired_batches": count,
        "regression_limit_percent": limit,
        "status": status,
    }


def format_p90_interval(comparison):
    interval = comparison["p90_change_ci_percent"]
    if interval is None:
        return "Unavailable"
    return f'{interval["lower"]:+.2f}% to {interval["upper"]:+.2f}%'


def cdf(series, labels, title, budget_ms=None, *, ratio=False):
    width, height = 720, 260
    left, right, top, bottom = 60, 690, 15, 210
    scale = 1 if ratio else 1000
    limit = max(budget_ms or 0, *(max(values) * scale for values in series)) * 1.05

    def point(x, cumulative):
        return f"{left + x / limit * (right - left):.2f},{bottom - cumulative * (bottom - top):.2f}"

    svg = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Empirical CDF of {escape(title)}">',
    ]
    grid = []
    ticks = []
    for tick in range(5):
        fraction = tick / 4
        x = left + fraction * (right - left)
        y = bottom - fraction * (bottom - top)
        grid.append(f"M{x:.2f},{top} V{bottom} M{left},{y:.2f} H{right}")
        ticks.append(f'<text x="{x:.2f}" y="230" text-anchor="middle">{limit * fraction:.3g}</text>')
        ticks.append(f'<text x="52" y="{y + 4:.2f}" text-anchor="end">{fraction:.0%}</text>')
    p90_y = bottom - 0.90 * (bottom - top)
    svg.extend([
        f'<path class="cdf-grid" d="{" ".join(grid)}" fill="none" stroke="#dce4eb"/>',
        f'<path class="cdf-p90" d="M{left},{p90_y:.2f} H{right}" stroke="#49657e" stroke-dasharray="5 4"/>',
        f'<path d="M{left},{top} V{bottom} H{right}" fill="none" stroke="#495461"/>',
        f'<text x="52" y="{p90_y + 4:.2f}" text-anchor="end" fill="#49657e">90%</text>',
        *ticks,
    ])
    budget_caption = ""
    if budget_ms is not None:
        budget_x = left + budget_ms / limit * (right - left)
        svg.append(f'<path class="cdf-budget" d="M{budget_x:.2f},{top} V{bottom}" stroke="#626c73" stroke-dasharray="5 4"/>')
        budget_caption = f" Vertical dashes mark the {budget_ms:g} ms budget."
    for values, label, color in zip(series, labels, COLORS):
        points = [point(0, 0)]
        seen = 0
        for value, count in sorted(Counter(values).items()):
            points.append(point(value * scale, seen / len(values)))
            seen += count
            points.append(point(value * scale, seen / len(values)))
        points.append(point(limit, 1))
        svg.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="{color}" stroke-width="2"><title>{label}</title></polyline>')
    axis = "Relative runtime (×)" if ratio else "Execution time (ms)"
    svg.append(f'<text x="375" y="251" text-anchor="middle">{axis}</text></svg>')
    legend = "".join(
        f'<span style="color:{color}">{label} (n={len(values):,})</span> '
        for label, color, values in zip(labels, COLORS, series)
    )
    return (f'<figure>{"".join(svg)}<figcaption>{escape(title)} · {legend}'
            f'· Horizontal dashes mark p90.{budget_caption}</figcaption></figure>')


def flatten_batches(runs):
    return [[value for batch in run for value in batch] for run in runs]


def score_batches(case, runs, extra):
    ratio = RATIO_SCORES.get(case.get("score_metric"))
    if ratio is None:
        return runs
    # Pair the two loops within each execution before taking p90.
    numerator, denominator, _ = ratio
    timings = {"execution_seconds": runs, **extra}
    return [
        [[a / b for a, b in zip(numerator_batch, denominator_batch)]
         for numerator_batch, denominator_batch in zip(numerator_run, denominator_run)]
        for numerator_run, denominator_run in zip(timings[numerator], timings[denominator])
    ]


def budget_score(statistic, values):
    return {"max": max, "p90": percentile90, "p98": percentile98}[statistic](values)


def budget_status(score, limit):
    return "PASS" if score <= limit else "FAIL"


def summary_report(results, compare):
    threshold = SUMMARY_HIGHLIGHT_PERCENT / 100
    if compare:
        headings = ("Test", "Baseline p90", "Candidate p90", "p90 change",
                    "p90 change CI", "Regression gate", "Budget", "Baseline status", "Candidate status")
        legend = (
            f"Light green marks a candidate p90 score more than {SUMMARY_HIGHLIGHT_PERCENT}% lower "
            f"than the baseline. Light red marks a score more than {SUMMARY_HIGHLIGHT_PERCENT}% higher."
        )
    else:
        headings = ("Test", "p90 score", "Budget", "Status")
        legend = "Light red marks tests that exceeded their runtime budget."
    header = "".join(
        f'<th scope="col"><button type="button">{heading}</button></th>' for heading in headings
    )
    rows = []
    for case, (runs, extra, _, _, comparison) in results:
        series = flatten_batches(runs)
        scores = [percentile90(values) for values in flatten_batches(score_batches(case, runs, extra))]
        limit = case["max_execution_seconds"]
        statistic = case["budget_statistic"]
        statuses = [budget_status(budget_score(statistic, values), limit) for values in series]
        ratio_score = case.get("score_metric") in RATIO_SCORES
        if ratio_score:
            cells = [f"{score:.2f}×" for score in scores]
        else:
            cells = [f"{score * 1000:.4f} ms" for score in scores]
        sort_values = {index: (score, int(ratio_score)) for index, score in enumerate(scores)}
        row_style = ""
        if compare:
            baseline, candidate = scores
            delta = comparison["p90_change_percent"]
            cells.extend([f"{delta:+.2f}%", format_p90_interval(comparison), comparison["status"] or "—"])
            sort_values[2] = (delta, 0)
            interval = comparison["p90_change_ci_percent"]
            sort_values[3] = (interval["lower"], 0) if interval is not None else (0, 1)
            if candidate < baseline * (1 - threshold):
                row_style = ' class="improved"'
            elif candidate > baseline * (1 + threshold):
                row_style = ' class="flagged"'
        elif statuses[0] == "FAIL":
            row_style = ' class="flagged"'
        cells.extend([f"{statistic} ≤ {limit * 1000:g} ms", *statuses])
        cells_html = ""
        for index, cell in enumerate(cells):
            data = ""
            if index in sort_values:
                value, group = sort_values[index]
                data = f' data-value="{value}" data-group="{group}"'
            cells_html += f"<td{data}>{cell}</td>"
        case_id = escape(case["id"])
        title = escape(case["title"])
        rows.append(f'<tr{row_style}><th scope="row"><a href="#case-{case_id}">{case_id} {title}</a></th>{cells_html}</tr>')
    return (
        f'<h2 id="summary-heading">Summary</h2><p>{legend}</p>'
        f'<table id="summary" aria-labelledby="summary-heading"><thead><tr>{header}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def case_report(case, result, labels):
    runs, extra, screenshots, profiles, comparison = result
    series = flatten_batches(runs)
    extra_series = {key: flatten_batches(values) for key, values in extra.items()}
    timing_labels = EXTRA_TIMINGS | case.get("timing_labels", {})
    allocation_labels = ALLOCATION_METRICS | case.get("allocation_labels", {})
    ratio = RATIO_SCORES.get(case.get("score_metric"))
    scoring_runs = score_batches(case, runs, extra)
    score_series = flatten_batches(scoring_runs) if ratio else series
    title = "Script draw submission" if screenshots else case.get("primary_timing", "Execution time")
    budget = case["max_execution_seconds"]
    stat = case["budget_statistic"]
    headers = "".join(f"<th>{label}</th>" for label in labels)

    def row(label, values):
        return f'<tr><th scope="row">{label}</th>' + "".join(f"<td>{v}</td>" for v in values) + "</tr>"

    rows = []
    for metric in case["metrics"]:
        key = metric["id"], metric["summary"]
        label = METRICS[key] if key in METRICS else f"p90 {escape(timing_labels[key[0]])} (ms)"
        if key[0] == "ns_per_call":
            values = [f"{fmean(x) * 1e9 / case['calls_per_execution']:.2f}" for x in series]
        elif key[0] in RATIO_SCORES:
            values = [f"{percentile90(x):.2f}×" for x in score_series]
        else:
            values = [f"{percentile90(x) * 1000:.4f}" for x in extra_series.get(key[0], series)]
            if key[0] == "execution_seconds":
                label = f"p90 {escape(title.lower())} (ms)"
        rows.append(row(label, values))
        if case.get("per_call_timing") and (key[0] == "execution_seconds" or key[0] in extra_series):
            timings = extra_series.get(key[0], series)
            rows.append(row(label.removesuffix(" (ms)") + " (ns/call)", [
                f"{percentile90(samples) * 1e9 / case['calls_per_execution']:.2f}"
                for samples in timings
            ]))
    rows.append(row(f"p98 {escape(title.lower())} (ms)", [
        f"{percentile98(values) * 1000:.4f}" for values in series
    ]))
    rows.append(row(f"Budget ({stat} ≤ {budget * 1000:g} ms)", [
        f"{budget_status(score, budget)} ({score * 1000:.4f} ms)"
        for score in (budget_score(stat, values) for values in series)
    ]))
    rows.append(row("Executions over budget", [
        f"{sum(value > budget for value in x):,} / {len(x):,}" for x in series
    ]))
    for key, values in profiles["allocation_counts"].items():
        rows.append(row(f"p90 allocator requests per operation · {escape(allocation_labels[key])}", [
            f"{percentile90(samples) / case['calls_per_execution']:.2f}" for samples in values
        ]))
    for key, values in profiles["peak_live_bytes"].items():
        rows.append(row(f"p90 peak additional live bytes per execution · {PEAK_LIVE_METRICS[key]}", [
            f"{percentile90(samples):,}" for samples in values
        ]))
    for key, values in profiles.get("observations", {}).items():
        label = escape(case["observation_labels"][key])
        rows.append(row(f"p90 · {label}", [f"{percentile90(samples):.6g}" for samples in values]))
        rows.append(row(f"Maximum · {label}", [f"{max(samples):.6g}" for samples in values]))
    profile_note = (
        "<p>Allocation counts include C3 heap allocation and resize requests in one separate"
        " instrumented batch per checkout.</p>" if profiles["allocation_counts"] else ""
    )
    if profiles["peak_live_bytes"]:
        profile_note += (
            "<p>Peak live bytes are the maximum increase in live requested heap bytes above the value"
            " at the start of each measured loop, sampled in a separate instrumented batch.</p>"
        )
    change = ""
    if comparison is not None:
        interval = comparison["p90_change_ci_percent"]
        interval_note = "Confidence interval unavailable."
        if interval is not None:
            level = f'{100 * interval["confidence_level"]:g}%'
            interval_note = f'The {level} paired bootstrap interval spans {format_p90_interval(comparison)}.'
        change = (
            f'<p>p90 score change <strong>{comparison["p90_change_percent"]:+.2f}%</strong> over '
            f'{comparison["paired_batches"]} batch pairs. {interval_note} Negative favors the candidate.</p>'
        )
        if comparison["status"] is not None:
            batches = ", ".join(str(stage["paired_batches"]) for stage in comparison["sampling_history"])
            change += (
                f'<p>Regression limit {comparison["regression_limit_percent"]:+g}%. '
                f'Result <strong>{comparison["status"]}</strong>. Sampled totals {batches}.</p>'
            )
    groups = "".join(f"<h{level}>{escape(part)}</h{level}>" for level, part in enumerate(case["section_path"], 2))
    counts = case["sampling"]
    score_note = ""
    charts = ""
    if ratio:
        numerator, denominator, ratio_label = ratio
        numerator_title = EXTRA_TIMINGS.get(numerator, title)
        denominator_title = EXTRA_TIMINGS.get(denominator, title)
        score_note = (f"<p>The score is the p90 of {escape(numerator_title.lower())} time ÷ "
                      f"{escape(denominator_title.lower())} time, paired within each execution. "
                      f"Lower is better. 1.00× indicates parity. The budget applies to {escape(title.lower())} time.</p>")
        charts = cdf(score_series, labels, f"Paired {ratio_label} ratio", ratio=True)
    charts += cdf(series, labels, title, budget * 1000)
    charts += "".join(cdf(values, labels, timing_labels[key]) for key, values in extra_series.items())
    frames = image_report(screenshots, labels, case["drawing"]["diff_tolerance"]) if screenshots else ""
    return (
        f'{groups}<section id="case-{case["id"]}"><h5>{case["id"]} {escape(case["title"])}</h5>'
        f'<p>{escape(case["purpose"])}</p><p>{case["calls_per_execution"]:,} operations per execution, '
        f'{len(runs[0])} processes per checkout, {counts["executions_per_batch"]} timed and '
        f'{counts["warmup_executions"]} discarded warmup executions per process.</p>'
        f'<table><thead><tr><th>Metric</th>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table>'
        f'{score_note}{profile_note}{change}{charts}{frames}'
        f'<p><a class="back-to-top" href="#top">Back to top</a></p></section>'
    )


def write_json_report(path, metadata, results):
    labels = ("baseline", "candidate") if len(metadata["checkouts"]) == 2 else ("checkout",)
    cases = []
    for case, (runs, extra, _, profiles, comparison) in results:
        scores = list(map(percentile90, flatten_batches(score_batches(case, runs, extra))))
        entry = {
            "id": case["id"],
            "title": case["title"],
            "calls_per_execution": case["calls_per_execution"],
            "score_metric": case.get("score_metric", "execution_seconds"),
            "max_execution_seconds": case["max_execution_seconds"],
            "budget_statistic": case["budget_statistic"],
            "runs": {},
        }
        if comparison is not None:
            entry.update(comparison)
        for index, label in enumerate(labels):
            times = flatten_batches(runs)[index]
            budget_value = budget_score(case["budget_statistic"], times)
            entry["runs"][label] = {
                "sample_count": len(times),
                "score_p90": scores[index],
                "execution_seconds_p90": percentile90(times),
                "execution_seconds_p98": percentile98(times),
                "budget_status": budget_status(budget_value, case["max_execution_seconds"]),
                "additional_timings_p90_seconds": {
                    key: percentile90(flatten_batches(series)[index]) for key, series in extra.items()
                },
                **{
                    field + "_p90": {key: percentile90(series[index]) for key, series in metrics.items()}
                    for field, metrics in profiles.items() if metrics
                },
                **({"observations_max": {key: max(values[index]) for key, values in profiles["observations"].items()}}
                   if "observations" in profiles else {}),
            }
        cases.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"environment": metadata, "cases": cases}, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def write_report(path, metadata, results):
    generated_at = datetime.now().astimezone()
    labels = ["Baseline", "Candidate"] if len(metadata["checkouts"]) == 2 else ["Checkout"]
    heading = "Comparison" if len(labels) == 2 else "Single checkout"
    details = "".join(
        f'<li>{label}: <code>{escape(item["path"])}</code> · '
        f'<code>{escape(item["revision"] or "Git revision unavailable")}</code>'
        f'{" (local build inputs modified)" if item["modified_build_inputs"] else ""}</li>'
        for label, item in zip(labels, metadata["checkouts"])
    )
    same = ""
    if len(labels) == 2 and metadata["checkouts"][0]["path"] == metadata["checkouts"][1]["path"]:
        same = "<p>Same-checkout control. Observed differences characterize run-to-run variation.</p>"
    summary = summary_report(results, len(labels) == 2)
    sections = "".join(case_report(case, runs, labels) for case, runs in results)
    raw = json.dumps({
        "environment": metadata,
        "element_unit": "seconds",
        "cases": [
            {
                "manifest": case,
                "samples": dict(zip(labels, runs)),
                "additional_samples": {key: dict(zip(labels, values)) for key, values in extra.items()},
                **({"comparison": comparison} if comparison is not None else {}),
                **{
                    output: {key: dict(zip(labels, values)) for key, values in metrics.items()}
                    for output, metrics in profiles.items() if metrics or output == "allocation_counts"
                },
            }
            for case, (runs, extra, _, profiles, comparison) in results
        ],
    }, separators=(",", ":"))
    page = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Punk Runtime Performance · {heading}</title>
<style>
body {{ max-width: 65rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #172332; }}
h1, h2, h3, h4, h5 {{ line-height: 1.25; }} h5 {{ font-size: 1.15rem; }}
table {{ width: 100%; border-collapse: collapse; }} td, th {{ padding: .45rem .8rem; border-bottom: 1px solid #cbd3d9; text-align: left; }}
#summary tbody tr {{ cursor: pointer; }}
#summary {{ font-size: .92rem; }}
#summary a, .back-to-top {{ color: #155a70; }}
#summary a:visited, .back-to-top:visited {{ color: #574578; }}
#summary a:hover, #summary a:focus-visible, .back-to-top:hover, .back-to-top:focus-visible {{ color: #093f55; }}
#summary tbody tr:hover a, #summary tbody tr:focus-within a {{ text-decoration-thickness: .16em; }}
#summary th button {{ font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; }}
#summary th button::after {{ content: " ↕"; }}
#summary th[aria-sort="ascending"] button::after {{ content: " ↑"; }}
#summary th[aria-sort="descending"] button::after {{ content: " ↓"; }}
#summary tr.flagged {{ background: #fce8e8; }}
#summary tr.improved {{ background: #e6f4ea; }}
figure {{ margin: 1.2rem 0; }} svg {{ width: 100%; background: #f6f8fa; }} svg text {{ font-size: 12px; }}
figcaption span {{ margin-right: .7rem; }} pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
.frames {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 1rem; }}
.frames figure {{ margin: .25rem 0; }} .frames img {{ display: block; max-width: 100%; height: auto; image-rendering: pixelated; }}
h6 {{ font-size: 1rem; margin-bottom: .5rem; }}
</style></head><body><main>
<h1 id="top">Punk Runtime Performance · {heading}</h1><ul>{details}</ul>{same}
<p>{escape(metadata["compiler"])} · {escape(metadata["platform"])} · -O2
{ "· off-screen SDL software renderer for drawing" if metadata["drawing"] else "· headless" }
· {metadata.get("case_jobs", 1)} case worker(s)</p>
<p>Generated at <time datetime="{generated_at.isoformat(timespec="seconds")}">{escape(generated_at.strftime("%Y-%m-%d %H:%M:%S %Z"))}</time></p>
{'<p>Parallel sampling may increase timing variance. Use --jobs 1 for final regression checks.</p>'
 if metadata.get("case_jobs", 1) > 1 else ""}
{summary}{sections}<details><summary>Raw samples and run metadata (JSON)</summary><pre>{escape(raw)}</pre></details>
<script>
const summaryTable = document.querySelector("#summary");
const summaryBody = summaryTable.tBodies[0];
const headers = Array.from(summaryTable.tHead.rows[0].cells);
const collator = new Intl.Collator(undefined, {{ numeric: true }});
headers.forEach((header, column) => {{
    header.querySelector("button").addEventListener("click", () => {{
        const descending = header.getAttribute("aria-sort") === "ascending";
        headers.forEach(cell => cell.removeAttribute("aria-sort"));
        header.setAttribute("aria-sort", descending ? "descending" : "ascending");
        const direction = descending ? -1 : 1;
        const rows = Array.from(summaryBody.rows);
        rows.sort((left, right) => {{
            const a = left.cells[column];
            const b = right.cells[column];
            if (a.dataset.value !== undefined) {{
                // Keep elapsed times and dimensionless ratios in separate groups.
                return (Number(a.dataset.group) - Number(b.dataset.group)) ||
                    direction * (Number(a.dataset.value) - Number(b.dataset.value));
            }}
            return direction * collator.compare(a.textContent.trim(), b.textContent.trim());
        }});
        rows.forEach(row => summaryBody.appendChild(row));
    }});
}});
summaryBody.addEventListener("click", (event) => {{
    if (event.target.closest("a")) return;
    const row = event.target.closest("tr");
    if (row) window.location.hash = row.querySelector("a").hash;
}});
</script>
</main></body></html>
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")


def ordered_map(function, inputs, workers):
    if workers == 1:
        return list(map(function, inputs))
    # The workers mostly wait on independent build or sample subprocesses.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(function, inputs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkouts", type=Path, nargs="+", metavar="PUNK_DIR",
                        help="Punk source directory, with or without Git metadata")
    parser.add_argument("--compare", action="store_true", help="compare baseline and candidate in that order")
    parser.add_argument("--case", action="append", help="book section number, repeat to select multiple cases")
    parser.add_argument("--jobs", type=int, default=1, metavar="N",
                        help="measure up to N cases concurrently (default: 1)")
    parser.add_argument("--batches", type=int, metavar="N",
                        help="override the initial batch count per checkout for each selected case")
    parser.add_argument("--regression-limit", type=float, metavar="PERCENT",
                        help="compare against a p90 increase limit, adding pairs up to 200, 400 and 800 as needed")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--output", type=Path, default=Path("report.html"))
    output.add_argument("--json-output", type=Path, metavar="PATH",
                        help="write compact JSON results and skip screenshot capture")
    parser.add_argument("--c3c", default="c3c")
    parser.add_argument("--sdl-bindings", type=Path, help="use the same unpacked bindings for both builds")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if len(args.checkouts) != (2 if args.compare else 1):
        parser.error("--compare requires baseline and candidate directories; single mode requires one")
    if args.batches is not None and args.batches < 1:
        parser.error("--batches must be at least 1")
    if args.regression_limit is not None and (
        not args.compare or not math.isfinite(args.regression_limit) or args.regression_limit < 0
    ):
        parser.error("--regression-limit requires --compare and a finite nonnegative percentage")
    case_ids = args.case or [path.stem for path in (ROOT / "cases").glob("*.json")]
    if not case_ids or any(not re.fullmatch(r"\d+(?:\.\d+)+", case_id) for case_id in case_ids):
        parser.error("select a numeric book section such as 5.5.1")
    try:
        progress("Punk runtime benchmarks · " + ("comparison mode" if args.compare else "single mode"))
        checkouts = [path.resolve(strict=True) for path in args.checkouts]
        # A candidate may introduce the harness. Use that same harness for both builds.
        harness = checkouts[-1] / HARNESS
        if not harness.is_file():
            raise ValueError(f"engine harness missing at {harness}")
        compiler = shutil.which(args.c3c)
        if not compiler:
            raise ValueError(f"C3 compiler not found: {args.c3c}")
        compiler = str(Path(compiler).resolve())
        cases = [load_case(case_id) for case_id in sorted(set(case_ids), key=lambda x: tuple(map(int, x.split("."))))]
        if args.batches is not None:
            for case in cases:
                case["sampling"]["batches"] = args.batches
        case_jobs = min(args.jobs, len(cases))
        drawing = any("drawing" in case for case in cases)
        allocations = any(case.get(field) for case in cases for field, _, _ in PROFILE_SERIES.values())
        native_baseline = any(case.get("score_metric") in RATIO_SCORES for case in cases)
        native_calls = any(case.get("native_calls") for case in cases)
        native_workloads = any(case.get("native_workloads") for case in cases)
        metadata = {
            "checkouts": [source_metadata(path) for path in checkouts],
            "compiler": command([compiler, "--version"]).splitlines()[0],
            "platform": platform.platform(),
            "drawing": drawing,
            "case_jobs": case_jobs,
        }
        bindings = args.sdl_bindings.resolve() if args.sdl_bindings else checkouts[-1] / "lib/sdl3.c3l"
        with tempfile.TemporaryDirectory(prefix="punk-perf-") as directory:
            staging = Path(directory)
            labels = ("baseline", "candidate") if args.compare else ("Punk",)

            def build(index):
                label = labels[index]
                item = metadata["checkouts"][index]
                revision = item["revision"] or "Git revision unavailable"
                progress(f"Building {label} source at {item['path']} ({revision}, -O2)")
                build_args = [
                    sys.executable, str(harness), "build", "--checkout", item["path"],
                    "--work", str(staging / f"build-{index}"), "--c3c", compiler,
                    "--bindings", str(bindings),
                ]
                if drawing:
                    build_args.append("--drawing")
                if allocations:
                    build_args.append("--allocations")
                if native_baseline:
                    build_args.append("--native-baseline")
                if native_calls:
                    build_args.append("--native-calls")
                if native_workloads:
                    build_args.append("--native-workloads")
                executable = command(build_args, timeout=190)
                progress(f"  {label} build complete")
                return executable

            executables = ordered_map(build, range(len(checkouts)), len(checkouts))

            def measure_case(case):
                try:
                    result = measure(executables, harness, case, staging,
                                     capture_images=args.json_output is None, regression_limit=args.regression_limit)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    raise ValueError(f"case {case['id']}: {error}") from error
                return case, result

            progress(f"Measuring with {case_jobs} case worker(s)")
            results = ordered_map(measure_case, cases, case_jobs)
        path = args.json_output or args.output
        progress(f"Writing {'JSON' if args.json_output else 'HTML'} report to {path.resolve()}")
        writer = write_json_report if args.json_output else write_report
        writer(path, metadata, results)
        print(path.resolve())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Punk performance runner: {error}\n")


if __name__ == "__main__":
    main()
