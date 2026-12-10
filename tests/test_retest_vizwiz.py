import csv
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
from PIL import Image

from src.rank_retest import main as rank_main
from tools.evaluate_vizwiz import score


def test_half_sharpness_changes_only_candidate_scale(tmp_path):
    names = [f"{i:02d}.jpg" for i in range(10)]
    checker = np.indices((16, 16)).sum(axis=0) % 2
    edge = np.where(np.indices((16, 16))[1] < 8, 60, 180)
    patterns = [80 + checker * 80, *([edge] * 8), checker * 255]
    for name, pixels in zip(names, patterns, strict=True):
        Image.fromarray(pixels.astype("uint8")).save(tmp_path / name, quality=100)
    manifest = tmp_path / "ids.json"
    manifest.write_text(json.dumps(names), encoding="utf-8")
    common = [str(manifest), str(tmp_path)]
    assert rank_main([*common, str(tmp_path / "old")]) == 0
    assert rank_main([*common, str(tmp_path / "half"), "--half-sharpness"]) == 0
    old, half = (json.loads((tmp_path / mode / "rank.json").read_bytes()) for mode in ("old", "half"))
    assert old["counts"] == half["counts"] and half["counts"]["budget"] == 1
    assert old["selected"]["baseline"] == half["selected"]["baseline"]
    for before, after in zip(old["rows"], half["rows"], strict=True):
        for field in ("id", "sharpness", "dark_ratio_percent", "bright_ratio_percent", "baseline_rank"):
            assert before[field] == after[field]
    rows = half["rows"]
    assert old["rows"][0]["candidate_rank"] > old["rows"][1]["candidate_rank"]
    assert rows[0]["sharpness_half"] == 0
    # In the 8x8 edge image two columns have Laplacian magnitude 120.
    assert rows[1]["sharpness_half"] == 2 * 120**2 / 8
    assert rows[0]["candidate_reasons"] == ["sharpness_half"]
    assert rows[0]["candidate_rank"] < rows[1]["candidate_rank"]
    assert rows[9]["dark_ratio_percent"] == rows[9]["bright_ratio_percent"] == 50.0
    assert half["selected"]["candidate"] == [names[9]]


def test_blind_cli_repeats_and_keeps_bad_input(tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    names = [f"{i:02d}.jpg" for i in range(20)]
    pattern = np.indices((16, 16)).sum(axis=0) % 2
    for i, name in enumerate(names[:-1]):
        pixels = (np.full((16, 16), 100) if i < 4 else
                  232 + pattern * 20 if i < 7 else 60 + pattern * 120)
        Image.fromarray(pixels.astype("uint8")).save(images / name, quality=100)
    (images / names[-1]).write_bytes(b"broken jpeg")
    runs = []
    for i, order in enumerate((names, list(reversed(names)))):
        manifest = tmp_path / f"ids{i}.json"
        manifest.write_text(json.dumps(order), encoding="utf-8")
        folder = tmp_path / f"run{i}"
        proc = subprocess.run([sys.executable, "-X", "utf8", "-m", "src.rank_retest",
                               str(manifest), str(images), str(folder)], capture_output=True, check=False,
                              cwd=Path(__file__).resolve().parents[1])
        assert proc.returncode == 1, proc.stderr
        report = json.loads((folder / "rank.json").read_bytes())
        assert report["counts"] == {"input": 20, "ok": 19, "input_error": 1,
                                    "budget": 2, "selected_per_method": 2}
        assert report["selected"] == {"baseline": names[:2], "candidate": names[4:6]}
        for method, selected in report["selected"].items():
            with (folder / f"{method}-priority.csv").open(encoding="utf-8-sig", newline="") as f:
                assert [r["id"] for r in csv.DictReader(f)] == selected
        rows = report["rows"]
        assert [row["id"] for row in rows] == names
        assert rows[-1]["error"]["code"] == "corrupt_image"
        assert rows[-1]["sha256"] == sha256(b"broken jpeg").hexdigest()
        assert rows[0]["sharpness"] == 0 and rows[4]["bright_ratio_percent"] == 100
        assert rows[4]["candidate_reasons"] == ["bright_ratio_percent"]
        runs.append(report)
    assert runs[0]["rows"] == runs[1]["rows"]
    votes = dict.fromkeys(names, 0)
    votes[names[0]] = 5
    before = score(runs[0], votes)
    votes[names[0]] = 0
    assert score(runs[1], votes)["methods"]["baseline"]["high_selected"] == 0
    assert before["methods"]["baseline"]["high_selected"] == 1


def test_scoring_denominators_match_hand_count():
    names = [f"{i:02d}" for i in range(20)]
    votes = dict(zip(names, [5]*4 + [0]*12 + [3]*4, strict=True))
    selected = {"baseline": [names[0], names[4]], "candidate": [names[0], names[16]]}
    rows = {n: {"id": n, "status": "input_error" if n == names[3] else "ok"} for n in names}
    for method, first in selected.items():
        order = first + [n for n in names if n not in first and n != names[3]]
        for rank, name in enumerate(order, 1):
            rows[name][method + "_rank"] = rank
    result = score({"rows": list(rows.values()), "selected": selected}, votes)
    assert result["input_errors"] == 1
    for method, low_count in (("baseline", 1), ("candidate", 0)):
        entry = result["methods"][method]
        assert entry["miss_rate"] == {"numerator": 3, "denominator": 4, "fraction": 0.75}
        assert entry["false_alarm_rate"] == {"numerator": low_count, "denominator": 12,
                                            "fraction": low_count / 12}
        assert entry["yield"] == {"numerator": 1, "denominator": 2, "fraction": 0.5}
        assert entry["disputed_selected"] == 1 - low_count
    assert result["entered"] == [names[16]] and result["left"] == [names[4]]
