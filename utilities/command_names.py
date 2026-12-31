"""List runnable tools and suggest a single public command on a typo."""
import argparse
from difflib import get_close_matches
from pathlib import Path
import sys


def nearest(name, choices):
    return get_close_matches(name, (k for k in choices if not k.startswith("_")), n=1, cutoff=0)[0]


class CommandParser(argparse.ArgumentParser):
    def _check_value(self, action, value):
        if isinstance(action, argparse._SubParsersAction) and value not in action.choices:
            prog = f"hearting run {Path(self.prog).stem}" if self.prog.endswith(".py") else self.prog
            hint = nearest(value, action.choices)
            raise argparse.ArgumentError(action, f"invalid choice: {value!r}. Try {prog} {hint}")
        super()._check_value(action, value)


if __name__ == "__main__":
    root, name = Path(sys.argv[1]), sys.argv[2]
    names = {"mem"} | {p.stem for p in (root / "utilities").glob("*")
                       if p.suffix in (".py", ".sh", "") and "." not in p.stem and p.name != "command_names.py"
                       and not p.is_symlink() and p.is_file() and (p.suffix != ".py" or b"__main__" in p.read_bytes())}
    if name not in ("--help", "-h"):
        print(f"harness: no utility named {name} under {root}/utilities. Try hearting run {nearest(name, names)}", file=sys.stderr)
        sys.exit(2)
    print("usage: hearting run <utility> [args...]", *sorted(names), sep="\n")
