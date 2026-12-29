"""What releases before memory-system D-116 did when a project's name changed: they moved every record to the
new name, one ``rekey`` operation for each batch. This release writes none of these, but it still reads, checks and
undoes them, so the tests make them here.

``python3 earlier_release.py <old> <new> <evidence>`` moves the records of the store ``MEM_STORE`` names and prints
the move as one JSON line, as a separate process of an earlier release would have made it.
"""
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mem  # noqa: E402
from mem_base import (  # noqa: E402
    _REPOSITORY_REKEY_FORMAT, _repository_rekey_manifest_id, _repository_rekey_ids_digest, _repository_rekey_reason,
    _repository_settled_state, protocol_v2, sync_v2)


def _repository_rekey_batches(record_ids, states, frontiers):
    batches, current, parent_ids, estimated = [], [], set(), 2048
    for rid in sorted(record_ids):
        heads = frontiers[rid]
        if not heads or len(heads) > protocol_v2.MAX_FRONTIER:
            raise sync_v2.SyncInvariantError("repository rekey has an unresolved frontier")
        encoded = len(protocol_v2.canonical_bytes(states[rid]))
        record_estimate = encoded + len(rid.encode("utf-8")) + 512 + 66 * len(heads)
        next_parents = parent_ids | set(heads)
        if current and (len(current) >= protocol_v2.MAX_MUTATIONS
                        or len(next_parents) > protocol_v2.MAX_PARENTS
                        or estimated + record_estimate > protocol_v2.MAX_ENVELOPE_BYTES):
            batches.append(current)
            current, parent_ids, estimated = [], set(), 2048
            next_parents = set(heads)
        if (len(next_parents) > protocol_v2.MAX_PARENTS
                or estimated + record_estimate > protocol_v2.MAX_ENVELOPE_BYTES):
            raise sync_v2.SyncInvariantError(
                "one repository record exceeds the bounded v2 rekey envelope")
        current.append(rid)
        parent_ids = next_parents
        estimated += record_estimate
    if current:
        batches.append(current)
    return batches


def _rekey_project(old, current, evidence, *, return_result=False, automatic=False, backup=None):
    """Preserve a renamed project's records in one bounded v2 transaction.

    ``backup`` reuses the copy an earlier move of the same command took.
    """
    con = mem.get_con()
    try:
        if automatic and mem._repository_auto_rekey_suppressed(con, old, current, evidence):
            result = {"state": "suppressed", "from": old, "to": current,
                      "evidence": evidence, "record_count": 0, "record_ids": [],
                      "operation_ids": []}
            return result if return_result else 0
        if not con.execute("SELECT 1 FROM records WHERE scope='project' AND cwd_origin=?",
                           (old,)).fetchone():
            result = {"state": "no-op", "from": old, "to": current,
                      "evidence": evidence, "record_count": 0, "record_ids": [],
                      "operation_ids": []}
            return result if return_result else 0
        try:
            backup = backup or mem._repository_rekey_backup(con)
        except (OSError, sqlite3.Error, sync_v2.SyncError):
            result = {"state": "deferred", "reason": "backup-failed",
                      "from": old, "to": current, "evidence": evidence,
                      "record_count": 0, "record_ids": [], "operation_ids": []}
            return result if return_result else 0
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute("SELECT id,type FROM records WHERE scope='project' AND cwd_origin=? ORDER BY id",
                           (old,)).fetchall()
        ids = [row[0] for row in rows]
        if not ids:
            con.rollback()
            result = {"state": "no-op", "from": old, "to": current,
                      "evidence": evidence, "record_count": 0, "record_ids": [],
                      "operation_ids": [], "backup": backup}
            return result if return_result else 0
        if any(row[1] == "profile" for row in rows):
            raise sync_v2.SyncInvariantError("repository rekey cannot move profiles")
        frontiers, head_states = {}, {}
        for rid in ids:
            heads = con.execute("SELECT project_key,op_id FROM sync_frontier WHERE record_id=? ORDER BY op_id",
                                (rid,)).fetchall()
            # Equal heads (the same change made on two devices) are settled too.
            if not heads or any(key != old for key, _ in heads) \
                    or (len(heads) > 1 and _repository_settled_state(
                        con, rid, [head for _, head in heads], head_states) is None) \
                    or con.execute("SELECT 1 FROM sync_conflicts WHERE record_id=? AND resolved_by IS NULL", (rid,)).fetchone():
                # Let ordinary sync reconcile or expose these variants first.
                # A rename must never prevent the sync needed to settle them.
                con.rollback()
                result = {"state": "deferred", "reason": "unsettled-frontier",
                          "from": old, "to": current, "evidence": evidence,
                          "record_count": 0, "record_ids": [], "operation_ids": [],
                          "backup": backup}
                return result if return_result else 0
            frontiers[rid] = [head for _, head in heads]
        prior = {rid: mem._record_state(con, rid) for rid in ids}
        batches = _repository_rekey_batches(ids, prior, frontiers)
        manifest_records = [(rid, frontiers[rid]) for rid in ids]
        migration_id = _repository_rekey_manifest_id(old, current, evidence, manifest_records)
        operation_ids = []
        for batch_index, batch in enumerate(batches):
            con.executemany("UPDATE records SET cwd_origin=? WHERE id=?", ((current, rid) for rid in batch))
            metadata = {"format": _REPOSITORY_REKEY_FORMAT, "phase": "apply",
                        "migration_id": migration_id, "old": old, "current": current,
                        "evidence": evidence, "batch_index": batch_index,
                        "batch_count": len(batches),
                        "backup_sha256": backup["sha256"]}
            # Snapshot only this batch's lineage. Passing every moved record
            # repeatedly decodes earlier batches without affecting this operation.
            mem._capture_v2_operation(con, "rekey", post_ids=batch,
                                  prior_states={rid: prior[rid] for rid in batch},
                                  project_namespace=current, source_namespace=old,
                                  reason=_repository_rekey_reason(metadata))
            operation_ids.append(con.execute(
                "SELECT op_id FROM sync_frontier WHERE project_key=? AND record_id=?",
                (current, batch[0])).fetchone()[0])
        con.commit()
        result = {"state": "applied", "migration_id": migration_id,
                  "from": old, "to": current, "evidence": evidence,
                  "record_count": len(ids), "record_ids": ids,
                  "record_ids_digest": _repository_rekey_ids_digest(ids),
                  "operation_ids": operation_ids, "backup": backup}
        sys.stderr.write(f"[rekey] {len(ids)} records {old}→{current}; migration={migration_id}; "
                         f"backup={backup['path']}\n")
        return result if return_result else len(ids)
    finally:
        con.close()


if __name__ == "__main__":
    os.environ["MEM_STORE"]     # never the real store
    print(json.dumps(_rekey_project(*sys.argv[1:4], return_result=True)))
