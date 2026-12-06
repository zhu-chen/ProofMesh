"""Line-delimited MCP endpoint, in-process or proxied over HTTP."""

import argparse
from http.client import IncompleteRead
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .db import ProofMeshDB
from .import_gap import NoRedirect
from .rpc import HOST_UPGRADE_MESSAGE, dispatch, error
from .service import ProofMeshService
from .usage_adapters import (ADAPTERS, REPORTING_TOOLS, TOKEN_ARGUMENTS, cached_arguments,
                             canonical_usage_target, claim_from_response, claim_identity,
                             confirm_submission, default_state_path, discard_submission, is_confirmed,
                             load_state, make_adapter, merge_latest_state, prepare_arguments,
                             remember_submission, save_state, select_latest_snapshot,
                             submission_identity, submission_keys)
from .verifier import Verifier

BUDGETED_TOOLS = ("claim_next_node", "claim_node", "renew_lease", "verify_draft", "submit_proof", "submit_refinement",
                  "submit_skeleton", "create_task", "replan_node", "claim_exploration", "claim_next_exploration", "renew_exploration",
                  "delegate_exploration", "check_exploration", "submit_exploration_candidate",
                  "guide_exploration_node", "apply_exploration_candidate", "review_exploration_candidate",
                  "resolve_exploration")
FINAL_HANDOFF_FIELDS = {"work_id", "agent_id", "epoch", "content", "category", "tokens_used"}
BUDGET_MESSAGE = "Local participant budget exceeded; call save_checkpoint(release=True) or report_failure and stop"
RESEARCH_BUDGET_MESSAGE = "Local participant budget exceeded; publish a final exploration handoff and stop"


def _response_ok(response):
    if not isinstance(response, dict) or response.get("error") is not None:
        return False
    result = response.get("result")
    return not (isinstance(result, dict) and result.get("isError") is True)


def _known_error(response):
    """True when the Host definitely rejected the request before committing it."""
    if not isinstance(response, dict):
        return False
    if response.get("error") is not None:
        return True
    result = response.get("result")
    return isinstance(result, dict) and result.get("isError") is True


def _claim_matches_arguments(claim, arguments):
    if claim is None or not isinstance(arguments, dict):
        return False
    if arguments.get("node_id") != claim.node_id:
        return False
    epoch = arguments.get("lease_epoch")
    return epoch is None or (type(epoch) is int and epoch == claim.lease_epoch)


def remote(url, token, message):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(url, data=json.dumps(message).encode(), headers=headers)
    try:
        response = build_opener(NoRedirect()).open(req, timeout=1100)
    except HTTPError as exc:
        if exc.code != 503:
            raise
        with exc:
            payload = exc.read(1025)
            if len(payload) > 1024:
                raise
            try:
                length = int(exc.headers.get("Content-Length", ""))
            except ValueError:
                length = 0
            if not exc.headers.get("Transfer-Encoding") and length > len(payload):
                raise IncompleteRead(payload, length - len(payload)) from exc
            try:
                body = json.loads(payload)
            except (ValueError, RecursionError):
                body = None
        if body != {"error": HOST_UPGRADE_MESSAGE}:
            raise
        reply = None
        if not isinstance(message, dict) or "id" in message:
            reply = error(message.get("id") if isinstance(message, dict) else None, -32011, HOST_UPGRADE_MESSAGE)
            details = {"http_status": 503}
            delay = exc.headers.get("Retry-After", "")
            if re.fullmatch(r"[0-9]{1,9}", delay):
                details["retry_after_seconds"] = int(delay)
            reply["error"]["data"] = details
        return reply, {"version": None, "tools_hash": None, "upgrade_refused": True}
    with response:
        meta = {"version": response.headers.get("X-ProofMesh-Version"),
                "tools_hash": response.headers.get("X-ProofMesh-Tools-Hash")}
        return (None if response.status == 202 else json.load(response)), meta


_TOKEN_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def token_env_name(value):
    if not _TOKEN_ENV.fullmatch(value or ""):
        raise argparse.ArgumentTypeError("--token-env must be an ASCII shell identifier")
    return value


def read_token_file(path):
    candidate = Path(path).expanduser()
    try:
        with candidate.open("rb") as stream:
            if sys.platform != "win32" and os.fstat(stream.fileno()).st_mode & 0o077:
                raise ValueError(f"token file is group/world accessible; run chmod 600 {candidate}")
            token = stream.read().decode("utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read token file: {exc}") from exc
    if not token:
        raise ValueError("token file is empty")
    return token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--db")
    mode.add_argument("--url")
    parser.add_argument("--token", default=None)
    parser.add_argument("--token-env", default="PROOFMESH_TOKEN", type=token_env_name,
                        help="environment variable holding the member token")
    parser.add_argument("--token-file", type=Path,
                        help="read the member token from a private file instead of the environment")
    parser.add_argument("--usage-adapter", choices=sorted(ADAPTERS),
                        help="read exact token usage from a local harness log and inject it into reporting tools")
    parser.add_argument("--usage-state", type=Path,
                        help="private deduplication ledger for --usage-adapter (default: ~/.proofmesh-usage-state.json)")
    parser.add_argument("--usage-session",
                        help="bind the adapter to one harness session id (WorkBuddy: sessionId)")
    parser.add_argument("--agent-slot", type=int, help="attach this client to an enabled Prover slot")
    parser.add_argument("--verifier-backend", choices=("lean", "mock"))
    parser.add_argument("--max-minutes", type=float, default=os.getenv("PROOFMESH_MAX_MINUTES"))
    parser.add_argument("--max-calls", type=int, default=os.getenv("PROOFMESH_MAX_CALLS"))
    parser.add_argument("--allow-agent-approve-replan", action="store_true",
                        default=os.getenv("PROOFMESH_ALLOW_AGENT_APPROVE_REPLAN") == "1")
    args = parser.parse_args()
    if args.max_minutes is not None and (not math.isfinite(args.max_minutes) or args.max_minutes < 0):
        parser.error("--max-minutes must be finite and non-negative")
    if args.max_calls is not None and args.max_calls < 0:
        parser.error("--max-calls must be non-negative")
    if args.token_file is not None:
        try:
            args.token = read_token_file(args.token_file)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.token is None:
        args.token = os.getenv(args.token_env)
    started = time.monotonic()
    calls = 0
    last_tools_hash = None
    usage_adapter = make_adapter(args.usage_adapter, session_id=args.usage_session) if args.usage_adapter else None
    usage_state_path = (args.usage_state or default_state_path()) if usage_adapter else None
    usage_state = load_state(usage_state_path) if usage_adapter else None
    usage_claim = None
    usage_manual_claims = set()
    usage_unrecovered_claims = set()
    usage_target = canonical_usage_target(db=args.db, url=args.url)
    usage_namespace = hashlib.sha256(usage_target.encode("utf-8")).hexdigest()[:12]
    db = ProofMeshDB(args.db) if args.db else None
    lifecycle = ExitStack()
    try:
        if args.agent_slot is not None:
            from .provider import stdio_slot
            if not args.url or not args.token:
                parser.error("--agent-slot needs --url and a named member token")
            try:
                args.token = lifecycle.enter_context(stdio_slot(args.url, args.token, args.agent_slot))
            except (ValueError, OSError) as exc:
                parser.error(f"failed to attach Prover slot: {exc}")
        service = None
        if db:
            service = ProofMeshService(db, Verifier(args.verifier_backend),
                                       import_signature_index=os.getenv("PROOFMESH_IMPORT_SIGNATURE_INDEX"))
        for line in sys.stdin.buffer:
            notify = False
            tool_name = None
            tool_arguments = None
            base_arguments = None
            usage_key = None
            pending_usage = None
            tokens_supplied = False
            tokens_numeric = False
            snapshot_preexisting = False
            snapshot_created = False
            snapshot_version = None
            own_version = None
            selected_snapshot_keys = ()
            discarded_submission = None
            manual_added = False
            tools_hash = None
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                response = error(None, -32700, "Parse error")
            else:
                try:
                    blocked = False
                    tool_call = isinstance(message, dict) and message.get("method") == "tools/call"
                    if tool_call:
                        params = message.get("params")
                        if isinstance(params, dict):
                            tool_name = params.get("name")
                            tool_arguments = params.get("arguments")
                            base_arguments = tool_arguments
                        capped = ((args.max_calls is not None and calls >= args.max_calls)
                                  or (args.max_minutes is not None and time.monotonic() - started >= args.max_minutes * 60))
                        calls += 1
                        if capped and isinstance(params, dict):
                            handoff = (isinstance(tool_arguments, dict) and tool_arguments.get("category") == "handoff"
                                       and FINAL_HANDOFF_FIELDS.issuperset(tool_arguments))
                            blocked = (isinstance(tool_name, str) and tool_name in BUDGETED_TOOLS) or (tool_name == "publish_exploration" and not handoff)
                    if blocked:
                        budget_message = RESEARCH_BUDGET_MESSAGE if "exploration" in tool_name else BUDGET_MESSAGE
                        response = error(message["id"], -32010, budget_message) if "id" in message else None
                    else:
                        if (usage_adapter and isinstance(tool_name, str)
                                and tool_name in REPORTING_TOOLS and isinstance(tool_arguments, dict)):
                            tokens_supplied = any(name in tool_arguments for name in TOKEN_ARGUMENTS)
                            tokens_numeric = any(type(tool_arguments.get(name)) is int
                                                 for name in TOKEN_ARGUMENTS)
                            raw_usage_key = submission_identity(tool_name, tool_arguments)
                            usage_key = f"{usage_namespace}:{raw_usage_key}" if raw_usage_key else None
                            if usage_key:
                                # A sibling proxy may have persisted the first attempt
                                # after this process started; consult the disk first.
                                merge_latest_state(usage_state, usage_state_path)
                            cached = cached_arguments(usage_state, usage_key) if usage_key else None
                            snapshot_preexisting = bool(usage_key and usage_key in usage_state.get("submissions", {}))
                            if tokens_supplied:
                                # The model/sidecar supplied token fields; never overwrite them.
                                pass
                            elif usage_key and usage_key in usage_state.get("submissions", {}):
                                # A retry of an already-forwarded submission must carry exactly the
                                # same token fields (including none) so the Host can match its receipt.
                                updated = {**tool_arguments, **(cached or {})}
                                message = {**message, "params": {**params, "arguments": updated}}
                                tool_arguments = updated
                            elif (usage_claim is not None
                                  and claim_identity(usage_claim) not in usage_manual_claims
                                  and claim_identity(usage_claim) not in usage_unrecovered_claims
                                  and not (tool_name == "save_checkpoint" and tool_arguments.get("release") is not True)):
                                # A non-releasing checkpoint has no Host receipt, so a lost response
                                # followed by a retry would record the same usage twice. Leave it to
                                # the prompt/manual reporting path instead of auto-injecting.
                                try:
                                    injected, delta = prepare_arguments(
                                        usage_adapter, usage_claim, tool_arguments, usage_state["seen"])
                                except (OSError, ValueError) as exc:
                                    print(f"Usage adapter error: {exc}", file=sys.stderr)
                                else:
                                    if injected is not None:
                                        message = {**message, "params": {**params, "arguments": injected}}
                                        tool_arguments = injected
                                        pending_usage = delta
                        if usage_adapter and usage_key and tool_name in REPORTING_TOOLS and isinstance(tool_arguments, dict):
                            # Fix the exact fields before forwarding: a truncated HTTP response
                            # must not let a retry compute a different payload for the same receipt.
                            # Never overwrite an existing snapshot (pending or confirmed).
                            if usage_key not in usage_state.get("submissions", {}):
                                forwarded = {name: tool_arguments[name] for name in TOKEN_ARGUMENTS
                                             if name in tool_arguments}
                                keys = pending_usage.keys if pending_usage is not None else submission_keys(usage_state, usage_key)
                                snapshot_version = remember_submission(usage_state, usage_key, forwarded, keys)
                                own_version = snapshot_version
                                if not save_state(usage_state_path, usage_state):
                                    # The actual request forwarded in this fallback carries the
                                    # original (possibly empty) token set; keep that in memory so
                                    # an in-process retry cannot compute a different receipt.
                                    print("Usage adapter: cannot persist usage state; skipping injection", file=sys.stderr)
                                    if base_arguments is not None:
                                        message = {**message, "params": {**params, "arguments": base_arguments}}
                                        tool_arguments = base_arguments
                                    pending_usage = None
                                    own_version = remember_submission(usage_state, usage_key, base_arguments or {})
                                else:
                                    snapshot_created = True
                            # Use the snapshot actually selected by the shared ledger
                            # (another proxy may have won the first-writer merge).
                            selected = select_latest_snapshot(usage_state, usage_state_path, usage_key)
                            if selected is not None:
                                selected_tokens, selected_keys, selected_version, confirmed = selected
                                if not tokens_supplied:
                                    # Replace the complete token-field set: an empty
                                    # first-writer snapshot must remove injected fields too.
                                    effective = {key: value for key, value in tool_arguments.items()
                                                 if key not in TOKEN_ARGUMENTS}
                                    effective.update(selected_tokens)
                                    selected_snapshot_keys = tuple(selected_keys)
                                else:
                                    effective = tool_arguments
                                if effective != tool_arguments:
                                    message = {**message, "params": {**params, "arguments": effective}}
                                    tool_arguments = effective
                                if snapshot_created and selected_version != own_version:
                                    # The ledger kept another proxy's snapshot; this request
                                    # must not later delete that version.
                                    snapshot_created = False
                                snapshot_version = selected_version or snapshot_version
                                if confirmed:
                                    snapshot_created = False
                                if selected_version and selected_version != own_version:
                                    # Another proxy's usage is being replayed; do not mark
                                    # this request's freshly computed delta as seen.
                                    pending_usage = None
                        if (usage_adapter and tokens_numeric and usage_claim is not None
                                and tool_name in REPORTING_TOOLS
                                and _claim_matches_arguments(usage_claim, tool_arguments)):
                            # Pause auto-injection before sending: if the response is lost after
                            # the Host accepted a manual report, a later release must not re-add it.
                            manual_key = claim_identity(usage_claim)
                            manual_added = manual_key not in usage_manual_claims
                            usage_manual_claims.add(manual_key)
                        if service:
                            response = dispatch(service, message, allow_agent_approve_replan=args.allow_agent_approve_replan)
                        else:
                            response, meta = remote(args.url, args.token, message)
                            if tool_call and meta.get("upgrade_refused"):
                                calls -= 1
                            tools_hash = meta["tools_hash"]
                        if tools_hash:
                            listed = isinstance(message, dict) and message.get("method") == "tools/list"
                            notify = last_tools_hash is not None and tools_hash != last_tools_hash and not listed
                            last_tools_hash = tools_hash
                        if usage_adapter and isinstance(response, dict):
                            changed = False
                            known_failure = _known_error(response)
                            if usage_key and known_failure and not is_confirmed(usage_state, usage_key):
                                # Only discard a snapshot created by this request. A rejected
                                # retry must not erase the original unknown-result snapshot.
                                if snapshot_created and discard_submission(usage_state, usage_key):
                                    changed = True
                                    discarded_submission = ((usage_key, snapshot_version)
                                                           if snapshot_version else usage_key)
                                pending_usage = None
                            if manual_added and known_failure:
                                usage_manual_claims.discard(claim_identity(usage_claim))
                            if pending_usage is not None and _response_ok(response) and not usage_key:
                                usage_state["seen"].update(dict.fromkeys(pending_usage.keys, True))
                                pending_usage = None
                                changed = True
                            if (usage_key and tool_name in REPORTING_TOOLS and _response_ok(response)):
                                actual_tokens = {name: tool_arguments[name] for name in TOKEN_ARGUMENTS
                                                 if name in tool_arguments
                                                 and type(tool_arguments[name]) is int}
                                keys = []
                                if pending_usage is not None:
                                    keys.extend(pending_usage.keys)
                                keys.extend(selected_snapshot_keys)
                                if not keys and not tokens_supplied:
                                    keys.extend(submission_keys(usage_state, usage_key))
                                keys = tuple(dict.fromkeys(keys))
                                # The successful request may have carried explicit or
                                # ledger-selected fields; persist exactly what won.
                                remember_submission(usage_state, usage_key, actual_tokens, keys)
                                if keys:
                                    usage_state["seen"].update(dict.fromkeys(keys, True))
                                confirm_submission(usage_state, usage_key)
                                pending_usage = None
                                changed = True
                            if changed:
                                save_state(usage_state_path, usage_state,
                                           removed=(discarded_submission,) if discarded_submission else ())
                            if (tokens_numeric and usage_claim is not None and _response_ok(response)
                                    and tool_name in REPORTING_TOOLS
                                    and _claim_matches_arguments(usage_claim, tool_arguments)):
                                # A successful manual report owns this lease's usage; stop auto-injection.
                                # Do not apply a replayed old receipt to a newly claimed lease.
                                usage_manual_claims.add(claim_identity(usage_claim))
                            claim = claim_from_response(tool_name, tool_arguments, response)
                            if claim is not None:
                                # Replayed kept_claim responses must keep the original child
                                # window so usage recorded before the replay is not lost.
                                same = (usage_claim is not None
                                        and usage_claim.node_id == claim.node_id
                                        and usage_claim.lease_epoch == claim.lease_epoch)
                                if not same:
                                    if (tool_name == "submit_skeleton"
                                            and (usage_claim is None or snapshot_preexisting)):
                                        # The Host does not expose the child's own full TTL,
                                        # so a replayed/lost first response cannot be told
                                        # apart from a fresh child. Skip auto reporting rather
                                        # than report a partial or wrongly-attributed window.
                                        usage_unrecovered_claims.add(claim_identity(claim))
                                    usage_claim = claim
                except (OSError, ValueError, URLError, sqlite3.Error, IncompleteRead) as exc:
                    print(f"Proxy error: {exc}", file=sys.stderr)
                    detail = ("Incomplete HTTP response; request outcome unknown" if isinstance(exc, IncompleteRead)
                              else "Proxy request failed")
                    response = (None if isinstance(message, dict) and "id" not in message
                                else error(message.get("id") if isinstance(message, dict) else None,
                                           -32603, detail))
            if response is not None:
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            if notify:
                sys.stdout.buffer.write(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n')
            if response is not None or notify:
                sys.stdout.buffer.flush()
    finally:
        lifecycle.close()
        if db:
            db.close()


if __name__ == "__main__":
    main()
