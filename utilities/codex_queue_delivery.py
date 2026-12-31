#!/usr/bin/env python3
"""At-least-once completion delivery through Codex's native per-thread queue.

The app-server queue API is used directly so Hearting can supply a stable
``clientUserMessageId`` and inspect only its own pending item. One completion
observation pass may reuse a bounded queue-only connection. The interactive
TUI remains the only subscriber and approval owner; no events are subscribed
to and no user-owned queue item is edited or reordered. An ACKed exact
Hearting item may be best-effort deleted after full identity and body checks.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import stat
import struct
import time
from typing import Any


MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_QUEUE_PAGES = 16
MAX_PAGE_SIZE = 100
MAX_QUEUE_RETIREMENTS = 4
NATIVE_QUEUE_CLIENT_ID = "codex-native-queue-v1"
NATIVE_QUEUE_BATCH_CLIENT_ID = "codex-native-queue-batch-v1"
COMPLETION_QUEUE_ACCEPTED = "codex-native-queue-accepted"


class QueueDeliveryError(RuntimeError):
    """A native queue operation failed; ``ambiguous`` marks a sent request."""

    def __init__(self, reason: str, *, ambiguous: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.ambiguous = ambiguous


def resolve_endpoint(path: Path) -> Path:
    """Accept Codex 0.157's owned short-path daemon socket symlink."""
    if not path.is_absolute():
        raise QueueDeliveryError("queue-endpoint-path-unsafe")
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            target = Path(os.readlink(path))
            if info.st_uid != os.geteuid() or not target.is_absolute() or target.is_symlink():
                raise QueueDeliveryError("queue-endpoint-path-unsafe")
            parent = target.parent.lstat()
            if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
                raise QueueDeliveryError("queue-endpoint-path-unsafe")
            path = target
        return path
    except OSError as exc:
        raise QueueDeliveryError("queue-endpoint-unavailable") from exc


class _WebSocket:
    """Small synchronous WebSocket client for Codex's local UDS control API."""

    def __init__(self, path: Path, *, timeout: float,
                 deadline: float | None = None):
        path = resolve_endpoint(path)
        try:
            info = path.lstat()
        except OSError as exc:
            raise QueueDeliveryError("queue-endpoint-unavailable") from exc
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise QueueDeliveryError("queue-endpoint-permissions-unsafe")
        self.path = path
        self.endpoint_stamp = (path, info.st_dev, info.st_ino)
        self.timeout = timeout
        self.deadline = deadline
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.socket.settimeout(_rpc_timeout(timeout, deadline))
            self.socket.connect(str(path))
            self._upgrade(deadline=deadline)
        except (OSError, QueueDeliveryError) as exc:
            self.socket.close()
            if isinstance(exc, QueueDeliveryError):
                raise
            if deadline is not None and time.monotonic() >= deadline:
                raise QueueDeliveryError("queue-operation-deadline-exceeded") from exc
            raise QueueDeliveryError("queue-endpoint-unavailable") from exc
        self.next_id = 1
        self.request_sent = False

    def close(self) -> None:
        self.socket.close()

    def _read_until(self, marker: bytes, limit: int, *,
                    deadline: float | None = None) -> bytes:
        while marker not in self.buffer:
            if deadline is not None:
                self.socket.settimeout(_rpc_timeout(self.timeout, deadline))
            if len(self.buffer) > limit:
                raise QueueDeliveryError("queue-websocket-header-oversized")
            chunk = self.socket.recv(4096)
            if not chunk:
                raise QueueDeliveryError("queue-websocket-disconnected")
            self.buffer.extend(chunk)
        end = self.buffer.index(marker) + len(marker)
        value = bytes(self.buffer[:end])
        del self.buffer[:end]
        return value

    def _upgrade(self, *, deadline: float | None = None) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            "GET /rpc HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        if deadline is not None:
            self.socket.settimeout(_rpc_timeout(self.timeout, deadline))
        self.socket.sendall(request.encode("ascii"))
        # The buffer is initialized lazily because the handshake precedes the
        # rest of the instance state.
        self.buffer = bytearray()
        response = self._read_until(b"\r\n\r\n", 16 * 1024,
                                    deadline=deadline).decode("latin-1")
        lines = response.split("\r\n")
        if not lines or " 101 " not in f" {lines[0]} ":
            raise QueueDeliveryError("queue-websocket-upgrade-refused")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise QueueDeliveryError("queue-websocket-handshake-invalid")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        size = len(payload)
        if size > MAX_FRAME_BYTES:
            raise QueueDeliveryError("queue-websocket-message-oversized")
        first = bytes((0x80 | opcode,))
        if size < 126:
            header = first + bytes((0x80 | size,))
        elif size <= 0xFFFF:
            header = first + bytes((0x80 | 126,)) + struct.pack("!H", size)
        else:
            header = first + bytes((0x80 | 127,)) + struct.pack("!Q", size)
        masked = bytes(byte ^ mask[index & 3] for index, byte in enumerate(payload))
        self.socket.sendall(header + mask + masked)

    def _recv_exact(self, size: int, *, deadline: float | None = None) -> bytes:
        while len(self.buffer) < size:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QueueDeliveryError("queue-websocket-timeout",
                                             ambiguous=getattr(self, "request_sent", False))
                self.socket.settimeout(remaining)
            chunk = self.socket.recv(max(4096, size - len(self.buffer)))
            if not chunk:
                raise QueueDeliveryError("queue-websocket-disconnected",
                                         ambiguous=getattr(self, "request_sent", False))
            self.buffer.extend(chunk)
        value = bytes(self.buffer[:size])
        del self.buffer[:size]
        return value

    def _recv_message(self, *, deadline: float | None = None) -> tuple[int, bytes]:
        parts = bytearray()
        initial_opcode = None
        while True:
            first, second = self._recv_exact(2, deadline=deadline)
            final = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._recv_exact(2, deadline=deadline))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._recv_exact(8, deadline=deadline))[0]
            if size > MAX_FRAME_BYTES:
                raise QueueDeliveryError("queue-websocket-message-oversized")
            mask = self._recv_exact(4, deadline=deadline) if masked else b""
            data = self._recv_exact(size, deadline=deadline)
            if masked:
                data = bytes(byte ^ mask[index & 3] for index, byte in enumerate(data))
            if opcode == 0x8:
                raise QueueDeliveryError("queue-websocket-closed",
                                         ambiguous=getattr(self, "request_sent", False))
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                initial_opcode = opcode
            elif opcode != 0x0 or initial_opcode is None:
                raise QueueDeliveryError("queue-websocket-frame-invalid",
                                         ambiguous=getattr(self, "request_sent", False))
            parts.extend(data)
            if len(parts) > MAX_FRAME_BYTES:
                raise QueueDeliveryError("queue-websocket-message-oversized")
            if final:
                return initial_opcode or opcode, bytes(parts)

    def request(self, method: str, params: dict[str, Any], *,
                deadline: float | None = None) -> dict[str, Any]:
        self.request_sent = False
        absolute_deadline = getattr(self, "deadline", None)
        if deadline is not None:
            absolute_deadline = (deadline if absolute_deadline is None
                                 else min(absolute_deadline, deadline))
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            raise QueueDeliveryError("queue-operation-deadline-exceeded")
        request_deadline = time.monotonic() + self.timeout
        if absolute_deadline is not None:
            request_deadline = min(request_deadline, absolute_deadline)
        operation_deadline_wins = (absolute_deadline is not None
                                   and absolute_deadline <= time.monotonic() + self.timeout)
        self.socket.settimeout(max(0.0, request_deadline - time.monotonic()))
        request_id = self.next_id
        self.next_id += 1
        self.request_sent = True  # A partial send also has an ambiguous outcome.
        try:
            self._send_frame(0x1, json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }, separators=(",", ":")).encode("utf-8"))
        except (OSError, TimeoutError) as exc:
            if (operation_deadline_wins and absolute_deadline is not None
                    and time.monotonic() >= absolute_deadline):
                raise QueueDeliveryError("queue-operation-deadline-exceeded",
                                         ambiguous=self.request_sent) from exc
            raise QueueDeliveryError("queue-websocket-timeout",
                                     ambiguous=self.request_sent) from exc
        self.request_sent = True
        while True:
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                if operation_deadline_wins:
                    raise QueueDeliveryError("queue-operation-deadline-exceeded",
                                             ambiguous=self.request_sent)
                raise QueueDeliveryError("queue-websocket-timeout", ambiguous=self.request_sent)
            try:
                opcode, raw = self._recv_message(deadline=request_deadline)
            except QueueDeliveryError as exc:
                if (operation_deadline_wins and exc.reason == "queue-websocket-timeout"
                        and absolute_deadline is not None
                        and time.monotonic() >= absolute_deadline):
                    raise QueueDeliveryError("queue-operation-deadline-exceeded",
                                             ambiguous=self.request_sent) from exc
                if (not exc.ambiguous and method in {"thread/queue/add", "thread/queue/start",
                                                   "turn/steer"}
                        and exc.reason in {"queue-websocket-message-oversized",
                                           "queue-websocket-frame-invalid"}):
                    raise QueueDeliveryError(exc.reason, ambiguous=True) from exc
                raise
            except (OSError, TimeoutError) as exc:
                if (operation_deadline_wins and absolute_deadline is not None
                        and time.monotonic() >= absolute_deadline):
                    raise QueueDeliveryError("queue-operation-deadline-exceeded",
                                             ambiguous=self.request_sent) from exc
                raise QueueDeliveryError("queue-websocket-timeout", ambiguous=self.request_sent) from exc
            if opcode != 0x1:
                continue
            try:
                value = json.loads(raw)
            except (UnicodeDecodeError, ValueError) as exc:
                raise QueueDeliveryError("queue-websocket-json-invalid", ambiguous=self.request_sent) from exc
            if not isinstance(value, dict):
                continue
            # A server request is never an RPC response, even when the numeric
            # id collides. This queue-only client does not answer server requests.
            if isinstance(value.get("method"), str):
                continue
            if value.get("id") != request_id:
                # Notifications and unrelated responses do not affect delivery.
                continue
            if "error" in value:
                error = value["error"]
                code = error.get("code") if isinstance(error, dict) else None
                message = error.get("message") if isinstance(error, dict) else None
                safe = str(message or "request-failed").replace("\n", " ")[:160]
                raise QueueDeliveryError(f"queue-rpc-refused:{method}:{code}:{safe}", ambiguous=False)
            result = value.get("result")
            if not isinstance(result, dict):
                raise QueueDeliveryError(f"queue-rpc-result-invalid:{method}", ambiguous=self.request_sent)
            return result

    def initialize(self) -> None:
        if self.deadline is not None:
            self.socket.settimeout(_rpc_timeout(self.timeout, self.deadline))
        result = self.request("initialize", {
            "clientInfo": {"name": "hearting-native-queue", "title": "Hearting Queue", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, deadline=self.deadline)
        if not isinstance(result, dict):
            raise QueueDeliveryError("queue-initialize-result-invalid")
        if self.deadline is not None:
            self.socket.settimeout(_rpc_timeout(self.timeout, self.deadline))
        self._send_frame(0x1, json.dumps({"jsonrpc": "2.0", "method": "initialized"},
                                         separators=(",", ":")).encode("utf-8"))


def _connect(path: Path, timeout: float, *,
             deadline: float | None = None) -> _WebSocket:
    if deadline is not None:
        _rpc_timeout(timeout, deadline)
    client = _WebSocket(path, timeout=timeout, deadline=deadline)
    try:
        if deadline is not None:
            _rpc_timeout(timeout, deadline)
        client.initialize()
        return client
    except Exception:
        client.close()
        raise


class DeliverySession:
    """Reuse one queue-only WebSocket for a bounded completion observation pass."""

    def __init__(self, path: Path, *, timeout: float = 5.0,
                 deadline: float | None = None):
        self.path: Path | None = None
        self.timeout = timeout
        self.deadline = deadline
        self.client: _WebSocket | None = None

    def __enter__(self) -> "DeliverySession":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def close(self) -> None:
        client = self.client
        self.client = None
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

    def request(self, path: Path, method: str, params: dict[str, Any], *,
                timeout: float | None = None,
                deadline: float | None = None) -> dict[str, Any]:
        timeout = self.timeout if timeout is None else timeout
        if self.deadline is not None:
            deadline = (self.deadline if deadline is None
                        else min(self.deadline, deadline))
        if deadline is not None:
            _rpc_timeout(timeout, deadline)
        try:
            endpoint = resolve_endpoint(path)
        except QueueDeliveryError:
            self.close()
            raise
        if self.path is None:
            self.path = endpoint
        elif endpoint != self.path:
            self.close()
            # Rebind only on the next RPC, after the caller has observed this
            # endpoint change and restarted its exact-state check.
            self.path = endpoint
            raise QueueDeliveryError("queue-session-endpoint-changed")
        if self.client is None:
            self.client = _connect(endpoint, timeout, **_deadline_kwargs(deadline))
        client = self.client
        client.timeout = timeout
        client.deadline = deadline
        client.socket.settimeout(_rpc_timeout(timeout, deadline))
        try:
            return client.request(method, params, **_deadline_kwargs(deadline))
        except QueueDeliveryError as exc:
            if not exc.reason.startswith("queue-rpc-refused:"):
                self.close()
            raise
        except (OSError, TimeoutError) as exc:
            ambiguous = client.request_sent
            self.close()
            raise QueueDeliveryError(f"queue-rpc-transport-failed:{method}",
                                     ambiguous=ambiguous) from exc


def _session_kwargs(session):
    return {"session": session} if session is not None else {}


def _deadline_kwargs(deadline):
    # Callers without a deadline keep the original call shape.
    return {"deadline": deadline} if deadline is not None else {}


def _rpc(path: Path, method: str, params: dict[str, Any], *, timeout: float,
         session: DeliverySession | None = None,
         deadline: float | None = None) -> dict[str, Any]:
    if session is not None:
        return session.request(path, method, params, timeout=timeout,
                               **_deadline_kwargs(deadline))
    client = _connect(path, timeout, **_deadline_kwargs(deadline))
    try:
        return client.request(method, params, **_deadline_kwargs(deadline))
    except QueueDeliveryError as exc:
        if exc.ambiguous:
            raise
        raise
    except (OSError, TimeoutError) as exc:
        raise QueueDeliveryError(f"queue-rpc-transport-failed:{method}",
                                 ambiguous=client.request_sent) from exc
    finally:
        client.close()


def _rpc_timeout(timeout: float, deadline: float | None) -> float:
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise QueueDeliveryError("queue-operation-deadline-exceeded")
    return min(timeout, remaining)


def list_queue(path: Path, thread_id: str, *, timeout: float = 5.0,
               session: DeliverySession | None = None,
               deadline: float | None = None,
               stop_at: str | None = None) -> list[dict[str, Any]]:
    """The thread's waiting items; with ``stop_at``, no page is read after the one that holds that item."""
    if not thread_id:
        raise QueueDeliveryError("queue-thread-id-missing")
    cursor = None
    values: list[dict[str, Any]] = []
    for _ in range(MAX_QUEUE_PAGES):
        params: dict[str, Any] = {"threadId": thread_id, "limit": MAX_PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        response = _rpc(path, "thread/queue/list", params,
                        timeout=_rpc_timeout(timeout, deadline),
                        **_session_kwargs(session), **_deadline_kwargs(deadline))
        page = response.get("data")
        if not isinstance(page, list):
            raise QueueDeliveryError("queue-list-response-invalid")
        values.extend(item for item in page if isinstance(item, dict))
        cursor = response.get("nextCursor")
        if not cursor or stop_at and any(item.get("id") == stop_at for item in values):
            return values
    raise QueueDeliveryError("queue-list-page-limit-exceeded")


def delete_queue_item(path: Path, thread_id: str, submission_id: str, *,
                      timeout: float = 5.0,
                      session: DeliverySession | None = None,
                      deadline: float | None = None) -> bool:
    """Delete one exact native queued submission; unknown results are failures."""
    if (not isinstance(thread_id, str) or not thread_id
            or not isinstance(submission_id, str) or not submission_id):
        raise QueueDeliveryError("queue-delete-identity-invalid")
    result = _rpc(path, "thread/queue/delete", {
        "threadId": thread_id, "queuedSubmissionId": submission_id,
    }, timeout=_rpc_timeout(timeout, deadline),
                  **_session_kwargs(session), **_deadline_kwargs(deadline))
    deleted = result.get("deleted")
    if not isinstance(deleted, bool):
        raise QueueDeliveryError("queue-delete-response-invalid")
    return deleted


def native_client_message_id(storage_key: str, delivery_ids, *, batch: bool = False) -> str:
    """Stable queue ID shared by the producer and exact-item retirement."""
    namespace = NATIVE_QUEUE_BATCH_CLIENT_ID if batch else NATIVE_QUEUE_CLIENT_ID
    material = "\0".join((namespace, storage_key, *sorted(delivery_ids)))
    return "delivery-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def completion_queue_acceptance_id(thread_id: str, client_message_id: str) -> str:
    """Scope send evidence to the actual queue and its exact client item."""
    binding = json.dumps([thread_id, client_message_id], separators=(",", ":"))
    return "queue:" + hashlib.sha256(binding.encode("utf-8")).hexdigest()


def receipt_markers(storage_key: str, records: list[dict]) -> tuple[str, ...]:
    """What a message that carries these records is known by, however it was worded: each record's marker line."""
    from dispatch_recipient_receipt import receipt_marker

    return tuple(receipt_marker(record, storage_key) for record in records)


def carried_markers(storage_key: str, client_id: object, content: object) -> tuple[str, ...]:
    """The markers of the records a completion message of Hearting's carries, ``()`` for any other input. Its client
    id is made of exactly those records, so a paste or a quotation of a marker is never one."""
    from dispatch_recipient_receipt import MARKER_LINE_RE

    text = content[0].get("text") if isinstance(content, list) and content and isinstance(content[0], dict) else None
    if not isinstance(text, str) or not _peer_text_input(content, text):
        return ()
    markers = tuple(line for line in text.split("\n") if MARKER_LINE_RE.fullmatch(line))
    ids = [marker.split()[1] for marker in markers]
    return markers if client_id in {native_client_message_id(storage_key, ids, batch=batch)
                                    for batch in (False, True)} else ()


def completion_messages(path: Path, thread_id: str, storage_key: str, *, waiting: bool = False,
                        session: DeliverySession | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """``(client id, carried_markers)`` of each completion message this thread has read, or has ``waiting``. One id
    can be there twice, as after an add whose answer was lost: neither copy speaks for the other."""
    if waiting:
        items = [(item.get("clientUserMessageId"), item.get("input"))
                 for item in list_queue(path, thread_id, **_session_kwargs(session))]
    else:
        read = _observe_peer_message(path, thread_id, None, timeout=5.0, naming="HEARTING_RECEIPT_V1 ").turn or {}
        items = [(item.get("clientId"), item.get("content")) for item in read.get("items", ())]
    return [(client_id, markers) for client_id, content in items
            if (markers := carried_markers(storage_key, client_id, content))]


def native_completion_body(storage_key: str, records: list[dict], receipt: dict,
                           followup: str, *, root: Path | None = None, first_line: bool = True) -> str:
    """Build producer bytes from the canonical receipt and immutable markers, under the line that says what
    happened (`delivery_first_line`); without ``first_line`` as releases before it sent them."""
    envelope = "AGENT_HARNESS_COMPLETION_V1\n" + json.dumps(
        receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    body = "\n".join((envelope + followup, *receipt_markers(storage_key, records)))
    if not first_line:
        return body
    import delivery_first_line
    import notice_text
    root = root or Path(receipt.get("job_registry") or "/").parent
    return notice_text.with_first_line(delivery_first_line.first_line(_batch_view(root, storage_key, records), body), body)


def native_batch_unit_body(root: Path, storage_key: str, records: list[dict], **options) -> str:
    """Render one producer-identical sibling batch unit; ``options`` as ``delivery_context`` takes them."""
    import dispatch_session_sweep as sweep
    return sweep.delivery_context(_batch_view(root, storage_key, records), **options)


def _batch_view(root: Path, storage_key: str, records: list[dict]) -> list:
    import dispatch_session_sweep as sweep
    return [(root, [{**record, "attempts": 0, sweep.STORAGE_KEY: storage_key}
                    for record in sorted(records, key=lambda record: record["delivery_id"])])]


def wholly_ours(root: Path, storage_key: str, client_id: object, content: object,
                receipt: dict | None = None) -> bool:
    """Whether a waiting completion message is, to the letter, one Hearting wrote for the records it carries, in any
    language or earlier wording, its first line included (a release before that line sent the text alone). A person
    can edit an item that waits, so any other text may hold their words.
    ``receipt``: what an observer of several records put in its own message."""
    import dispatch_pending_delivery as pending
    from dispatch_completion_join import COMPLETION_MATCH_VARIANTS, completion_followup_text, with_sent_wordings
    import delivery_first_line
    import notice_text

    markers = carried_markers(storage_key, client_id, content)
    members = [pending.read(root, storage_key, marker.split()[1]) for marker in markers]
    if not members or None in members or receipt_markers(storage_key, members) != markers:
        return False
    if client_id == native_client_message_id(storage_key, [member["delivery_id"] for member in members], batch=True):
        receipts = [None]
    else:
        receipts = [one for one in (receipt, members[0]["receipt"] if len(members) == 1 else None) if one]

    def body(one, **options):
        if one is None:
            return native_batch_unit_body(root, storage_key, members, first_line=False, **options)
        jobs = str(one.get("job_registry") or Path(root) / "jobs.log")
        return native_completion_body(storage_key, members, one, completion_followup_text(
            one, jobs=jobs, **options), first_line=False)

    text = content[0]["text"]
    under = notice_text.under_first_line(text)
    return (text == under or delivery_first_line.is_its_line(text, _batch_view(root, storage_key, members))) \
        and under in with_sent_wordings(
            body(one, lang=lang, **options)
            for one in receipts for lang in notice_text.languages() for options in COMPLETION_MATCH_VARIANTS)


def retire_acked_completion(root: Path, path: Path, thread_id: str, seed: dict | list[dict],
                            storage_key: str, *, timeout: float = 1.0,
                            deadline: float | None = None,
                            session: DeliverySession | None = None,
                            receipt: dict | None = None) -> bool:
    """Best-effort remove exact, fully ACKed Hearting completion items.

    The caller supplies the exact receiver thread, and an observer of several
    records the ``receipt`` its own message carries. Any incomplete, changed, or
    ambiguous evidence preserves the queue item. The total caller deadline also
    bounds connection initialization and every paginated list RPC.
    """
    import dispatch_pending_delivery as pending
    from dispatch_recipient_receipt import IDENTITY_KEY

    seeds = seed if isinstance(seed, list) else [seed]
    if (not seeds or any(not isinstance(row, dict)
                         or row.get("recipient_kind") != "codex-native-queue"
                         or row.get("state") != "acked" for row in seeds)):
        return False
    try:
        seed_ids = set()
        for row in seeds:
            delivery_id = row.get("delivery_id")
            if not isinstance(delivery_id, str) or not delivery_id.startswith("delivery-"):
                return False
            fresh = pending.read(root, storage_key, delivery_id)
            if not isinstance(fresh, dict) or fresh.get("state") != "acked":
                return False
            expected_identity = row.get(IDENTITY_KEY)
            if not isinstance(expected_identity, dict):
                expected_identity = pending.received_ack_identity(row, storage_key, delivery_id)
            if pending.received_ack_identity(fresh, storage_key, delivery_id) != expected_identity:
                return False
            seed_ids.add(delivery_id)
        end = deadline if deadline is not None else time.monotonic() + 1.5
        queue = list_queue(path, thread_id, timeout=_rpc_timeout(timeout, end),
                           session=session, deadline=end)
        deleted = 0
        for item in queue:
            if deleted >= MAX_QUEUE_RETIREMENTS:
                break
            client_id, item_id = item.get("clientUserMessageId"), item.get("id")
            markers = carried_markers(storage_key, client_id, item.get("input"))
            ids = [marker.split()[1] for marker in markers]
            if (not seed_ids.intersection(ids) or not isinstance(item_id, str) or not item_id
                    or sum(other.get("clientUserMessageId") == client_id or other.get("id") == item_id
                           for other in queue) != 1):
                continue
            members = [pending.read(root, storage_key, delivery_id) for delivery_id in ids]
            if (any(not isinstance(member, dict) or member.get("state") != "acked"
                    or member.get("recipient_kind") != "codex-native-queue" for member in members)
                    or not wholly_ours(root, storage_key, client_id, item["input"], receipt)):
                continue
            if delete_queue_item(path, thread_id, item_id, timeout=_rpc_timeout(timeout, end),
                                 session=session, deadline=end):
                deleted += 1
        return deleted > 0
    except Exception:  # noqa: BLE001 - retirement is advisory; preserve the ACK result.
        return False


def queued_text_evidence(thread_id: str, submission_id: str, text: str) -> str:
    """Send evidence for the exact text a queue item was accepted with: a person can edit a waiting item."""
    binding = json.dumps([thread_id, submission_id, text], separators=(",", ":"))
    return "queue-text:" + hashlib.sha256(binding.encode("utf-8")).hexdigest()


def retire_resolved_notice(root: Path, storage_key: str, delivery_id: str, *, path: Path | None = None) -> bool:
    """Best-effort remove the waiting queue item of a supervision notice just closed as resolved.

    Only the one item the queue accepted for this record goes, and only while its text is still the
    text that was sent. Anything else -- read already, edited, unnamed, an RPC that fails -- stays as
    it is. One try, no retry. The queue deletes by item ID alone, so an edit saved between the read
    and the delete goes with the item.
    """
    import dispatch_pending_delivery as pending

    try:
        record = pending.read(root, storage_key, delivery_id)
        if (record is None or record.get("recipient_kind") != "codex-native-queue"
                or record.get("state") != "rejected" or record.get("expiry_reason") != "supervision-resolved"):
            return False
        fence = pending.read_submission_fence(root, storage_key, delivery_id) or {}
        item_id, thread_id = fence.get("queue_submission_id"), fence.get("target_thread_id")
        evidence = (record.get(pending.TIMESTAMP_PROVENANCE_FIELD) or {}).get("last_send_event_id")
        if (fence.get("state") != "accepted" or not item_id or not str(evidence).startswith("queue-text:")
                or fence.get("record_identity") not in (
                    None, pending.received_ack_identity(record, storage_key, delivery_id))):
            return False
        if path is None:
            from codex_queue_dispatch import resolve_queue_socket
            path = resolve_queue_socket()
        end = time.monotonic() + 1.5
        with DeliverySession(path, timeout=1.0, deadline=end) as session:
            # The queue has no single-item read: this one thread's queue is listed until that item shows.
            items = [item for item in list_queue(path, thread_id, timeout=1.0, session=session, deadline=end,
                                                 stop_at=item_id) if item.get("id") == item_id]
            if len(items) != 1 or items[0].get("clientUserMessageId") != delivery_id:
                return False
            content = items[0].get("input")
            text = content[0].get("text") if content else None
            if (not isinstance(text, str) or not _peer_text_input(content, text)
                    or queued_text_evidence(thread_id, item_id, text) != evidence):
                return False
            return delete_queue_item(path, thread_id, item_id, timeout=1.0, session=session, deadline=end)
    except Exception:  # noqa: BLE001 - retirement is advisory; the resolved closure stands.
        return False


def _latest_turn(path: Path, thread_id: str, *, timeout: float,
                 session: DeliverySession | None = None) -> dict[str, Any] | None:
    result = _rpc(path, "thread/turns/list", {
        "threadId": thread_id, "limit": 1, "sortDirection": "desc",
    }, timeout=timeout, **_session_kwargs(session))
    turns = result.get("data")
    if not isinstance(turns, list) or not turns:
        return None
    return turns[0] if isinstance(turns[0], dict) else None


def _latest_turn_status(path: Path, thread_id: str, *, timeout: float,
                        session: DeliverySession | None = None) -> str | None:
    turn = _latest_turn(path, thread_id, timeout=timeout, **_session_kwargs(session))
    status = turn.get("status") if turn else None
    return status if isinstance(status, str) else None


def _turns_page(path: Path, thread_id: str, cursor: str | None, view: str, limit: int, *, timeout: float,
                session: DeliverySession | None = None) -> tuple[list[Any], str | None]:
    """``(turns, the next page's cursor)``, newest first."""
    params: dict[str, Any] = {"threadId": thread_id, "limit": limit, "sortDirection": "desc", "itemsView": view}
    if cursor:
        params["cursor"] = cursor
    response = _rpc(path, "thread/turns/list", params, timeout=timeout, **_session_kwargs(session))
    turns = response.get("data")
    if not isinstance(turns, list):
        raise QueueDeliveryError("queue-turns-response-invalid")
    return turns, response.get("nextCursor")


def _turn_items(path: Path, thread_id: str, turn_id: str, cursor: str | None, index: int, *, timeout: float,
                session: DeliverySession | None = None) -> list[Any] | None:
    """The items of the turn at ``index`` of the page that begins at ``cursor``; None when they fit no message."""
    if index:
        _, cursor = _turns_page(path, thread_id, cursor, "notLoaded", index, timeout=timeout, session=session)
    try:
        turns, _ = _turns_page(path, thread_id, cursor, "full", 1, timeout=timeout, session=session)
    except QueueDeliveryError as exc:
        if exc.reason != "queue-websocket-message-oversized":
            raise
        return None
    if not turns or not isinstance(turns[0], dict) or turns[0].get("id") != turn_id:
        raise QueueDeliveryError("queue-turn-history-changed")
    return turns[0].get("items")


def read_exact_turn(path: Path, thread_id: str, turn_id: str, *, timeout: float = 5.0,
                    session: DeliverySession | None = None) -> dict[str, Any] | None:
    """Read one exact native turn from the thread history; never use message IDs.

    Its ``items`` are read only when it was interrupted: what it was asked is needed to go on with it.
    What all turns of a long conversation hold does not fit one message."""
    if not isinstance(thread_id, str) or not thread_id or not isinstance(turn_id, str) or not turn_id:
        raise QueueDeliveryError("queue-turn-identity-invalid")
    cursor = None
    matches = []
    for _ in range(MAX_QUEUE_PAGES):
        turns, following = _turns_page(path, thread_id, cursor, "notLoaded", MAX_PAGE_SIZE,
                                       timeout=timeout, session=session)
        matches.extend((turn, cursor, index) for index, turn in enumerate(turns)
                       if isinstance(turn, dict) and turn.get("id") == turn_id)
        if len(matches) > 1:
            raise QueueDeliveryError("queue-turn-identity-conflict")
        cursor = following
        if not cursor:
            if not matches:
                return None
            turn, page, index = matches[0]
            status = turn.get("status")
            if not isinstance(status, str) or not status:
                raise QueueDeliveryError("queue-turn-status-unavailable")
            items = (_turn_items(path, thread_id, turn_id, page, index, timeout=timeout, session=session)
                     if status == "interrupted" else None)
            return {"id": turn_id, "status": status, "items": items}
    raise QueueDeliveryError("queue-turn-history-page-limit-exceeded")


def find_turn_by_client_message_id(
    path: Path, thread_id: str, client_message_id: str, *, timeout: float = 5.0,
    strict_history: bool = False, session: DeliverySession | None = None,
) -> dict[str, Any] | None:
    """Find the turn that consumed an exact queued client message id.

    A queued message opens its own turn, and the summary view keeps a turn's first message."""
    if strict_history:
        observation = _observe_peer_message(path, thread_id, client_message_id,
                                            timeout=timeout)
        if observation.status == "conflict":
            raise QueueDeliveryError("queue-peer-history-conflict")
        return observation.turn if observation.status == "matched" else None
    cursor = None
    for _ in range(MAX_QUEUE_PAGES):
        turns, cursor = _turns_page(path, thread_id, cursor, "summary", MAX_PAGE_SIZE,
                                    timeout=timeout, session=session)
        for turn in turns:
            items = turn.get("items") if isinstance(turn, dict) else None
            if isinstance(items, list) and any(
                isinstance(item, dict) and item.get("clientId") == client_message_id
                for item in items
            ):
                return turn
        if not cursor:
            return None
    # Completion delivery keeps its existing bounded at-least-once behavior.
    return None


class _PeerObservation:
    __slots__ = ("status", "turn", "reason")

    def __init__(self, status: str, turn: dict[str, Any] | None = None,
                 reason: str | None = None):
        self.status = status
        self.turn = turn
        self.reason = reason


@functools.lru_cache(maxsize=8)
def _own_group(gid: int) -> bool:
    """Whether this group is the user's alone, as Ubuntu and Debian make one per user. Their umask leaves its write
    bit on, and that lets nobody else write."""
    try:
        import grp
        import pwd
        user, group = pwd.getpwuid(os.geteuid()), grp.getgrgid(gid)
    except (ImportError, KeyError):
        return False
    return (gid == user.pw_gid and group.gr_name == user.pw_name
            and not set(group.gr_mem) - {user.pw_name})


def _native_file(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    return (kind_ok and info.st_uid == os.geteuid() and not info.st_mode & 0o002
            and (not info.st_mode & 0o020 or _own_group(info.st_gid)))


def _native_rollout_file(path: Path, *, trusted_home: Path) -> bool:
    """Validate a regular owned rollout under the already trusted native home."""
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o002):
            return False
        path.resolve(strict=True).relative_to(trusted_home.resolve(strict=True))
    except (OSError, ValueError):
        return False
    return True


def _observe_peer_message(path, thread_id, client_message_id, *, timeout,
                          expected_message=None, naming=None):
    """Observe an exact userMessage in the native projection without writing it.

    ``naming`` asks by content instead: every message of Hearting's own (its client id) that names this delivery,
    whatever batch it came in. What is there counts though the running turn's later items are not projected yet."""
    deadline = time.monotonic() + max(0.0, timeout)
    state_db = history_db = None

    def unknown(reason):
        return _PeerObservation("unknown", reason=reason)

    def open_readonly(db_path):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True,
                                     timeout=min(0.05, remaining))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(
            lambda: int(time.monotonic() >= deadline), 200)
        connection.execute("BEGIN")
        return connection

    try:
        endpoint = Path(path)
        if (not endpoint.is_absolute() or endpoint.name != "app-server-control.sock"
                or endpoint.parent.name != "app-server-control"):
            return unknown("native-home-unbound")
        home = endpoint.parent.parent
        control_dir = endpoint.parent
        if not _native_file(home, directory=True) or not _native_file(control_dir, directory=True):
            return unknown("native-home-unsafe")

        state_path = home / "state_5.sqlite"
        history_path = home / "thread_history_1.sqlite"
        if not _native_file(state_path) or not _native_file(history_path):
            return unknown("native-history-unavailable")

        state_db = open_readonly(state_path)
        native = state_db.execute(
            "SELECT rollout_path, history_mode FROM threads WHERE id = ?",
            (thread_id,),
        ).fetchone()
        if (native is None or native["history_mode"] != "paginated"
                or not isinstance(native["rollout_path"], str)):
            return unknown("native-thread-unbound")

        rollout = Path(native["rollout_path"])
        if (not rollout.is_absolute()
                or not _native_rollout_file(rollout, trusted_home=home)):
            return unknown("native-rollout-unbound")
        try:
            rollout_size = rollout.stat().st_size
        except (OSError, ValueError):
            return unknown("native-rollout-unbound")

        history_db = open_readonly(history_path)
        projection = history_db.execute(
            "SELECT next_rollout_byte_offset, next_rollout_ordinal "
            "FROM thread_history_projection_state WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if projection is None:
            return unknown("native-projection-missing")
        projected_offset = projection["next_rollout_byte_offset"]
        projected_ordinal = projection["next_rollout_ordinal"]
        if (type(projected_offset) is not int or type(projected_ordinal) is not int
                or projected_offset < 0 or projected_ordinal < 0):
            return unknown("native-projection-invalid")

        item_state = history_db.execute(
            "SELECT COUNT(*) AS total, COUNT(rollout_ordinal) AS ordered, "
            "MAX(rollout_ordinal) AS maximum FROM thread_items WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if (item_state["total"] != item_state["ordered"]
                or (item_state["maximum"] is not None
                    and item_state["maximum"] >= projected_ordinal)):
            return unknown("native-projection-incomplete")
        projection_complete = projected_offset == rollout_size

        if naming is not None:
            found = [(json.loads(row["item_json"]), row["status"]) for row in history_db.execute(
                "SELECT ti.item_json, tt.status FROM thread_items AS ti LEFT JOIN thread_turns AS tt "
                "ON tt.thread_id = ti.thread_id AND tt.turn_id = ti.turn_id "
                "WHERE ti.thread_id = ? AND ti.item_type = 'userMessage' "
                "AND json_extract(ti.item_json, '$.clientId') LIKE 'delivery-%' AND instr(ti.item_json, ?) > 0",
                (thread_id, naming))]
            found = [(item, status) for item, status in found
                     if _peer_text_input(item.get("content"), item["content"][0].get("text"))]
            return _PeerObservation("matched", {"items": [item for item, _status in found],
                                                "failed": [item for item, status in found if status == "failed"]})
        rows = history_db.execute(
            "SELECT ti.turn_id, ti.item_id, ti.item_type, ti.item_json, "
            "tt.turn_id AS confirmed_turn_id, tt.status AS confirmed_turn_status "
            "FROM thread_items AS ti "
            "LEFT JOIN thread_turns AS tt "
            "ON tt.thread_id = ti.thread_id AND tt.turn_id = ti.turn_id "
            "WHERE ti.thread_id = ? AND ti.item_type = 'userMessage' "
            "AND json_extract(ti.item_json, '$.clientId') = ? "
            "ORDER BY ti.rollout_ordinal LIMIT 2",
            (thread_id, client_message_id),
        ).fetchall()
        if len(rows) > 1:
            return _PeerObservation("conflict", reason="duplicate-client-id")
        if rows:
            row = rows[0]
            try:
                item = json.loads(row["item_json"])
            except (TypeError, json.JSONDecodeError):
                return unknown("candidate-json-invalid")
            turn_id = row["turn_id"]
            if (not isinstance(item, dict) or not isinstance(turn_id, str) or not turn_id
                    or row["confirmed_turn_id"] != turn_id
                    or item.get("clientId") != client_message_id
                    or row["item_type"] != "userMessage"
                    or item.get("type") != "userMessage"):
                return _PeerObservation("conflict", reason="candidate-binding-conflict")
            if (expected_message is not None
                    and not _peer_text_input(item.get("content"), expected_message)):
                return _PeerObservation("conflict", reason="candidate-content-conflict")
            if not projection_complete:
                return unknown("native-projection-incomplete")
            # The confirmed turn's own status is the receiving-turn evidence a
            # consumed completion is retained with; without it, proven
            # consumption could never be accepted.
            return _PeerObservation("matched", {"id": turn_id,
                                                "status": row["confirmed_turn_status"],
                                                "items": [item]})
        if not projection_complete:
            return unknown("native-projection-incomplete")
        return _PeerObservation("not_observed")
    except (OSError, sqlite3.Error, TimeoutError, TypeError, ValueError):
        return unknown("native-history-unavailable")
    finally:
        if history_db is not None:
            history_db.close()
        if state_db is not None:
            state_db.close()


def holds_message(path: Path, thread_id: str, client_message_id: str, *,
                  session: DeliverySession | None = None) -> bool:
    """Whether this thread has the message, waiting or read, or its history cannot say."""
    return (_pending_item(list_queue(path, thread_id, **_session_kwargs(session)), client_message_id)[0]
            or _observe_peer_message(path, thread_id, client_message_id, timeout=5.0).status != "not_observed")


def native_history_unknown(path: Path, thread_id: str, client_message_id: str, *,
                           timeout: float = 5.0) -> bool:
    """Whether the history cannot say now if this message was read (neither found nor absent)."""
    return _observe_peer_message(path, thread_id, client_message_id, timeout=timeout).status == "unknown"


def received_texts(path: Path, thread_id: str, delivery_id: str, *, labelled: bool = False) -> list[str]:
    """The texts of this thread's own user messages that Hearting queued and that name ``delivery_id``, or, when
    ``labelled``, the one queued under that id. Another process asks this read-only; a store that cannot be read
    shows none."""
    observed = _observe_peer_message(path, thread_id, delivery_id if labelled else None, timeout=1.0,
                                     naming=None if labelled else delivery_id)
    return [item["content"][0]["text"] for item in (observed.turn or {}).get("items", ())]


def unanswered_texts(path: Path, thread_id: str, delivery_id: str) -> list[str]:
    """Those of :func:`received_texts` whose turn ended ``failed``, as at the usage limit, in every copy."""
    seen = _observe_peer_message(path, thread_id, None, timeout=1.0, naming=delivery_id).turn or {}
    kept = [item for item in seen.get("items", ()) if item not in seen["failed"]]
    texts = {item["content"][0]["text"] for item in kept}
    return [text for item in seen.get("failed", ()) if (text := item["content"][0]["text"]) not in texts]


def _start_interrupted_owned_item(
    path: Path, *, thread_id: str, client_message_id: str, item_id: str,
    timeout: float, session: DeliverySession | None = None, own_text=None,
) -> bool:
    # Never start a thread merely because the queue contains user input. This
    # code reaches queue/start only for the exact Hearting clientUserMessageId,
    # and for a notice only while ``own_text`` knows its input: a person can edit
    # an item that waits, and has not submitted what they wrote.
    queued = list_queue(path, thread_id, timeout=timeout, **_session_kwargs(session))
    pending, current_id = _pending_item(queued, client_message_id)
    if not pending or current_id != item_id:
        return False
    if _latest_turn_status(path, thread_id, timeout=timeout,
                           **_session_kwargs(session)) != "interrupted":
        return False
    if own_text is not None and not own_text(next(item.get("input") for item in queued if item.get("id") == item_id)):
        return False
    params = {"threadId": thread_id, "queuedSubmissionId": item_id}
    result = _rpc(path, "thread/queue/start", params, timeout=timeout,
                  **_session_kwargs(session))
    turn = result.get("turn")
    if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
        raise QueueDeliveryError("queue-start-response-invalid", ambiguous=True)
    return True


def _pending_item(items, client_message_id):
    matches = [item for item in items
               if item.get("clientUserMessageId") == client_message_id]
    if not matches:
        return False, None
    # Matching malformed or duplicate entries still suppress retransmission.
    # Only one unambiguous item can authorize an interrupted restart.
    item_id = matches[0].get("id") if len(matches) == 1 else None
    return True, item_id if isinstance(item_id, str) and item_id else None


def _known_consumed(path, thread_id, client_message_id, *, timeout, strict_history=False,
                    session: DeliverySession | None = None, expected_message=None):
    if strict_history:
        observation = _observe_peer_message(
            path, thread_id, client_message_id, timeout=timeout,
            expected_message=expected_message,
        )
        if observation.status == "conflict":
            raise QueueDeliveryError("queue-peer-history-conflict")
        return observation.turn if observation.status == "matched" else None
    try:
        return find_turn_by_client_message_id(path, thread_id, client_message_id, timeout=timeout,
                                              **_session_kwargs(session))
    except QueueDeliveryError as exc:
        # History can be unavailable or oversized on a long coding turn.
        # That is an ambiguous result under the accepted at-least-once policy,
        # never evidence of consumption. Exact pending lookup still follows.
        return None


def _peer_text_input(content, message):
    """Whether this input is ``message`` alone. A notice is asked for by its receipt markers instead (a tuple,
    ``receipt_markers``): the text that carries every one as a line of its own, whatever it says around them."""
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return False
    item = content[0]
    text = item.get("text")
    if isinstance(message, tuple):
        same = bool(message) and isinstance(text, str) and set(message) <= set(text.split("\n"))
    else:
        same = text == message
    return (item.get("type") == "text" and same
            and set(item) <= {"type", "text", "text_elements"}
            and item.get("text_elements", []) == [])


def _exact_peer_content(turn, client_message_id, message):
    items = turn.get("items") if isinstance(turn, dict) else None
    matches = [item for item in items if isinstance(item, dict)
               and item.get("clientId") == client_message_id] if isinstance(items, list) else []
    return (len(matches) == 1 and matches[0].get("type") == "userMessage"
            and _peer_text_input(matches[0].get("content"), message))


_PEER_RESULT_DEFAULTS = (
    ("latest_turn_status", None), ("latest_turn_id", None), ("start_hold", None),
    ("steer_turn_id", None), ("steer_refusal", None),
    ("requeued_after_lost_steer", False), ("promoted_from_queue", False),
)


def _steer_active_turn(path: Path, *, thread_id: str, client_message_id: str,
                       message: str, turn_id: str, timeout: float,
                       session: DeliverySession | None = None) -> str:
    """Inject one exact message into the active turn; the result must name a turn."""
    result = _rpc(path, "turn/steer", {
        "threadId": thread_id, "expectedTurnId": turn_id,
        "clientUserMessageId": client_message_id,
        "input": [{"type": "text", "text": message}],
    }, timeout=timeout, **_session_kwargs(session))
    accepted = result.get("turnId")
    if not isinstance(accepted, str) or not accepted:
        raise QueueDeliveryError("queue-steer-response-invalid", ambiguous=True)
    return accepted


def _peer_interrupted_start(
    path: Path, *, thread_id: str, client_message_id: str, item_id: str,
    allow_restart: bool, owned_queue_only_restart: bool, timeout: float,
    session: DeliverySession | None = None,
) -> tuple[bool, str | None]:
    """Start the exact Hearting item only when the sender-side gate allowed it."""
    if not allow_restart:
        return False, "start-disabled"
    if owned_queue_only_restart:
        try:
            queued = list_queue(path, thread_id, timeout=timeout, **_session_kwargs(session))
        except QueueDeliveryError:
            # A read cannot have changed anything; the item is already queued.
            return False, "start-refused"
        for item in queued:
            owner = item.get("clientUserMessageId")
            if not isinstance(owner, str) or not owner.startswith("delivery-"):
                return False, "user-queue"
    try:
        started = _start_interrupted_owned_item(
            path, thread_id=thread_id, client_message_id=client_message_id,
            item_id=item_id, timeout=timeout, **_session_kwargs(session))
    except QueueDeliveryError as exc:
        if exc.ambiguous:
            raise
        return False, "start-refused"
    return (True, None) if started else (False, "start-refused")


def _peer_latest_turn(path, thread_id, *, timeout, session=None):
    """Latest turn for a decision made before any write: a read failure is not ambiguous."""
    try:
        return _latest_turn(path, thread_id, timeout=timeout, **_session_kwargs(session))
    except QueueDeliveryError as exc:
        if exc.ambiguous:
            raise QueueDeliveryError(exc.reason, ambiguous=False) from exc
        raise


def _turn_fields(turn):
    status = turn.get("status") if isinstance(turn, dict) else None
    turn_id = turn.get("id") if isinstance(turn, dict) else None
    return (status if isinstance(status, str) else None,
            turn_id if isinstance(turn_id, str) and turn_id else None)


def _promote_pending_to_steer(
    path: Path, *, thread_id: str, client_message_id: str, message: str,
    item_id: str, turn_id: str, timeout: float,
    session: DeliverySession | None = None, before_steer=None, before_add=None,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move one exact queued Hearting item into the active turn.

    The queue item is deleted first (``deleted: true`` confirmed) so the same
    client id never exists twice; a steer refused after that is queued again.
    """
    result = dict(base or {})
    result.update(latest_turn_status="inProgress", latest_turn_id=turn_id)
    if before_steer is not None:
        before_steer(turn_id)
    elif before_add is not None:
        before_add()
    try:
        deleted = delete_queue_item(path, thread_id, item_id, timeout=timeout,
                                    **_session_kwargs(session))
    except QueueDeliveryError as exc:
        try:
            queued = list_queue(path, thread_id, timeout=timeout, **_session_kwargs(session))
        except QueueDeliveryError as listing:
            raise QueueDeliveryError("queue-peer-promote-delete-ambiguous",
                                     ambiguous=True) from listing
        pending, current_id = _pending_item(queued, client_message_id)
        if not pending:
            raise QueueDeliveryError("queue-peer-promote-delete-ambiguous",
                                     ambiguous=True) from exc
        result.update(status="queued", queued_submission_id=current_id,
                      already_pending=True, started_after_interrupt=False,
                      steer_refusal="promote-delete-failed:" + exc.reason)
        return result
    if deleted is not True:
        raise QueueDeliveryError("queue-peer-promote-delete-unconfirmed", ambiguous=True)
    try:
        accepted = _steer_active_turn(
            path, thread_id=thread_id, client_message_id=client_message_id,
            message=message, turn_id=turn_id, timeout=timeout, session=session)
    except QueueDeliveryError as exc:
        if exc.ambiguous:
            raise
        if before_add is not None:
            before_add()
        added = _rpc(path, "thread/queue/add", {
            "threadId": thread_id, "clientUserMessageId": client_message_id,
            "input": [{"type": "text", "text": message}],
        }, timeout=timeout, **_session_kwargs(session))
        submission = added.get("queuedSubmission")
        new_id = submission.get("id") if isinstance(submission, dict) else None
        result.update(status="queued",
                      queued_submission_id=new_id if isinstance(new_id, str) and new_id else None,
                      already_pending=False, started_after_interrupt=False,
                      steer_refusal=exc.reason)
        return result
    result.update(status="steered", queued_submission_id=None, already_pending=True,
                  started_after_interrupt=False, steer_turn_id=accepted,
                  promoted_from_queue=True)
    return result


def send_at_least_once(
    path: Path, *, thread_id: str, client_message_id: str, message: str,
    timeout: float = 5.0, allow_restart: bool = True,
    retry_ambiguous: bool = True, allow_add: bool = True,
    require_message_match: bool = False, before_add=None,
    session: DeliverySession | None = None,
    # Peer-only extensions. All default off: completion callers keep their
    # exact RPC sequence.
    steer: bool = False, owned_queue_only_restart: bool = False,
    observe_turn: bool = False, steer_turn_id: str | None = None,
    before_steer=None, before_first_add=None,
    queue_on_steer_refusal_read_failure: bool = False,
    markers: tuple[str, ...] = (), own_text=None,
) -> dict[str, Any]:
    """Inspect exact history and pending input before every at-least-once send.

    With ``require_message_match`` the client id must hold ``message`` itself, or, for a notice, any wording that
    carries its ``markers``. An interrupted thread is then started on it only if ``own_text(input)``."""
    if not thread_id or not client_message_id.startswith("delivery-"):
        raise QueueDeliveryError("queue-delivery-identity-invalid")
    if not isinstance(message, str) or not message.strip() or len(message.encode("utf-8")) > 16 * 1024:
        raise QueueDeliveryError("queue-message-invalid")
    if steer and not require_message_match:
        raise QueueDeliveryError("queue-steer-requires-exact-message")
    peer_turn = steer or observe_turn
    expected = (markers or message) if require_message_match else None
    first_connection = None

    def done(result):
        if peer_turn:
            for key, value in _PEER_RESULT_DEFAULTS:
                result.setdefault(key, value)
        return result

    for retry in range(2):
        consumed = _known_consumed(path, thread_id, client_message_id, timeout=timeout,
                                   strict_history=require_message_match,
                                   expected_message=expected,
                                   **_session_kwargs(session))
        if consumed is not None:
            if require_message_match and not _exact_peer_content(consumed, client_message_id, expected):
                raise QueueDeliveryError("queue-peer-history-mismatch", ambiguous=True)
            return done({"status": "consumed", "queued_submission_id": None,
                         "already_pending": False, "started_after_interrupt": False,
                         "turn_id": consumed.get("id"), "turn_status": consumed.get("status")})
        queued = list_queue(path, thread_id, timeout=timeout, **_session_kwargs(session))
        pending, item_id = _pending_item(queued, client_message_id)
        if pending:
            if require_message_match:
                matches = [item for item in queued if isinstance(item, dict)
                           and item.get("clientUserMessageId") == client_message_id]
                if len(matches) != 1 or not _peer_text_input(matches[0].get("input"), expected):
                    raise QueueDeliveryError("queue-peer-pending-mismatch", ambiguous=True)
            if not peer_turn:
                started = allow_restart and bool(item_id) and _start_interrupted_owned_item(
                    path, thread_id=thread_id, client_message_id=client_message_id,
                    item_id=item_id, timeout=timeout, own_text=own_text, **_session_kwargs(session))
                return {"status": "queued", "queued_submission_id": item_id,
                        "already_pending": True, "started_after_interrupt": started}
            latest_status, latest_id = _turn_fields(
                _peer_latest_turn(path, thread_id, timeout=timeout, session=session))
            base = {"latest_turn_status": latest_status, "latest_turn_id": latest_id}
            if steer and latest_status == "inProgress" and latest_id and item_id:
                return done(_promote_pending_to_steer(
                    path, thread_id=thread_id, client_message_id=client_message_id,
                    message=message, item_id=item_id, turn_id=latest_id, timeout=timeout,
                    session=session, before_steer=before_steer, before_add=before_add,
                    base=base))
            started, hold = False, None
            if latest_status == "interrupted":
                if item_id:
                    started, hold = _peer_interrupted_start(
                        path, thread_id=thread_id, client_message_id=client_message_id,
                        item_id=item_id, allow_restart=allow_restart,
                        owned_queue_only_restart=owned_queue_only_restart,
                        timeout=timeout, session=session)
                else:
                    hold = "start-refused"
            return done(dict(base, status="queued", queued_submission_id=item_id,
                             already_pending=True, started_after_interrupt=started,
                             start_hold=hold))
        # Close the common consume-between-history-and-list race. Another
        # writer may still win after this read; accepted duplicates are benign.
        consumed = _known_consumed(path, thread_id, client_message_id, timeout=timeout,
                                   strict_history=require_message_match,
                                   expected_message=expected,
                                   **_session_kwargs(session))
        if consumed is not None:
            if require_message_match and not _exact_peer_content(consumed, client_message_id, expected):
                raise QueueDeliveryError("queue-peer-history-mismatch", ambiguous=True)
            return done({"status": "consumed", "queued_submission_id": None,
                         "already_pending": False, "started_after_interrupt": False,
                         "turn_id": consumed.get("id"), "turn_status": consumed.get("status")})
        lost = False
        if steer_turn_id and not allow_add:
            known = read_exact_turn(path, thread_id, steer_turn_id, timeout=timeout,
                                    **_session_kwargs(session))
            if known is None:
                raise QueueDeliveryError("queue-peer-steer-turn-missing")
            if known["status"] == "inProgress":
                return done({"status": "steered", "queued_submission_id": None,
                             "already_pending": True, "started_after_interrupt": False,
                             "steer_turn_id": steer_turn_id,
                             "latest_turn_status": "inProgress",
                             "latest_turn_id": steer_turn_id})
            observation = _observe_peer_message(path, thread_id, client_message_id,
                                                timeout=timeout, expected_message=message)
            if observation.status == "matched":
                turn = observation.turn
                if not _exact_peer_content(turn, client_message_id, message):
                    raise QueueDeliveryError("queue-peer-history-mismatch", ambiguous=True)
                return done({"status": "consumed", "queued_submission_id": None,
                             "already_pending": False, "started_after_interrupt": False,
                             "turn_id": turn.get("id"), "turn_status": turn.get("status")})
            if observation.status == "conflict":
                raise QueueDeliveryError("queue-peer-history-conflict")
            if observation.status != "not_observed":
                raise QueueDeliveryError("queue-peer-steer-unconfirmed", ambiguous=True)
            lost = True
        if not allow_add and not lost:
            raise QueueDeliveryError("queue-add-previously-unconfirmed", ambiguous=True)
        extra = {}
        if peer_turn:
            try:
                latest = _peer_latest_turn(path, thread_id, timeout=timeout, session=session)
            except QueueDeliveryError as exc:
                if before_first_add is None or session is None or session.client is None or lost or queued or exc.reason != (
                        f"queue-rpc-refused:thread/turns/list:-32600:thread {thread_id} is not "
                        "materialized yet; thread/turns/list is unavailable before first user message"):
                    raise
                from fleet.collectors.codex import _thread_source
                first_connection = session.client
                try:
                    thread = _rpc(path, "thread/read", {"threadId": thread_id, "includeTurns": False},
                                  timeout=timeout, session=session).get("thread")
                except QueueDeliveryError as exc:
                    raise QueueDeliveryError(exc.reason) from exc  # No add was attempted.
                if _thread_source(thread) != "user" or thread.get("id") != thread_id:
                    raise QueueDeliveryError("target-native-process-changed")
                latest, before_add, retry_ambiguous = None, before_first_add, False
            latest_status, latest_id = _turn_fields(latest)
            if steer and not lost and latest_status == "inProgress" and latest_id:
                if before_steer is not None:
                    before_steer(latest_id)
                elif before_add is not None:
                    before_add()
                try:
                    accepted = _steer_active_turn(
                        path, thread_id=thread_id, client_message_id=client_message_id,
                        message=message, turn_id=latest_id, timeout=timeout, session=session)
                except QueueDeliveryError as exc:
                    if exc.ambiguous:
                        raise
                    extra["steer_refusal"] = exc.reason
                    try:
                        latest_status, latest_id = _turn_fields(
                            _peer_latest_turn(path, thread_id, timeout=timeout, session=session))
                    except QueueDeliveryError as read_error:
                        if (not queue_on_steer_refusal_read_failure
                                or not exc.reason.startswith("queue-rpc-refused:turn/steer:")
                                or read_error.reason == "queue-session-endpoint-changed"):
                            raise
                        # The steer was refused. Queue after the existing authorization
                        # check and require an observed turn state for any restart.
                        latest_status, latest_id = None, None
                else:
                    return done({"status": "steered", "queued_submission_id": None,
                                 "already_pending": False, "started_after_interrupt": False,
                                 "steer_turn_id": accepted, "latest_turn_status": "inProgress",
                                 "latest_turn_id": latest_id})
            extra.update(latest_turn_status=latest_status, latest_turn_id=latest_id,
                         requeued_after_lost_steer=lost)
            interrupted = latest_status == "interrupted"
        else:
            interrupted = allow_restart and _latest_turn_status(
                path, thread_id, timeout=timeout, **_session_kwargs(session)) == "interrupted"
        try:
            if before_add is not None:
                before_add()
            if first_connection is not None:
                endpoint = resolve_endpoint(path)
                info = endpoint.lstat()
                stamp = (endpoint, info.st_dev, info.st_ino)
                if session.client is not first_connection or stamp != first_connection.endpoint_stamp:
                    raise QueueDeliveryError("queue-session-endpoint-changed")
            result = _rpc(path, "thread/queue/add", {
                "threadId": thread_id, "clientUserMessageId": client_message_id,
                "input": [{"type": "text", "text": message}],
            }, timeout=timeout, **_session_kwargs(session))
        except QueueDeliveryError as exc:
            if not exc.ambiguous or retry or not retry_ambiguous:
                raise
            continue
        submission = result.get("queuedSubmission")
        item_id = submission.get("id") if isinstance(submission, dict) else None
        if not isinstance(item_id, str) or not item_id:
            item_id = None
        # Successful add is acceptance even when the server omits item identity.
        started = False
        if peer_turn:
            if interrupted and item_id:
                started, extra["start_hold"] = _peer_interrupted_start(
                    path, thread_id=thread_id, client_message_id=client_message_id,
                    item_id=item_id, allow_restart=allow_restart,
                    owned_queue_only_restart=owned_queue_only_restart,
                    timeout=timeout, session=session)
            elif interrupted:
                extra["start_hold"] = "start-refused"
        elif interrupted and item_id:
            started = _start_interrupted_owned_item(
                path, thread_id=thread_id, client_message_id=client_message_id,
                item_id=item_id, timeout=timeout, own_text=own_text, **_session_kwargs(session))
        return done(dict(extra, status="queued", queued_submission_id=item_id,
                         already_pending=False, started_after_interrupt=started))
    raise QueueDeliveryError("queue-add-unconfirmed", ambiguous=True)


def take_back(path: Path, thread_id: str, marker: str, *, keeps, before_delete=None,
              timeout: float = 5.0) -> str | bool | None:
    """Take Hearting's unread item that carries this receipt marker out of a thread's queue before another
    session is given it, whatever batch it came in, unless the thread still ``keeps`` something in its text.

    Its client message id: it is out. None: there is none to take, or this queue cannot be listed (a closed window's
    thread), so sending stays at-least-once. False: the removal could not be prepared or confirmed.
    The next pass looks again.
    """
    try:
        found = [(item.get("id"), text, item["clientUserMessageId"]) for item in list_queue(path, thread_id, timeout=timeout)
                 if str(item.get("clientUserMessageId") or "").startswith("delivery-")
                 for text in [item["input"][0]["text"]] if marker in text]
    except (QueueDeliveryError, KeyError, IndexError, TypeError):
        return None
    if not found or keeps(found[0][1]):
        return None
    item_id, text, client_id = found[0]
    if (not isinstance(item_id, str) or not item_id
            or (before_delete is not None and not before_delete(item_id, client_id, text))):
        return False
    try:
        return delete_queue_item(path, thread_id, item_id, timeout=timeout) and client_id
    except QueueDeliveryError:
        return False


def poll_owned_item(
    path: Path, *, thread_id: str, client_message_id: str, timeout: float = 5.0,
    session: DeliverySession | None = None, own_text=None,
) -> dict[str, Any]:
    """Restart exactly one Hearting item; human-only/ambiguous queues stay put."""
    pending, item_id = _pending_item(
        list_queue(path, thread_id, timeout=timeout, **_session_kwargs(session)), client_message_id)
    if not pending:
        return {"pending": False, "started": False}
    started = bool(item_id) and _start_interrupted_owned_item(
        path, thread_id=thread_id, client_message_id=client_message_id,
        item_id=item_id, timeout=timeout, own_text=own_text, **_session_kwargs(session))
    return {"pending": True, "started": started, "queued_submission_id": item_id}
