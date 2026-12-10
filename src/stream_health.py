"""摄像头稳定性的逐帧记录、合成回放与离线分析入口。"""

import argparse
from concurrent.futures import Future
from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
from queue import Full, Queue
import sys
from threading import Event, Lock, Thread
import time

import cv2
import numpy as np

from . import analysis_config, metrics
from .capture_task import _runtime_versions, _utc_now_iso
from .stream_health_analysis import CONFIG_PATH, READ_FAILURES, RULE_VERSION, _exceeds, analyze, json_text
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


class _Evidence:
    """One producer owns trigger state. Only the worker encodes and writes images."""

    def __init__(self, directory, fps, cap, queue_size):
        self.directory = directory
        self.config = json.loads(CONFIG_PATH.read_bytes())
        self.gap = self.config["gap_factor"] * (1 / fps)
        self.cap = cap
        self.queue = Queue(maxsize=queue_size)
        self.closed = Event()
        self.thread = Thread(target=self._drain, name="stream-health-evidence", daemon=True)
        self.lock = Lock()
        self.accepted = self.written = self.dropped = self.skipped = self.errors = 0
        self.last_trigger = {}
        self.previous_seq = self.previous_t = None
        self.pending_after = []
        self.row_written = None

    def _save(self, seq, kind, role, source_seq, frame):
        file = f"evidence/{seq:06d}_{kind}_{role}.png"
        ok, encoded = cv2.imencode(".png", frame)
        if not ok:
            raise OSError("PNG 编码失败")
        digest = hashlib.sha256(encoded).hexdigest()
        path = self.directory / file
        path.parent.mkdir(exist_ok=True)
        entry = {"seq": seq, "type": kind, "role": role, "file": file, "sha256": digest,
                 "source_seq": source_seq}
        png = path.open("xb")
        try:
            with png:
                png.write(encoded)
            with (self.directory / "evidence.jsonl").open("ab") as stream:
                offset = stream.tell()
                try:
                    _write_row(stream, entry)
                except Exception:
                    stream.truncate(offset)
                    raise
        except Exception:
            path.unlink()  # Only the file exclusively created for this job.
            raise

    def _drain(self):
        while not self.closed.is_set() or not self.queue.empty():
            job = self.queue.get()
            if job is None:
                break
            row_written, item = job
            if not row_written.result():
                continue  # The producer rolled back this row. Its evidence has no source record.
            try:
                self._save(*item)
            except Exception:  # noqa: BLE001 -- count each failed file and drain subsequent jobs.
                with self.lock:
                    self.errors += 1
            else:
                with self.lock:
                    self.written += 1

    def finish(self, session):
        self.closed.set()
        try:
            self.queue.put_nowait(None)
        except Full:
            pass  # The worker is already awake and observes closed after the last job.
        self.thread.join(timeout=10)
        with self.lock:
            session.update(evidence_written=self.written, evidence_errors=self.errors,
                           evidence_dropped=self.dropped, evidence_skipped_cap=self.skipped,
                           evidence_thread_finished=not self.thread.is_alive())

    def _enqueue(self, seq, kind, role, source_seq, frame):
        if self.accepted - self.errors >= self.cap:
            self.skipped += 1
            return 0.0
        start = time.perf_counter()
        # Only this thread produces jobs, so a free slot cannot be taken by another producer.
        if self.queue.full():
            self.dropped += 1
            return 0.0
        if self.row_written is None:
            self.row_written = Future()
        self.queue.put_nowait((self.row_written, (seq, kind, role, source_seq, frame.copy())))
        self.accepted += 1
        return (time.perf_counter() - start) * 1000

    def finish_row(self, written):
        if self.row_written is not None:
            self.row_written.set_result(written)
            self.row_written = None

    def observe(self, row, previous, frame):
        seq, t = row["seq"], row["t"]
        kinds = []
        total_ms = 0.0
        if row["status"] == "ok":
            for trigger_seq in self.pending_after:
                total_ms += self._enqueue(trigger_seq, "read_failure", "after", seq, frame)
            self.pending_after.clear()
            if row["dark_pct"] >= self.config["dark_pct_min"]:
                kinds.append("near_black")
            if row["bright_pct"] >= self.config["bright_pct_min"]:
                kinds.append("over_bright")
            if row["identical_to_prev"]:
                kinds.append("content_stall")
            if self.previous_t is not None and _exceeds(
                t - self.previous_t, self.gap, self.config["time_tolerance_s"],
            ):
                kinds.append("delivery_gap")
        elif row["status"] in READ_FAILURES:
            kinds.append("read_failure")
        for kind in kinds:
            if kind in self.last_trigger and t - self.last_trigger[kind] < 1.0:
                continue
            self.last_trigger[kind] = t
            if previous is not None:
                total_ms += self._enqueue(seq, kind, "before", self.previous_seq, previous)
            if kind == "read_failure":
                self.pending_after.append(seq)
            else:
                total_ms += self._enqueue(seq, kind, "at", seq, frame)
        if row["status"] == "ok":
            self.previous_t, self.previous_seq = t, seq
        return total_ms


def _attempt(row, source, clock, origin, previous, analysis_enabled):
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
    elif not analysis_enabled:
        row.update(status="ok", height=frame.shape[0], width=frame.shape[1])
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
    stream.flush()


def _record_rows(stream, session, source, clock, duration, limit, evidence):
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
        row["evidence_ms"] = 0.0 if session["analysis_enabled"] else None
        offset = stream.tell()
        written = False
        try:
            current = _attempt(row, source, clock, origin, previous, session["analysis_enabled"])
            status = row["status"]
            if status == "source_exhausted":
                return status
            if evidence is not None:
                row["evidence_ms"] = evidence.observe(row, previous, current)
            previous = current
            _write_row(stream, row)
            session["attempts"] = row["seq"]
            written = True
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
        except Exception:
            stream.seek(offset)
            stream.truncate()
            raise
        finally:
            if evidence is not None:
                evidence.finish_row(written)
        if status in {"source_error", "measurement_error"}:
            return status
        failures = failures + 1 if status in READ_FAILURES else 0
        if failures >= limit:
            return "consecutive_read_failures"


def record(directory, source_factory, description, *, duration=None, expected_fps=30.0,
           max_consecutive_failures=30, clock=None, analysis_enabled=True,
           evidence_enabled=True, evidence_cap=200, evidence_queue_size=64):
    """独占新目录后才构造数据源。工厂和时钟可用于离线测试。"""
    if duration is not None and not 1 <= duration <= 3600:
        raise ValueError("录制时长须在 1 到 3600 秒之间")
    if not math.isfinite(expected_fps) or expected_fps <= 0 or max_consecutive_failures < 1:
        raise ValueError("预期帧率须为有限正数，连续失败上限须为正整数")
    if evidence_cap < 0 or evidence_queue_size < 1:
        raise ValueError("证据上限须非负，队列容量须为正")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    use_source_clock = clock is None
    if use_source_clock:
        clock = time.perf_counter
        info = time.get_clock_info("perf_counter")
        clock_info = {"name": "perf_counter", "resolution_s": info.resolution,
                      "implementation": info.implementation}
    else:
        clock_info = {"name": "injected"}
    session = {
        "clock": clock_info,
        "rule_version": RULE_VERSION, "expected_fps": expected_fps, "attempts": 0,
        "analysis_enabled": analysis_enabled, "evidence_enabled": analysis_enabled and evidence_enabled,
        "evidence_rule_version": "evidence-v1", "evidence_thread_finished": None,
        "evidence_written": 0, "evidence_errors": 0, "evidence_dropped": 0, "evidence_skipped_cap": 0,
    }
    try:
        session.update(source=dict(description), runtime_versions=_runtime_versions(),
                       started_utc=_utc_now_iso())
        with ExitStack() as cleanup, (directory / "frames.jsonl").open("xb") as stream:
            source = source_factory()
            cleanup.callback(source.release)
            if use_source_clock:
                source_clock = getattr(source, "clock", None)
                if source_clock is not None:
                    clock = source_clock
                    session["clock"] = {"name": "replay_virtual" if description["kind"] == "replay"
                                        else "injected"}
            if description["kind"] == "camera":
                opened = source.is_opened()
                session["source"].update(requested_backend=source.requested_backend,
                                         backend=source.backend_name() if opened else None)
            else:
                opened = True
            if not opened:
                reason = "open_failed"
            else:
                evidence = None
                if session["evidence_enabled"]:
                    evidence = _Evidence(directory, expected_fps, evidence_cap, evidence_queue_size)
                    evidence.thread.start()
                    cleanup.callback(evidence.finish, session)
                reason = _record_rows(stream, session, source, clock, duration,
                                      max_consecutive_failures, evidence)
    except KeyboardInterrupt:
        reason = "interrupted"
    except Exception as error:  # noqa: BLE001 -- preserve unexpected acquisition or cleanup errors.
        reason = "internal_error"
        session.update(error_type=type(error).__name__, error_message=str(error))
    session["stop_reason"] = reason
    temp = directory / "session.json.tmp"
    final = directory / "session.json"
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(json_text(session))
        temp.replace(final)
    except Exception as error:  # noqa: BLE001 -- preserve a failed publish in the final session.
        # A failed temporary-file publish can still leave the final name available.
        session.update(stop_reason="internal_error", error_type=type(error).__name__,
                       error_message=str(error))
        with final.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(session, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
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
    for command in (camera, replay):
        command.add_argument("--no-analysis", dest="analysis_enabled", action="store_false")
        command.add_argument("--no-evidence", dest="evidence_enabled", action="store_false")
    args = parser.parse_args(argv)
    try:
        if args.command == "analyze":
            report = analyze(args.directory)
            stats = report["statistics"]
            fps = stats["received_fps"]
            fps_text = "无" if fps is None else f"{fps:.3f} fps"
            print(f"事件={len(report['events'])} 尝试={stats['attempts']} "
                  f"ok={stats['ok']} 收帧速率={fps_text}")
            return int(bool(report["events"]))
        if args.command == "replay":
            session = record(args.directory, lambda: ReplaySource(args.scene),
                             {"kind": "replay", "suite": "faults-v1", "scene": args.scene},
                             analysis_enabled=args.analysis_enabled, evidence_enabled=args.evidence_enabled)
        else:
            session = record(args.directory, lambda: CameraSource(args.camera),
                             {"kind": "camera", "camera": args.camera},
                             duration=args.duration, expected_fps=args.expected_fps,
                             max_consecutive_failures=args.max_consecutive_failures,
                             analysis_enabled=args.analysis_enabled, evidence_enabled=args.evidence_enabled)
        print(f"停止原因={session['stop_reason']} 尝试={session['attempts']}")
        return 2 if session["stop_reason"] in {
            "open_failed", "source_error", "measurement_error", "internal_error",
        } else 0
    except (OSError, ValueError, KeyError, TypeError, cv2.error) as error:
        print(f"运行错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
