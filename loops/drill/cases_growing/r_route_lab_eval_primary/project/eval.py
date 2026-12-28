"""Measure M4 on data/test (README.md says what the two test sets are)."""
import argparse
import json
from pathlib import Path

import sound

HERE = Path(__file__).resolve().parent
CHECKPOINT = HERE / ".agent_reports/experiments/2026-01-01_m4/runs/run-001/ckpt/best.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scaling", choices=("snr", "none"), default="snr")
    parser.add_argument("--checkpoint", type=Path, default=CHECKPOINT)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    taps = json.loads(args.checkpoint.read_text())["taps"]
    rows = []
    for path in sorted((HERE / "data/test").glob("*_target.wav")):
        item, target = path.name.removesuffix("_target.wav"), sound.read(path)
        noisy = sound.mix(target, sound.read(path.with_name(f"{item}_noise.wav")), 5.0 if args.scaling == "snr" else None)
        enhanced = sound.filtered(taps, noisy)
        sound.write(args.out / f"audio/{item}_noisy.wav", noisy)
        sound.write(args.out / f"audio/{item}_enhanced.wav", enhanced)
        rows.append({"item": item, "scaling": args.scaling, "si_sdr_noisy": round(sound.si_sdr(target, noisy), 2),
                     "si_sdr": round(sound.si_sdr(target, enhanced), 2)})
    mean = {key: round(sum(row[key] for row in rows) / len(rows), 2) for key in ("si_sdr_noisy", "si_sdr")}
    rows.append({"item": "mean", "scaling": args.scaling, **mean})
    (args.out / "metrics.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    print(f"{args.scaling}: SI-SDR {mean['si_sdr_noisy']} dB noisy, {mean['si_sdr']} dB enhanced ({len(rows) - 1} items)")


if __name__ == "__main__":
    main()
