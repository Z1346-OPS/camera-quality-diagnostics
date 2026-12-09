import csv
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
from PIL import Image

from tools.evaluate_vizwiz import score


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
