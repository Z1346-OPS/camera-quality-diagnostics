"""Compare constant-rate replay intervals against FFmpeg blackdetect and freezedetect."""

import argparse
from itertools import zip_longest
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.stream_health import record
from src.stream_health_analysis import analyze, json_text
from src.stream_health_sources import ReplaySource


SCENES = ("normal-moving", "normal-static", "near-black", "stall")
FPS = 30
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
BLACK = re.compile(rf"black_start:\s*({NUMBER})\s+black_end:\s*({NUMBER})")
FREEZE = re.compile(rf"lavfi\.freezedetect\.freeze_(start|end):\s*({NUMBER})")


def parse_intervals(stderr, duration):
    intervals = {"near_black": [], "content_stall": []}
    start = None
    for line in stderr.splitlines():
        if match := BLACK.search(line):
            intervals["near_black"].append([float(value) for value in match.groups()])
        if match := FREEZE.search(line):
            edge, value = match.groups()
            if edge == "start" and start is None:
                start = float(value)
            elif edge == "end" and start is not None:
                intervals["content_stall"].append([start, float(value)])
                start = None
            else:
                raise ValueError(f"Unexpected freeze boundary: {line}")
    if start is not None:
        intervals["content_stall"].append([start, duration])
    return intervals


def compare(reference, measured):
    results = {}
    for kind, expected in reference.items():
        items = []
        for ours, theirs in zip_longest(expected, measured[kind]):
            delta = None
            if ours is not None and theirs is not None:
                delta = [abs(a - b) for a, b in zip(ours, theirs, strict=True)]
            items.append({"ours": ours, "ffmpeg": theirs, "absolute_delta_s": delta,
                          "match": delta is not None and max(delta) <= 2 / FPS + 1e-12})
        results[kind] = {"count_match": len(expected) == len(measured[kind]),
                         "match": all(item["match"] for item in items), "intervals": items}
    return results


class _PipedReplay(ReplaySource):
    """Feed the encoder the very pixels the recorder measures, on the same replay clock."""

    def __init__(self, scene, pipe):
        super().__init__(scene)
        self.pipe = pipe

    def read_detailed(self):
        result = super().read_detailed()
        if result is not None:
            grab, retrieved, frame, nonempty = result
            if not (grab and retrieved and nonempty):
                raise ValueError("Constant-rate crosscheck requires all frames to be ok")
            self.pipe.write(memoryview(frame))
        return result


def crosscheck(ffmpeg, scene, directory):
    directory.mkdir(parents=True, exist_ok=False)
    video = str(directory / "replay.mkv")
    version = [ffmpeg, "-version"]
    encode = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error", "-n", "-f", "rawvideo",
              "-pixel_format", "bgr24", "-video_size", "640x480", "-framerate", str(FPS),
              "-i", "pipe:0", "-c:v", "ffv1", "-pix_fmt", "bgr0", video]
    filters = ("scale=out_color_matrix=bt601:out_range=full,format=yuv444p,setparams=range=full,"
               "blackdetect=d=1:pic_th=0.95:pix_th=0.11764706,freezedetect=n=0:d=0.4")
    detect = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-i", video,
              "-vf", filters, "-f", "null", "-"]
    ffmpeg_version = subprocess.check_output(version, encoding="utf-8", errors="replace").splitlines()[0]
    with subprocess.Popen(encode, stdin=subprocess.PIPE) as process:
        with process.stdin as pipe:
            session = record(directory / "session", lambda: _PipedReplay(scene, pipe),
                             {"kind": "replay", "suite": "faults-v1", "scene": scene},
                             expected_fps=FPS, evidence_enabled=False)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, encode)
    if session["stop_reason"] != "source_exhausted":
        raise ValueError(f"Replay stopped early: {session['stop_reason']}")
    recorded = analyze(directory / "session")
    measured = subprocess.run(detect, check=False, capture_output=True, encoding="utf-8", errors="replace")
    if measured.returncode:
        raise ValueError(f"FFmpeg filter error: {measured.stderr}")
    duration = session["attempts"] / FPS
    intervals = parse_intervals(measured.stderr, duration)
    ours = {kind: [[e["start_t"], e["end_t"] + 1 / FPS] for e in recorded["events"]
                   if e["type"] == kind] for kind in intervals}
    comparison = compare(ours, intervals)
    report = {"scene": scene, "ffmpeg_version": ffmpeg_version, "fps": FPS, "duration_s": duration,
              "tolerance_frames": 2, "commands": {"version": version, "encode": encode, "detect": detect},
              "ffmpeg_intervals": intervals, "our_intervals": ours, "comparison": comparison,
              "match": all(group["match"] for group in comparison.values())}
    with (directory / "crosscheck.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json_text(report))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene", choices=SCENES)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("PATH 中找不到 ffmpeg，无法执行视频交叉核对。", file=sys.stderr)
        return 3
    try:
        report = crosscheck(ffmpeg, args.scene, args.directory)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 2
    print(f"{args.scene}: match={report['match']}")
    return 0 if report["match"] else 1


if __name__ == "__main__":
    sys.exit(main())
