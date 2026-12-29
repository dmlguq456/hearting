# Judging the out-of-date sample

One pass, one judge. Each item of `stale` is one stored record. Check what it
claims against what exists now (files and folders it points at, the code, the
branch state), reading only. Set `verdict`:

- `ok` what could be checked still holds (usually: the file or name it points at
  is there).
- `stale` it is wrong today: the thing it points at is gone or moved, a state it
  reports ("not merged yet", "this version is the reference") has passed, or the
  behaviour or setup it describes changed.
- `unknown` nothing to check against from this device (outside service, another
  machine, a point-in-time note).

Do not write record text, ids or paths anywhere outside this file.
