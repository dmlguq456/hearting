#!/usr/bin/env python3
"""Shared records of a Codex parent's completion sidecar and its registered delivery."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from dispatch_registry_cache import registry_file_lines


class ManagedDispatchError(RuntimeError):
    """The parent delivery could not be proved or its sidecar launched."""


@dataclass(frozen=True)
class ManagedSidecar:
    pid: int
    sealed_batch_id: str
    log_file: Path


def registered_parent_delivery(jobs: Path, attempt_id: str) -> str:
    """Read the immutable parent delivery stamped on one exact attempt."""

    try:
        lines = registry_file_lines(jobs)
    except OSError as exc:
        raise ManagedDispatchError("managed-registry-unreadable") from exc
    observed = ""
    for line in lines:
        if attempt_id not in line:
            continue
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = dict(
            part.split("=", 1)
            for part in fields[5].split(",")
            if "=" in part
        )
        if metadata.get("attempt_id") == attempt_id:
            observed = metadata.get("parent_completion_delivery", "")
    if not observed:
        raise ManagedDispatchError("managed-parent-delivery-missing")
    return observed
