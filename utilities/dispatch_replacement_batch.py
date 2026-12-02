"""Seal one group's resolved launch input before its first reservation or child.

A later group `start` reads this immutable input to find and continue a member
that ended without a result (`dispatch-batch.py` `discover_unstarted_partial_group`).
"""
from __future__ import annotations

from pathlib import Path

import dispatch_contract as DC
import dispatch_replacement as R
from replica_batch_contract import verify_manifest
from recovery_history import INPUT_SCHEMA, RecoveryHistoryError, batch_input_path


def _input_path(jobs, digest):
    try:
        return batch_input_path(jobs, digest)
    except RecoveryHistoryError as exc:
        raise DC.DispatchContractError(exc.reason, exc.detail) from exc


def seal_launch_input(jobs, args, route, manifest, digest):
    """Persist resolved batch input before the first reservation or child start."""
    if args.continuation is not None:
        return
    checked, actual, _ = verify_manifest(manifest)
    if actual != digest:
        raise DC.DispatchContractError('replacement-batch-manifest-invalid')
    options = {
        'route': str(args.route.resolve()), 'parallel_group': args.parallel_group,
        'slug_prefix': args.slug_prefix, 'parent': args.parent,
        'prompt_text': args.prompt_text, 'qa': args.qa,
        'log_dir': str(args.log_dir) if args.log_dir else None,
        'allow_degraded_independence': args.allow_degraded_independence,
        'subdivision_manifest': getattr(args, 'subdivision_manifest', None),
    }
    if getattr(args, 'reviewed_evidence', None):
        options['reviewed_evidence'] = args.reviewed_evidence
    payload = {'schema': INPUT_SCHEMA, 'jobs': str(Path(jobs).resolve()),
               'route_id': route['route_id'], 'route_hash': route['route_hash'],
               'manifest': checked, 'manifest_digest': digest, 'options': options}
    path = _input_path(jobs, digest)
    previous = R._read(path)
    if previous:
        # Display prefixes do not participate in the canonical batch identity.
        # Keep the first launch input when an idempotent caller changes its label.
        if not isinstance(previous.get('options'), dict) or not previous['options'].get('slug_prefix'):
            raise DC.DispatchContractError('replacement-batch-input-conflict')
        normalized = dict(payload, options=dict(options, slug_prefix=previous['options']['slug_prefix']))
        if previous != normalized:
            raise DC.DispatchContractError('replacement-batch-input-conflict')
        return
    R._once(path, payload)
