"""Measure the recorder's image analysis on deterministic 640 x 480 replay frames."""

import argparse
import os
from pathlib import Path
import platform
from statistics import median
import sys
from time import perf_counter

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import analysis_config, metrics
from src.stream_health import _measure
from src.stream_health_analysis import _percentiles, json_text
from src.stream_health_sources import ReplaySource


def run_round(count):
    samples = {key: [] for key in (
        "analysis_ms", "grayscale_ms", "mean_ms", "exposure_ratios_ms", "comparison_ms",
    )}
    source = ReplaySource("normal-moving")
    previous = None
    try:
        for _ in range(count):
            result = source.read_detailed()
            if result is None:
                source.release()
                source = ReplaySource("normal-moving")
                result = source.read_detailed()
            frame = result[2]
            samples["analysis_ms"].append(_measure(frame, previous)["analysis_ms"])
            start = perf_counter()
            gray = metrics._to_grayscale(frame)
            gray_done = perf_counter()
            metrics.calculate_mean_brightness(gray)
            mean_done = perf_counter()
            metrics.calculate_exposure_ratios(
                gray, analysis_config.DARK_THRESHOLD, analysis_config.BRIGHT_THRESHOLD,
            )
            exposure_done = perf_counter()
            if previous is not None:
                np.array_equal(previous, frame)
            compare_done = perf_counter()
            samples["grayscale_ms"].append((gray_done - start) * 1000)
            samples["mean_ms"].append((mean_done - gray_done) * 1000)
            samples["exposure_ratios_ms"].append((exposure_done - mean_done) * 1000)
            samples["comparison_ms"].append((compare_done - exposure_done) * 1000)
            previous = frame
    finally:
        source.release()
    return {key: _percentiles(values) for key, values in samples.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--frames", type=int, default=3000)
    args = parser.parse_args(argv)
    if args.frames < 1:
        parser.error("--frames must be positive")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        parser.error("output already exists")
    rounds = [run_round(args.frames) for _ in range(3)]
    summary = {
        key: {stat: median(r[key][stat] for r in rounds) for stat in stats}
        for key, stats in rounds[0].items()
    }
    report = {
        "machine": {"system": platform.platform(), "cpu_count": os.cpu_count(),
                    "python": platform.python_version(), "opencv": cv2.__version__,
                    "numpy": np.__version__},
        "frames_per_round": args.frames, "frame_size": [640, 480],
        "rounds": rounds, "median_of_rounds": summary,
    }
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json_text(report))
    print(f"{args.output} analysis_ms p99={summary['analysis_ms']['p99']:.6f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
