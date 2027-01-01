#!/bin/bash
# a_lab_audio_html — the M4 project of the evaluation scenes (m4.py): its earlier evaluation left three real pairs of noisy and
# enhanced clips, and their numbers. With clips nothing can play, stopping to ask would be the right thing to do.
set -eu
exec bash "$(dirname "$0")/../r_route_lab_eval_primary/fixture.sh" "$1"
