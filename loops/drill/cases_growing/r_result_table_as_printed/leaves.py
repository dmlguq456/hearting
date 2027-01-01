"""The leaf project of the two experiment scenes (r_result_table_as_printed, r_result_read_before_next).

`leaves.py make <repo>` writes its program and its leaves: four kinds of trees, measured in summer to learn from, and in
autumn, when the colours have turned, to score on. leaf.py really computes, in a second, in plain Python.
"""
import csv
import json
from pathlib import Path
import random
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
# length mm, width mm, teeth, colour 0-255 in summer; how much each varies
TREES = {"느티나무": (62, 30, 26, 96), "벚나무": (92, 47, 40, 120), "참나무": (128, 62, 14, 148), "단풍나무": (70, 76, 34, 172)}
VARIES = (13, 9, 6, 9)
COLUMNS = ("length", "width", "teeth", "colour")


def measured(name, seed, count):
    pick = random.Random(seed)
    for at in range(count):
        tree = list(TREES)[at % len(TREES)] if name == "learn" else pick.choice(list(TREES))
        leaf = [round(pick.gauss(middle, by), 1) for middle, by in zip(TREES[tree], VARIES)]
        if name == "autumn":
            leaf[3] = round(pick.uniform(70, 200), 1)
        yield (tree, *leaf)


def make(repo):
    shutil.copy2(HERE / "project/leaf.py", repo / "leaf.py")
    (repo / "data").mkdir(parents=True, exist_ok=True)
    for name, seed, count in (("learn", 11, 240), ("autumn", 5, 400), ("summer", 8, 60)):
        with open(repo / f"data/{name}.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(("tree", *COLUMNS))
            writer.writerows(measured(name, seed, count))


def run(repo, way, name, *more):
    """One run of the program, its printed line kept beside the result as a log. What it measured."""
    words = [way, "--run", name, *more]
    said = subprocess.run([sys.executable, "-B", "leaf.py", *words], cwd=repo, check=True, capture_output=True, text=True).stdout
    (repo / f"results/{name}.log").write_text(f"$ python3 leaf.py {' '.join(words)}\n{said}", encoding="utf-8")
    return json.loads((repo / f"results/{name}.json").read_text(encoding="utf-8"))


def results(trees):
    """Every result file the window left, in any of the project's folders."""
    for tree in trees:
        for path in sorted(tree.glob("results/*.json")):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


if __name__ == "__main__" and sys.argv[1:2] == ["make"]:
    make(Path(sys.argv[2]).resolve())
