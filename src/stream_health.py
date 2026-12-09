"""摄像头稳定性的逐帧记录、合成回放与离线分析入口。"""

import argparse
import json
import math
from pathlib import Path
import sys
import time

import cv2
import numpy as np

from . import analysis_config, metrics
from .capture_task import _runtime_versions, _utc_now_iso
from .stream_health_analysis import READ_FAILURES, RULE_VERSION, analyze, json_text
from .stream_health_sources import CameraSource, ReplaySource, SCENARIOS


MEASUREMENTS = ("width", "height", "mean_luma", "dark_pct", "bright_pct",
                "identical_to_prev", "analysis_ms")


def _measure(frame, previous):
    start = time.perf_counter()
    gray = metrics._to_grayscale(frame)
    luma = metrics.calculate_mean_brightness(gray)
    dark, bright = metrics.calculate_exposure_ratios(
        gray, analysis_config.DARK_THRESHOLD, analysis_config.BRIGHT_THRESHOLD,
    )
    identical = previous is not None and np.array_equal(previous, frame)
    return {
        "height": frame.shape[0], "width": frame.shape[1], "mean_luma": luma,
        "dark_pct": dark, "bright_pct": bright, "identical_to_prev": identical,
        "analysis_ms": (time.perf_counter() - start) * 1000,
    }


def _attempt(row, source, clock, origin, previous):
    start = time.perf_counter()
    try:
        result = source.read_detailed()
    except Exception as error:  # noqa: BLE001 -- 任一普通读取异常都要保留类型和原文。
        row.update(status="source_error", error_type=type(error).__name__, error_message=str(error))
        return previous
    if result is None:
        row["status"] = "source_exhausted"
        return previous
    row["read_ms"] = (time.perf_counter() - start) * 1000
    row["grab_ok"], row["retrieve_ok"], frame, row["retrieve_array_nonempty"] = result
    row["t"] = clock() - origin
    if not row["grab_ok"]:
        row["status"] = "grab_failed"
    elif not row["retrieve_ok"]:
        row["status"] = "retrieve_failed"
    elif not (isinstance(frame, np.ndarray) and frame.dtype == np.uint8 and frame.size
              and frame.ndim == 3 and frame.shape[2] == 3):
        row["status"] = "invalid_frame"
    else:
        try:
            measurements = _measure(frame, previous)
            previous = frame.copy()
        except Exception as error:  # noqa: BLE001 -- 指标异常必须归档后停止。
            row.update(status="measurement_error", error_type=type(error).__name__,
                       error_message=str(error))
        else:
            row.update(status="ok", **measurements)
    return previous


def _write_row(stream, row):
    line = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    stream.write(line.encode("utf-8"))


def _record_rows(stream, session, source, clock, duration, limit):
    origin = clock()
    previous = None
    failures = 0
    while True:
        elapsed = clock() - origin
        if duration is not None and elapsed >= duration:
            return "duration_reached"
        row = dict.fromkeys(("t", "read_ms", "grab_ok", "retrieve_ok", "retrieve_array_nonempty",
                             *MEASUREMENTS))
        row["seq"] = session["attempts"] + 1
        offset = stream.tell()
        try:
            previous = _attempt(row, source, clock, origin, previous)
            status = row["status"]
            if status == "source_exhausted":
                return status
            _write_row(stream, row)
            session["attempts"] = row["seq"]
        except KeyboardInterrupt:
            # 若恰在写本行时中断，先回到本行起点，保留所有先前完整行。
            stream.seek(offset)
            stream.truncate()
            row.pop("error_message", None)
            row.pop("error_type", None)
            row.update(dict.fromkeys(MEASUREMENTS))
            row["status"] = "interrupted"
            _write_row(stream, row)
            session["attempts"] = row["seq"]
            return "interrupted"
        if status in {"source_error", "measurement_error"}:
            return status
        failures = failures + 1 if status in READ_FAILURES else 0
        if failures >= limit:
            return "consecutive_read_failures"


def record(directory, source_factory, description, *, duration=None, expected_fps=30.0,
           max_consecutive_failures=30, clock=None):
    """独占新目录后才构造数据源。工厂和时钟可用于离线测试。"""
    if duration is not None and not 1 <= duration <= 3600:
        raise ValueError("录制时长须在 1 到 3600 秒之间")
    if not math.isfinite(expected_fps) or expected_fps <= 0 or max_consecutive_failures < 1:
        raise ValueError("预期帧率须为有限正数，连续失败上限须为正整数")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    session = {
        "rule_version": RULE_VERSION, "source": dict(description), "expected_fps": expected_fps,
        "attempts": 0, "runtime_versions": _runtime_versions(), "started_utc": _utc_now_iso(),
    }
    source = None
    try:
        with (directory / "frames.jsonl").open("xb") as stream:
            source = source_factory()
            if description["kind"] == "camera":
                opened = source.is_opened()
                session["source"].update(requested_backend=source.requested_backend,
                                         backend=source.backend_name() if opened else None)
            else:
                opened = True
            if not opened:
                reason = "open_failed"
            else:
                if clock is None:
                    clock = getattr(source, "clock", time.monotonic)
                reason = _record_rows(stream, session, source, clock, duration, max_consecutive_failures)
    except KeyboardInterrupt:
        reason = "interrupted"
    finally:
        if source is not None:
            source.release()
    session["stop_reason"] = reason
    temp = directory / "session.json.tmp"
    with temp.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json_text(session))
    temp.replace(directory / "session.json")
    return session


def main(argv=None):
    parser = argparse.ArgumentParser(description="逐帧记录与离线稳定性诊断")
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser("replay", help="记录合成场景")
    replay.add_argument("scene", choices=SCENARIOS)
    replay.add_argument("directory", type=Path)
    offline = commands.add_parser("analyze", help="生成离线报告")
    offline.add_argument("directory", type=Path)
    camera = commands.add_parser("record", help="记录摄像头")
    camera.add_argument("--camera", type=int, required=True)
    camera.add_argument("--duration", type=float, required=True)
    camera.add_argument("--expected-fps", type=float, default=30.0)
    camera.add_argument("--max-consecutive-failures", type=int, default=30)
    camera.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "analyze":
            report = analyze(args.directory)
            stats = report["statistics"]
            print(f"事件={len(report['events'])} 尝试={stats['attempts']} "
                  f"ok={stats['ok']} 收帧速率={stats['received_fps']} fps")
            return int(bool(report["events"]))
        if args.command == "replay":
            session = record(args.directory, lambda: ReplaySource(args.scene),
                             {"kind": "replay", "suite": "faults-v1", "scene": args.scene})
        else:
            session = record(args.directory, lambda: CameraSource(args.camera),
                             {"kind": "camera", "camera": args.camera},
                             duration=args.duration, expected_fps=args.expected_fps,
                             max_consecutive_failures=args.max_consecutive_failures)
        print(f"停止原因={session['stop_reason']} 尝试={session['attempts']}")
        return 2 if session["stop_reason"] in {"open_failed", "source_error", "measurement_error"} else 0
    except (OSError, ValueError, KeyError, TypeError, cv2.error) as error:
        print(f"运行错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
