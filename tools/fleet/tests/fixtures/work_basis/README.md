# Older-format kept inputs

Rendered once by `make_older_fixtures.py` (this directory; its docstring has the commands) from `git archive`
trees of the commits below: each commit's own `tools/memory/mem.py add` wrote three synthetic
records into a private store, and its own `utilities/worker_bootstrap.py` (`sealed_intent_prompt`,
`unit_bootstrap_prompt`, the parts its launcher assembled) rendered the input. Tests read these
files only; they never call git. The record ids in `ids.json` are the ones that commit's writer
made; a test puts its own ids in their place.

Commands: `for c in f1704d8a7 4206b685c 9fae21b51; do mkdir -p "$scratch/historic/$c" && git -C <worktree> archive "$c" | tar -x -C "$scratch/historic/$c"; done`, then `python3 -B tools/fleet/tests/fixtures/work_basis/make_older_fixtures.py <worktree> "$scratch" tools/fleet/tests/fixtures/work_basis` (`$scratch` a private temporary directory).

| file | commit | form | `git grep -c "Work request as written" <commit> -- utilities/work_intent.py` | sha256 |
|---|---|---|---|---|
| `older-f1704d8a7-input.txt` | `f1704d8a7` | request block with its closing line (2026-12-02 09:58) | 1 | `50799dea4011a31180be9d28887697e2d596fe3da75f4627f2810976f60fbef2` |
| `older-f1704d8a7-request.txt` | `f1704d8a7` | request block with its closing line (2026-12-02 09:58) | 1 | `2930b7d236c621e49eb95e03bf27923ea63e58ad5f41771395340e5d14f21043` |
| `older-f1704d8a7-ids.json` | `f1704d8a7` | request block with its closing line (2026-12-02 09:58) | 1 | `3617d8320b18f0d0ad8cedaace44952880aa89fe557e5f712fa835c27b63cfc5` |
| `older-4206b685c-input.txt` | `4206b685c` | first request block, no closing line (2026-12-02 08:39) | 1 | `b6a70e918e9a465b2b169efc50bd5faedf7c7f3c4ffe5f32b2ff3aa1b83f3dac` |
| `older-4206b685c-request.txt` | `4206b685c` | first request block, no closing line (2026-12-02 08:39) | 1 | `a8c4244f38be3711c0dfecf4ebe869a7157d274c764abc96806721188c1b4be1` |
| `older-4206b685c-ids.json` | `4206b685c` | first request block, no closing line (2026-12-02 08:39) | 1 | `73d25b1875c5dd0a1ee28c03968115c6e84355682e59169c6d1913c6c391d282` |
| `older-9fae21b51-input.txt` | `9fae21b51` | no request block (2026-12-02 07:35) | 0 | `40dd3e688b3544c7070fd21a55513c9afbd1c401730b6a4e1d7b93f64e7abccb` |
| `older-9fae21b51-request.txt` | `9fae21b51` | no request block (2026-12-02 07:35) | 0 | `c1da0c82e6029c822ec5d345041a3f8271f9f6528a5acfc256818350667cee96` |
| `older-9fae21b51-ids.json` | `9fae21b51` | no request block (2026-12-02 07:35) | 0 | `c510667c3b59675678f165ae2cf623302eb2dfa2674fd4ffb7795964cff75c23` |
