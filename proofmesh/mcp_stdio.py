"""Line-delimited MCP endpoint, in-process or proxied over HTTP."""

import argparse
from http.client import IncompleteRead
import json
import math
import os
import re
import signal
import sqlite3
import sys
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .db import ProofMeshDB
from .import_gap import NoRedirect
from .rpc import HOST_UPGRADE_MESSAGE, dispatch, error
from .service import ProofMeshService
from .verifier import Verifier

BUDGETED_TOOLS = ("claim_next_node", "claim_node", "renew_lease", "verify_draft", "submit_proof", "submit_refinement",
                  "submit_skeleton", "create_task", "replan_node", "claim_exploration", "claim_next_exploration", "renew_exploration",
                  "delegate_exploration", "check_exploration", "submit_exploration_candidate",
                  "guide_exploration_node", "apply_exploration_candidate", "review_exploration_candidate",
                  "resolve_exploration")
FINAL_HANDOFF_FIELDS = {"work_id", "agent_id", "epoch", "content", "category", "tokens_used"}
BUDGET_MESSAGE = "Local participant budget exceeded; call save_checkpoint(release=True) or report_failure and stop"
RESEARCH_BUDGET_MESSAGE = "Local participant budget exceeded; publish a final exploration handoff and stop"
CLAIM_TOOLS = ("claim_node", "claim_next_node", "submit_skeleton")
TERMINAL_TOOLS = ("submit_proof", "submit_refinement", "submit_skeleton", "report_failure")


def request_succeeded(response):
    if not isinstance(response, dict) or "error" in response:
        return False
    result = response.get("result")
    return isinstance(result, dict) and not result.get("isError")


def claim_window(name, arguments, response):
    """Return the node lease carried by a claim reply, if the reply grants one."""
    if name not in CLAIM_TOOLS or not request_succeeded(response):
        return None
    content = response["result"].get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return None
    try:
        data = json.loads(content[0].get("text", ""))
    except (TypeError, ValueError):
        return None
    if name == "submit_skeleton":
        data = data.get("kept_claim") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("dispatched") is False:
        return None
    node_id, epoch = data.get("node_id"), data.get("lease_epoch")
    agent_id = arguments.get("agent_id") if isinstance(arguments, dict) else None
    if not isinstance(node_id, str) or type(epoch) is not int or not isinstance(agent_id, str):
        return None
    return {"node_id": node_id, "agent_id": agent_id, "lease_epoch": epoch}


def remote(url, token, message, timeout=1100):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(url, data=json.dumps(message).encode(), headers=headers)
    try:
        response = build_opener(NoRedirect()).open(req, timeout=timeout)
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
    parser.add_argument("--agent-slot", type=int, help="attach this client to an enabled Prover slot")
    parser.add_argument("--verifier-backend", choices=("lean", "mock"))
    parser.add_argument("--max-minutes", type=float, default=os.getenv("PROOFMESH_MAX_MINUTES"))
    parser.add_argument("--max-calls", type=int, default=os.getenv("PROOFMESH_MAX_CALLS"))
    parser.add_argument("--auto-release", action="store_true",
                        default=os.getenv("PROOFMESH_AUTO_RELEASE") == "1",
                        help="release an active node lease with save_checkpoint(release=True) when the proxy exits")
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
    active_claim = None
    service = None
    db = ProofMeshDB(args.db) if args.db else None
    lifecycle = ExitStack()

    def terminate(signum, frame):
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, terminate)
        except (ValueError, OSError):
            pass
    try:
        if args.agent_slot is not None:
            from .provider import stdio_slot
            if not args.url or not args.token:
                parser.error("--agent-slot needs --url and a named member token")
            try:
                args.token = lifecycle.enter_context(stdio_slot(args.url, args.token, args.agent_slot))
            except (ValueError, OSError) as exc:
                parser.error(f"failed to attach Prover slot: {exc}")
        if db:
            service = ProofMeshService(db, Verifier(args.verifier_backend),
                                       import_signature_index=os.getenv("PROOFMESH_IMPORT_SIGNATURE_INDEX"))
        for line in sys.stdin.buffer:
            notify = False
            tool_call = False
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
                        capped = ((args.max_calls is not None and calls >= args.max_calls)
                                  or (args.max_minutes is not None and time.monotonic() - started >= args.max_minutes * 60))
                        calls += 1
                        if capped and isinstance(params, dict):
                            name = params.get("name")
                            arguments = params.get("arguments")
                            handoff = (isinstance(arguments, dict) and arguments.get("category") == "handoff"
                                       and FINAL_HANDOFF_FIELDS.issuperset(arguments))
                            blocked = name in BUDGETED_TOOLS or (name == "publish_exploration" and not handoff)
                    if blocked:
                        budget_message = RESEARCH_BUDGET_MESSAGE if "exploration" in name else BUDGET_MESSAGE
                        response = error(message["id"], -32010, budget_message) if "id" in message else None
                    elif service:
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
                except (OSError, ValueError, URLError, sqlite3.Error, IncompleteRead) as exc:
                    print(f"Proxy error: {exc}", file=sys.stderr)
                    detail = ("Incomplete HTTP response; request outcome unknown" if isinstance(exc, IncompleteRead)
                              else "Proxy request failed")
                    response = (None if isinstance(message, dict) and "id" not in message
                                else error(message.get("id") if isinstance(message, dict) else None,
                                           -32603, detail))
            if tool_call and isinstance(params, dict) and request_succeeded(response):
                name = params.get("name")
                arguments = params.get("arguments")
                if name in CLAIM_TOOLS:
                    active_claim = claim_window(name, arguments, response)
                elif name in TERMINAL_TOOLS:
                    active_claim = None
                elif (name == "save_checkpoint" and isinstance(arguments, dict)
                      and arguments.get("release") is True):
                    active_claim = None
            if response is not None:
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            if notify:
                sys.stdout.buffer.write(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n')
            if response is not None or notify:
                sys.stdout.buffer.flush()
    finally:
        if args.auto_release and active_claim is not None:
            message = {"jsonrpc": "2.0", "id": "auto-release", "method": "tools/call", "params": {
                "name": "save_checkpoint", "arguments": {
                    "node_id": active_claim["node_id"], "agent_id": active_claim["agent_id"],
                    "release": True, "lease_epoch": active_claim["lease_epoch"],
                    "submission_id": "auto-release-" + uuid.uuid4().hex[:16],
                    "note": "Released automatically when the stdio proxy exited."}}}
            try:
                if service:
                    dispatch(service, message, allow_agent_approve_replan=args.allow_agent_approve_replan)
                else:
                    remote(args.url, args.token, message, timeout=15)
            except (OSError, ValueError, URLError, sqlite3.Error, IncompleteRead) as exc:
                print(f"Auto-release failed: {exc}", file=sys.stderr)
        lifecycle.close()
        if db:
            db.close()


if __name__ == "__main__":
    main()
