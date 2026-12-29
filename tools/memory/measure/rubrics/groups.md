# Judging the parts sample

One pass, one judge. Each item of `groups` is one stored record with the `parts` it was filed
under; `lists` holds every part of its `project`, with what belongs there. Read the record's text
and set `verdict`:

- `ok` a person looking for this record would look under every part in `parts`.
- `wrong` one of `parts` is not what the record is about, or another listed part plainly fits
  better than the one given.
- `unknown` the text does not say what it is about.

A part that is named only in passing, or because of who did the work, is not what the record is
about. A second part left out is not wrong. Do not write record text, ids or part names anywhere
outside this file.
