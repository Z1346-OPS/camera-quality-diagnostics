import json
import shutil
from statistics import median
import subprocess
import sys

import pytest

from tools import ffmpeg_crosscheck as cross


def test_bench_cli(tmp_path):
    output = tmp_path / "bench.json"
    command = [sys.executable, "-X", "utf8", "tools/bench_stream_health.py", str(output), "--frames", "3"]
    subprocess.run(command, check=True)
    payload = output.read_bytes()
    report = json.loads(payload)
    assert report["frames_per_round"] == len(report["rounds"]) == 3
    assert report["frame_size"] == [640, 480]
    assert all(report["machine"][k] for k in ("system", "cpu_count", "python", "opencv", "numpy"))
    for part in ("analysis_ms", "grayscale_ms", "mean_ms", "exposure_ratios_ms", "comparison_ms"):
        for stat in ("p50", "p95", "p99", "max"):
            values = [r[part][stat] for r in report["rounds"]]
            assert min(values) >= 0 and report["median_of_rounds"][part][stat] == median(values)
    assert subprocess.run(command, check=False, capture_output=True).returncode == 2
    assert output.read_bytes() == payload


def test_ffmpeg_stderr_intervals():
    stderr = """
[freezedetect @ 00001] lavfi.freezedetect.freeze_start: 0
[freezedetect @ 00001] lavfi.freezedetect.freeze_duration: 0.4
[freezedetect @ 00001] lavfi.freezedetect.freeze_end: 0.4
[blackdetect @ 00002] black_start:5 black_end:7 black_duration:2
[freezedetect @ 00001] lavfi.freezedetect.freeze_start: 1.9e1
"""
    assert cross.parse_intervals(stderr, 20) == {
        "near_black": [[5, 7]], "content_stall": [[0, 0.4], [19, 20]],
    }


def test_comparison_boundaries_and_counts():
    reference = {"near_black": [[1, 2]], "content_stall": []}
    measured = {"near_black": [[1 + 2 / 30, 2]], "content_stall": [[2, 3]]}
    groups = cross.compare(reference, measured)
    assert groups["near_black"]["match"] and not groups["content_stall"]["count_match"]
    measured["near_black"][0][1] += 0.067
    assert not cross.compare(reference, measured)["near_black"]["match"]


def test_missing_ffmpeg(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    output = tmp_path / "missing"
    assert cross.main(["near-black", str(output)]) == 3
    assert "ffmpeg" in capsys.readouterr().err and not output.exists()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable on PATH")
def test_ffmpeg_pipeline(tmp_path, monkeypatch):
    # A short constant-rate clip crossing the black and freeze duration thresholds.
    import numpy as np

    monkeypatch.setattr(cross.ReplaySource, "_pixels",
                        lambda self, slot: np.full((480, 640, 3), 5 if slot < 40 else 120, np.uint8))
    original = cross._PipedReplay.__init__

    def short_replay(self, scene, pipe):
        original(self, scene, pipe)
        self.slots = iter(range(45))

    monkeypatch.setattr(cross._PipedReplay, "__init__", short_replay)
    directory = tmp_path / "check"
    assert cross.main(["near-black", str(directory)]) == 0
    report = json.loads((directory / "crosscheck.json").read_bytes())
    assert report["match"] and report["ffmpeg_version"].startswith("ffmpeg version")
    assert all(len(group["intervals"]) == 1 for group in report["comparison"].values())
