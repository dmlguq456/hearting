#!/bin/bash
exec python3 -B "$(dirname "$0")/more.py" "$1" --settled
