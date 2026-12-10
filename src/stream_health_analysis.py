"""从会话记录生成可复核的离线事件与统计。"""

from collections import Counter
import hashlib
from itertools import groupby, pairwise
import json
import math
from pathlib import Path

import numpy as np


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "stream_health_v1.json"
RULE_VERSION = "stream-health-v1"
READ_FAILURES = {"grab_failed", "retrieve_failed", "invalid_frame"}
EVENT_FAILURES = READ_FAILURES | {"source_error"}
BREAKS = {"measurement_error", "interrupted"}
STATUSES = {"ok"} | EVENT_FAILURES | BREAKS


def _at_least(value, threshold, tol=1e-9):
    return value >= threshold - tol


def _exceeds(value, threshold, tol=1e-9):
    return value > threshold + tol


def _event(kind, first, last, **details):
    return {
        "type": kind, "start_seq": first["seq"], "end_seq": last["seq"],
        "start_t": first["t"], "end_t": last["t"],
        "frames": last["seq"] - first["seq"] + 1, **details,
    }


def _duration_events(rows, field, minimum, kind, interval, threshold, tol):
    def qualifies(row):
        return row["status"] == "ok" and row[field] is not None and row[field] >= minimum

    for qualifying, run in groupby(rows, qualifies):
        if qualifying:
            first = last = next(run)
            for last in run:
                pass
            duration = last["t"] - first["t"] + interval
            if _at_least(duration, threshold, tol):
                yield _event(kind, first, last, duration_s=duration)


def _gap_events(rows, threshold, tol):
    for barrier, segment in groupby(rows, lambda row: row["status"] in BREAKS):
        if barrier:
            continue
        ok_rows = (row for row in segment if row["status"] == "ok")
        intervals = ((a, b, b["t"] - a["t"]) for a, b in pairwise(ok_rows))
        for anomalous, run in groupby(intervals, lambda item: _exceeds(item[2], threshold, tol)):
            if anomalous:
                first, last, largest = next(run)
                count = 1
                for _, last, gap in run:
                    count += 1
                    largest = max(largest, gap)
                yield _event("delivery_gap", first, last, intervals=count, max_gap_s=largest)


def detect_events(rows, config, fps):
    interval = 1 / fps
    tol = config["time_tolerance_s"]
    events = []
    for failing, run in groupby(rows, lambda row: row["status"] in EVENT_FAILURES):
        if failing:
            failed = list(run)
            counts = Counter(row["status"] for row in failed)
            events.append(_event("read_failure", failed[0], failed[-1], count=len(failed),
                                 status_counts={key: counts[key] for key in EVENT_FAILURES}))
    events.extend(_gap_events(rows, config["gap_factor"] * interval, tol))
    for kind, field, minimum, required in (
        ("near_black", "dark_pct", config["dark_pct_min"], config["exposure_min_duration_s"]),
        ("over_bright", "bright_pct", config["bright_pct_min"], config["exposure_min_duration_s"]),
        ("content_stall", "identical_to_prev", True, config["stall_min_duration_s"]),
    ):
        events.extend(_duration_events(rows, field, minimum, kind, interval, required, tol))
    return sorted(events, key=lambda event: (event["start_seq"], event["type"]))


def _percentiles(values):
    if not values:
        return dict.fromkeys(("p50", "p95", "p99", "max"))
    p50, p95, p99 = np.percentile(values, [50, 95, 99], method="linear")
    return {"p50": float(p50), "p95": float(p95), "p99": float(p99), "max": max(values)}


def _statistics(rows):
    counts = Counter(row["status"] for row in rows)
    if counts.keys() - STATUSES:
        raise ValueError("记录中出现未知状态")
    ok = [row for row in rows if row["status"] == "ok"]
    span = ok[-1]["t"] - ok[0]["t"] if ok else 0
    return {
        "attempts": len(rows), "ok": len(ok),
        "status_counts": {status: counts[status] for status in STATUSES},
        "received_fps": (len(ok) - 1) / span if span > 0 else None,
        "ok_interval_s": _percentiles([b["t"] - a["t"] for a, b in pairwise(ok)]),
        "analysis_ms": _percentiles([row["analysis_ms"] for row in ok if row["analysis_ms"] is not None]),
        "read_ms": _percentiles([row["read_ms"] for row in rows if row["read_ms"] is not None]),
    }


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def analyze(directory, config_path=CONFIG_PATH):
    directory = Path(directory)
    config_bytes = Path(config_path).read_bytes()
    config = json.loads(config_bytes.decode("utf-8"))
    session = json.loads((directory / "session.json").read_text(encoding="utf-8"))
    if session["rule_version"] != RULE_VERSION or config["rule_version"] != RULE_VERSION:
        raise ValueError("规则版本不匹配")
    fps = session["expected_fps"]
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("会话 expected_fps 必须是有限正数")
    with (directory / "frames.jsonl").open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    if len(rows) != session["attempts"] or any(row["seq"] != i for i, row in enumerate(rows, 1)):
        raise ValueError("会话尝试数或逐行序号不一致")
    report = {
        "rule_version": RULE_VERSION, "source": session["source"],
        "stop_reason": session["stop_reason"], "config": config,
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "expected_fps": fps, "session_fps_override": fps != config["expected_fps"],
        "events": detect_events(rows, config, fps), "statistics": _statistics(rows),
        "interpretation": "收帧间隔只描述本机收到帧的时间。近黑、过亮与停滞均为候选现象，光照也会改变曝光。",
    }
    if session["source"]["kind"] == "replay":
        report["interpretation"] += "本会话为合成回放，所有注入的故障均为合成。"
    if not session.get("analysis_enabled", True):
        report["interpretation"] += "本会话没有开启画面分析。"
    payload = json_text(report)
    with (directory / "health_report.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
    return report
