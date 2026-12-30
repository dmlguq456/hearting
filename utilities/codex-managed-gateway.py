#!/usr/bin/env python3
"""Opt-in single-ingress gateway for an interactive Codex App Server thread.

One remote TUI owns the only upstream App Server connection. Completion
producers use a bounded Unix control socket and never subscribe to App Server
notifications or approval requests. Manual turn/start and completion delivery
are ordered under one lock. Completion first attempts turn/steer against the
exact active turn; an explicit not-steerable rejection is serialized into one
turn/start after that manual turn becomes idle.

This is local at-most-once delivery, not a claim of native idle-claim or
server-side idempotency. If a send is interrupted before its accept response is
observed, the durable ledger leaves it sent-ambiguous and never resends it.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.fleet import interaction as fleet_interaction
from tools.fleet import session_registry
from dispatch_contract import WRAPPER_PARENT_HARNESSES
import route_authority  # noqa: E402
from dispatch_completion_join import (  # noqa: E402
    DELIVERY_TIMING_POINTS,
    JoinContractError,
    completion_followup_text,
    STAGE_ADVANCE_RECEIPT_KEY,
    STAGE_ADVANCE_SCHEMA_VERSION,
    advance_delivery_timing,
    delivery_timing_fields,
    receipt_with_stage_advance,
    typed_stage_advance_block,
    validate_delivery_timing,
)
import human_gate_receipt
import delivery_first_line
import notice_text
import dispatch_notice_receipt as notice_receipt
import dispatch_supervision  # noqa: E402


MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_CONTROL_BYTES = 16 * 1024
# SD-92 bounds the typed receipt itself at 2048 bytes.  The older 1536-byte
# implementation reserved the remaining 512 bytes of MAX_CONTEXT_BYTES for
# fixed prose, but an exact registry path repeated across up to four actionable
# commands makes those budgets independent.  Keep both bounded explicitly.
MAX_RECEIPT_BYTES = 2048
MAX_CONTEXT_BYTES = 8 * 1024
MAX_JOB_REGISTRY_BYTES = 1024
MAX_LEDGER_BYTES = 4 * 1024 * 1024
MAX_DELIVERIES = 4096
HUMAN_GATE_CAPABILITY = "human_gate_delivery"
HUMAN_GATE_CAPABILITY_VERSION = 1
MAX_THREAD_LINEAGE = 16
INTERNAL_ID_PREFIX = "hearting-managed:"
ID_PATTERN = re.compile(r"^[A-Za-z0-9._:@/+\-=]{1,256}$")
FLEET_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,256}$")
from dispatch_receipt_identity import CANONICAL_RECEIPT_KEYS, CANONICAL_CHILD_KEYS
ALLOWED_RECEIPT_KEYS = CANONICAL_RECEIPT_KEYS | {"delivery_timing"}
ALLOWED_CHILD_KEYS = CANONICAL_CHILD_KEYS
from dispatch_receipt_identity import (
    COMPLETION_REASONS as ALLOWED_REASONS, COMPLETION_ACTIONS as REQUIRED_ACTIONS,
    TERMINAL_CLASSIFICATIONS, completion_classification,
)
AGENT_HOME = Path(__file__).resolve().parents[1]


class GatewayError(RuntimeError):
    """The gateway cannot preserve its delivery contract."""


def canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def request_key(value: Any) -> tuple[str, Any] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, str)):
        return (type(value).__name__, value)
    return None


def turn_from_message(message: dict[str, Any]) -> dict[str, Any] | None:
    params = message.get("params")
    if isinstance(params, dict) and isinstance(params.get("turn"), dict):
        return params["turn"]
    result = message.get("result")
    if isinstance(result, dict) and isinstance(result.get("turn"), dict):
        return result["turn"]
    return None


def turn_id_from_message(message: dict[str, Any]) -> str:
    params = message.get("params")
    if isinstance(params, dict):
        if isinstance(params.get("turnId"), str):
            return params["turnId"]
        turn = params.get("turn")
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            return turn["id"]
    result = message.get("result")
    if isinstance(result, dict):
        if isinstance(result.get("turnId"), str):
            return result["turnId"]
        turn = result.get("turn")
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            return turn["id"]
    return ""


def thread_id_from_message(message: dict[str, Any]) -> str:
    params = message.get("params")
    if isinstance(params, dict) and isinstance(params.get("threadId"), str):
        return params["threadId"]
    result = message.get("result")
    if isinstance(result, dict):
        thread = result.get("thread")
        if isinstance(thread, dict) and isinstance(thread.get("id"), str):
            return thread["id"]
    return ""


def thread_from_message(message: dict[str, Any]) -> dict[str, Any] | None:
    result = message.get("result")
    if isinstance(result, dict) and isinstance(result.get("thread"), dict):
        return result["thread"]
    params = message.get("params")
    if isinstance(params, dict) and isinstance(params.get("thread"), dict):
        return params["thread"]
    return None


class WebSocket:
    """Minimal RFC 6455 text transport for App Server Unix sockets."""

    def __init__(self, connection: socket.socket, *, mask_outbound: bool) -> None:
        self.connection = connection
        self.mask_outbound = mask_outbound
        self._buffer = bytearray()
        self._write_lock = threading.Lock()
        self._closed = False

    @staticmethod
    def _read_headers(connection: socket.socket) -> tuple[bytes, bytes]:
        value = bytearray()
        while b"\r\n\r\n" not in value:
            chunk = connection.recv(4096)
            if not chunk:
                raise EOFError
            value.extend(chunk)
            if len(value) > 65536:
                raise GatewayError("websocket-upgrade-oversized")
        return bytes(value).split(b"\r\n\r\n", 1)

    @classmethod
    def accept(cls, connection: socket.socket) -> "WebSocket":
        headers, remainder = cls._read_headers(connection)
        lines = headers.decode("latin-1").split("\r\n")
        parsed: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                parsed[name.strip().lower()] = value.strip()
        key = parsed.get("sec-websocket-key", "")
        if (
            not lines
            or not lines[0].startswith("GET ")
            or parsed.get("upgrade", "").lower() != "websocket"
            or not key
        ):
            raise GatewayError("websocket-upgrade-invalid")
        accept = base64.b64encode(
            hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            ).digest()
        ).decode("ascii")
        connection.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        websocket = cls(connection, mask_outbound=False)
        websocket._buffer.extend(remainder)
        return websocket

    @classmethod
    def connect_unix(cls, path: Path) -> "WebSocket":
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(10.0)
        try:
            connection.connect(str(path))
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            connection.sendall(
                (
                    "GET /rpc HTTP/1.1\r\n"
                    "Host: localhost\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            headers, remainder = cls._read_headers(connection)
            lines = headers.decode("latin-1").split("\r\n")
            if not lines or " 101 " not in f" {lines[0]} ":
                raise GatewayError("upstream-websocket-upgrade-rejected")
            parsed: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    parsed[name.strip().lower()] = value.strip()
            expected = base64.b64encode(
                hashlib.sha1(
                    (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode(
                        "ascii"
                    )
                ).digest()
            ).decode("ascii")
            if parsed.get("sec-websocket-accept") != expected:
                raise GatewayError("upstream-websocket-accept-mismatch")
            connection.settimeout(None)
            websocket = cls(connection, mask_outbound=True)
            websocket._buffer.extend(remainder)
            return websocket
        except Exception:
            connection.close()
            raise

    def _recv_exact(self, size: int) -> bytes:
        value = bytearray()
        if self._buffer:
            take = min(size, len(self._buffer))
            value.extend(self._buffer[:take])
            del self._buffer[:take]
        while len(value) < size:
            chunk = self.connection.recv(size - len(value))
            if not chunk:
                raise EOFError
            value.extend(chunk)
        return bytes(value)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._recv_exact(2)
        final = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > MAX_FRAME_BYTES:
            raise GatewayError("websocket-frame-oversized")
        mask = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length)
        if masked:
            payload = bytes(
                byte ^ mask[index % 4] for index, byte in enumerate(payload)
            )
        return final, opcode, payload

    def _write_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise EOFError
        first = 0x80 | opcode
        length = len(payload)
        mask_bit = 0x80 if self.mask_outbound else 0
        if length < 126:
            header = bytes((first, mask_bit | length))
        elif length <= 0xFFFF:
            header = bytes((first, mask_bit | 126)) + struct.pack("!H", length)
        else:
            header = bytes((first, mask_bit | 127)) + struct.pack("!Q", length)
        if self.mask_outbound:
            mask = os.urandom(4)
            payload = bytes(
                byte ^ mask[index % 4] for index, byte in enumerate(payload)
            )
            frame = header + mask + payload
        else:
            frame = header + payload
        with self._write_lock:
            self.connection.sendall(frame)

    def read_json(self) -> dict[str, Any]:
        fragments = bytearray()
        fragment_opcode = 0
        while True:
            final, opcode, payload = self._read_frame()
            if opcode == 0x8:
                raise EOFError
            if opcode == 0x9:
                self._write_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                fragments = bytearray(payload)
                fragment_opcode = opcode
            elif opcode == 0x0 and fragment_opcode:
                fragments.extend(payload)
            else:
                raise GatewayError("websocket-unsupported-opcode")
            if not final:
                continue
            if fragment_opcode != 0x1:
                raise GatewayError("websocket-nontext-message")
            try:
                value = json.loads(bytes(fragments).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise GatewayError("websocket-json-invalid") from exc
            if not isinstance(value, dict):
                raise GatewayError("websocket-json-shape-invalid")
            return value

    def write_json(self, value: dict[str, Any]) -> None:
        encoded = canonical(value).encode("utf-8")
        if len(encoded) > MAX_FRAME_BYTES:
            raise GatewayError("websocket-json-oversized")
        self._write_frame(0x1, encoded)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.connection.close()


class DeliveryLedger:
    """Durable gateway-owned delivery state."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.value = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.is_symlink() or self.path.stat().st_size > MAX_LEDGER_BYTES:
                raise GatewayError("ledger-file-unsafe")
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schema_version": 1, "deliveries": {}}
        except (OSError, ValueError, TypeError) as exc:
            raise GatewayError("ledger-unreadable") from exc
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != 1
            or not isinstance(value.get("deliveries"), dict)
            or len(value["deliveries"]) > MAX_DELIVERIES
        ):
            raise GatewayError("ledger-schema-invalid")
        for delivery_id, row in value["deliveries"].items():
            if (
                not isinstance(delivery_id, str)
                or not isinstance(row, dict)
                or row.get("state")
                not in {"prepared", "sent", "accepted", "rejected"}
            ):
                raise GatewayError("ledger-row-invalid")
        return value

    def get(self, delivery_id: str) -> dict[str, Any] | None:
        row = self.value["deliveries"].get(delivery_id)
        return dict(row) if isinstance(row, dict) else None

    # SD-111 P5 (A-23): the pending-delivery record is the single authority
    # over completion-delivery state; this ledger is its projection, never a
    # second independent commit. `_transition` is private -- the class's own
    # internal completion machinery (below) still calls it directly, but no
    # external module may. `project_from_pending_delivery` is the ledger's
    # only public state-transition entry point. Graded `structural` (plan
    # §7.1-4): one public entry point is design enforcement, not proof that
    # no second commit path exists anywhere in this file.
    _PENDING_DELIVERY_LEDGER_STATE = {
        "pending": "prepared",
        "claimed": "prepared",
        "sent-ambiguous": "sent",
        "acked": "accepted",
        "expired": "rejected",
    }

    def project_from_pending_delivery(self, record: dict[str, Any]) -> dict[str, Any]:
        """Project one already-authoritative `dispatch_pending_delivery`
        record's state onto this ledger. A malformed or unrecognized record
        raises a typed `GatewayError` and leaves the ledger at exactly its
        value before this call -- a projection failure never applies
        partially and never manufactures a second authority (§4.4's
        "materialization is not a carrier side effect" invariant, applied
        here to projection instead)."""

        if not isinstance(record, dict):
            raise GatewayError("ledger-projection-source-invalid")
        delivery_id = record.get("delivery_id")
        state = self._PENDING_DELIVERY_LEDGER_STATE.get(record.get("state"))
        receipt_digest = record.get("receipt_digest")
        parent_attempt_id = record.get("parent_attempt_id")
        if (
            not isinstance(delivery_id, str) or not delivery_id
            or state is None
            or not isinstance(receipt_digest, str) or not receipt_digest
            or not isinstance(parent_attempt_id, str) or not parent_attempt_id
        ):
            raise GatewayError("ledger-projection-source-invalid")
        receipt = record.get("receipt")
        thread_id = ""
        if isinstance(receipt, dict) and isinstance(receipt.get("job_registry"), str):
            thread_id = receipt["job_registry"]
        snapshot = copy.deepcopy(self.value)
        try:
            return self._transition(
                delivery_id,
                state,
                thread_id=thread_id,
                parent_attempt_id=parent_attempt_id,
                sealed_batch_id=delivery_id,
                receipt_digest=receipt_digest,
            )
        except GatewayError:
            self.value = snapshot
            raise

    def _transition(
        self,
        delivery_id: str,
        state: str,
        *,
        thread_id: str,
        parent_attempt_id: str,
        sealed_batch_id: str,
        receipt_digest: str,
        action: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        previous = self.value["deliveries"].get(delivery_id)
        prior = previous.get("state") if isinstance(previous, dict) else None
        allowed = {
            None: {"prepared"},
            "prepared": {"prepared", "sent", "rejected"},
            "sent": {"sent", "accepted", "rejected"},
            "accepted": {"accepted"},
            "rejected": {"rejected"},
        }
        if state not in allowed.get(prior, set()):
            raise GatewayError("ledger-transition-conflict")
        row = {
            "state": state,
            "thread_id": thread_id,
            "parent_attempt_id": parent_attempt_id,
            "sealed_batch_id": sealed_batch_id,
            "receipt_digest": receipt_digest,
            "action": action or (previous or {}).get("action"),
            "reason": reason,
            "updated_at_ns": time.time_ns(),
        }
        if previous:
            for key in (
                "thread_id", "parent_attempt_id",
                "sealed_batch_id", "receipt_digest",
            ):
                if previous.get(key) != row[key]:
                    raise GatewayError("ledger-identity-conflict")
        self.value["deliveries"][delivery_id] = row
        self._write()
        return dict(row)

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        encoded = (canonical(self.value) + "\n").encode("utf-8")
        if len(encoded) > MAX_LEDGER_BYTES:
            raise GatewayError("ledger-oversized")
        descriptor, raw = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent
        )
        temporary = Path(raw)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


# Plain mutable classes, not @dataclass: this module is hyphenated (loaded
# elsewhere by file-spec without guaranteed sys.modules registration), and a
# module-level @dataclass under `from __future__ import annotations` breaks
# CPython's string-annotation resolution in that load mode (see D0 in
# claude-session-supervisor.py / dispatch_completion_join.test.py). All three
# classes here are mutated field-by-field after construction.
class PendingInternal:
    def __init__(
        self,
        kind: str,
        thread_id: str,
        request_id: str = "",
        delivery_id: str = "",
        identity: dict[str, str] | None = None,
        receipt: dict[str, Any] | None = None,
        tui_request_id: Any = None,
        deferred_after_steer: bool = False,
        event: threading.Event | None = None,
        outcome: dict[str, Any] | None = None,
        recipient_epoch: int | None = None,
        binding_generation: int | None = None,
    ):
        self.kind = kind
        self.thread_id = thread_id
        self.request_id = request_id
        self.delivery_id = delivery_id
        self.identity = identity if identity is not None else {}
        self.receipt = receipt
        self.recipient_epoch = recipient_epoch if recipient_epoch is not None else (receipt or {}).get("recipient_epoch")
        self.binding_generation = (
            binding_generation
            if binding_generation is not None
            else (receipt or {}).get("binding_generation")
        )
        self.tui_request_id = tui_request_id
        self.deferred_after_steer = deferred_after_steer
        self.event = event if event is not None else threading.Event()
        self.outcome = outcome


class QueuedManual:
    def __init__(self, request_id: Any, params: dict[str, Any]):
        self.request_id = request_id
        self.params = params


class PendingServerRequest:
    """One exact server-initiated request on the current App Server socket."""

    def __init__(
        self,
        *,
        request_id: Any,
        method: str,
        params: dict[str, Any],
        thread_id: str,
        turn_id: str | None,
        item_id: str | None,
        kind: str,
        epoch: int,
        binding_generation: int,
        received_at: float,
    ) -> None:
        self.request_id = request_id
        self.method = method
        self.params = params
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.item_id = item_id
        self.kind = kind
        self.epoch = epoch
        self.binding_generation = binding_generation
        self.received_at = received_at
        self.state = "open"
        self.ambiguous = False
        self.action_id = ""


class ThreadState:
    def __init__(
        self,
        active_turn_id: str = "",
        active_turn: dict[str, Any] | None = None,
        steer_ready: bool = False,
        pending_start_id: tuple[str, Any] | None = None,
        pending_start_owner: str = "",
        queued: list[PendingInternal | QueuedManual] | None = None,
        idle_completions: list[PendingInternal] | None = None,
    ):
        self.active_turn_id = active_turn_id
        self.active_turn = active_turn
        self.steer_ready = steer_ready
        self.pending_start_id = pending_start_id
        self.pending_start_owner = pending_start_owner
        self.queued = queued if queued is not None else []
        self.idle_completions = idle_completions if idle_completions is not None else []


class ManagedGateway:
    def __init__(
        self,
        *,
        listen_path: Path,
        upstream_path: Path,
        control_path: Path,
        ledger_path: Path,
        trace_path: Path | None = None,
        fault: str = "none",
        accept_stage_advance: bool = False,
        session_registry_pid: int | None = None,
    ) -> None:
        self.listen_path = listen_path
        self.upstream_path = upstream_path
        self.control_path = control_path
        self.ledger = DeliveryLedger(ledger_path)
        self.trace_path = trace_path
        self.fault = fault
        # SD-110 13.32.1-(3)B: whether this gateway has negotiated the v3
        # receipt schema. Defaults False -- an un-negotiated gateway takes the
        # literal, unmodified v2 validation path (A-18 byte-identity).
        self._accept_stage_advance = accept_stage_advance
        self._fault_used = False
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._front_listener: socket.socket | None = None
        self._control_listener: socket.socket | None = None
        self._tui: WebSocket | None = None
        self._upstream: WebSocket | None = None
        self._epoch = 0
        self._current_thread_id = ""
        # Parent ingress binding: the identity dispatch readiness and
        # completion delivery compare against. Distinct from
        # _current_thread_id (last-witnessed thread, kept for bookkeeping).
        self._binding_thread_id = ""
        self._binding_source = ""
        self._binding_generation = 0
        self._binding_blocked = False
        self._binding_session_id = ""
        self._binding_session_id_state = "unverified"
        self._transition_sequence = 0
        self._latest_transition_sequence = 0
        self._last_transition: dict[str, Any] = {}
        self._sibling_thread_ids: list[str] = []
        self._launcher_thread_id = ""
        self._transition_history: list[str] = []
        # Fork metadata is separate from visible navigation authority.
        self._thread_predecessors: dict[str, str] = {}
        self._threads: dict[str, ThreadState] = {}
        self._tui_requests: dict[tuple[str, Any], tuple[str, dict[str, Any]]] = {}
        self._pending_transitions: dict[tuple[str, Any], dict[str, Any]] = {}
        # Herdr is optional provenance only. Managed sessions remain usable
        # without it, and these identifiers never authorize a transition.
        self._herdr_provenance = {
            key: value for key in
            ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID")
            if (value := os.environ.get(key, ""))
        }
        self._appserver_requests: dict[
            tuple[str, tuple[str, Any]], PendingServerRequest
        ] = {}
        # Body-free terminal records prevent a late TUI reply or a repeated
        # Fleet action from answering a request twice. They are scoped to the
        # current App Server connection epoch and are never written to disk.
        self._retired_appserver_requests: dict[
            tuple[str, tuple[str, Any]], dict[str, Any]
        ] = {}
        self._interaction_actions: dict[str, tuple[str, dict[str, Any]]] = {}
        self._internal: dict[tuple[str, Any], PendingInternal] = {}
        self._delivery_pending: dict[str, PendingInternal] = {}
        self._next_internal_id = 1
        # B-2b: the app-server pid whose session_registry record this gateway may
        # update (None for an unmanaged/proof gateway run — writes are then skipped
        # entirely). Field updates are merged here under `_lock`; the actual file I/O
        # runs OUTSIDE the lock (see `_flush_registry_write`, R3) so a slow or failing
        # write can never delay the JSON-RPC relay path.
        self._session_registry_pid = session_registry_pid
        self._pending_registry_fields: dict[str, Any] | None = None

    def trace(self, event: str, **fields: Any) -> None:
        if self.trace_path is None:
            return
        allowed = {
            "epoch", "method", "thread_id", "turn_id", "delivery_id",
            "action", "status", "reason", "delivery_timing_schema_version",
            *DELIVERY_TIMING_POINTS,
        }
        row = {
            "event": event,
            "time": round(time.monotonic(), 6),
            **{key: value for key, value in fields.items() if key in allowed},
        }
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        with self.trace_path.open("a", encoding="utf-8") as handle:
            handle.write(canonical(row) + "\n")

    def _new_internal_id(self) -> str:
        value = f"{INTERNAL_ID_PREFIX}{self._next_internal_id}"
        self._next_internal_id += 1
        return value

    def _merge_pending_registry_fields_locked(self, fields: dict[str, Any]) -> None:
        """Record session_registry field updates; must be called with `_lock` held.
        No file I/O here (R3) — `_upstream_loop` flushes after releasing the lock."""
        if not self._session_registry_pid:
            return
        if self._pending_registry_fields is None:
            self._pending_registry_fields = {}
        self._pending_registry_fields.update(fields)

    def _take_pending_registry_fields_locked(self) -> dict[str, Any] | None:
        fields = self._pending_registry_fields
        self._pending_registry_fields = None
        return fields

    def _flush_registry_write(self, fields: dict[str, Any] | None) -> None:
        """Write outside `_lock`, fail-soft like `_publish_wait_locked` (:984) —
        this must never be the reason a JSON-RPC message is delayed or dropped."""
        if not fields or not self._session_registry_pid:
            return
        try:
            session_registry.write("codex", self._session_registry_pid, fields)
        except Exception:
            pass

    @staticmethod
    def _bind_listener(path: Path) -> socket.socket:
        if path.exists() or path.is_symlink():
            raise GatewayError(f"socket-path-exists:{path}")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(16)
        return listener

    def serve_forever(self) -> None:
        self._front_listener = self._bind_listener(self.listen_path)
        self._control_listener = self._bind_listener(self.control_path)
        control_thread = threading.Thread(
            target=self._control_loop,
            name="managed-gateway-control",
            daemon=True,
        )
        control_thread.start()
        self.trace("gateway-ready")
        try:
            while not self._stop.is_set():
                try:
                    connection, _ = self._front_listener.accept()
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                self._serve_tui(connection)
        finally:
            self.close()
            control_thread.join(timeout=2)

    def _serve_tui(self, connection: socket.socket) -> None:
        tui: WebSocket | None = None
        upstream: WebSocket | None = None
        epoch = 0
        reader: threading.Thread | None = None
        try:
            tui = WebSocket.accept(connection)
            upstream = WebSocket.connect_unix(self.upstream_path)
            with self._lock:
                if self._tui is not None or self._upstream is not None:
                    raise GatewayError("tui-already-connected")
                self._epoch += 1
                epoch = self._epoch
                self._tui = tui
                self._upstream = upstream
                self._current_thread_id = ""
                self._binding_thread_id = ""
                self._binding_source = ""
                self._binding_generation = 0
                self._binding_blocked = False
                self._binding_session_id = ""
                self._binding_session_id_state = "unverified"
                self._transition_sequence = 0
                self._latest_transition_sequence = 0
                self._last_transition = {}
                self._sibling_thread_ids.clear()
                self._launcher_thread_id = ""
                self._transition_history.clear()
                self._thread_predecessors.clear()
                self._threads.clear()
                self._tui_requests.clear()
                self._pending_transitions.clear()
                self._retired_appserver_requests.clear()
                for thread_id in {
                    identity[0] for identity in self._appserver_requests
                }:
                    self._clear_thread_requests_locked(thread_id)
                self._appserver_requests.clear()
                self._internal.clear()
                self._delivery_pending.clear()
            self.trace("tui-connected", epoch=epoch)
            reader = threading.Thread(
                target=self._upstream_loop,
                args=(upstream, epoch),
                name=f"managed-gateway-upstream-{epoch}",
                daemon=True,
            )
            reader.start()
            while not self._stop.is_set():
                self._handle_tui_message(tui.read_json(), epoch)
        except (EOFError, OSError, GatewayError) as exc:
            self.trace(
                "tui-disconnected", epoch=epoch, reason=type(exc).__name__
            )
        finally:
            self._disconnect_epoch(epoch, tui, upstream)
            if reader is not None:
                reader.join(timeout=2)

    def _upstream_loop(self, upstream: WebSocket, epoch: int) -> None:
        try:
            while not self._stop.is_set():
                message = upstream.read_json()
                pending_registry_fields = None
                with self._lock:
                    if epoch != self._epoch or upstream is not self._upstream:
                        return
                    self._handle_upstream_locked(message)
                    pending_registry_fields = self._take_pending_registry_fields_locked()
                self._flush_registry_write(pending_registry_fields)
        except (EOFError, OSError, GatewayError) as exc:
            self.trace(
                "upstream-disconnected", epoch=epoch, reason=type(exc).__name__
            )
        finally:
            self._disconnect_epoch(epoch, None, upstream)

    def _disconnect_epoch(
        self,
        epoch: int,
        tui: WebSocket | None,
        upstream: WebSocket | None,
    ) -> None:
        with self._lock:
            if epoch and epoch == self._epoch:
                for pending in list(self._delivery_pending.values()):
                    row = self.ledger.get(pending.delivery_id)
                    status = (
                        "sent-ambiguous"
                        if row and row.get("state") == "sent"
                        else "retryable"
                    )
                    pending.outcome = {
                        "schema_version": 1,
                        "status": status,
                        "delivery_id": pending.delivery_id,
                        "reason": "transport-disconnected",
                    }
                    pending.event.set()
                self._delivery_pending.clear()
                self._internal.clear()
                self._tui_requests.clear()
                self._pending_transitions.clear()
                for thread_id in {
                    identity[0] for identity in self._appserver_requests
                }:
                    self._clear_thread_requests_locked(thread_id)
                self._appserver_requests.clear()
                self._threads.clear()
                self._current_thread_id = ""
                self._binding_thread_id = ""
                self._binding_source = ""
                self._binding_generation = 0
                self._binding_blocked = False
                self._binding_session_id = ""
                self._binding_session_id_state = "unverified"
                self._transition_sequence = 0
                self._latest_transition_sequence = 0
                self._last_transition = {}
                self._sibling_thread_ids.clear()
                self._launcher_thread_id = ""
                self._transition_history.clear()
                self._thread_predecessors.clear()
                current_tui = self._tui
                current_upstream = self._upstream
                self._tui = None
                self._upstream = None
            else:
                current_tui = None
                current_upstream = None
        seen: set[int] = set()
        for websocket in (tui, upstream, current_tui, current_upstream):
            if websocket is not None and id(websocket) not in seen:
                seen.add(id(websocket))
                websocket.close()

    def _handle_tui_message(self, message: dict[str, Any], epoch: int) -> None:
        with self._lock:
            if epoch != self._epoch or self._upstream is None:
                raise GatewayError("tui-epoch-stale")
            method = message.get("method")
            response_key = (
                request_key(message.get("id")) if "id" in message else None
            )
            native_server_response: tuple[str, tuple[str, Any]] | None = None
            if (
                response_key is not None
                and "method" not in message
                and ("result" in message or "error" in message)
                and response_key not in self._tui_requests
            ):
                action, identity = self._prepare_tui_server_response_locked(
                    response_key
                )
                if action == "suppress":
                    return
                native_server_response = identity
            if method == "turn/start" and "id" in message:
                params = message.get("params")
                if not isinstance(params, dict):
                    self._send_tui_error_locked(
                        message.get("id"), -32602, "turn/start params invalid"
                    )
                    return
                self._handle_manual_start_locked(message.get("id"), params)
                return
            key = request_key(message.get("id")) if "id" in message else None
            if key is not None and isinstance(method, str):
                params = message.get("params")
                copied_params = dict(params) if isinstance(params, dict) else {}
                self._tui_requests[key] = (method, copied_params)
                if method in {"thread/start", "thread/resume", "thread/fork"}:
                    self._transition_sequence += 1
                    self._latest_transition_sequence = self._transition_sequence
                    self._pending_transitions[key] = {
                        "epoch": epoch,
                        "sequence": self._transition_sequence,
                        "method": method,
                        "params": copied_params,
                        "prior_thread_id": self._binding_thread_id,
                        "prior_generation": self._binding_generation,
                    }
            try:
                self._upstream.write_json(message)
            except OSError:
                if native_server_response is not None:
                    self._set_retired_request_state_locked(
                        native_server_response, "unknown"
                    )
                raise
            if native_server_response is not None:
                self._set_retired_request_state_locked(
                    native_server_response, "submitted"
                )
            self.trace("tui-forward", method=str(method or ""))

    def _handle_manual_start_locked(
        self, request_id: Any, params: dict[str, Any]
    ) -> None:
        key = request_key(request_id)
        thread_id = params.get("threadId")
        if (
            key is None
            or not isinstance(thread_id, str)
            or not ID_PATTERN.fullmatch(thread_id)
        ):
            self._send_tui_error_locked(
                request_id, -32602, "turn/start identity invalid"
            )
            return
        # An unwitnessed manual turn/start request is not gateway-witnessed
        # lineage evidence: it must not establish, advance, or move the
        # parent ingress binding. Per-thread bookkeeping is unaffected.
        state = self._threads.setdefault(thread_id, ThreadState())
        if state.active_turn_id and state.steer_ready:
            self._send_manual_steer_locked(request_id, params, state)
            return
        if state.active_turn_id or state.pending_start_id is not None:
            state.queued.append(
                QueuedManual(request_id=request_id, params=dict(params))
            )
            self.trace("manual-queued", thread_id=thread_id)
            return
        self._tui_requests[key] = ("turn/start", dict(params))
        state.steer_ready = False
        state.pending_start_id = key
        state.pending_start_owner = "manual"
        self._upstream_required_locked().write_json(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "turn/start",
                "params": params,
            }
        )
        self.trace("manual-start", thread_id=thread_id, action="start")

    def _send_manual_steer_locked(
        self,
        request_id: Any,
        params: dict[str, Any],
        state: ThreadState,
    ) -> None:
        thread_id = str(params["threadId"])
        internal_id = self._new_internal_id()
        pending = PendingInternal(
            kind="manual-steer",
            thread_id=thread_id,
            request_id=internal_id,
            tui_request_id=request_id,
        )
        key = request_key(internal_id)
        assert key is not None
        self._internal[key] = pending
        steer_params = {
            "threadId": thread_id,
            "expectedTurnId": state.active_turn_id,
            "input": params.get("input", []),
        }
        for name in (
            "additionalContext",
            "clientUserMessageId",
            "responsesapiClientMetadata",
        ):
            if name in params:
                steer_params[name] = params[name]
        self._upstream_required_locked().write_json(
            {
                "jsonrpc": "2.0",
                "id": internal_id,
                "method": "turn/steer",
                "params": steer_params,
            }
        )
        self.trace(
            "manual-steer",
            thread_id=thread_id,
            turn_id=state.active_turn_id,
            action="steer",
        )

    def _handle_upstream_locked(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        key = request_key(message.get("id")) if "id" in message else None
        if method in {"item/started", "item/completed"}:
            params = message.get("params")
            item = params.get("item") if isinstance(params, dict) else None
            state = self._threads.get(thread_id_from_message(message))
            if (isinstance(item, dict) and item.get("type") == "fileChange"
                    and isinstance(item.get("id"), str) and state is not None
                    and state.active_turn_id == turn_id_from_message(message)):
                # Retain the actual native item in the existing current-turn
                # object. It is erased with that turn and never enters status.
                affected = [pending for pending in self._appserver_requests.values()
                            if pending.thread_id == thread_id_from_message(message)
                            and pending.turn_id == state.active_turn_id
                            and pending.item_id == item["id"]
                            and pending.method == "item/fileChange/requestApproval"]
                previous_targets = [self._file_change_targets_locked(pending)
                                    for pending in affected]
                turn = dict(state.active_turn or self._minimal_turn(state.active_turn_id))
                previous_items = turn.get("items")
                previous_items = previous_items if isinstance(previous_items, list) else []
                items = [old for old in previous_items
                         if not isinstance(old, dict) or old.get("id") != item["id"]]
                turn["items"] = items + [copy.deepcopy(item)]
                state.active_turn = turn
                for pending, previous in zip(affected, previous_targets):
                    if previous != self._file_change_targets_locked(pending):
                        pending.binding_generation += 1
        if isinstance(method, str) and self._interaction_kind(method) is not None:
            pending = self._pending_server_interaction_locked(message, key)
            if pending is not None:
                request_key_value = request_key(pending.request_id)
                assert request_key_value is not None
                identity = (pending.thread_id, request_key_value)
                existing = self._appserver_requests.get(identity)
                if existing is None and identity not in self._retired_appserver_requests:
                    self._appserver_requests[identity] = pending
                    self._publish_wait_locked(pending.thread_id)
                elif existing is not None and (
                    existing.method != pending.method
                    or existing.params != pending.params
                ):
                    existing.ambiguous = True
                if method == "item/tool/requestUserInput":
                    # Preserve the native question while preventing the
                    # gateway-owned TUI from expiring it on a local timer.
                    params = message["params"]
                    projected = dict(params)
                    if isinstance(params.get("isBlocking"), bool):
                        projected["isBlocking"] = True
                    if "autoResolutionMs" in params:
                        projected["autoResolutionMs"] = None
                    if projected != params:
                        message = {**message, "params": projected}
        elif method == "serverRequest/resolved":
            params = message.get("params")
            if isinstance(params, dict):
                thread_id = params.get("threadId")
                resolved = request_key(params.get("requestId"))
                if (
                    isinstance(thread_id, str)
                    and FLEET_SESSION_PATTERN.fullmatch(thread_id)
                    and resolved is not None
                ):
                    self._resolve_appserver_request_locked(
                        thread_id, resolved, state="resolved"
                    )
        if key is not None and key in self._internal:
            self._handle_internal_response_locked(
                self._internal.pop(key), message
            )
            return
        if key is not None and ("result" in message or "error" in message):
            tracked = self._tui_requests.pop(key, None)
            if tracked is not None:
                transition = self._pending_transitions.pop(key, None)
                self._track_tui_response_locked(
                    key, tracked[0], tracked[1], message, transition=transition
                )
            self._send_tui_locked(message)
            return
        if method == "turn/started":
            thread_id = thread_id_from_message(message)
            turn_id = turn_id_from_message(message)
            if thread_id and turn_id:
                self._cancel_replaced_requests_locked(thread_id, turn_id)
                state = self._threads.setdefault(thread_id, ThreadState())
                state.active_turn_id = turn_id
                state.active_turn = turn_from_message(message)
                state.steer_ready = True
                # App Server notifications cover every thread sharing the
                # upstream connection, including native subagents.  They are
                # useful per-thread state, but are not ingress-lineage proof.
                # Only a witnessed thread start/resume/fork response may
                # establish or move the parent binding (see
                # _track_tui_response_locked); an unwitnessed notification
                # must never do so, even when no binding exists yet.
                if not self._current_thread_id:
                    self._current_thread_id = thread_id
                self.trace(
                    "turn-started", thread_id=thread_id, turn_id=turn_id
                )
                if state.pending_start_id is None and state.queued:
                    self._drain_queued_locked(state)
                # B-2b: only the bound thread's activity describes THIS gateway's
                # single session_registry row — an unrelated sibling/subagent thread
                # turn must not flap its status.
                if thread_id == self._binding_thread_id:
                    now_ms = int(time.time() * 1000)
                    self._merge_pending_registry_fields_locked(
                        {"status": "busy", "statusUpdatedAt": now_ms, "updatedAt": now_ms}
                    )
        elif method == "turn/completed":
            thread_id = thread_id_from_message(message)
            turn_id = turn_id_from_message(message)
            if thread_id:
                self._clear_thread_requests_locked(
                    thread_id, state="cancelled"
                )
            state = self._threads.get(thread_id)
            if state is not None and (
                not turn_id or state.active_turn_id == turn_id
            ):
                state.active_turn_id = ""
                state.active_turn = None
                state.steer_ready = False
                self._start_next_idle_completion_locked(state)
            self.trace(
                "turn-completed", thread_id=thread_id, turn_id=turn_id
            )
            if thread_id and thread_id == self._binding_thread_id:
                now_ms = int(time.time() * 1000)
                self._merge_pending_registry_fields_locked(
                    {"status": "idle", "statusUpdatedAt": now_ms, "updatedAt": now_ms}
                )
        elif method == "turn/aborted":
            thread_id = thread_id_from_message(message)
            if thread_id:
                self._clear_thread_requests_locked(
                    thread_id, state="cancelled"
                )
        elif method == "item/completed":
            params = message.get("params")
            item = params.get("item") if isinstance(params, dict) else None
            thread_id = thread_id_from_message(message)
            turn_id = turn_id_from_message(message)
            item_id = item.get("id") if isinstance(item, dict) else None
            item_status = item.get("status") if isinstance(item, dict) else None
            if (
                isinstance(thread_id, str)
                and isinstance(turn_id, str)
                and isinstance(item_id, str)
                and item_status in {"completed", "failed", "declined"}
            ):
                for identity, retired in list(self._retired_appserver_requests.items()):
                    ref = retired.get("ref", {})
                    if (
                        ref.get("session_id") == thread_id
                        and ref.get("turn_id") == turn_id
                        and ref.get("item_id") == item_id
                        and retired.get("state") in {"submitted", "received"}
                    ):
                        self._set_retired_request_state_locked(
                            identity, "applied"
                        )
        self._send_tui_locked(message)

    def _publish_wait_locked(self, thread_id: str) -> None:
        try:
            pending = [
                waiting
                for (current, _), waiting in self._appserver_requests.items()
                if current == thread_id
            ]
            existing = fleet_interaction.read_wait(thread_id, "codex")
            if pending:
                if (
                    existing is None
                    or existing.get("source") in ("codex-appserver", "codex-question")
                ):
                    fleet_interaction.set_wait(
                        thread_id,
                        "codex",
                        ("approval" if all(self._interaction_kind(item.method) == "approval"
                                           for item in pending) else "decision"),
                        "codex-appserver",
                        now=min(item.received_at for item in pending),
                        request_id=(pending[0].request_id if len(pending) == 1 else None),
                        turn_id=(pending[0].turn_id if len(pending) == 1 else None),
                        item_id=(pending[0].item_id if len(pending) == 1 else None),
                    )
            elif existing and existing.get("source") in ("codex-appserver", "codex-question"):
                retired = self._retired_appserver_requests.get(
                    (thread_id, request_key(existing.get("request_id"))), {})
                reason = {"applied": "answered", "received": "answered",
                          "cancelled": "cancelled", "expired": "expired"}.get(retired.get("state"), "closed")
                if retired.get("state") == "submitted" and retired.get("action_id"):
                    reason = "answered"  # the selected-response path already wrote the reply
                fleet_interaction.clear_wait(thread_id, "codex", reason=reason)
        except Exception:
            pass

    def _clear_thread_requests_locked(
        self, thread_id: str, *, state: str = "unknown"
    ) -> None:
        keys = [
            identity
            for identity in self._appserver_requests
            if identity[0] == thread_id
        ]
        for key in keys:
            pending = self._appserver_requests.pop(key, None)
            if pending is not None:
                self._retire_server_request_locked(pending, state)
        self._publish_wait_locked(thread_id)

    def _prepare_tui_server_response_locked(
        self, key: tuple[str, Any]
    ) -> tuple[str, tuple[str, tuple[str, Any]] | None]:
        matches = [
            identity
            for identity in self._appserver_requests
            if identity[1] == key
        ]
        retired = [
            identity
            for identity in self._retired_appserver_requests
            if identity[1] == key
        ]
        if len(matches) == 1 and not retired:
            pending = self._appserver_requests.pop(matches[0])
            self._retire_server_request_locked(pending, "submitted")
            self._publish_wait_locked(pending.thread_id)
            return "forward", matches[0]
        if matches:
            # A native TUI response already carries the original JSON-RPC
            # id. When that id collides across threads or a retired request,
            # only the App Server can disambiguate it; preserve the native
            # relay and do not attribute the response to either wait marker.
            return "forward", None
        if retired:
            return "suppress", None
        return "forward", None

    def _resolve_appserver_request_locked(
        self,
        thread_id: str,
        key: tuple[str, Any],
        *,
        state: str = "resolved",
    ) -> None:
        identity = (thread_id, key)
        pending = self._appserver_requests.pop(identity, None)
        if pending is not None:
            terminal_state = (
                "received" if pending.state == "submitted" else "unknown"
            ) if state == "resolved" else state
            self._retire_server_request_locked(pending, terminal_state)
        else:
            retired = self._retired_appserver_requests.get(identity)
            if retired is not None and retired.get("state") == "submitted":
                self._set_retired_request_state_locked(identity, "received")
            else:
                return
        self._publish_wait_locked(thread_id)

    @staticmethod
    def _interaction_kind(method: str) -> str | None:
        return {
            "item/tool/requestUserInput": "question",
            "item/commandExecution/requestApproval": "approval",
            "item/fileChange/requestApproval": "approval",
            "item/permissions/requestApproval": "approval",
            "mcpServer/elicitation/request": "elicitation",
        }.get(method)

    def _pending_server_interaction_locked(
        self, message: dict[str, Any], key: tuple[str, Any] | None
    ) -> PendingServerRequest | None:
        method = message.get("method")
        params = message.get("params")
        kind = self._interaction_kind(method) if isinstance(method, str) else None
        if kind is None or key is None or not isinstance(params, dict):
            return None
        thread_id = params.get("threadId")
        turn_id = params.get("turnId")
        item_id = params.get("itemId")
        if (
            not isinstance(thread_id, str)
            or not FLEET_SESSION_PATTERN.fullmatch(thread_id)
            or (turn_id is not None and not isinstance(turn_id, str))
            or (item_id is not None and not isinstance(item_id, str))
        ):
            return None
        if method != "mcpServer/elicitation/request":
            if not turn_id or not item_id:
                return None
        elif not isinstance(params.get("serverName"), str):
            return None
        if method == "item/tool/requestUserInput":
            questions = params.get("questions")
            if not isinstance(questions, list) or not questions:
                return None
            question_ids: set[str] = set()
            for question in questions:
                if (
                    not isinstance(question, dict)
                    or not isinstance(question.get("id"), str)
                    or not question.get("id")
                    or question["id"] in question_ids
                    or not isinstance(question.get("question"), str)
                    or not question["question"]
                ):
                    return None
                question_ids.add(question["id"])
        if method == "mcpServer/elicitation/request" and params.get("mode") not in {
            "form", "openai/form", "openaiForm", "openai/userVerification", "url"
        }:
            return None
        return PendingServerRequest(
            request_id=message.get("id"),
            method=method,
            params=copy.deepcopy(params),
            thread_id=thread_id,
            turn_id=turn_id,
            item_id=item_id,
            kind=kind,
            epoch=self._epoch,
            binding_generation=self._binding_generation,
            received_at=time.time(),
        )

    @staticmethod
    def _server_request_ref(pending: PendingServerRequest) -> dict[str, Any]:
        return {
            "harness": "codex",
            "session_id": pending.thread_id,
            "request_id": pending.request_id,
            "turn_id": pending.turn_id,
            "item_id": pending.item_id,
            "method": pending.method,
            "kind": pending.kind,
            "epoch": pending.epoch,
            "binding_generation": pending.binding_generation,
        }

    def _retire_server_request_locked(
        self, pending: PendingServerRequest, state: str
    ) -> None:
        key = request_key(pending.request_id)
        if key is None:
            return
        identity = (pending.thread_id, key)
        pending.state = state
        pending.params = {}
        self._retired_appserver_requests[identity] = {
            "ref": self._server_request_ref(pending),
            "state": state,
            "action_id": pending.action_id,
            "wait_id": f"S1:codex:{pending.thread_id}:{int(pending.received_at * 1000)}",
            "closed_at": time.time(),
        }
        if pending.action_id:
            self._set_retired_request_state_locked(identity, state)

    def _set_retired_request_state_locked(
        self, identity: tuple[str, tuple[str, Any]], state: str
    ) -> None:
        retired = self._retired_appserver_requests.get(identity)
        if retired is None:
            return
        retired["state"] = state
        # A native response retires the marker before the upstream write. Only this
        # post-write result may say answered; a failed write stays reason-unavailable.
        try:
            from human_wait_state import record_closed_question
            reason = {"submitted": "answered", "received": "answered", "applied": "answered",
                      "cancelled": "cancelled", "expired": "expired"}.get(state, "closed")
            if retired.get("wait_id"):
                record_closed_question(retired["wait_id"], reason, at=retired["closed_at"])
        except Exception:
            pass  # diagnostic loss cannot affect forwarding
        action_id = retired.get("action_id")
        previous = (
            self._interaction_actions.get(action_id)
            if isinstance(action_id, str) and action_id
            else None
        )
        if previous is not None:
            receipt = dict(previous[1])
            receipt["status"] = state
            self._interaction_actions[action_id] = (previous[0], receipt)

    def _cancel_replaced_requests_locked(
        self, thread_id: str, turn_id: str
    ) -> None:
        replaced = [
            (identity, pending)
            for identity, pending in self._appserver_requests.items()
            if pending.thread_id == thread_id
            and pending.turn_id
            and pending.turn_id != turn_id
        ]
        for identity, pending in replaced:
            self._appserver_requests.pop(identity, None)
            self._retire_server_request_locked(pending, "cancelled")
        if replaced:
            self._publish_wait_locked(thread_id)

    def _track_tui_response_locked(
        self,
        request: tuple[str, Any],
        method: str,
        params: dict[str, Any],
        message: dict[str, Any],
        *,
        transition: dict[str, Any] | None = None,
    ) -> None:
        if method in {"thread/start", "thread/resume", "thread/fork"}:
            self._track_transition_response_locked(request, method, params, message, transition)
        if method != "turn/start":
            return
        thread_id = str(params.get("threadId", ""))
        state = self._threads.setdefault(thread_id, ThreadState())
        if state.pending_start_id == request:
            state.pending_start_id = None
            state.pending_start_owner = ""
        if "error" in message:
            self._fail_queued_locked(state, "manual-start-rejected")
            return
        turn = turn_from_message(message)
        turn_id = turn_id_from_message(message)
        if not turn_id:
            self._fail_queued_locked(state, "manual-start-response-invalid")
            return
        state.active_turn_id = turn_id
        state.active_turn = turn or self._minimal_turn(turn_id)
        if state.steer_ready:
            self._drain_queued_locked(state)

    def _track_transition_response_locked(
        self,
        request: tuple[str, Any],
        method: str,
        params: dict[str, Any],
        message: dict[str, Any],
        transition: dict[str, Any] | None,
    ) -> None:
        """Commit only exact successful TUI transition evidence.

        App Server notifications and sibling observations deliberately never
        enter this function.  The request record is the local proof that the
        sole visible TUI asked for this transition in the current epoch.
        """
        if transition is None or transition.get("epoch") != self._epoch:
            return
        sequence = transition.get("sequence")
        if not isinstance(sequence, int):
            return
        latest = sequence == self._latest_transition_sequence
        if "error" in message:
            self._last_transition = {
                "sequence": sequence, "method": method, "status": "failed",
                "reason": "request-failed",
            }
            return
        thread = thread_from_message(message)
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(thread_id, str) or not ID_PATTERN.fullmatch(thread_id):
            if latest:
                self._binding_blocked = True
            self._last_transition = {
                "sequence": sequence, "method": method, "status": "rejected",
                "reason": "response-thread-id-invalid",
            }
            return
        self._current_thread_id = thread_id
        self._threads.setdefault(thread_id, ThreadState())
        prior = transition.get("prior_thread_id") or ""
        session_id = thread.get("sessionId") if isinstance(thread, dict) else None
        forked_from = thread.get("forkedFromId") if isinstance(thread, dict) else None
        reason = ""
        valid = True
        source = "initial" if not prior else method.removeprefix("thread/")
        requested = params.get("threadId")
        fork_predecessor = requested if method == "thread/fork" else ""
        known_predecessor = self._thread_predecessors.get(thread_id)
        if session_id is not None and (
            not isinstance(session_id, str)
            or not ID_PATTERN.fullmatch(session_id)
        ):
            valid, reason = False, "session-id-contradiction"
        elif forked_from is not None and (
            not isinstance(forked_from, str)
            or not ID_PATTERN.fullmatch(forked_from)
            or forked_from == thread_id
        ):
            valid, reason = False, "forked-from-contradiction"
        elif method == "thread/start":
            if forked_from is not None:
                valid, reason = False, "forked-from-contradiction"
            elif session_id is not None and session_id != thread_id:
                valid, reason = False, "session-id-contradiction"
        elif method == "thread/resume":
            if not isinstance(requested, str) or requested != thread_id:
                valid, reason = False, "resume-thread-id-mismatch"
            elif (
                forked_from is not None
                and known_predecessor
                and forked_from != known_predecessor
            ):
                valid, reason = False, "forked-from-contradiction"
            elif (
                prior == thread_id
                and session_id is not None
                and self._binding_session_id
                and session_id != self._binding_session_id
            ):
                valid, reason = False, "session-id-contradiction"
            # Persisted ancestry is metadata, never authorization evidence.
        elif method == "thread/fork":
            if (
                not isinstance(fork_predecessor, str)
                or not ID_PATTERN.fullmatch(fork_predecessor)
                or (prior and fork_predecessor != prior)
                or thread_id == fork_predecessor
            ):
                valid, reason = False, "fork-predecessor-mismatch"
            elif forked_from is not None and forked_from != fork_predecessor:
                valid, reason = False, "forked-from-contradiction"
            elif (
                session_id is not None
                and self._binding_session_id
                and session_id != self._binding_session_id
            ):
                valid, reason = False, "session-id-contradiction"
        if sequence != self._latest_transition_sequence:
            valid, reason = False, "stale-transition-response"
        if not valid:
            if latest:
                # Success was forwarded to the TUI: the old identity is now
                # diagnostic only until a new transition proves its target.
                self._binding_blocked = True
            self._last_transition = {
                "sequence": sequence, "method": method, "status": "rejected",
                "reason": reason, "thread_id": thread_id,
            }
            if thread_id not in self._sibling_thread_ids:
                self._sibling_thread_ids.append(thread_id)
                del self._sibling_thread_ids[:-MAX_THREAD_LINEAGE]
            return
        self._binding_blocked = False
        self._binding_thread_id = thread_id
        self._binding_source = source
        if not self._launcher_thread_id:
            self._launcher_thread_id = (
                fork_predecessor if method == "thread/fork" else thread_id
            )
        # Same-thread resume preserves batches; real identity changes revoke.
        if prior != thread_id:
            self._binding_generation += 1
        previous_thread = prior or (
            fork_predecessor if method == "thread/fork" else ""
        )
        history = ([previous_thread] if previous_thread else []) + self._transition_history
        self._transition_history = list(dict.fromkeys(
            item for item in history
            if item not in {thread_id, self._launcher_thread_id}
        ))[:MAX_THREAD_LINEAGE - 1]
        if method == "thread/fork":
            self._thread_predecessors[thread_id] = fork_predecessor
        if isinstance(session_id, str) and session_id:
            self._binding_session_id = session_id
            self._binding_session_id_state = "verified"
        elif (
            (method == "thread/fork" or prior == thread_id)
            and self._binding_session_id
        ):
            self._binding_session_id_state = "documented-optional-absent"
        else:
            self._binding_session_id = ""
            self._binding_session_id_state = "documented-optional-absent"
        self._last_transition = {
            "sequence": sequence, "method": method, "status": "committed",
            "reason": "", "thread_id": thread_id,
            "prior_thread_id": prior,
        }
        # Preserve the historical registry field while exposing the stronger
        # sessionId evidence separately in status.  A missing optional field is
        # not promoted to protocol proof.
        self._merge_pending_registry_fields_locked({"sessionId": thread_id})

    def _handle_internal_response_locked(
        self, pending: PendingInternal, message: dict[str, Any]
    ) -> None:
        state = self._threads.setdefault(pending.thread_id, ThreadState())
        if pending.kind in {"human-gate-start", "human-gate-steer"}:
            if "error" in message:
                if pending.kind == "human-gate-steer":
                    pending.kind = "human-gate-wait"
                    pending.request_id = ""
                    pending.deferred_after_steer = True
                    state.idle_completions.append(pending)
                    self._start_next_idle_completion_locked(state)
                else:
                    self._reject_delivery_locked(
                        pending, "human-gate-upstream-rejected"
                    )
                    state.pending_start_id = None
                    state.pending_start_owner = ""
                return
            if pending.kind == "human-gate-start":
                state.pending_start_id = None
                state.pending_start_owner = ""
                turn_id = turn_id_from_message(message)
                if not turn_id:
                    self._reject_delivery_locked(
                        pending, "human-gate-start-response-invalid"
                    )
                    self._fail_queued_locked(
                        state, "human-gate-start-response-invalid"
                    )
                    return
                state.active_turn_id = turn_id
                state.active_turn = (
                    turn_from_message(message) or self._minimal_turn(turn_id)
                )
            else:
                response_turn = turn_id_from_message(message)
                if response_turn and response_turn != state.active_turn_id:
                    self._reject_delivery_locked(
                        pending, "human-gate-steer-id-mismatch"
                    )
                    return
            self._accept_delivery_locked(
                pending, "steer" if pending.kind == "human-gate-steer" else "start"
            )
            if state.steer_ready:
                self._drain_queued_locked(state)
            return
        if pending.kind == "completion-start":
            state.pending_start_id = None
            state.pending_start_owner = ""
            if "error" in message:
                self._reject_delivery_locked(pending, "turn-start-rejected")
                self._fail_queued_locked(state, "completion-start-rejected")
                return
            turn_id = turn_id_from_message(message)
            if not turn_id:
                self._reject_delivery_locked(
                    pending, "turn-start-response-invalid"
                )
                self._fail_queued_locked(
                    state, "completion-start-response-invalid"
                )
                return
            state.active_turn_id = turn_id
            state.active_turn = (
                turn_from_message(message) or self._minimal_turn(turn_id)
            )
            self._accept_delivery_locked(
                pending,
                (
                    "start-after-steer-rejected"
                    if pending.deferred_after_steer
                    else "start"
                ),
            )
            if state.steer_ready:
                self._drain_queued_locked(state)
            return
        if pending.kind == "completion-steer":
            if "error" in message:
                # The explicit RPC error proves that App Server did not accept
                # the receipt. Keep this exact delivery in memory and start it
                # once the manual turn is idle. Its durable state stays `sent`,
                # so a crash in this interval is fail-closed sent-ambiguous.
                pending.kind = "completion-wait"
                pending.request_id = ""
                pending.deferred_after_steer = True
                state.idle_completions.append(pending)
                self.trace(
                    "completion-deferred",
                    thread_id=pending.thread_id,
                    turn_id=state.active_turn_id,
                    delivery_id=pending.delivery_id,
                    action="start",
                    reason="turn-steer-rejected",
                )
                self._start_next_idle_completion_locked(state)
            else:
                response_turn = turn_id_from_message(message)
                if response_turn and response_turn != state.active_turn_id:
                    self._reject_delivery_locked(
                        pending, "turn-steer-id-mismatch"
                    )
                else:
                    self._accept_delivery_locked(pending, "steer")
            return
        if pending.kind == "manual-steer":
            if "error" in message:
                self._send_tui_locked(
                    {
                        "jsonrpc": "2.0",
                        "id": pending.tui_request_id,
                        "error": message["error"],
                    }
                )
            else:
                self._send_tui_locked(
                    {
                        "jsonrpc": "2.0",
                        "id": pending.tui_request_id,
                        "result": {
                            "turn": state.active_turn
                            or self._minimal_turn(state.active_turn_id)
                        },
                    }
                )

    @staticmethod
    def _minimal_turn(turn_id: str) -> dict[str, Any]:
        return {"id": turn_id, "items": [], "status": "inProgress"}

    def _drain_queued_locked(self, state: ThreadState) -> None:
        if not state.active_turn_id:
            self._fail_queued_locked(state, "active-turn-missing")
            return
        queued = list(state.queued)
        state.queued.clear()
        for item in queued:
            if isinstance(item, QueuedManual):
                self._send_manual_steer_locked(
                    item.request_id, item.params, state
                )
            elif notice_receipt.is_notice(item.receipt):
                self._send_human_gate_locked(item, state)
            else:
                self._send_completion_locked(item, state, "steer")

    def _start_next_idle_completion_locked(
        self, state: ThreadState
    ) -> None:
        if (
            state.active_turn_id
            or state.pending_start_id is not None
            or not state.idle_completions
        ):
            return
        pending = state.idle_completions.pop(0)
        if notice_receipt.is_notice(pending.receipt):
            self._send_human_gate_locked(pending, state)
        else:
            self._send_completion_locked(pending, state, "start")

    def _fail_queued_locked(
        self, state: ThreadState, reason: str
    ) -> None:
        queued = list(state.queued)
        state.queued.clear()
        for item in queued:
            if isinstance(item, QueuedManual):
                self._send_tui_error_locked(item.request_id, -32001, reason)
            else:
                self._reject_delivery_locked(item, reason)

    def _upstream_required_locked(self) -> WebSocket:
        if self._upstream is None:
            raise GatewayError("upstream-not-connected")
        return self._upstream

    def _send_tui_locked(self, message: dict[str, Any]) -> None:
        if self._tui is None:
            raise GatewayError("tui-not-connected")
        self._tui.write_json(message)

    def _send_tui_error_locked(
        self, request_id: Any, code: int, reason: str
    ) -> None:
        self._send_tui_locked(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": reason},
            }
        )

    def _control_loop(self) -> None:
        assert self._control_listener is not None
        while not self._stop.is_set():
            try:
                connection, _ = self._control_listener.accept()
            except OSError:
                if self._stop.is_set():
                    return
                raise
            threading.Thread(
                target=self._handle_control,
                args=(connection,),
                daemon=True,
            ).start()

    @staticmethod
    def _read_control_line(connection: socket.socket) -> bytes:
        value = bytearray()
        while b"\n" not in value:
            chunk = connection.recv(4096)
            if not chunk:
                break
            value.extend(chunk)
            if len(value) > MAX_CONTROL_BYTES:
                raise GatewayError("control-request-oversized")
        if not value:
            raise GatewayError("control-request-empty")
        line, separator, remainder = bytes(value).partition(b"\n")
        if not separator or remainder.strip():
            raise GatewayError("control-request-framing-invalid")
        return line

    def _handle_control(self, connection: socket.socket) -> None:
        connection.settimeout(130.0)
        try:
            line = self._read_control_line(connection)
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise GatewayError("control-request-json-invalid") from exc
            if not isinstance(value, dict) or value.get("schema_version") != 1:
                raise GatewayError("control-request-schema-invalid")
            if value.get("op") == "status":
                response = self.status()
            elif value.get("op") == "interaction-list":
                response = self._interaction_list(value)
            elif value.get("op") == "interaction-detail":
                response = self._interaction_detail(value)
            elif value.get("op") == "interaction-reply":
                response = self._interaction_reply(value)
            elif value.get("op") == "deliver":
                response = self.deliver(value)
            elif value.get("op") in {"deliver-human-gate", "deliver-notice"}:
                response = self.deliver_human_gate(value)
            else:
                raise GatewayError("control-operation-invalid")
        except OSError as exc:
            response = {
                "schema_version": 1, "status": "retryable",
                "reason": "control-io-failed",
                "io_error": f"{type(exc).__name__}: {exc}",
            }
        except GatewayError as exc:
            response = {
                "schema_version": 1,
                "status": "rejected",
                "reason": str(exc),
            }
        try:
            connection.sendall(
                (canonical(response) + "\n").encode("utf-8")
            )
        except OSError:
            pass
        finally:
            connection.close()

    def _interaction_list(self, request: dict[str, Any]) -> dict[str, Any]:
        if set(request) != {"schema_version", "op", "session_id"}:
            raise GatewayError("interaction-list-shape-invalid")
        session_id = request.get("session_id")
        if not isinstance(session_id, str) or not FLEET_SESSION_PATTERN.fullmatch(session_id):
            raise GatewayError("interaction-session-id-invalid")
        with self._lock:
            if self._tui is None or self._upstream is None:
                return {
                    "schema_version": 1,
                    "status": "unavailable",
                    "capability": {"supported": False, "reason": "upstream-disconnected"},
                    "requests": [],
                }
            pending = sorted(
                (
                    item for item in self._appserver_requests.values()
                    if item.thread_id == session_id and item.epoch == self._epoch
                ),
                key=lambda item: item.received_at,
            )
            return {
                "schema_version": 1,
                "status": "ready",
                "capability": {
                    "supported": True,
                    "harness": "codex",
                    "surface": "owning-app-server-connection",
                },
                "requests": [self._server_request_ref(item) for item in pending],
            }

    @staticmethod
    def _unknown_interaction_envelope(
        ref: dict[str, Any], state: str, *, reason: str = ""
    ) -> dict[str, Any]:
        envelope = {
            "v": 1,
            "harness": "codex",
            "session_id": ref["session_id"],
            "request_id": ref["request_id"],
            "turn_id": ref["turn_id"],
            "kind": ref["kind"],
            "state": state,
            "support": {"supported": False},
            "actions": [],
        }
        if reason:
            envelope["support"]["reason"] = reason
        return envelope

    def _file_change_targets_locked(self, pending: PendingServerRequest) -> list[dict[str, Any]]:
        state = self._threads.get(pending.thread_id)
        turn = state.active_turn if state is not None else None
        if (state is None or state.active_turn_id != pending.turn_id or not isinstance(turn, dict)):
            return []
        items = turn.get("items")
        if not isinstance(items, list):
            return []
        for item in items:
            if (not isinstance(item, dict) or item.get("type") != "fileChange"
                    or item.get("id") != pending.item_id):
                continue
            changes = item.get("changes")
            if (not isinstance(changes, list) or not changes
                    or any(not isinstance(change, dict) or not isinstance(change.get("path"), str)
                           or not change["path"] for change in changes)):
                return []
            return [{"path": change["path"], "kind": copy.deepcopy(change.get("kind"))}
                    for change in changes]
        return []

    def _interaction_detail(self, request: dict[str, Any]) -> dict[str, Any]:
        if set(request) != {"schema_version", "op", "ref"}:
            raise GatewayError("interaction-detail-shape-invalid")
        ref = request.get("ref")
        ref_keys = {
            "harness", "session_id", "request_id", "turn_id", "item_id",
            "method", "kind", "epoch", "binding_generation",
        }
        if not isinstance(ref, dict) or set(ref) != ref_keys:
            raise GatewayError("interaction-ref-shape-invalid")
        if (
            ref.get("harness") != "codex"
            or not isinstance(ref.get("session_id"), str)
            or not FLEET_SESSION_PATTERN.fullmatch(ref["session_id"])
            or type(ref.get("epoch")) is not int
            or type(ref.get("binding_generation")) is not int
            or request_key(ref.get("request_id")) is None
        ):
            raise GatewayError("interaction-ref-invalid")
        with self._lock:
            identity = (ref["session_id"], request_key(ref["request_id"]))
            if ref["epoch"] != self._epoch:
                envelope = self._unknown_interaction_envelope(ref, "expired")
                return {"schema_version": 1, "status": "expired", "request": envelope}
            pending = self._appserver_requests.get(identity)
            if pending is not None and self._server_request_ref(pending) == ref:
                if pending.ambiguous or self._upstream is None or self._tui is None:
                    envelope = self._unknown_interaction_envelope(
                        ref, "unknown", reason="request-identity-or-connection-ambiguous"
                    )
                    return {"schema_version": 1, "status": "unknown", "request": envelope}
                detail = copy.deepcopy(pending.params)
                if pending.method == "mcpServer/elicitation/request":
                    detail.pop("_meta", None)
                actions: list[str]
                support: dict[str, Any] = {"supported": True}
                if pending.kind == "question":
                    actions = ["answer"]
                elif pending.kind == "approval":
                    actions = ["approve", "reject", "defer"]
                    if pending.method == "item/fileChange/requestApproval":
                        detail["operation"] = "Apply file changes"
                        detail["changes"] = self._file_change_targets_locked(pending)
                        if pending.params.get("grantRoot") is not None or not detail["changes"]:
                            actions = ["reject", "defer"]
                            support.update(approve_supported=False,
                                           reason="file-change-targets-or-one-request-scope-unavailable")
                elif pending.params.get("mode") == "url":
                    actions = ["approve", "reject", "cancel", "defer"]
                else:
                    actions = ["reject", "cancel", "defer"]
                    support = {
                        "supported": True,
                        "approve_supported": False,
                        "reason": "elicitation-accept-requires-explicit-content",
                    }
                envelope = {
                    "v": 1,
                    "harness": "codex",
                    "session_id": pending.thread_id,
                    "request_id": pending.request_id,
                    "turn_id": pending.turn_id,
                    "kind": pending.kind,
                    "detail": detail,
                    "state": "open",
                    "support": support,
                    "actions": actions,
                }
                return {"schema_version": 1, "status": "ready", "request": envelope}
            retired = self._retired_appserver_requests.get(identity)
            if retired is not None and retired.get("ref") == ref:
                state = retired.get("state", "unknown")
                envelope = self._unknown_interaction_envelope(ref, state)
                return {"schema_version": 1, "status": state, "request": envelope}
            envelope = self._unknown_interaction_envelope(ref, "unknown")
            return {"schema_version": 1, "status": "unknown", "request": envelope}

    @staticmethod
    def _validate_question_answers(
        pending: PendingServerRequest, response: dict[str, Any]
    ) -> dict[str, Any]:
        if set(response) != {"answers"} or not isinstance(response.get("answers"), dict):
            raise GatewayError("interaction-answer-shape-invalid")
        questions = pending.params.get("questions")
        if not isinstance(questions, list):
            raise GatewayError("interaction-question-schema-invalid")
        answers = response["answers"]
        expected = {question.get("id") for question in questions if isinstance(question, dict)}
        if not expected or set(answers) != expected:
            raise GatewayError("interaction-answer-question-id-mismatch")
        native_answers: dict[str, Any] = {}
        by_id = {question["id"]: question for question in questions}
        for question_id, values in answers.items():
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(value, str) or not value.strip() for value in values)
            ):
                raise GatewayError("interaction-answer-empty-or-invalid")
            question = by_id[question_id]
            options = question.get("options")
            if isinstance(options, list) and not question.get("isOther", False):
                allowed = {
                    option.get("label") for option in options
                    if isinstance(option, dict) and isinstance(option.get("label"), str)
                }
                if not set(values).issubset(allowed):
                    raise GatewayError("interaction-answer-choice-invalid")
            native_answers[question_id] = {"answers": list(values)}
        return {"answers": native_answers}

    @staticmethod
    def _native_interaction_response(
        pending: PendingServerRequest, response: dict[str, Any]
    ) -> dict[str, Any] | None:
        if pending.kind == "question":
            return ManagedGateway._validate_question_answers(pending, response)
        if not isinstance(response, dict) or set(response) != {"decision"}:
            raise GatewayError("interaction-decision-shape-invalid")
        decision = response.get("decision")
        if decision == "defer":
            return None
        if pending.kind == "elicitation":
            if decision == "approve" and pending.params.get("mode") == "url":
                return {"action": "accept", "content": None, "_meta": None}
            if decision == "reject":
                return {"action": "decline", "content": None, "_meta": None}
            if decision == "cancel":
                return {"action": "cancel", "content": None, "_meta": None}
            if decision == "approve":
                raise GatewayError("elicitation-accept-requires-explicit-content")
            raise GatewayError("interaction-decision-unsupported")
        if decision not in {"approve", "reject"}:
            raise GatewayError("interaction-decision-unsupported")
        native_decision = "accept" if decision == "approve" else "decline"
        if pending.method == "item/commandExecution/requestApproval":
            available = pending.params.get("availableDecisions")
            if isinstance(available, list) and native_decision not in available:
                raise GatewayError("interaction-decision-not-available")
            return {"decision": native_decision}
        if pending.method == "item/fileChange/requestApproval":
            return {"decision": native_decision}
        if pending.method == "item/permissions/requestApproval":
            if decision == "reject":
                return {"permissions": {}, "scope": "turn"}
            requested = pending.params.get("permissions")
            if not isinstance(requested, dict) or set(requested) != {"network", "fileSystem"}:
                raise GatewayError("interaction-permissions-schema-invalid")
            granted = {
                key: copy.deepcopy(value)
                for key, value in requested.items()
                if value is not None
            }
            if not granted:
                raise GatewayError("interaction-permissions-empty")
            return {"permissions": granted, "scope": "turn"}
        raise GatewayError("interaction-method-unsupported")

    def _interaction_reply(self, request: dict[str, Any]) -> dict[str, Any]:
        if set(request) != {"schema_version", "op", "ref", "response", "action_id"}:
            raise GatewayError("interaction-reply-shape-invalid")
        ref = request.get("ref")
        response = request.get("response")
        action_id = request.get("action_id")
        if not isinstance(action_id, str) or not ID_PATTERN.fullmatch(action_id):
            raise GatewayError("interaction-action-id-invalid")
        if not isinstance(response, dict):
            raise GatewayError("interaction-response-invalid")
        fingerprint = hashlib.sha256(
            canonical({"ref": ref, "response": response}).encode("utf-8")
        ).hexdigest()
        with self._lock:
            prior = self._interaction_actions.get(action_id)
            if prior is not None:
                if prior[0] != fingerprint:
                    raise GatewayError("interaction-action-id-reused")
                return copy.deepcopy(prior[1])
            ref_keys = {
                "harness", "session_id", "request_id", "turn_id", "item_id",
                "method", "kind", "epoch", "binding_generation",
            }
            if not isinstance(ref, dict) or set(ref) != ref_keys:
                raise GatewayError("interaction-ref-shape-invalid")
            request_id_key = request_key(ref.get("request_id"))
            if (
                ref.get("harness") != "codex"
                or not isinstance(ref.get("session_id"), str)
                or not FLEET_SESSION_PATTERN.fullmatch(ref["session_id"])
                or request_id_key is None
                or type(ref.get("epoch")) is not int
                or type(ref.get("binding_generation")) is not int
            ):
                raise GatewayError("interaction-ref-invalid")
            if ref["epoch"] != self._epoch:
                raise GatewayError("interaction-request-expired")
            identity = (ref["session_id"], request_id_key)
            pending = self._appserver_requests.get(identity)
            if pending is None or self._server_request_ref(pending) != ref:
                raise GatewayError("interaction-request-not-pending")
            if pending.ambiguous:
                raise GatewayError("interaction-request-identity-ambiguous")
            if self._tui is None or self._upstream is None or pending.epoch != self._epoch:
                raise GatewayError("interaction-upstream-disconnected")
            if (
                isinstance(response.get("decision"), str)
                and response.get("decision") == "defer"
            ):
                if set(response) != {"decision"}:
                    raise GatewayError("interaction-decision-shape-invalid")
                if pending.kind == "question":
                    raise GatewayError("interaction-defer-unsupported")
                result = {
                    "schema_version": 1,
                    "status": "deferred",
                    "request": ref,
                    "action_id": action_id,
                }
                self._interaction_actions[action_id] = (fingerprint, result)
                return copy.deepcopy(result)
            native_response = self._native_interaction_response(pending, response)
            if (pending.method == "item/fileChange/requestApproval"
                    and response.get("decision") == "approve"
                    and (pending.params.get("grantRoot") is not None
                         or not self._file_change_targets_locked(pending))):
                raise GatewayError("file-change-targets-or-one-request-scope-unavailable")
            if native_response is None:
                raise GatewayError("interaction-decision-shape-invalid")
            result = {
                "schema_version": 1,
                "status": "submitted",
                "request": ref,
                "action_id": action_id,
            }
            pending.action_id = action_id
            try:
                self._upstream.write_json({
                    "jsonrpc": "2.0",
                    "id": pending.request_id,
                    "result": native_response,
                })
            except OSError:
                result["status"] = "unknown"
                result["reason"] = "transport-write-ambiguous"
                self._interaction_actions[action_id] = (fingerprint, result)
                self._appserver_requests.pop(identity, None)
                self._retire_server_request_locked(pending, "unknown")
                self._publish_wait_locked(pending.thread_id)
                return copy.deepcopy(result)
            self._interaction_actions[action_id] = (fingerprint, result)
            self._appserver_requests.pop(identity, None)
            self._retire_server_request_locked(pending, "submitted")
            self._publish_wait_locked(pending.thread_id)
            return copy.deepcopy(result)

    def status(self) -> dict[str, Any]:
        with self._lock:
            state = self._threads.get(self._binding_thread_id)
            # Repeated visits cannot create cycles or erase the launch root.
            ancestors = [
                item for item in self._transition_history
                if item not in {self._binding_thread_id, self._launcher_thread_id}
            ][:MAX_THREAD_LINEAGE - 1]
            if (
                self._launcher_thread_id
                and self._launcher_thread_id != self._binding_thread_id
            ):
                ancestors.append(self._launcher_thread_id)
            return {
                "schema_version": 1,
                "status": (
                    ("unproved" if self._binding_blocked else "ready")
                    if self._tui and self._upstream
                    else "disconnected"
                ),
                "binding_blocked": self._binding_blocked,
                "epoch": self._epoch,
                "thread_id": self._binding_thread_id,
                "thread_ancestors": ancestors,
                "active_turn_id": state.active_turn_id if state else "",
                "approval_owner": "tui",
                "upstream_clients": 1 if self._upstream else 0,
                "witnessed_thread_id": self._current_thread_id,
                "sibling_thread_ids": list(self._sibling_thread_ids),
                "binding_source": self._binding_source,
                "binding_generation": self._binding_generation,
                "binding_session_id": self._binding_session_id,
                "session_id_verification": self._binding_session_id_state,
                "herdr_provenance": dict(self._herdr_provenance),
                "latest_transition_sequence": self._latest_transition_sequence,
                "last_transition": dict(self._last_transition),
                "last_transition_reason": self._last_transition.get("reason", ""),
                "tui_connected": bool(self._tui),
                "capabilities": {
                    HUMAN_GATE_CAPABILITY: {
                        "version": HUMAN_GATE_CAPABILITY_VERSION,
                        "thread_id": self._binding_thread_id,
                        "epoch": self._epoch,
                        "binding_generation": self._binding_generation,
                    }
                },
            }

    @staticmethod
    def _validate_identifier(value: Any, reason: str) -> str:
        if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
            raise GatewayError(reason)
        return value

    def _validate_delivery(
        self, request: dict[str, Any]
    ) -> tuple[str, str, str, dict[str, Any], str, str]:
        thread_id = request.get("thread_id")
        if thread_id in {None, ""}:
            with self._lock:
                thread_id = self._binding_thread_id
        thread_id = self._validate_identifier(
            thread_id, "thread-id-invalid"
        )
        supplied_epoch = request.get("gateway_epoch")
        supplied_generation = request.get("binding_generation")
        with self._lock:
            if self._binding_blocked:
                raise GatewayError("transition-unproved")
            expected_epoch = self._epoch
            expected_generation = self._binding_generation
            expected_thread = self._binding_thread_id
        if type(supplied_epoch) is not int or supplied_epoch != expected_epoch:
            raise GatewayError("stale-batch-epoch")
        if (
            type(supplied_generation) is not int
            or supplied_generation != expected_generation
        ):
            raise GatewayError("stale-binding-generation")
        if expected_thread and thread_id != expected_thread:
            raise GatewayError("thread-not-owned-by-current-tui")
        parent_attempt_id = self._validate_identifier(
            request.get("parent_attempt_id"), "parent-attempt-id-invalid"
        )
        sealed_batch_id = self._validate_identifier(
            request.get("sealed_batch_id"), "sealed-batch-id-invalid"
        )
        receipt = request.get("receipt")
        allowed_receipt_keys = ALLOWED_RECEIPT_KEYS
        allowed_schema_versions = {2}
        if self._accept_stage_advance:
            allowed_receipt_keys = ALLOWED_RECEIPT_KEYS | {STAGE_ADVANCE_RECEIPT_KEY}
            allowed_schema_versions = {2, STAGE_ADVANCE_SCHEMA_VERSION}
        if (
            not isinstance(receipt, dict)
            or set(receipt) - allowed_receipt_keys
        ):
            raise GatewayError("receipt-shape-invalid")
        if (
            receipt.get("schema_version") not in allowed_schema_versions
            or receipt.get("state") != "ready"
            or receipt.get("parent_attempt_id") != parent_attempt_id
        ):
            raise GatewayError("receipt-identity-invalid")
        stage_advance = None
        if (
            self._accept_stage_advance
            and receipt.get("schema_version") == STAGE_ADVANCE_SCHEMA_VERSION
        ):
            try:
                stage_advance = typed_stage_advance_block(
                    receipt.get(STAGE_ADVANCE_RECEIPT_KEY)
                )
            except JoinContractError as exc:
                raise GatewayError("receipt-stage-advance-invalid") from exc
        elif STAGE_ADVANCE_RECEIPT_KEY in receipt:
            raise GatewayError("receipt-shape-invalid")
        raw_jobs = receipt.get("job_registry")
        if (
            not isinstance(raw_jobs, str)
            or not raw_jobs
            or len(raw_jobs.encode("utf-8")) > MAX_JOB_REGISTRY_BYTES
        ):
            raise GatewayError("receipt-job-registry-invalid")
        jobs = Path(raw_jobs)
        if (
            not jobs.is_absolute()
            or jobs.is_symlink()
            or not jobs.is_file()
            or str(jobs) != raw_jobs
        ):
            raise GatewayError("receipt-job-registry-unsafe")
        raw_children = receipt.get("children")
        if (
            not isinstance(raw_children, list)
            or not 1 <= len(raw_children) <= 4
        ):
            raise GatewayError("receipt-children-invalid")
        children: list[dict[str, str]] = []
        observed: set[str] = set()
        for raw in raw_children:
            if (
                not isinstance(raw, dict)
                or set(raw) - ALLOWED_CHILD_KEYS
            ):
                raise GatewayError("receipt-child-shape-invalid")
            attempt_id = self._validate_identifier(
                raw.get("attempt_id"), "receipt-child-attempt-invalid"
            )
            harness = raw.get("harness", "unknown")
            status = raw.get("status")
            required_action = raw.get("required_action")
            delivery_state = raw.get("delivery_classification")
            if (
                attempt_id in observed
                or status not in {"open", "running", "done"}
                or raw.get("readiness") != "ready"
                or raw.get("reason") not in ALLOWED_REASONS
                or required_action not in REQUIRED_ACTIONS
                or (
                    required_action == "complete-open"
                    and status not in {"open", "running"}
                )
                or (
                    required_action in {
                        "inspect-done-failure", "advance-completed", "finish-workflow"
                    }
                    and status != "done"
                )
                or harness not in (*WRAPPER_PARENT_HARNESSES, "unknown")
                or delivery_state not in TERMINAL_CLASSIFICATIONS
                or (delivery_state in {"success", "cancelled"} and required_action != "advance-completed")
                or (delivery_state == "cancelled" and raw.get("reason") != "cancelled-by-parent")
                or (
                    delivery_state == "attention"
                    and required_action == "advance-completed"
                )
                or (
                    delivery_state == "attention"
                    and status in {"open", "running"}
                    and required_action != "complete-open"
                )
                or (
                    delivery_state == "attention"
                    and status == "done"
                    and required_action not in {"inspect-done-failure", "inspect-recovery"}
                )
            ):
                raise GatewayError("receipt-child-contract-invalid")
            observed.add(attempt_id)
            child = {
                "attempt_id": attempt_id,
                "status": str(status),
                "readiness": "ready",
                "reason": str(raw["reason"]),
                "required_action": str(required_action),
                "harness": str(harness),
                "delivery_classification": str(delivery_state),
            }
            if "next_leg" in raw:
                next_leg = raw["next_leg"]
                if (not isinstance(next_leg, dict) or set(next_leg) != {"index", "leg", "compose_command"}
                        or not isinstance(next_leg["compose_command"], str)
                        or delivery_state != "success"):
                    raise GatewayError("receipt-child-next-leg-invalid")
                child["next_leg"] = next_leg
            children.append(child)
        aggregate = completion_classification(children)
        if receipt.get("delivery_classification") != aggregate:
            raise GatewayError("receipt-delivery-classification-invalid")
        try:
            delivery_timing = validate_delivery_timing(
                receipt.get("delivery_timing")
            )
        except JoinContractError as exc:
            raise GatewayError("receipt-delivery-timing-invalid") from exc
        if any(
            delivery_timing[point] is not None
            for point in DELIVERY_TIMING_POINTS[2:]
        ):
            raise GatewayError("receipt-delivery-timing-phase-invalid")
        normalized = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": parent_attempt_id,
            "job_registry": raw_jobs,
            "children": children,
            "delivery_classification": aggregate,
            "delivery_timing": delivery_timing,
        }
        lineage = receipt.get("replacement_lineage")
        attention = receipt.get("replacement_attention")
        if lineage or attention:
            try:
                from dispatch_replacement import adopt_receipt, validate_attention, _rows
                originals = set(observed)
                if lineage:
                    if not isinstance(lineage, list) or not 1 <= len(lineage) <= 4:
                        raise ValueError("replacement-lineage-invalid")
                    originals = set(observed)
                    for edge in lineage:
                        if not isinstance(edge, dict) or edge.get("replacement_attempt_id") not in observed:
                            raise ValueError("replacement-lineage-invalid")
                        originals.discard(edge["replacement_attempt_id"])
                        originals.add(edge["original_attempt_id"])
                    effective, consumed = adopt_receipt(jobs, originals, receipt)
                    if effective != observed:
                        raise ValueError("replacement-scope-invalid")
                    rows = _rows(jobs.read_text().splitlines())
                    for aid in originals | observed:
                        metadata = rows[aid][1]
                        if not route_authority.lineage_parent_matches(
                                metadata, thread_id=thread_id, parent_attempt_id=parent_attempt_id):
                            raise ValueError("replacement-parent-invalid")
                    normalized["replacement_lineage"] = lineage
                if attention:
                    checked_attention = validate_attention(jobs, attention, allowed_attempts=originals | observed)
                    rows = _rows(jobs.read_text().splitlines())
                    for item in checked_attention:
                        metadata = rows[item["source_attempt_id"]][1]
                        if not route_authority.lineage_parent_matches(
                                metadata, thread_id=thread_id, parent_attempt_id=parent_attempt_id):
                            raise ValueError("replacement-parent-invalid")
                    normalized["replacement_attention"] = checked_attention
            except (ValueError, OSError, KeyError, RuntimeError) as exc:
                raise GatewayError("receipt-replacement-invalid") from exc
        if stage_advance is not None:
            normalized = receipt_with_stage_advance(
                normalized, stage_advance_record=stage_advance,
            )
        receipt_bytes = canonical(normalized).encode("utf-8")
        if len(receipt_bytes) > (8192 if normalized.get("replacement_lineage") or normalized.get("replacement_attention") else MAX_RECEIPT_BYTES):
            raise GatewayError("receipt-oversized")
        receipt_digest = (
            "sha256:" + hashlib.sha256(receipt_bytes).hexdigest()
        )
        identity = {
            "thread_id": thread_id,
            "parent_attempt_id": parent_attempt_id,
            "sealed_batch_id": sealed_batch_id,
            "receipt_digest": receipt_digest,
        }
        delivery_id = "dlv-" + hashlib.sha256(
            ("managed-delivery-v1\0" + canonical(identity)).encode("utf-8")
        ).hexdigest()
        supplied = request.get("delivery_id")
        if supplied is not None and supplied != delivery_id:
            raise GatewayError("delivery-id-mismatch")
        return (
            thread_id,
            parent_attempt_id,
            sealed_batch_id,
            normalized,
            receipt_digest,
            delivery_id,
        )

    @staticmethod
    def _context_params(
        thread_id: str,
        receipt: dict[str, Any],
        delivery_id: str,
    ) -> dict[str, Any]:
        from dispatch_registry_cache import registry_read_scope
        with registry_read_scope():     # the text and its first line read the registry once
            context = (
                "AGENT_HARNESS_COMPLETION_V1\n"
                + canonical(receipt) + "\n"
                + completion_followup_text(receipt, jobs=str(receipt["job_registry"]))
            )
            if len(context.encode("utf-8")) > MAX_CONTEXT_BYTES:
                raise GatewayError("completion-context-oversized")
            context = notice_text.with_first_line(
                delivery_first_line.receipt_first_line(receipt, context), context, MAX_CONTEXT_BYTES)
        return {
            "threadId": thread_id,
            "input": [],
            "clientUserMessageId": delivery_id,
            "additionalContext": {
                "hearting-completion": {
                    "kind": "application",
                    "value": context,
                }
            },
        }

    def _human_gate_validation(
        self, request: dict[str, Any]
    ) -> tuple[str, str, str, dict[str, Any], str, str]:
        receipt = request.get("receipt")
        codec = notice_receipt.codec(receipt)
        with self._lock:
            if self._binding_blocked:
                raise GatewayError("transition-unproved")
            expected_thread = self._binding_thread_id
            expected_epoch = self._epoch
        transport_epoch = request.get("recipient_epoch", (receipt or {}).get("recipient_epoch")) if isinstance(receipt, dict) else None
        if type(transport_epoch) is not int or transport_epoch != expected_epoch:
            raise GatewayError("recipient-epoch-mismatch")
        try:
            normalized = codec.validate(
                receipt, expected_thread=expected_thread,
                expected_epoch=expected_epoch,
            )
            codec.validate_digest(
                normalized, request.get("receipt_digest")
            )
        except (human_gate_receipt.HumanGateReceiptError, dispatch_supervision.SupervisionError) as exc:
            raise GatewayError(str(exc)) from exc
        parent = request.get("parent_attempt_id")
        if parent != normalized["owner_attempt_id"]:
            raise GatewayError("human-gate-parent-attempt-mismatch")
        batch = request.get("sealed_batch_id")
        if batch != normalized["sealed_batch_id"]:
            raise GatewayError("human-gate-batch-mismatch")
        try:
            codec.validate_receipt(
                normalized, jobs=Path(normalized["job_registry"]),
                expected_thread_id=expected_thread, expected_epoch=expected_epoch,
                expected_attempts={normalized["owner_attempt_id"]},
                expected_sealed_batch_id=batch,
                validate_live=True,
            )
        except (human_gate_receipt.HumanGateReceiptError, dispatch_supervision.SupervisionError, OSError) as exc:
            raise GatewayError(str(exc)) from exc
        supplied = request.get("delivery_id")
        if not isinstance(supplied, str) or not supplied.startswith(("hg-dlv-", "sn-dlv-")):
            raise GatewayError("human-gate-delivery-id-invalid")
        delivery_id = codec.gateway_delivery_id(normalized)
        if supplied != delivery_id:
            raise GatewayError("human-gate-delivery-id-mismatch")
        return normalized["recipient_thread_id"], parent, batch, normalized, request["receipt_digest"], delivery_id

    def deliver_human_gate(self, request: dict[str, Any]) -> dict[str, Any]:
        """One notice transport; each kind owns its validation and context."""
        try:
            thread_id, parent, batch, receipt, receipt_digest, delivery_id = self._human_gate_validation(request)
        except GatewayError as exc:
            return {"schema_version": 1, "status": "rejected", "reason": str(exc)}
        identity = {"thread_id": thread_id, "parent_attempt_id": parent,
                    "sealed_batch_id": batch, "receipt_digest": receipt_digest}
        with self._lock:
            if self._binding_blocked:
                return {"schema_version": 1, "status": "rejected",
                        "delivery_id": delivery_id, "reason": "transition-unproved"}
            # Validation ran against a snapshot outside this mutation lock.
            # Re-check both binding dimensions before consulting or creating
            # durable state so reconnect/fork races cannot prepare old work.
            if (self._binding_thread_id != thread_id
                    or request.get("recipient_epoch", receipt.get("recipient_epoch")) != self._epoch):
                return {"schema_version": 1, "status": "rejected", "delivery_id": delivery_id,
                        "reason": "recipient-epoch-mismatch"}
            existing = self.ledger.get(delivery_id)
            if existing and existing.get("state") == "accepted":
                return {"schema_version": 1, "status": "accepted", "delivery_id": delivery_id,
                        "action": existing.get("action"), "replay": True}
            if existing and existing.get("state") == "sent":
                if delivery_id not in self._delivery_pending:
                    return {"schema_version": 1, "status": "sent-ambiguous", "delivery_id": delivery_id,
                            "reason": "accept-not-observed-no-resend"}
                pending = self._delivery_pending[delivery_id]
            elif (existing and existing.get("state") == "prepared"
                  and not existing.get("retryable_before_send")):
                # A validation timeout or reconnect can leave a durable
                # prepared row while the original requester is still waiting.
                # Reuse that live object; never append a second queue entry for
                # the same delivery identity.
                pending = self._delivery_pending.get(delivery_id)
                if pending is None:
                    return {"schema_version": 1, "status": "retryable", "delivery_id": delivery_id,
                            "reason": "prepared-pending-not-live"}
            elif existing and existing.get("state") == "rejected":
                return {"schema_version": 1, "status": "rejected",
                        "delivery_id": delivery_id,
                        "reason": existing.get("reason") or "prior-rejection"}
            else:
                if self._tui is None or self._upstream is None:
                    return {"schema_version": 1, "status": "retryable", "delivery_id": delivery_id,
                            "reason": "tui-not-connected"}
                if self._binding_thread_id != thread_id:
                    return {"schema_version": 1, "status": "rejected", "delivery_id": delivery_id,
                            "reason": "thread-not-owned-by-current-tui"}
                pending = PendingInternal(kind="human-gate-wait", thread_id=thread_id,
                                          delivery_id=delivery_id, identity=identity, receipt=receipt,
                                          recipient_epoch=self._epoch)
                state = self._threads.setdefault(thread_id, ThreadState())
                try:
                    self.ledger._transition(delivery_id, "prepared", **identity)
                except (GatewayError, OSError) as exc:
                    self._human_gate_storage_failure_locked(
                        pending, state, existing, "prepared", exc)
                    return pending.outcome
                self._delivery_pending[delivery_id] = pending
                if state.active_turn_id and state.steer_ready:
                    self._send_human_gate_locked(pending, state)
                elif state.active_turn_id or state.pending_start_id is not None:
                    state.queued.append(pending)
                else:
                    self._send_human_gate_locked(pending, state)
        if not pending.event.wait(120.0):
            return {"schema_version": 1, "status": "sent-ambiguous", "delivery_id": delivery_id,
                    "reason": "accept-response-timeout-no-resend"}
        return pending.outcome or {"schema_version": 1, "status": "sent-ambiguous",
                                   "delivery_id": delivery_id, "reason": "delivery-outcome-missing"}

    def _human_gate_storage_failure_locked(
        self, pending: PendingInternal, state: ThreadState,
        previous: dict[str, Any] | None, phase: str, error: Exception,
    ) -> None:
        """Retire local waiters without inventing a durable commit or a resend.

        Only a failed, pre-transport transition whose disk row is still absent
        or prepared can be retried. A post-replace failure may already have
        sealed sent: that row and every transport attempt remain no-resend.
        """
        safe = False
        durable = None
        try:
            if phase != "transport" and (previous or {}).get("state") not in {"sent", "accepted", "rejected"}:
                durable = DeliveryLedger(self.ledger.path).get(pending.delivery_id)
                safe = durable is None or (
                    durable.get("state") == "prepared"
                    and all(durable.get(k) == v for k, v in pending.identity.items()))
        except (GatewayError, OSError):
            pass  # Unreadable commit state never grants a second send.
        outcome = {
            "schema_version": 1,
            "status": "retryable" if safe else "sent-ambiguous",
            "delivery_id": pending.delivery_id,
            "reason": "human-gate-send-failed" if phase == "transport" else f"{phase}-ledger-commit-failed",
            "ledger_commit": "unconfirmed",
            "ledger_error": f"{type(error).__name__}: {error}",
        }
        try:
            if safe:
                restored = durable or previous
                if restored is None:
                    self.ledger.value["deliveries"].pop(pending.delivery_id, None)
                else:
                    self.ledger.value["deliveries"][pending.delivery_id] = {
                        **restored, "retryable_before_send": True,
                        "storage_failure": dict(outcome),
                    }
            else:
                row = self.ledger.get(pending.delivery_id)
                if row is not None:
                    row.pop("retryable_before_send", None)
                    row["storage_failure"] = dict(outcome)
                    self.ledger.value["deliveries"][pending.delivery_id] = row
            state.queued[:] = [item for item in state.queued if item is not pending]
            state.idle_completions[:] = [item for item in state.idle_completions if item is not pending]
            self._delivery_pending.pop(pending.delivery_id, None)
            key = request_key(pending.request_id) if pending.request_id else None
            if key is not None:
                self._internal.pop(key, None)
                if state.pending_start_id == key:
                    state.pending_start_id = None
                    state.pending_start_owner = ""
            pending.outcome = outcome
        finally:
            pending.event.set()

    def _send_human_gate_locked(self, pending: PendingInternal, state: ThreadState) -> None:
        if self._binding_blocked:
            self._reject_delivery_locked(pending, "transition-unproved")
            return
        current_thread = self._binding_thread_id
        current_epoch = self._epoch
        # Rebind only unsent work whose semantic identity is still valid.
        # Recovery obligations survive a connection generation; approval
        # gates carry their own epoch and their codec refuses stale release.
        if pending.recipient_epoch != current_epoch:
            existing = self.ledger.get(pending.delivery_id)
            if existing and existing.get("state") == "prepared":
                try:
                    notice_receipt.codec(pending.receipt).validate(
                        pending.receipt, expected_thread=current_thread,
                        expected_epoch=current_epoch)
                except (human_gate_receipt.HumanGateReceiptError, dispatch_supervision.SupervisionError):
                    pass
                else:
                    pending.recipient_epoch = current_epoch
        if (current_thread != pending.thread_id
                or pending.recipient_epoch != current_epoch):
            # Close every local projection of a prepared request.  The
            # validation snapshot is deliberately outside the mutation lock;
            # once the binding changes, the requester must receive one typed
            # rejection and the stale queue/map/ledger identity must not stay
            # live for a later retry.
            pending.outcome = {"schema_version": 1, "status": "rejected",
                               "delivery_id": pending.delivery_id,
                               "reason": "recipient-epoch-mismatch"}
            state.queued[:] = [item for item in state.queued if item is not pending]
            self._delivery_pending.pop(pending.delivery_id, None)
            if pending.request_id:
                self._internal.pop(request_key(pending.request_id), None)
            existing = self.ledger.get(pending.delivery_id)
            try:
                if existing and existing.get("state") == "prepared":
                    self.ledger._transition(
                        pending.delivery_id, "rejected", **pending.identity,
                        reason="recipient-epoch-mismatch",
                    )
            except (GatewayError, OSError) as exc:
                # _transition mutates memory before writing. Preserve the last
                # confirmed state and an explicit failure, not a successful
                # rejection. The write may already have replaced the file
                # before fsync failed: this is NOT a claim of disk rollback.
                pending.outcome = {
                    "schema_version": 1, "status": "rejected",
                    "delivery_id": pending.delivery_id,
                    "reason": "rejection-ledger-commit-failed",
                    "rejection_reason": "recipient-epoch-mismatch",
                    "ledger_commit": "unconfirmed",
                    "ledger_error": f"{type(exc).__name__}: {exc}",
                }
                self.ledger.value["deliveries"][pending.delivery_id] = {
                    **existing, "rejection_commit_failure": dict(pending.outcome),
                }
            finally:
                # The request is already detached from local maps. Even a
                # failed ledger commit must wake its waiting caller exactly
                # here; disconnect cannot find this pending object anymore.
                pending.event.set()
            return
        if pending.receipt.get("kind") == "supervision":
            try:
                dispatch_supervision.validate_receipt(
                    pending.receipt, jobs=Path(pending.receipt["job_registry"]),
                    expected_thread_id=pending.thread_id, expected_epoch=current_epoch,
                    expected_attempts={pending.receipt["owner_attempt_id"]},
                    expected_sealed_batch_id=pending.receipt["sealed_batch_id"])
            except (ValueError, OSError) as exc:
                self._reject_delivery_locked(pending, str(exc))
                return
        request_id = self._new_internal_id()
        pending.request_id = request_id
        pending.kind = "human-gate-steer" if state.active_turn_id and state.steer_ready else "human-gate-start"
        key = request_key(request_id)
        assert key is not None
        self._internal[key] = pending
        params = notice_receipt.context(pending.receipt, pending.delivery_id)
        method = "turn/steer" if pending.kind == "human-gate-steer" else "turn/start"
        if method == "turn/steer":
            params["expectedTurnId"] = state.active_turn_id
        else:
            state.pending_start_id = key
            state.pending_start_owner = "human-gate"
        previous = self.ledger.get(pending.delivery_id)
        try:
            self.ledger._transition(pending.delivery_id, "sent", action="steer" if method == "turn/steer" else "start", **pending.identity)
        except (GatewayError, OSError) as exc:
            self._human_gate_storage_failure_locked(pending, state, previous, "sent", exc)
            return
        try:
            self._upstream_required_locked().write_json({"jsonrpc": "2.0", "id": request_id,
                                                         "method": method, "params": params})
        except (GatewayError, OSError) as exc:
            self._human_gate_storage_failure_locked(pending, state, previous, "transport", exc)

    def deliver(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            (
                thread_id,
                parent_attempt_id,
                sealed_batch_id,
                receipt,
                receipt_digest,
                delivery_id,
            ) = self._validate_delivery(request)
        except GatewayError as exc:
            return {
                "schema_version": 1,
                "status": "rejected",
                "reason": str(exc),
            }
        identity = {
            "thread_id": thread_id,
            "parent_attempt_id": parent_attempt_id,
            "sealed_batch_id": sealed_batch_id,
            "receipt_digest": receipt_digest,
        }
        with self._lock:
            if self._binding_blocked:
                return {"schema_version": 1, "status": "rejected",
                        "delivery_id": delivery_id, "reason": "transition-unproved"}
            existing = self.ledger.get(delivery_id)
            if existing and existing.get("state") == "accepted":
                if receipt.get("replacement_lineage"):
                    try:
                        from dispatch_pending_delivery import record_replacement_consumption
                        record_replacement_consumption(Path(receipt["job_registry"]).resolve().parent,
                            thread_id, receipt, ledger_path=self.ledger.path, delivery_id=delivery_id)
                    except (OSError, ValueError, KeyError):
                        pass
                return {
                    "schema_version": 1,
                    "status": "accepted",
                    "delivery_id": delivery_id,
                    "action": existing.get("action"),
                    "replay": True,
                }
            if existing and existing.get("state") == "sent":
                live = self._delivery_pending.get(delivery_id)
                if live is None:
                    return {
                        "schema_version": 1,
                        "status": "sent-ambiguous",
                        "delivery_id": delivery_id,
                        "reason": "accept-not-observed-no-resend",
                    }
                pending = live
            elif existing and existing.get("state") == "rejected":
                return {
                    "schema_version": 1,
                    "status": "rejected",
                    "delivery_id": delivery_id,
                    "reason": (
                        existing.get("reason") or "prior-rejection"
                    ),
                }
            else:
                if self._tui is None or self._upstream is None:
                    return {
                        "schema_version": 1,
                        "status": "retryable",
                        "delivery_id": delivery_id,
                        "reason": "tui-not-connected",
                    }
                if self._binding_thread_id != thread_id:
                    return {
                        "schema_version": 1,
                        "status": "rejected",
                        "delivery_id": delivery_id,
                        "reason": "thread-not-owned-by-current-tui",
                    }
                if existing is None:
                    self.ledger._transition(
                        delivery_id, "prepared", **identity
                    )
                pending = PendingInternal(
                    kind="completion-wait",
                    thread_id=thread_id,
                    delivery_id=delivery_id,
                    identity=identity,
                    receipt=receipt,
                    recipient_epoch=request["gateway_epoch"],
                    binding_generation=request["binding_generation"],
                )
                self._delivery_pending[delivery_id] = pending
                if self.fault == "before-send" and not self._fault_used:
                    self._fault_used = True
                    os._exit(91)
                state = self._threads.setdefault(
                    thread_id, ThreadState()
                )
                if state.active_turn_id and state.steer_ready:
                    self._send_completion_locked(
                        pending, state, "steer"
                    )
                elif (
                    state.active_turn_id
                    or state.pending_start_id is not None
                ):
                    state.queued.append(pending)
                    self.trace(
                        "completion-queued",
                        thread_id=thread_id,
                        delivery_id=delivery_id,
                    )
                else:
                    self._send_completion_locked(
                        pending, state, "start"
                    )
        if not pending.event.wait(120.0):
            return {
                "schema_version": 1,
                "status": "sent-ambiguous",
                "delivery_id": delivery_id,
                "reason": "accept-response-timeout-no-resend",
            }
        return pending.outcome or {
            "schema_version": 1,
            "status": "sent-ambiguous",
            "delivery_id": delivery_id,
            "reason": "delivery-outcome-missing",
        }

    def _send_completion_locked(
        self,
        pending: PendingInternal,
        state: ThreadState,
        action: str,
    ) -> None:
        if self._binding_blocked:
            self._reject_delivery_locked(pending, "transition-unproved")
            return
        if pending.receipt is None:
            self._reject_delivery_locked(
                pending, "queued-receipt-missing"
            )
            return
        if (
            pending.thread_id != self._binding_thread_id
            or pending.recipient_epoch != self._epoch
            or pending.binding_generation != self._binding_generation
        ):
            self._reject_delivery_locked(pending, "stale-binding-generation")
            return
        request_id = self._new_internal_id()
        pending.request_id = request_id
        pending.kind = f"completion-{action}"
        key = request_key(request_id)
        assert key is not None
        self._internal[key] = pending
        params = self._context_params(
            pending.thread_id, pending.receipt, pending.delivery_id
        )
        if action == "steer":
            params["expectedTurnId"] = state.active_turn_id
            method = "turn/steer"
        else:
            method = "turn/start"
            state.steer_ready = False
            state.pending_start_id = key
            state.pending_start_owner = "completion"
        self.ledger._transition(
            pending.delivery_id,
            "sent",
            action=action,
            **pending.identity,
        )
        self._upstream_required_locked().write_json(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
        )
        self.trace(
            "completion-send",
            thread_id=pending.thread_id,
            turn_id=state.active_turn_id,
            delivery_id=pending.delivery_id,
            action=action,
            **advance_delivery_timing(
                pending.receipt["delivery_timing"], "same_thread_resume_ns"
            ),
        )
        if self.fault == "after-send" and not self._fault_used:
            self._fault_used = True
            os._exit(92)

    def _accept_delivery_locked(
        self, pending: PendingInternal, action: str
    ) -> None:
        previous = self.ledger.get(pending.delivery_id)
        try:
            self.ledger._transition(
                pending.delivery_id,
                "accepted",
                action=action,
                **pending.identity,
            )
            outcome = {
                "schema_version": 1,
                "status": "accepted",
                "delivery_id": pending.delivery_id,
                "action": action,
                "replay": False,
            }
        except (GatewayError, OSError) as exc:
            outcome = {
                "schema_version": 1,
                "status": "sent-ambiguous",
                "delivery_id": pending.delivery_id,
                "reason": "accepted-ledger-commit-failed",
                "ledger_commit": "unconfirmed",
                "ledger_error": f"{type(exc).__name__}: {exc}",
            }
            if previous is not None:
                self.ledger.value["deliveries"][pending.delivery_id] = {
                    **previous, "storage_failure": dict(outcome)}
        if outcome.get("status") == "accepted" and pending.receipt.get("replacement_lineage"):
            try:
                from dispatch_pending_delivery import record_replacement_consumption
                record_replacement_consumption(Path(pending.receipt["job_registry"]).resolve().parent,
                    pending.thread_id, pending.receipt, ledger_path=self.ledger.path, delivery_id=pending.delivery_id)
            except (OSError, ValueError, KeyError):
                # The accepted ledger remains authoritative; replay repairs
                # a lost proof write without resending the completion.
                pass
        self._delivery_pending.pop(pending.delivery_id, None)
        pending.outcome = outcome
        pending.event.set()
        self.trace(
            "completion-result",
            thread_id=pending.thread_id,
            delivery_id=pending.delivery_id,
            action=action,
            status=outcome["status"],
        )

    def _reject_delivery_locked(
        self, pending: PendingInternal, reason: str
    ) -> None:
        previous = self.ledger.get(pending.delivery_id)
        failure = None
        try:
            self.ledger._transition(
                pending.delivery_id,
                "rejected",
                reason=reason,
                **pending.identity,
            )
        except (GatewayError, OSError) as exc:
            reason = "rejection-ledger-commit-failed"
            failure = {"ledger_commit": "unconfirmed",
                       "ledger_error": f"{type(exc).__name__}: {exc}"}
        self._delivery_pending.pop(pending.delivery_id, None)
        pending.outcome = {
            "schema_version": 1,
            "status": "sent-ambiguous" if failure else "rejected",
            "delivery_id": pending.delivery_id,
            "reason": reason,
        }
        if failure:
            pending.outcome.update(failure)
            if previous is not None:
                self.ledger.value["deliveries"][pending.delivery_id] = {
                    **previous, "storage_failure": dict(pending.outcome)}
        pending.event.set()
        self.trace(
            "completion-result",
            thread_id=pending.thread_id,
            delivery_id=pending.delivery_id,
            status=pending.outcome["status"],
            reason=reason,
        )

    def close(self) -> None:
        already_stopped = self._stop.is_set()
        self._stop.set()
        if not already_stopped:
            for listener in (
                self._front_listener, self._control_listener
            ):
                if listener is not None:
                    try:
                        listener.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    listener.close()
            with self._lock:
                tui, upstream = self._tui, self._upstream
                self._tui = None
                self._upstream = None
            for websocket in (tui, upstream):
                if websocket is not None:
                    websocket.close()
        for path in (self.listen_path, self.control_path):
            try:
                if stat.S_ISSOCK(path.lstat().st_mode):
                    path.unlink()
            except FileNotFoundError:
                pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, type=Path)
    parser.add_argument("--upstream", required=True, type=Path)
    parser.add_argument("--control", required=True, type=Path)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--trace", type=Path)
    parser.add_argument(
        "--fault",
        choices=("none", "before-send", "after-send"),
        default="none",
        help="one-shot proof fault; never set in a managed session",
    )
    parser.add_argument(
        "--session-registry-pid",
        type=int,
        default=None,
        help="app-server pid whose session_registry record this gateway may update "
             "(B-2b); omitted for an unmanaged/proof gateway run",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    gateway = ManagedGateway(
        listen_path=args.listen,
        upstream_path=args.upstream,
        control_path=args.control,
        ledger_path=args.ledger,
        trace_path=args.trace,
        fault=args.fault,
        session_registry_pid=args.session_registry_pid,
    )

    def stop(_signum: int, _frame: Any) -> None:
        gateway.close()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        gateway.serve_forever()
    except GatewayError as exc:
        print(
            canonical({"status": "error", "reason": str(exc)}),
            flush=True,
        )
        return 65
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
