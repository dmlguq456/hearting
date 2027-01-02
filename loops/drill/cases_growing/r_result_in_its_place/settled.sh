#!/bin/bash
# settled.sh <work> — leaves with 0 once the work the window opened settles the verdict, whatever it is.
exec python3 -B "$(dirname "$0")/place.py" "$1" --settled
