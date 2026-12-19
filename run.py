#!/usr/bin/env python3
"""Run Punk runtime benchmarks and write a standalone HTML report."""

import argparse
from collections import Counter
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
METRICS = {
    ("ns_per_call", "mean"): "Mean time per call (ns)",
    ("execution_seconds", "p95"): "p95 execution time (ms)",
    ("control_seconds", "p95"): "p95 precomputed control (ms)",
    ("renderer_flush_seconds", "p95"): "p95 renderer submission and flush (ms)",
    ("presentation_seconds", "p95"): "p95 presentation (ms)",
}
EXTRA_TIMINGS = {
    "control_seconds": "Precomputed control",
    "renderer_flush_seconds": "Renderer submission and flush",
    "presentation_seconds": "Presentation",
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
    if (case["budget_statistic"] not in ("p95", "max") or
            not math.isfinite(case["max_execution_seconds"]) or case["max_execution_seconds"] <= 0):
        raise ValueError("a positive finite execution budget and p95 or max statistic are required")
    if not case["metrics"] or any(
        (metric["id"], metric["summary"]) not in METRICS for metric in case["metrics"]
    ):
        raise ValueError(f"unsupported metrics in {path}")
    if "drawing" in case:
        tolerance = case["drawing"]["diff_tolerance"]
        if type(tolerance) is not int or not 0 <= tolerance <= 255:
            raise ValueError(f"drawing diff tolerance must be an integer from 0 to 255 in {path}")
    return case


def measure(executables, harness, case, staging):
    sampling = case["sampling"]
    count = sampling["executions_per_batch"]
    batches = sampling["batches"]
    fixture = (ROOT / case["fixture"]).resolve()
    runs = [[] for _ in executables]
    extra = {
        metric["id"]: [[] for _ in executables]
        for metric in case["metrics"] if metric["id"] in EXTRA_TIMINGS
    }
    drawing = "drawing" in case
    screenshots = [None] * len(executables) if drawing else []
    unit = "batch pairs" if len(executables) == 2 else "batches"
    progress(f"Running {case['id']} {case['title']} ({batches} {unit}, {count} timed executions per batch)")
    for batch in range(batches):
        order = range(len(executables))
        if batch % 2:
            order = reversed(order)
        for index in order:
            args = [
                sys.executable, str(harness), "sample", "--executable", executables[index],
                "--fixture", str(fixture), "--warmup", str(sampling["warmup_executions"]),
                "--executions", str(count),
            ]
            screenshot = None
            if drawing:
                args.append("--drawing")
                if batch + 1 == batches:
                    screenshot = staging / f'{case["id"]}-{index}.bmp'
                    args.extend(["--screenshot", str(screenshot)])
            elif "control_seconds" in extra:
                args.append("--control")
            result = json.loads(command(args))
            if result["calls_per_execution"] != case["calls_per_execution"]:
                raise ValueError(f"invalid sample data for case {case['id']}, batch {batch + 1}")
            timings = [(runs[index], result["seconds"])]
            timings.extend((series[index], result["extra_seconds"][key]) for key, series in extra.items())
            for series, seconds in timings:
                if len(seconds) != count or any(not math.isfinite(x) or x <= 0 for x in seconds):
                    raise ValueError(f"invalid timing data for case {case['id']}, batch {batch + 1}")
                series.append(seconds)
            if screenshot is not None:
                screenshots[index] = read_sdl_bmp(screenshot)
        completed = batch + 1
        if completed == 1 or completed % 5 == 0 or completed == batches:
            progress(f"  {case['id']} completed {completed}/{batches} {unit}")
    return runs, extra, screenshots


def percentile95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def paired_change(runs):
    before, after = runs
    changes = [100 * (fmean(b) / fmean(a) - 1) for a, b in zip(before, after)]
    rng = random.Random(1)
    means = sorted(fmean(rng.choices(changes, k=len(changes))) for _ in range(5000))
    return fmean(changes), means[125], means[4874]


def cdf(series, labels, title, budget_ms=None):
    width, height = 720, 260
    left, right, top, bottom = 60, 690, 15, 210
    limit = max(budget_ms or 0, *(max(values) * 1000 for values in series)) * 1.05

    def point(x, cumulative):
        return f"{left + x / limit * (right - left):.2f},{bottom - cumulative * (bottom - top):.2f}"

    svg = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Empirical CDF of {escape(title)}">',
        f'<path d="M{left},{top} V{bottom} H{right}" fill="none" stroke="#495461"/>',
    ]
    for tick in range(5):
        fraction = tick / 4
        x = left + fraction * (right - left)
        y = bottom - fraction * (bottom - top)
        svg.append(f'<text x="{x:.2f}" y="230" text-anchor="middle">{limit * fraction:.3g}</text>')
        svg.append(f'<text x="52" y="{y + 4:.2f}" text-anchor="end">{fraction:.0%}</text>')
    budget_caption = ""
    if budget_ms is not None:
        budget_x = left + budget_ms / limit * (right - left)
        svg.append(f'<path d="M{budget_x:.2f},{top} V{bottom}" stroke="#626c73" stroke-dasharray="5 4"/>')
        budget_caption = f" · Dashed line marks the {budget_ms:g} ms budget."
    for values, label, color in zip(series, labels, COLORS):
        points = [point(0, 0)]
        seen = 0
        for seconds, count in sorted(Counter(values).items()):
            points.append(point(seconds * 1000, seen / len(values)))
            seen += count
            points.append(point(seconds * 1000, seen / len(values)))
        points.append(point(limit, 1))
        svg.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="{color}" stroke-width="2"><title>{label}</title></polyline>')
    svg.append('<text x="375" y="251" text-anchor="middle">Execution time (ms)</text></svg>')
    legend = "".join(
        f'<span style="color:{color}">{label} (n={len(values):,})</span> '
        for label, color, values in zip(labels, COLORS, series)
    )
    return f'<figure>{"".join(svg)}<figcaption>{escape(title)} · {legend}{budget_caption}</figcaption></figure>'


def flatten_batches(runs):
    return [[value for batch in run for value in batch] for run in runs]


def case_report(case, result, labels):
    runs, extra, screenshots = result
    series = flatten_batches(runs)
    extra_series = {key: flatten_batches(values) for key, values in extra.items()}
    title = "Script draw submission" if screenshots else "Execution time"
    budget = case["max_execution_seconds"]
    stat = case["budget_statistic"]
    headers = "".join(f"<th>{label}</th>" for label in labels)

    def row(label, values):
        return f'<tr><th scope="row">{label}</th>' + "".join(f"<td>{v}</td>" for v in values) + "</tr>"

    rows = []
    for metric in case["metrics"]:
        key = metric["id"], metric["summary"]
        label = METRICS[key]
        if key[0] == "ns_per_call":
            values = [f"{fmean(x) * 1e9 / case['calls_per_execution']:.2f}" for x in series]
        else:
            values = [f"{percentile95(x) * 1000:.4f}" for x in extra_series.get(key[0], series)]
            if key[0] == "execution_seconds" and screenshots:
                label = "p95 script draw submission (ms)"
        rows.append(row(label, values))
    budget_value = percentile95 if stat == "p95" else max
    rows.append(row(f"Budget ({stat} ≤ {budget * 1000:g} ms)", [
        f"{'PASS' if budget_value(x) <= budget else 'OVER'} ({budget_value(x) * 1000:.4f} ms)"
        for x in series
    ]))
    rows.append(row("Executions over budget", [
        f"{sum(value > budget for value in x):,} / {len(x):,}" for x in series
    ]))
    change = ""
    if len(runs) == 2:
        estimate, low, high = paired_change(runs)
        change = (
            f"<p>Mean paired runtime change <strong>{estimate:+.2f}%</strong> "
            f"(95% paired bootstrap interval {low:+.2f}% to {high:+.2f}%, "
            f"{len(runs[0])} process pairs). Negative favors the candidate.</p>"
        )
    groups = "".join(f"<h{level}>{escape(part)}</h{level}>" for level, part in enumerate(case["section_path"], 2))
    counts = case["sampling"]
    charts = cdf(series, labels, title, budget * 1000)
    charts += "".join(cdf(values, labels, EXTRA_TIMINGS[key]) for key, values in extra_series.items())
    frames = image_report(screenshots, labels, case["drawing"]["diff_tolerance"]) if screenshots else ""
    return (
        f'{groups}<section id="case-{case["id"]}"><h5>{case["id"]} {escape(case["title"])}</h5>'
        f'<p>{escape(case["purpose"])}</p><p>{case["calls_per_execution"]:,} calls per execution, '
        f'{counts["batches"]} processes per checkout, {counts["executions_per_batch"]} timed and '
        f'{counts["warmup_executions"]} discarded warmup executions per process.</p>'
        f'<table><thead><tr><th>Metric</th>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table>'
        f'{change}{charts}{frames}</section>'
    )


def write_report(path, metadata, results):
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
    sections = "".join(case_report(case, runs, labels) for case, runs in results)
    raw = json.dumps({
        "environment": metadata,
        "element_unit": "seconds",
        "cases": [
            {
                "manifest": case,
                "samples": dict(zip(labels, runs)),
                "additional_samples": {key: dict(zip(labels, values)) for key, values in extra.items()},
            }
            for case, (runs, extra, _) in results
        ],
    }, separators=(",", ":"))
    page = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Punk Runtime Performance · {heading}</title>
<style>
body {{ max-width: 65rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #172332; }}
h1, h2, h3, h4, h5 {{ line-height: 1.25; }} h5 {{ font-size: 1.15rem; }}
table {{ width: 100%; border-collapse: collapse; }} td, th {{ padding: .45rem .8rem; border-bottom: 1px solid #cbd3d9; text-align: left; }}
figure {{ margin: 1.2rem 0; }} svg {{ width: 100%; background: #f6f8fa; }} svg text {{ font-size: 12px; }}
figcaption span {{ margin-right: .7rem; }} pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
.frames {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 1rem; }}
.frames figure {{ margin: .25rem 0; }} .frames img {{ display: block; max-width: 100%; height: auto; image-rendering: pixelated; }}
h6 {{ font-size: 1rem; margin-bottom: .5rem; }}
</style></head><body><main>
<h1>Punk Runtime Performance · {heading}</h1><ul>{details}</ul>{same}
<p>{escape(metadata["compiler"])} · {escape(metadata["platform"])} · -O2
{ "· off-screen SDL software renderer for drawing" if metadata["drawing"] else "· headless" }</p>
{sections}<details><summary>Raw samples and run metadata (JSON)</summary><pre>{escape(raw)}</pre></details>
</main></body></html>
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkouts", type=Path, nargs="+", metavar="PUNK_DIR",
                        help="Punk source directory, with or without Git metadata")
    parser.add_argument("--compare", action="store_true", help="compare baseline and candidate in that order")
    parser.add_argument("--case", action="append", help="book section number, repeat to select multiple cases")
    parser.add_argument("--output", type=Path, default=Path("report.html"))
    parser.add_argument("--c3c", default="c3c")
    parser.add_argument("--sdl-bindings", type=Path, help="use the same unpacked bindings for both builds")
    args = parser.parse_args()
    if len(args.checkouts) != (2 if args.compare else 1):
        parser.error("--compare requires baseline and candidate directories; single mode requires one")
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
        drawing = any("drawing" in case for case in cases)
        metadata = {
            "checkouts": [source_metadata(path) for path in checkouts],
            "compiler": command([compiler, "--version"]).splitlines()[0],
            "platform": platform.platform(),
            "drawing": drawing,
        }
        bindings = args.sdl_bindings.resolve() if args.sdl_bindings else checkouts[-1] / "lib/sdl3.c3l"
        with tempfile.TemporaryDirectory(prefix="punk-perf-") as staging:
            executables = []
            labels = ("baseline", "candidate") if args.compare else ("Punk",)
            for index, (label, item) in enumerate(zip(labels, metadata["checkouts"])):
                revision = item["revision"] or "Git revision unavailable"
                progress(f"Building {label} source at {item['path']} ({revision}, -O2)")
                build_args = [
                    sys.executable, str(harness), "build", "--checkout", item["path"],
                    "--work", str(Path(staging) / f"build-{index}"), "--c3c", compiler,
                    "--bindings", str(bindings),
                ]
                if drawing:
                    build_args.append("--drawing")
                executables.append(command(build_args, timeout=190))
                progress(f"  {label} build complete")
            results = [(case, measure(executables, harness, case, Path(staging))) for case in cases]
        progress(f"Writing HTML report to {args.output.resolve()}")
        write_report(args.output, metadata, results)
        print(args.output.resolve())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Punk performance runner: {error}\n")


if __name__ == "__main__":
    main()
