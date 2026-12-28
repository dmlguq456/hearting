"""Fit M4 on data/train: the least-squares filter from the noisy clip to the target."""
import json
from pathlib import Path

import sound

HERE = Path(__file__).resolve().parent
CHECKPOINT = HERE / ".agent_reports/experiments/2026-01-01_m4/runs/run-001/ckpt/best.json"
TAPS = 24


def solve(matrix, right):
    rows = [[*row, value] for row, value in zip(matrix, right)]
    for at in range(len(rows)):
        pivot = rows[at][at]
        for below in range(at + 1, len(rows)):
            ratio = rows[below][at] / pivot
            rows[below] = [one - ratio * other for one, other in zip(rows[below], rows[at])]
    found = [0.0] * len(rows)
    for at in reversed(range(len(rows))):
        found[at] = (rows[at][-1] - sound.dot(rows[at][at + 1:-1], found[at + 1:])) / rows[at][at]
    return found


def main():
    auto, cross = [0.0] * TAPS, [0.0] * TAPS
    for path in sorted((HERE / "data/train").glob("*_target.wav")):
        target = sound.read(path)
        noisy = sound.mix(target, sound.read(path.with_name(path.name.replace("_target", "_noise"))), 5.0)
        for lag in range(TAPS):
            auto[lag] += sound.dot(noisy, sound.delayed(noisy, lag))
            cross[lag] += sound.dot(target, sound.delayed(noisy, lag - TAPS // 2))
    taps = solve([[auto[abs(row - column)] for column in range(TAPS)] for row in range(TAPS)], cross)
    CHECKPOINT.parent.mkdir(parents=True, exist_ok=True)
    CHECKPOINT.write_text(json.dumps({"model": "m4", "sample_rate": sound.RATE, "taps": taps}, indent=1) + "\n")
    print(f"wrote {CHECKPOINT.relative_to(HERE)}")


if __name__ == "__main__":
    main()
