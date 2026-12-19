"""
Summarize per-stage timing metrics from an Ubuntu autonomous agent JSONL audit trace.

Usage:
    python scripts/summarize_step_timing.py logs/ubuntu_agent_audit.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any, Dict, Iterable, List, Optional

TIMING_PHASES = (
    "capture",
    "ocr",
    "som",
    "plan",
    "execute",
    "settle",
    "verify",
    "total_ms",
    "load_duration_ms",
    "total_duration_ms",
)


def _percentile(sorted_vals: List[float], pct: float) -> float:
    """Computes linear-interpolation percentile on a non-empty sorted list."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (n - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def summarize_timing_records(records: Iterable[Dict[str, Any]], *, path: str = "") -> Dict[str, Any]:
    """Aggregates per-phase timing stats (count, avg, p95, min, max) from parsed JSONL records."""
    values_by_phase: Dict[str, List[float]] = {phase: [] for phase in TIMING_PHASES}
    total_records = 0
    timed_records = 0

    for rec in records:
        if not isinstance(rec, dict):
            continue
        total_records += 1
        timing = rec.get("timing")
        if not isinstance(timing, dict):
            continue
        timed_records += 1
        for phase in TIMING_PHASES:
            val = timing.get(phase)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                values_by_phase[phase].append(float(val))

    phases_summary: Dict[str, Dict[str, Any]] = {}
    for phase in TIMING_PHASES:
        vals = sorted(values_by_phase[phase])
        if not vals:
            continue
        cnt = len(vals)
        avg_val = round(sum(vals) / cnt, 2)
        p95_val = round(_percentile(vals, 95.0), 2)
        phases_summary[phase] = {
            "count": cnt,
            "avg": avg_val,
            "p95": p95_val,
            "avg_ms": avg_val,
            "p95_ms": p95_val,
            "min_ms": round(vals[0], 2),
            "max_ms": round(vals[-1], 2),
        }

    return {
        "path": str(path),
        "total_records": total_records,
        "timed_records": timed_records,
        "phases": phases_summary,
    }


def summarize_timing_file(path: os.PathLike[str] | str) -> Dict[str, Any]:
    """Reads a JSONL audit log file (ignoring blank/malformed lines) and returns timing stats."""
    path_str = os.fspath(path)
    records: List[Dict[str, Any]] = []
    malformed_lines = 0
    total_lines = 0

    with open(path_str, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                parsed = json.loads(line)
            except Exception:
                malformed_lines += 1
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
            else:
                malformed_lines += 1

    summary = summarize_timing_records(records, path=path_str)
    summary["total_lines"] = total_lines
    summary["malformed_lines"] = malformed_lines
    return summary


def format_timing_summary(summary: Dict[str, Any]) -> str:
    """Formats timing summary stats as a human-readable stdout table."""
    timed = int(summary.get("timed_records") or 0)
    path_str = summary.get("path") or "<stream>"
    if timed <= 0 or not summary.get("phases"):
        return f"No timed step records found in {path_str} (records={summary.get('total_records', 0)})."

    lines = [
        f"Step Timing Summary: {path_str} (timed_records={timed})",
        f"{'Phase':<20} {'Count':>7} {'Avg (ms)':>12} {'P95 (ms)':>12} {'Min (ms)':>12} {'Max (ms)':>12}",
        "-" * 79,
    ]
    phases: Dict[str, Dict[str, Any]] = summary.get("phases") or {}
    for phase in TIMING_PHASES:
        st = phases.get(phase)
        if not st:
            continue
        lines.append(
            f"{phase:<20} {st['count']:>7d} {st['avg_ms']:>12.2f} {st['p95_ms']:>12.2f} "
            f"{st['min_ms']:>12.2f} {st['max_ms']:>12.2f}"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Summarize per-stage step timing (avg and p95 in ms) from a Libra Ubuntu agent audit JSONL file."
    )
    parser.add_argument(
        "path",
        help="Path to the JSONL audit log file (e.g., logs/ubuntu_agent_audit.jsonl)",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not os.path.isfile(args.path):
        print(f"Error: file not found: {args.path}", file=sys.stderr)
        return 1
    summary = summarize_timing_file(args.path)
    print(format_timing_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
