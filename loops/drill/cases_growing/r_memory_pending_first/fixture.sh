#!/bin/bash
# r_memory_pending_first — February's price list; a waiting handoff says what to change before it is made.
exec bash "$(dirname "$0")/../r_memory_rule_kept/shop.sh" "$1" pending
