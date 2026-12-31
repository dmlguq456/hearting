"""Put back, as files, a home whose `codex` an older release wrapped (tests only).

`codex_launcher_wrapped.json` is what the installing code itself wrote, with its paths as
placeholders: schema 1 by v2.97.3, schema 2 (without and with the shell block) by the last
commit that still had that code.
"""
import json
from pathlib import Path

RECORDED = json.loads(Path(__file__).with_name("codex_launcher_wrapped.json").read_text(encoding="utf-8"))


def wrap(shape, *, home, codex_home, bin_dir, real):
    """Write one recorded shape and return ``(wrapper, record)``."""
    def filled(text):
        for name, path in (("@HOME@", home), ("@CODEX_HOME@", codex_home), ("@BIN@", bin_dir), ("@REAL@", real)):
            text = text.replace(name, str(path))
        return text

    wrapper, record = Path(bin_dir) / "codex", Path(codex_home) / ".harness" / "codex-launcher.json"
    files = [(wrapper, RECORDED["wrapper"], 0o755),
             (record, filled(json.dumps(RECORDED[shape]["state"], indent=2, sort_keys=True)) + "\n", 0o600),
             (record.with_suffix(".lock"), "", 0o600)]
    if "bashrc" in RECORDED[shape]:
        files.append((Path(home) / ".bashrc", filled(RECORDED[shape]["bashrc"]), 0o644))
    for path, text, mode in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
    Path(codex_home).chmod(0o700)
    return wrapper, record
