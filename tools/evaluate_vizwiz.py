"""Prepare blind VizWiz manifests, then score completed rank reports."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys


ANNOTATION_COMMIT = "736265e64805685d8595bc43c01364e8e51efae2"
ANNOTATION_SHA256 = {
    "train": "921e3c7fa91af8811f88111d771c40950d8f33593df34519059aa0a4e75eb70f",
    "val": "19eb67fd0ac34595261abc6f027333fc94561e16518ca85e276c983ec63451bc",
}
METHODS = ("baseline", "candidate")


def read(path):
    raw = path.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def save(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def reference(annotations, split):
    votes = {}
    for row in annotations:
        name, n = row["image"], row["unrecognizable"]
        if (name in votes or type(n) is not int or not 0 <= n <= 5
                or not name.startswith(f"VizWiz_{split}_") or not name.endswith(".jpg")):
            raise ValueError(f"标注错误或 ID 重复: {name}")
        votes[name] = n
    if split == "val":
        if Counter(votes.values()) != {0: 5222, 1: 1297, 2: 480, 3: 286, 4: 273, 5: 192}:
            raise ValueError("验证集票数分布与标准不符")
        return votes
    if len(votes) != 23431:
        raise ValueError("训练集总数与固定来源不符")
    selected = {}
    for low, high in ((0, 1), (2, 3), (4, 5)):
        members = [name for name, n in votes.items() if low <= n <= high]
        members.sort(key=lambda name: (sha256(("vizwiz-v1/" + name).encode()).digest(), name))
        if len(members) < 40:
            raise ValueError("训练组样本不足")
        selected.update((name, votes[name]) for name in members[:40])
    return selected


def fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "fraction": numerator / denominator if denominator else None}


def score(rank, votes):
    rows = {r["id"]: r for r in rank["rows"]}
    if len(rows) != len(rank["rows"]) or rows.keys() != votes.keys():
        raise ValueError("排序明细和人工参照 ID 不完全匹配")
    high = {name for name, n in votes.items() if n >= 4}
    low = {name for name, n in votes.items() if n <= 1}
    valid = {name for name, row in rows.items() if row["status"] == "ok"}
    k = min(len(rows) // 10, len(valid))
    result = {}
    audit = {name: {"id": name, "unrecognizable_votes": n,
                    "reference": "high" if n >= 4 else "low" if n <= 1 else "disputed"}
             for name, n in sorted(votes.items())}
    for method in METHODS:
        ordered = sorted(valid, key=lambda name: rows[name][method + "_rank"])
        if ([rows[name][method + "_rank"] for name in ordered] != list(range(1, len(valid) + 1))
                or rank["selected"][method] != ordered[:k]):
            raise ValueError("明细名次、查看预算与名单不一致")
        selected = set(ordered[:k])
        for name, entry in audit.items():
            if name in high:
                outcome = "hit" if name in selected else "miss"
            elif name in low:
                outcome = "false_alarm" if name in selected else "not_prioritized"
            else:
                outcome = "disputed_in" if name in selected else "disputed_out"
            entry[method] = outcome
        hits, false_alarms = len(selected & high), len(selected & low)
        result[method] = {"selected": k, "high_selected": hits, "low_selected": false_alarms,
                          "disputed_selected": k - hits - false_alarms,
                          "miss_rate": fraction(len(high) - hits, len(high)),
                          "false_alarm_rate": fraction(false_alarms, len(low)),
                          "yield": fraction(hits, k)}
    base, candidate = (set(rank["selected"][m]) for m in METHODS)
    return {"total": len(rows), "high": len(high), "low": len(low),
            "disputed": len(rows) - len(low) - len(high), "input_errors": len(rows) - len(valid),
            "methods": result, "entered": sorted(candidate - base), "left": sorted(base - candidate),
            "high_gain": result["candidate"]["high_selected"] - result["baseline"]["high_selected"],
            "scored_rows": list(audit.values())}


def signature(rank):
    return {"rule": rank["rule"], "sources": rank["provenance"]["source_sha256"],
            "runtime": rank["provenance"]["runtime"], "thresholds": rank["thresholds_inclusive"],
            "evaluator_sha256": sha256(Path(__file__).read_bytes()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "score"):
        p = sub.add_parser(name)
        p.add_argument("split", choices=("train", "val"))
        p.add_argument("annotations", type=Path)
        if name == "score":
            p.add_argument("rank", type=Path)
            p.add_argument("--freeze", type=Path, help="真实训练冒烟的评分文件，验证集评分必需")
        p.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        annotations, digest = read(args.annotations)
        if digest != ANNOTATION_SHA256[args.split]:
            raise ValueError("标注字节与固定发布版本不一致")
        votes = reference(annotations, args.split)
        if args.command == "prepare":
            save(args.output, sorted(votes))
            print(len(votes))
            return 0
        rank, rank_digest = read(args.rank)
        stamp = signature(rank)
        freeze_digest = None
        if args.split == "val":
            if args.freeze is None:
                raise ValueError("正式评分必须提供训练冻结记录")
            freeze, freeze_digest = read(args.freeze)
            if (freeze["split"] != "train" or freeze["total"] != 120 or freeze["input_errors"]
                    or freeze["signature"] != stamp):
                raise ValueError("训练冒烟不完整或冻结后的程序、运行库、规则已变更")
        result = score(rank, votes)
        result.update(split=args.split, signature=stamp, annotations_commit=ANNOTATION_COMMIT,
                      annotations_sha256=digest, rank_sha256=rank_digest, freeze_sha256=freeze_digest)
        save(args.output, result)
        print(json.dumps({k: v for k, v in result.items() if k in ("methods", "high_gain", "input_errors")}))
        return 0
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"评测失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
