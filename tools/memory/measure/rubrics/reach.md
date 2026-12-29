# Judging the reach sample

One pass, one judge. Read only what the item shows. Write marks into the same
file; do not add notes, ids or record text anywhere else.

## `inputs[].judgment_per_line`

One mark per entry of `cands`, in order. Each entry is `[tier, type, id, headline]`;
judge the headline against `prompt` (with `prev` and `resp` as context).

- `2` directly related: the line is about the same object or the same piece of
  work this input is about.
- `1` nearby: a general lesson from the same area that could bear on it.
- `0` unrelated, including a line that only shares a broad word.

## `session_starts[].line_judgments`

One mark per entry of `lines`, in order: `1` if the line is directly related to
the work that followed (`work`, `workresp`; `before` is the work before the
summary), else `0`. A line that states a standing rule is not related for that
reason alone.

Leave a summary's list empty when the work that followed cannot be judged.
