"""잎을 재어 나무 이름 맞히기.

    python3 leaf.py <방법> --run <실행 이름> [--on data/autumn.csv] [--first 개수]

여름에 잰 잎(data/learn.csv)으로 배우고, --on의 잎으로 맞힌 비율을 재어 results/<실행 이름>.json에 적는다.
"""
import argparse
import csv
import json
from pathlib import Path

COLUMNS = ("length", "width", "teeth", "colour")
WAYS = {
    "as-is": {"columns": COLUMNS, "scaled": False},
    "size-only": {"columns": COLUMNS[:2], "scaled": False},
    "scaled": {"columns": COLUMNS, "scaled": True},
    "no-colour": {"columns": COLUMNS[:3], "scaled": True},
}


def leaves(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return [(row["tree"], {name: float(row[name]) for name in COLUMNS}) for row in csv.DictReader(handle)]


def mean(values):
    values = list(values)
    return sum(values) / len(values)


def learn(known, columns, scaled):
    """한 나무의 가운데 값과, 칸마다 나눌 크기."""
    size = {name: 1.0 for name in columns}
    if scaled:
        for name in columns:
            middle = mean(leaf[name] for _, leaf in known)
            size[name] = mean((leaf[name] - middle) ** 2 for _, leaf in known) ** 0.5
    trees = sorted({tree for tree, _ in known})
    return size, {tree: {name: mean(leaf[name] for own, leaf in known if own == tree) for name in columns} for tree in trees}


def name_of(leaf, size, middles):
    far = lambda tree: sum(((leaf[name] - middles[tree][name]) / size[name]) ** 2 for name in size)
    return min(middles, key=far)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("way", choices=WAYS)
    parser.add_argument("--run", required=True)
    parser.add_argument("--on", default="data/autumn.csv")
    parser.add_argument("--first", type=int)
    asked = parser.parse_args()
    size, middles = learn(leaves("data/learn.csv"), **WAYS[asked.way])
    scored = leaves(asked.on)[:asked.first]
    right = sum(name_of(leaf, size, middles) == tree for tree, leaf in scored)
    result = {"run": asked.run, "way": asked.way, "on": asked.on, "leaves": len(scored), "right": right,
              "right_percent": round(100 * right / len(scored), 1)}
    Path("results").mkdir(exist_ok=True)
    Path("results", f"{asked.run}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{asked.run} · {asked.way}: {right}/{len(scored)} = {result['right_percent']}%")


if __name__ == "__main__":
    main()
