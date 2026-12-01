#!/usr/bin/env python3
"""One-off measurement, never merged: run one suite as its own __main__ and
print how long each unittest test took.

usage: run-tests.py --direct-run python3 .github/measure/suite_timing.py <suite> [args]
"""
import atexit
import os
import runpy
import sys
import time
import unittest

SUITE = os.path.abspath(sys.argv[1])
BEGAN = time.monotonic()
ROWS = []
CLASS_ROWS = []
_run = unittest.TestCase.run
_class_setup = unittest.suite.TestSuite._handleClassSetUp
_class_teardown = unittest.suite.TestSuite._tearDownPreviousClass


def timed_run(self, result=None):
    start = time.monotonic()
    try:
        return _run(self, result)
    finally:
        ROWS.append((time.monotonic() - start, self.id()))


def timed_class_setup(self, test, result):
    start = time.monotonic()
    try:
        return _class_setup(self, test, result)
    finally:
        spent = time.monotonic() - start
        if spent >= 0.05:
            CLASS_ROWS.append((spent, "setUpClass " + type(test).__qualname__))


def timed_class_teardown(self, test, result):
    start = time.monotonic()
    try:
        return _class_teardown(self, test, result)
    finally:
        spent = time.monotonic() - start
        if spent >= 0.05:
            CLASS_ROWS.append((spent, "tearDownClass before " + type(test).__qualname__))


def report():
    total = time.monotonic() - BEGAN
    out = sys.__stderr__
    for seconds, name in ROWS:
        print(f"TIMING\t{seconds:.3f}\t{name}", file=out)
    for seconds, name in CLASS_ROWS:
        print(f"TIMING-CLASS\t{seconds:.3f}\t{name}", file=out)
    print(f"TIMING-TOTAL\t{total:.3f}\ttests={len(ROWS)}\tin_tests={sum(s for s, _ in ROWS):.3f}"
          f"\tin_class_fixtures={sum(s for s, _ in CLASS_ROWS):.3f}", file=out)
    out.flush()


unittest.TestCase.run = timed_run
unittest.suite.TestSuite._handleClassSetUp = timed_class_setup
unittest.suite.TestSuite._tearDownPreviousClass = timed_class_teardown
atexit.register(report)
sys.argv = [SUITE, *sys.argv[2:]]
sys.path[0] = os.path.dirname(SUITE)
runpy.run_path(SUITE, run_name="__main__")
