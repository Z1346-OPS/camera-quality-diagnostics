"""逐帧证据、合成故障时间表和命令行契约。"""

import hashlib
import json
from itertools import pairwise
import shutil

import cv2
import numpy as np
import pytest

from src import stream_health as health
from src.stream_health_analysis import CONFIG_PATH, _at_least, _exceeds, detect_events


# 逐场景手算。每项依次是类型、首末序号、区间行数、附加计数或秒数。
CASES = [
    ("normal-moving", 600, "source_exhausted", []),
    ("normal-static", 600, "source_exhausted", []),
    ("near-black", 600, "source_exhausted", [("near_black", 151, 210, 60, 2.0)]),
    ("over-bright", 600, "source_exhausted", [("over_bright", 301, 345, 45, 1.5)]),
    ("stall", 600, "source_exhausted", [
        ("content_stall", 101, 115, 15, 0.5), ("content_stall", 251, 280, 30, 1.0),
        ("content_stall", 401, 460, 60, 2.0),
    ]),
    ("frame-drop", 589, "source_exhausted", [("delivery_gap", 200, 201, 2, 1, 0.3666666666666667)]),
    ("slow-delivery", 454, "source_exhausted", [("delivery_gap", 300, 305, 6, 5, 1.0333333333333334)]),
    ("read-failure", 600, "source_exhausted", [
        ("read_failure", 121, 121, 1, 1), ("delivery_gap", 300, 311, 12, 1, 0.3666666666666667),
        ("read_failure", 301, 310, 10, 10),
    ]),
    ("failure-stop", 230, "consecutive_read_failures", [("read_failure", 201, 230, 30, 30)]),
]


def load_rows(directory):
    raw = (directory / "frames.jsonl").read_bytes()
    assert b"\r" not in raw
    assert not raw or raw.endswith(b"\n")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def load_session(directory):
    return json.loads((directory / "session.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("scene", "attempts", "reason", "expected"), CASES)
def test_complete_synthetic_sessions(tmp_path, scene, attempts, reason, expected):
    directory = tmp_path / scene
    assert health.main(["replay", scene, str(directory)]) == 0
    rows = load_rows(directory)
    session = load_session(directory)
    assert [r["seq"] for r in rows] == list(range(1, attempts + 1))
    assert session["attempts"] == attempts and session["stop_reason"] == reason
    assert health.main(["analyze", str(directory)]) == int(bool(expected))
    report = json.loads((directory / "health_report.json").read_text(encoding="utf-8"))
    assert "合成" in report["interpretation"]
    assert report["config_sha256"] == hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest()
    assert report["config"] == json.loads(CONFIG_PATH.read_bytes())
    for event, literal in zip(report["events"], expected, strict=True):
        kind, first, last, frames, detail, *extra = literal
        assert (event["type"], event["start_seq"], event["end_seq"], event["frames"]) == (
            kind, first, last, frames,
        )
        assert (event["start_t"], event["end_t"]) == (rows[first - 1]["t"], rows[last - 1]["t"])
        if kind == "delivery_gap":
            assert event["intervals"] == detail
            assert event["max_gap_s"] == pytest.approx(extra[0], rel=1e-9)
        elif kind == "read_failure":
            assert event["count"] == detail
            key = "retrieve_failed" if scene == "read-failure" and first == 121 else "grab_failed"
            assert {k: v for k, v in event["status_counts"].items() if v} == {key: detail}
        else:
            assert event["duration_s"] == pytest.approx(detail, rel=1e-9)

    # 时间表独立于生成器；同时逐行核对短注入和全部正常帧。
    slots = list(range(attempts))
    if scene == "frame-drop":
        slots = [k for k in range(600) if k not in range(200, 210) and k != 400]
    if scene == "slow-delivery":
        slots = [*range(300), 330, 360, 390, 420, 450, *range(451, 600)]
    for slot, row in zip(slots, rows, strict=True):
        assert row["t"] == pytest.approx(slot / 30, rel=1e-9)
        assert row["read_ms"] >= 0
        if scene == "read-failure" and slot == 120:
            assert row["status"] == "retrieve_failed" and row["retrieve_array_nonempty"] is True
            continue
        if (scene == "read-failure" and 300 <= slot <= 309) or (scene == "failure-stop" and slot >= 200):
            assert row["status"] == "grab_failed"
            continue
        assert row["status"] == "ok" and (row["width"], row["height"]) == (640, 480)
        assert row["analysis_ms"] >= 0
        if scene == "near-black" and (150 <= slot <= 209 or 360 <= slot <= 374):
            assert row["dark_pct"] >= 95
        elif scene == "over-bright" and 300 <= slot <= 344:
            assert row["bright_pct"] >= 95
        else:
            assert max(row["dark_pct"], row["bright_pct"]) < 50
        stall = scene == "stall" and (
            100 <= slot <= 114 or 250 <= slot <= 279 or 400 <= slot <= 459 or 520 <= slot <= 525
        )
        assert row["identical_to_prev"] is stall
    stats = report["statistics"]
    ok = [row for row in rows if row["status"] == "ok"]
    assert stats["attempts"] == attempts and stats["ok"] == len(ok)
    if scene == "normal-moving":
        assert stats["received_fps"] == pytest.approx(30.0, rel=1e-9)
    for name, values in [
        ("ok_interval_s", [b["t"] - a["t"] for a, b in pairwise(ok)]),
        ("read_ms", [r["read_ms"] for r in rows]),
        ("analysis_ms", [r["analysis_ms"] for r in ok]),
    ]:
        assert stats[name] == pytest.approx(dict(zip(
            ("p50", "p95", "p99", "max"), np.percentile(values, [50, 95, 99, 100], method="linear"),
        )), rel=1e-9)


def test_reproducible_replay_and_analysis(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for directory in (a, b):
        assert health.main(["replay", "failure-stop", str(directory)]) == 0
    for left, right in zip(load_rows(a), load_rows(b), strict=True):
        for key in ("read_ms", "analysis_ms"):
            del left[key], right[key]
        assert left == right
    # 第二次分析读取完全相同的会话字节，分别写入两个新文件。
    duplicate = tmp_path / "duplicate"
    duplicate.mkdir()
    for name in ("frames.jsonl", "session.json"):
        shutil.copyfile(a / name, duplicate / name)
    for directory in (a, duplicate):
        health.analyze(directory)
    assert (a / "health_report.json").read_bytes() == (duplicate / "health_report.json").read_bytes()
    before = {p.name: p.read_bytes() for p in a.iterdir()}
    assert health.main(["replay", "failure-stop", str(a)]) == 2
    assert health.main(["analyze", str(a)]) == 2
    assert {p.name: p.read_bytes() for p in a.iterdir()} == before


CFG = json.loads(CONFIG_PATH.read_bytes())


def event_row(seq, t, status="ok", **fields):
    return {"seq": seq, "t": t, "status": status, "dark_pct": 0, "bright_pct": 0,
            "identical_to_prev": False, **fields}


def test_time_comparators():
    assert _at_least(1 - 1e-9, 1) and not _at_least(1 - 1.01e-9, 1)
    assert not _exceeds(0.1 + 1e-9, 0.1) and _exceeds(0.1 + 1.01e-9, 0.1)


@pytest.mark.parametrize(("count", "field", "kind", "threshold"), [
    (30, "dark_pct", "near_black", 1.0), (30, "bright_pct", "over_bright", 1.0),
    (12, "identical_to_prev", "content_stall", 0.4),
])
@pytest.mark.parametrize("shorter", [False, True])
def test_duration_boundaries(count, field, kind, threshold, shorter):
    rows = [event_row(i + 1, (i + 7) / 30, **{field: True if count == 12 else 95})
            for i in range(count)]
    assert rows[-1]["t"] - rows[0]["t"] + 1 / 30 < threshold
    if shorter:
        rows[-1]["t"] -= 1e-6
    events = detect_events(rows, CFG, 30)
    assert [event["type"] for event in events] == ([] if shorter else [kind])
    if events:
        assert events[0]["duration_s"] == pytest.approx(threshold, rel=1e-9)


@pytest.mark.parametrize(("gap", "expected"), [(0.1, []), (0.100001, ["delivery_gap"])])
def test_gap_boundaries(gap, expected):
    rows = [event_row(1, 0), event_row(2, gap)]
    assert [e["type"] for e in detect_events(rows, CFG, 30)] == expected


@pytest.mark.parametrize("barrier", ["interrupted", "measurement_error"])
def test_terminal_status_breaks_segments(barrier):
    rows = [event_row(i + 1, i / 30, dark_pct=100, identical_to_prev=True) for i in range(11)]
    rows.append(event_row(12, 0.5, barrier))
    rows.extend(event_row(i + 13, 1 + i / 30, dark_pct=100, identical_to_prev=True) for i in range(11))
    assert detect_events(rows, CFG, 30) == []


FRAME = np.full((4, 6, 3), 100, dtype=np.uint8)
OK = (True, True, FRAME, True)
FAIL = (False, None, None, None)


class ScriptedSource:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.released = False

    def read_detailed(self):
        step = next(self.steps, None)
        if isinstance(step, BaseException):
            raise step
        return step

    def release(self):
        self.released = True


@pytest.mark.parametrize(("steps", "reason", "statuses", "fail_count"), [
    ([ValueError("首读异常")], "source_error", ["source_error"], 1),
    ([OK, FAIL, ValueError("读取异常")], "source_error", ["ok", "grab_failed", "source_error"], 2),
    ([OK, OK], "measurement_error", ["ok", "measurement_error"], 0),
    ([OK, KeyboardInterrupt()], "interrupted", ["ok", "interrupted"], 0),
    ([OK, OK], "interrupted", ["ok"], 0),
    ([FAIL, OK, FAIL, FAIL, OK], "consecutive_read_failures",
     ["grab_failed", "ok", "grab_failed", "grab_failed"], 3),
])
def test_stops_preserve_evidence(tmp_path, monkeypatch, steps, reason, statuses, fail_count):
    source = ScriptedSource(steps)
    clock = None
    if reason == "interrupted" and statuses == ["ok"]:
        ticks = iter([0, 0, 1])

        def clock():
            try:
                return next(ticks)
            except StopIteration:
                raise KeyboardInterrupt()

    if reason == "measurement_error":
        original = health.metrics.calculate_mean_brightness
        calls = iter([False, True])

        def measure(frame):
            if next(calls):
                raise RuntimeError("指标异常")
            return original(frame)

        monkeypatch.setattr(health.metrics, "calculate_mean_brightness", measure)
    directory = tmp_path / "session"
    health.record(directory, lambda: source, {"kind": "test"}, clock=clock, max_consecutive_failures=2)
    session = load_session(directory)
    rows = load_rows(directory)
    assert source.released and session["stop_reason"] == reason
    assert session["attempts"] == len(rows) and [r["status"] for r in rows] == statuses
    for row in rows:
        if row["status"] != "ok":
            assert all(row[k] is None for k in health.MEASUREMENTS)
    if reason in {"source_error", "measurement_error"}:
        error = steps[-1] if reason == "source_error" else RuntimeError("指标异常")
        assert (rows[-1]["error_type"], rows[-1]["error_message"]) == (type(error).__name__, str(error))
    report = health.analyze(directory)
    stats = report["statistics"]
    assert all(stats["status_counts"][s] == statuses.count(s) for s in stats["status_counts"])
    assert sum(e["count"] for e in report["events"] if e["type"] == "read_failure") == fail_count
    if statuses == ["source_error"]:
        assert stats["received_fps"] is None
        for group in ("read_ms", "analysis_ms", "ok_interval_s"):
            assert stats[group] == {"p50": None, "p95": None, "p99": None, "max": None}


class FakeCapture:
    def __init__(self, opened=True, grab=True, retrieved=True, frame=FRAME):
        self.opened, self.grabbed, self.retrieved, self.frame = opened, grab, retrieved, frame
        self.released = False

    def isOpened(self):
        return self.opened

    def getBackendName(self):
        assert self.opened
        return "FAKE"

    def grab(self):
        assert self.opened
        return self.grabbed

    def retrieve(self):
        assert self.grabbed
        return self.retrieved, self.frame

    def release(self):
        self.released = True


@pytest.mark.parametrize(("grab", "retrieved", "frame", "nonempty"), [
    (False, None, None, None), (True, False, FRAME, True),
    (True, False, np.empty(0), False), (True, True, FRAME, True),
    (True, True, None, False), (True, True, np.empty(0), False),
])
def test_camera_adapter(monkeypatch, grab, retrieved, frame, nonempty):
    capture = FakeCapture(grab=grab, retrieved=retrieved, frame=frame)
    calls = []

    def factory(camera, backend):
        calls.append((camera, backend))
        return capture

    monkeypatch.setattr(cv2, "VideoCapture", factory)
    source = health.CameraSource(7)
    a, b, returned, c = source.read_detailed()
    assert (a, b, c) == (grab, retrieved, nonempty)
    assert returned is (frame if retrieved else None)
    assert calls == [(7, getattr(cv2, source.requested_backend))]
    assert source.backend_name() == "FAKE"
    source.release()
    assert capture.released


def test_camera_open_failed(tmp_path, monkeypatch):
    capture = FakeCapture(opened=False)
    monkeypatch.setattr(cv2, "VideoCapture", lambda *_: capture)
    directory = tmp_path / "closed"
    assert health.main(["record", "--camera", "0", "--duration", "1", str(directory)]) == 2
    assert load_session(directory)["stop_reason"] == "open_failed"
    assert capture.released and (directory / "frames.jsonl").read_bytes() == b""


def test_camera_duration_and_session_fps(tmp_path, monkeypatch):
    capture = FakeCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda *_: capture)
    ticks = iter([10, 10, 10.5, 11])
    monkeypatch.setattr(health.time, "monotonic", lambda: next(ticks))
    directory = tmp_path / "camera"
    assert health.main(["record", "--camera", "3", "--duration", "1", "--expected-fps", "12",
                        str(directory)]) == 0
    session = load_session(directory)
    assert capture.released and session["stop_reason"] == "duration_reached"
    assert session["attempts"] == 1 and load_rows(directory)[0]["t"] == 0.5
    assert session["source"]["backend"] == "FAKE"
    report = health.analyze(directory)
    assert report["session_fps_override"] and report["expected_fps"] == 12


@pytest.mark.parametrize("duration", ["0.999", "3600.001", "nan"])
def test_duration_validation_precedes_camera(tmp_path, duration, monkeypatch):
    monkeypatch.setattr(cv2, "VideoCapture", lambda *_: pytest.fail("参数校验前打开摄像头"))
    assert health.main(["record", "--camera", "1", "--duration", duration, str(tmp_path / "out")]) == 2


def test_invalid_frame_and_identical_across_failures(tmp_path):
    invalid = [None, np.empty((0, 2, 3), np.uint8), np.ones((2, 2), np.uint8),
               np.ones((2, 2, 3), np.float32), np.ones((2, 2, 4), np.uint8)]
    steps = [OK, *((True, True, img, isinstance(img, np.ndarray) and img.size > 0) for img in invalid), OK]
    source = ScriptedSource(steps)
    directory = tmp_path / "s"
    health.record(directory, lambda: source, {"kind": "test"})
    rows = load_rows(directory)
    assert [r["status"] for r in rows] == ["ok"] + ["invalid_frame"] * 5 + ["ok"]
    assert rows[0]["identical_to_prev"] is False and rows[-1]["identical_to_prev"] is True
    assert all(r[k] is None for r in rows[1:-1] for k in health.MEASUREMENTS)
    assert source.released


def test_session_fps_controls_event_threshold(tmp_path):
    source = ScriptedSource([OK, OK])
    # 0.15 秒在 30 fps 下超过三倍间隔，在会话指定的 10 fps 下未超过。
    ticks = iter([0, 0, 0, 0, 0.15, 0.15])
    directory = tmp_path / "s"
    health.record(directory, lambda: source, {"kind": "test"}, expected_fps=10,
                  clock=lambda: next(ticks))
    report = health.analyze(directory)
    assert report["events"] == [] and report["session_fps_override"] is True
    assert report["statistics"]["ok_interval_s"]["max"] == 0.15


def test_interrupted_measurement_keeps_read_evidence(tmp_path, monkeypatch):
    def interrupt(_frame):
        raise KeyboardInterrupt()

    source = ScriptedSource([OK])
    monkeypatch.setattr(health.metrics, "calculate_mean_brightness", interrupt)
    directory = tmp_path / "s"
    health.record(directory, lambda: source, {"kind": "test"})
    row, = load_rows(directory)
    assert source.released and load_session(directory)["stop_reason"] == "interrupted"
    assert row["status"] == "interrupted" and row["t"] is not None and row["read_ms"] >= 0
    assert all(row[k] is True for k in ("grab_ok", "retrieve_ok", "retrieve_array_nonempty"))
    assert all(row[k] is None for k in health.MEASUREMENTS)
