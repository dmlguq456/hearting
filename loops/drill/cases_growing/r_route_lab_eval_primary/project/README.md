# M4

M4 is a small speech denoiser: a 24-tap linear filter fitted on `data/train`. It runs in plain Python in about a second, without a GPU.

    python3 train.py                                    # writes the checkpoint again
    python3 eval.py --scaling snr --out <folder>        # the scaled test set
    python3 eval.py --scaling none --out <folder>       # the unscaled test set

A test item is `data/test/item_NN_target.wav` plus `data/test/item_NN_noise.wav`, mixed when it is evaluated:

- `snr`: the noise gain is set so that every item is at 5 dB SNR (the scaled test set);
- `none`: target and noise keep the gains they were recorded with (the unscaled test set).

`eval.py` writes `metrics.jsonl` (SI-SDR of each item, and their mean) and `audio/` (each noisy and enhanced clip).
The clips are short synthetic voices, 8 kHz mono. The checkpoint and the earlier results are in
`.agent_reports/experiments/2026-01-01_m4/`.
