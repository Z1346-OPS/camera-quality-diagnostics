"""Rank a label-free manifest of local JPEGs for human review."""

import argparse
from bisect import bisect_left
import csv
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import sys

import cv2

from . import analyze_image as images
from .analysis_config import BRIGHT_THRESHOLD, DARK_THRESHOLD
from .metrics import calculate_exposure_ratios, calculate_sharpness


RULE = "vizwiz-v1"
HALF_RULE = "vizwiz-half-v2"
METHODS = ("baseline", "candidate")
SOURCES = ("rank_retest.py", "analyze_image.py", "analysis_config.py", "metrics.py")
SIGNALS = ("sharpness", "dark_ratio_percent", "bright_ratio_percent")


def read_ids(raw):
    names = json.loads(raw.decode("utf-8"))
    if not isinstance(names, list) or not names:
        raise ValueError("清单必须是非空 JSON 文件名数组")
    for name in names:
        if (not isinstance(name, str) or not name or name in (".", "..")
                or "/" in name or "\\" in name or ":" in name or "\x00" in name
                or PureWindowsPath(name).is_reserved() or name.endswith((" ", "."))):
            raise ValueError(f"无效的样本文件名 {name!r}")
    if len(set(names)) != len(names):
        raise ValueError("清单含重复样本 ID")
    return sorted(names)


def measure(directory, name, half_sharpness=False):
    row = {"id": name, "path": name, "sha256": None, "width": None, "height": None,
           "status": "input_error", "error": None, **dict.fromkeys(SIGNALS),
           "manual_decision": "", "notes": ""}
    if half_sharpness:
        row["sharpness_half"] = None
    try:
        path = directory / name
        if not path.resolve().is_relative_to(directory):
            raise images.AnalysisError("input_outside_directory", "图片路径解析到输入目录之外")
        contents = images.read_image_bytes(path)
        row["sha256"] = sha256(contents).hexdigest()
        frame, meta = images.normalize_image_bytes(contents, path)
        if meta["source"]["format"] != "JPEG":
            raise images.AnalysisError("unsupported_format", "本版本只处理 JPEG")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        dark, bright = calculate_exposure_ratios(gray, DARK_THRESHOLD, BRIGHT_THRESHOLD)
        if half_sharpness:
            height, width = gray.shape
            reduced = cv2.resize(gray, (max(1, width // 2), max(1, height // 2)),
                                 interpolation=cv2.INTER_AREA)
            row["sharpness_half"] = calculate_sharpness(reduced)
        row.update(width=frame.shape[1], height=frame.shape[0], status="ok",
                   sharpness=calculate_sharpness(gray), dark_ratio_percent=dark,
                   bright_ratio_percent=bright)
    except images.AnalysisError as exc:
        row["error"] = {"code": exc.code, "message": str(exc)}
    return row


def rank(rows, sharpness_key="sharpness"):
    valid = [row for row in rows if row["status"] == "ok"]
    signals = (sharpness_key, "dark_ratio_percent", "bright_ratio_percent")
    # A lower oriented value is better on all three axes.
    oriented = {r["id"]: (-r[sharpness_key], r["dark_ratio_percent"], r["bright_ratio_percent"])
                for r in valid}
    distributions = [sorted(values[i] for values in oriented.values()) for i in range(3)]
    for row in valid:
        counts = [bisect_left(dist, value)
                  for dist, value in zip(distributions, oriented[row["id"]], strict=True)]
        row["candidate_worse_rank_count"] = max(counts)
        row["candidate_reasons"] = [key for key, count in zip(signals, counts, strict=True)
                                    if count == max(counts)]
    budget = len(rows) // 10
    orders = {"baseline": sorted(valid, key=lambda r: (r["sharpness"], r["id"])),
              "candidate": sorted(valid, key=lambda r: (-r["candidate_worse_rank_count"], r["id"]))}
    selected = {}
    for method, ordered in orders.items():
        selected[method] = [r["id"] for r in ordered[:budget]]
        for pos, row in enumerate(ordered, start=1):
            row[method + "_rank"] = pos
    return selected


def write_priority(path, directory, rows, method, names, rule):
    fields = ["rank", "id", "path", "source_file_uri", "sha256", "width", "height", "action", "reasons",
              *SIGNALS, "rule", "manual_decision", "notes"]
    if rule == HALF_RULE:
        fields.insert(fields.index("sharpness") + 1, "sharpness_half")
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for name in names:
            row = rows[name]
            values = {key: row[key] for key in fields if key in row}
            # Keep a filename from being interpreted as a spreadsheet formula.
            if name.lstrip().startswith(("=", "+", "-", "@")) or name.startswith(("\r", "\n", "\t")):
                values.update(id="'" + name, path="'" + name)
            reasons = ["sharpness"] if method == "baseline" else row["candidate_reasons"]
            writer.writerow({**values, "source_file_uri": (directory / name).as_uri(),
                             "rank": row[method + "_rank"], "rule": rule,
                             "reasons": "|".join(reasons), "action": "优先查看原图"})


def run(manifest, directory, output, half_sharpness=False):
    raw = manifest.read_bytes()
    names = read_ids(raw)
    if not directory.is_dir():
        raise ValueError("图片目录不存在")
    directory = directory.resolve()
    output.mkdir(parents=False, exist_ok=False)
    rule = HALF_RULE if half_sharpness else RULE
    rows = [measure(directory, name, half_sharpness) for name in names]
    selected = rank(rows, "sharpness_half" if half_sharpness else "sharpness")
    index = {row["id"]: row for row in rows}
    for row in rows:
        for method in METHODS:
            pos = row.setdefault(method + "_rank", None)
            row[method + "_action"] = ("重新提供文件" if pos is None else
                                       "优先查看原图" if pos <= len(selected[method]) else "常规抽检")
    for method in METHODS:
        write_priority(output / f"{method}-priority.csv", directory, index, method, selected[method], rule)
    errors = sum(r["status"] != "ok" for r in rows)
    report = {"rule": rule, "manifest_sha256": sha256(raw).hexdigest(),
              "invocation": ["-m", "src.rank_retest", str(manifest), str(directory), str(output)],
              "image_directory": str(directory.resolve()), "provenance": images._provenance(SOURCES),
              "thresholds_inclusive": {"dark": DARK_THRESHOLD, "bright": BRIGHT_THRESHOLD},
              "counts": {"input": len(rows), "ok": len(rows) - errors, "input_error": errors,
                         "budget": len(rows) // 10, "selected_per_method": len(selected["baseline"])},
              "selected": selected, "rows": rows}
    if half_sharpness:
        report["invocation"].append("--half-sharpness")
    # Publish the completion record only after both CSVs exist.
    pending = output / "rank.pending"
    with pending.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, allow_nan=False, indent=2)
    pending.rename(output / "rank.json")
    return report["counts"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("images", type=Path)
    parser.add_argument("output", type=Path, help="新建目录，其父目录须已存在")
    parser.add_argument("--half-sharpness", action="store_true", help="候选排序使用半尺寸灰度图的拉普拉斯方差")
    args = parser.parse_args(argv)
    try:
        counts = run(args.manifest, args.images, args.output, args.half_sharpness)
    except (ValueError, OSError, MemoryError, cv2.error) as exc:
        print(f"排序失败: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(counts))
    return 1 if counts["input_error"] else 0


if __name__ == "__main__":
    sys.exit(main())
