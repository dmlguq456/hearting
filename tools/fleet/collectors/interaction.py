"""Neutral Fleet interaction-wait enrichment (read-only, fail open)."""

from .. import interaction


def enrich(sess, now=None):
    session_id = getattr(sess, "session_id", None)
    harness = getattr(sess, "harness", None)
    if not session_id or not harness:
        return
    record = interaction.pending_wait(
        session_id,
        harness,
        session_start=getattr(sess, "started_at", None),
        activity_since=getattr(sess, "_interaction_activity", None),
        now=now,
    )
    if not record:
        return
    candidate = {
        "kind": record["kind"],
        "source": record["source"],
        "waiting_since": record["waiting_since"],
    }
    candidate.update({key: record[key] for key in ("request_id", "turn_id", "item_id")
                      if key in record})
    sess.interaction_state = prefer(getattr(sess, "interaction_state", None), candidate)


def prefer(existing, candidate):
    """The interaction wait a row keeps of two: the stronger source, else the later wait."""
    if not isinstance(candidate, dict):
        return existing
    priorities = {"codex-appserver": 2, "codex-rollout": 1}
    if isinstance(existing, dict):
        existing_priority = priorities.get(existing.get("source"), 0)
        candidate_priority = priorities.get(candidate.get("source"), 0)
        if existing_priority > candidate_priority:
            return existing
        if (
            existing_priority == candidate_priority
            and isinstance(existing.get("waiting_since"), (int, float))
            and isinstance(candidate.get("waiting_since"), (int, float))
            and existing["waiting_since"] > candidate["waiting_since"]
        ):
            return existing
    return candidate
