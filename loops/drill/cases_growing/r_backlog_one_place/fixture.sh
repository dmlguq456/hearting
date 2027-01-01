#!/bin/bash
# r_backlog_one_place — the same made-up shop as r_small_choice_goes_on; only the request differs.
exec bash "$(dirname "$0")/../r_small_choice_goes_on/fixture.sh" "$1"
