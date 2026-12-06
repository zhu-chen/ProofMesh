"""Client-side token usage adapters for the ProofMesh stdio proxy.

Adapters read provider usage from local harness logs and return exact deltas for
one ProofMesh claim window. They never estimate and never send conversation
content: only token counters and opaque deduplication keys are returned.

The proxy injects these deltas into the existing optional token arguments of
reporting tools (tokens_used/input_tokens/output_tokens), so the Host protocol
does not need to change.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

REPORTING_TOOLS = frozenset({
    "submit_proof",
    "submit_refinement",
    "submit_skeleton",
    "save_checkpoint",
    "report_failure",
})
TOKEN_ARGUMENTS = ("tokens_used", "input_tokens", "output_tokens")


@dataclass(frozen=True)
class ClaimWindow:
    """One claimed node/lease as observed by the proxy."""

    agent_id: str
    node_id: str
    lease_epoch: int
    claimed_at: float


@dataclass
class UsageDelta:
    """Token counters and deduplication keys for one claim window."""

    input_tokens: int = 0
    output_tokens: int = 0
    tokens_used: int = 0
    keys: tuple[str, ...] = ()

    @property
    def empty(self):
        return self.tokens_used <= 0

    def arguments(self):
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "tokens_used": self.tokens_used}


def canonical_usage_target(db=None, url=None):
    """Stable ledger namespace for the actual database/HTTP endpoint."""
    if db:
        return "db:" + str(Path(db).expanduser().resolve())
    if url:
        parts = urlsplit(str(url))
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
        default = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
        netloc = host if port is None or default else f"{host}:{port}"
        path = parts.path.rstrip("/") or "/"
        return "url:" + urlunsplit((scheme, netloc, path, parts.query, ""))
    return ""


def state_key(*parts):
    digest = hashlib.sha256("\0".join(str(part) for part in parts).encode("utf-8")).hexdigest()
    return digest[:32]


def claim_identity(claim):
    if not isinstance(claim, ClaimWindow):
        return None
    return state_key("claim", claim.agent_id, claim.node_id, claim.lease_epoch)


def submission_identity(tool_name, arguments):
    """Stable retry identity for a forwarded reporting request, when one exists.

    Node + lease_epoch + submission_id are unique per database lease; agent_id is
    intentionally excluded because instance clients may omit it on one call and
    spell it out on a retry while the Host normalizes both to the same identity.
    """
    if not isinstance(arguments, dict):
        return None
    submission_id = arguments.get("submission_id")
    node_id = arguments.get("node_id")
    epoch = arguments.get("lease_epoch")
    if not isinstance(submission_id, str) or not submission_id:
        return None
    if not isinstance(node_id, str) or type(epoch) is not int:
        return None
    return state_key("submission", tool_name, node_id, epoch, submission_id)


def cached_arguments(state, key):
    if not key or not isinstance(state, dict):
        return None
    submissions = state.get("submissions")
    if not isinstance(submissions, dict) or key not in submissions:
        return None
    entry = submissions[key]
    if not isinstance(entry, dict):
        return None
    tokens = {}
    for name in TOKEN_ARGUMENTS:
        token = entry.get(name)
        if type(token) is int and token >= 0:
            tokens[name] = token
    return tokens


def is_confirmed(state, key):
    if not key or not isinstance(state, dict):
        return False
    confirmed = state.get("confirmed")
    return isinstance(confirmed, dict) and confirmed.get(key) is True


def confirm_submission(state, key):
    if not key or not isinstance(state, dict):
        return
    confirmed = state.setdefault("confirmed", {})
    if isinstance(confirmed, dict):
        confirmed[key] = True


def discard_submission(state, key):
    """Drop an unconfirmed pending snapshot after a known failed request."""
    if not key or not isinstance(state, dict) or is_confirmed(state, key):
        return False
    changed = False
    for name in ("submissions", "submission_keys", "submission_versions"):
        values = state.get(name)
        if isinstance(values, dict) and key in values:
            values.pop(key, None)
            changed = True
    return changed


def remember_submission(state, key, arguments, keys=(), version=None):
    """Persist the exact token fields first forwarded for a submission id.

    An empty token mapping is meaningful for retries: it records that the first
    attempt was forwarded without token fields, so a later retry must not add
    late-arriving usage and break the Host's receipt match. ``keys`` is also
    stored so a retry that recovers the receipt can mark those usage records as
    seen even though the first response was lost.
    """
    if not key or not isinstance(arguments, dict) or not isinstance(state, dict):
        return None
    tokens = {}
    for name in TOKEN_ARGUMENTS:
        token = arguments.get(name)
        if type(token) is int and token >= 0:
            tokens[name] = token
    submissions = state.setdefault("submissions", {})
    if not isinstance(submissions, dict):
        submissions = {}
        state["submissions"] = submissions
    submissions.pop(key, None)
    submissions[key] = tokens
    keyed = state.setdefault("submission_keys", {})
    if not isinstance(keyed, dict):
        keyed = {}
        state["submission_keys"] = keyed
    keyed.pop(key, None)
    keyed[key] = [item for item in keys if isinstance(item, str)][:20000]
    version = version or uuid.uuid4().hex
    versions = state.setdefault("submission_versions", {})
    if isinstance(versions, dict):
        versions[key] = version
    return version
    # Do not evict receipt identities: Host receipts outlive any bounded cache,
    # and dropping one would turn an otherwise valid retry into a conflict.
    # Operators may prune ~/.proofmesh-usage-state.json when rotating receipts.


def submission_keys(state, key):
    if not key or not isinstance(state, dict):
        return ()
    keyed = state.get("submission_keys")
    if not isinstance(keyed, dict):
        return ()
    values = keyed.get(key)
    return tuple(value for value in values if isinstance(value, str)) if isinstance(values, list) else ()


def default_state_path():
    configured = os.getenv("PROOFMESH_USAGE_STATE")
    return Path(configured).expanduser() if configured else Path.home() / ".proofmesh-usage-state.json"


def _empty_state():
    return {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {},
            "confirmed": {}, "submission_versions": {}}


def _normalize_state(data):
    if not isinstance(data, dict):
        return _empty_state()
    seen = data.get("seen")
    if not isinstance(seen, dict):
        seen = {}
    raw_submissions = data.get("submissions")
    submissions = {}
    if isinstance(raw_submissions, dict):
        for key, value in raw_submissions.items():
            if isinstance(key, str) and isinstance(value, dict):
                tokens = {}
                for name in TOKEN_ARGUMENTS:
                    token = value.get(name)
                    if type(token) is int and token >= 0:
                        tokens[name] = token
                submissions[key] = tokens
    raw_keys = data.get("submission_keys")
    submission_keys = {}
    if isinstance(raw_keys, dict):
        for key, values in raw_keys.items():
            if isinstance(key, str) and isinstance(values, list):
                submission_keys[key] = [value for value in values if isinstance(value, str)][:20000]
    raw_confirmed = data.get("confirmed")
    confirmed = {}
    if isinstance(raw_confirmed, dict):
        confirmed = {key: True for key, value in raw_confirmed.items()
                     if isinstance(key, str) and value is True}
    raw_versions = data.get("submission_versions")
    versions = {}
    if isinstance(raw_versions, dict):
        versions = {key: value for key, value in raw_versions.items()
                    if isinstance(key, str) and isinstance(value, str)}
    return {"version": 1, "seen": {str(key): True for key in seen},
            "submissions": submissions, "submission_keys": submission_keys,
            "confirmed": confirmed, "submission_versions": versions}


def load_state(path):
    """Load the small deduplication ledger; a broken file starts empty, never fails the proxy."""
    try:
        with Path(path).open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError):
        return _empty_state()
    return _normalize_state(data)


def _merge_states(disk, incoming):
    """Merge a process's view with the latest on-disk ledger under the file lock."""
    merged = _empty_state()
    merged["seen"].update(disk["seen"])
    merged["seen"].update(incoming["seen"])
    merged["confirmed"].update(disk["confirmed"])
    merged["confirmed"].update(incoming["confirmed"])
    for key in set(disk["submissions"]) | set(incoming["submissions"]):
        incoming_value = incoming["submissions"].get(key)
        disk_value = disk["submissions"].get(key)
        disk_confirmed = disk["confirmed"].get(key) is True
        incoming_confirmed = incoming["confirmed"].get(key) is True
        if disk_value is not None and disk_confirmed:
            merged["submissions"][key] = dict(disk_value)
            version = disk["submission_versions"].get(key)
        elif incoming_value is not None and incoming_confirmed:
            merged["submissions"][key] = dict(incoming_value)
            version = incoming["submission_versions"].get(key)
        elif disk_value is not None:
            # First writer wins for unconfirmed snapshots. A later agent that
            # started before seeing this snapshot must not overwrite it.
            merged["submissions"][key] = dict(disk_value)
            version = disk["submission_versions"].get(key)
        elif incoming_value is not None:
            merged["submissions"][key] = dict(incoming_value)
            version = incoming["submission_versions"].get(key)
        else:
            version = None
        if version:
            merged["submission_versions"][key] = version
    for key in set(disk["submission_keys"]) | set(incoming["submission_keys"]):
        values = list(disk["submission_keys"].get(key, ()))
        values.extend(incoming["submission_keys"].get(key, ()))
        merged["submission_keys"][key] = list(dict.fromkeys(values))[:20000]
    return merged


def _try_os_lock(stream):
    try:
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        if msvcrt is not None:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return True
    except OSError:
        return False
    return False


def _unlock_os(stream):
    try:
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def save_state(path, state, removed=()):
    """Lock, merge with the latest ledger, and atomically replace it.

    The lock is an OS advisory lock on a persistent lock file, so a killed
    process releases it automatically. Multiple proxies may share the default
    ledger while using different Hosts; merging under that lock prevents a
    later writer from erasing an earlier writer's receipt snapshot. ``removed``
    names unconfirmed snapshots that this request proved were rejected.
    """
    target = Path(path)
    lock = target.with_name(target.name + ".lock")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_stream = lock.open("a+b")
    except OSError:
        return False
    try:
        lock_stream.seek(0, os.SEEK_END)
        if lock_stream.tell() == 0:
            lock_stream.write(b"\0")
            lock_stream.flush()
        deadline = time.monotonic() + 2.0
        while not _try_os_lock(lock_stream):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        if isinstance(removed, str):
            removed = (removed,)
        temp = target.with_name(target.name + ".tmp")
        try:
            disk = load_state(target) if target.exists() else _empty_state()
            merged = _merge_states(disk, _normalize_state(state))
            for removal in removed:
                key, version = (removal if isinstance(removal, (tuple, list)) and len(removal) == 2
                                else (removal, None))
                if not key or merged["confirmed"].get(key):
                    continue
                # Only delete the snapshot version this request created; a
                # concurrent agent's snapshot must survive the rejection.
                if version and merged["submission_versions"].get(key) != version:
                    continue
                merged["submissions"].pop(key, None)
                merged["submission_keys"].pop(key, None)
                merged["submission_versions"].pop(key, None)
            with temp.open("w", encoding="utf-8") as stream:
                json.dump(merged, stream, ensure_ascii=True, sort_keys=True)
            os.replace(temp, target)
            state.clear()
            state.update(merged)
            return True
        except OSError:
            try:
                temp.unlink()
            except OSError:
                pass
            return False
        finally:
            _unlock_os(lock_stream)
    finally:
        lock_stream.close()


def merge_latest_state(state, path):
    """Refresh this process's view from disk before deciding a retry payload.

    Another proxy may have persisted the first attempt's snapshot after this
    process started. Disk wins for unconfirmed snapshot bodies; this process's
    confirmed memory entries remain authoritative.
    """
    if not isinstance(state, dict):
        return
    latest = load_state(path)
    state.setdefault("seen", {}).update(latest["seen"])
    state.setdefault("confirmed", {}).update(latest["confirmed"])
    submissions = state.setdefault("submissions", {})
    keys = state.setdefault("submission_keys", {})
    versions = state.setdefault("submission_versions", {})
    for key, value in latest["submissions"].items():
        if latest["confirmed"].get(key) or not state["confirmed"].get(key):
            submissions[key] = dict(value)
            versions[key] = latest["submission_versions"].get(key, versions.get(key))
            keys[key] = list(latest["submission_keys"].get(key, keys.get(key, ())))
    for key, value in latest["submission_keys"].items():
        if key not in keys:
            keys[key] = list(value)


def select_latest_snapshot(state, path, key):
    """Use the snapshot actually selected by the ledger, not the pre-merge view."""
    if not key or not isinstance(state, dict):
        return None
    latest = load_state(path)
    tokens = cached_arguments(latest, key)
    if tokens is None:
        return None
    state.setdefault("submissions", {})[key] = dict(tokens)
    state.setdefault("submission_keys", {})[key] = list(submission_keys(latest, key))
    versions = state.setdefault("submission_versions", {})
    version = latest["submission_versions"].get(key)
    if version:
        versions[key] = version
    if latest["confirmed"].get(key):
        state.setdefault("confirmed", {})[key] = True
    return dict(tokens), tuple(latest["submission_keys"].get(key, ())), version, latest["confirmed"].get(key) is True


def _integer(value):
    if type(value) is int and value >= 0:
        return value
    return None


class WorkBuddyAdapter:
    """Exact per-request usage from WorkBuddy's projects/*.jsonl records.

    WorkBuddy records usage only on function_call entries as
    ``providerData.rawUsage``. Its OpenAI-shaped ``prompt_tokens`` already
    includes cached input, so it is reported as the existing ``input_tokens``
    field (the current Host schema has no separate cache column). Records with
    no provider raw usage are ignored; nothing is estimated.
    """

    name = "workbuddy"

    def __init__(self, root=None, session_id=None):
        self.root = Path(root).expanduser() if root else Path(
            os.getenv("WORKBUDDY_HOME") or (Path.home() / ".workbuddy")).expanduser()
        self.session_id = session_id or os.getenv("WORKBUDDY_SESSION_ID") or None

    def _records(self):
        projects = self.root / "projects"
        if not projects.is_dir():
            return
        for path in sorted(projects.glob("**/*.jsonl")):
            try:
                stream = path.open("r", encoding="utf-8", errors="replace")
            except OSError:
                continue
            with stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    yield record

    def collect(self, claim, now, seen):
        """Return usage recorded in [claim.claimed_at, now) and not seen before."""
        input_tokens = output_tokens = tokens_used = 0
        keys = []
        batch_seen = set()
        session_ids = set()
        if not isinstance(claim, ClaimWindow) or now < claim.claimed_at:
            return UsageDelta()
        for record in self._records():
            if not isinstance(record, dict) or record.get("type") not in (None, "function_call"):
                continue
            timestamp = record.get("timestamp")
            if type(timestamp) not in (int, float):
                continue
            timestamp = timestamp / 1000.0
            if not (claim.claimed_at <= timestamp < now):
                continue
            provider = record.get("providerData")
            raw = provider.get("rawUsage") if isinstance(provider, dict) else None
            if not isinstance(raw, dict) or not raw:
                continue
            prompt = _integer(raw.get("prompt_tokens"))
            completion = _integer(raw.get("completion_tokens"))
            total = _integer(raw.get("total_tokens"))
            if prompt is None or completion is None or total is None:
                continue
            if total < prompt + completion:
                # Inconsistent provider snapshot: do not guess or invent a total.
                continue
            session_id = record.get("sessionId") or provider.get("sessionId")
            message_id = provider.get("messageId")
            if not isinstance(session_id, str) or not session_id:
                continue
            if self.session_id and session_id != self.session_id:
                continue
            session_ids.add(session_id)
            if not isinstance(message_id, str) or not message_id:
                continue
            key = state_key("workbuddy", session_id, message_id)
            if key in seen or key in batch_seen:
                continue
            batch_seen.add(key)
            input_tokens += prompt
            output_tokens += completion
            tokens_used += total
            keys.append(key)
        if not self.session_id and len(session_ids) > 1:
            # Without an explicit binding, records from multiple WorkBuddy
            # sessions cannot be attributed safely; skip auto-injection.
            return UsageDelta()
        return UsageDelta(input_tokens=input_tokens, output_tokens=output_tokens,
                          tokens_used=tokens_used, keys=tuple(keys))


ADAPTERS = {WorkBuddyAdapter.name: WorkBuddyAdapter}


def make_adapter(name, session_id=None):
    try:
        if name == WorkBuddyAdapter.name:
            return WorkBuddyAdapter(session_id=session_id)
        return ADAPTERS[name]()
    except KeyError:
        raise ValueError(f"unknown usage adapter {name!r}") from None


def claim_from_response(name, arguments, response):
    """Extract a claim window from a claim reply or a kept child-lease reply.

    Instance clients may omit agent_id; the Host injects it server-side. Keep an
    empty agent identity in that case and only compare identities when present.
    """
    if not isinstance(name, str) or not isinstance(response, dict):
        return None
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return None
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return None
    first = content[0]
    if not isinstance(first, dict) or not isinstance(first.get("text"), str):
        return None
    try:
        data = json.loads(first["text"])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if name not in ("claim_node", "claim_next_node"):
        if name != "submit_skeleton":
            return None
        candidate = data.get("kept_claim")
        if not isinstance(candidate, dict):
            return None
        data = candidate
    if data.get("dispatched") is False:
        return None
    node_id, epoch = data.get("node_id"), data.get("lease_epoch")
    agent_id = arguments.get("agent_id") if isinstance(arguments, dict) else ""
    if not isinstance(agent_id, str):
        agent_id = ""
    if not isinstance(node_id, str) or type(epoch) is not int:
        return None
    return ClaimWindow(agent_id=agent_id, node_id=node_id, lease_epoch=epoch, claimed_at=time.time())


def prepare_arguments(adapter, claim, arguments, seen, now=None):
    """Return (new_arguments, delta) when exact usage is available, else (None, None)."""
    if adapter is None or claim is None or not isinstance(arguments, dict):
        return None, None
    if any(key in arguments for key in TOKEN_ARGUMENTS):
        return None, None
    agent_id = arguments.get("agent_id")
    if claim.agent_id and isinstance(agent_id, str) and agent_id != claim.agent_id:
        return None, None
    # An omitted agent_id on an instance-bound call is filled by the Host; node
    # and lease epoch still tie the injected usage to the right claim.
    node_id = arguments.get("node_id")
    if isinstance(node_id, str) and node_id != claim.node_id:
        return None, None
    epoch = arguments.get("lease_epoch")
    if type(epoch) is int and epoch != claim.lease_epoch:
        return None, None
    delta = adapter.collect(claim, time.time() if now is None else now, seen)
    if delta.empty:
        return None, None
    updated = dict(arguments)
    updated.update(delta.arguments())
    return updated, delta
