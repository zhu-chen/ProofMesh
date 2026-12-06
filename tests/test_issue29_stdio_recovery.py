"""A truncated HTTP reply must not terminate the line-delimited MCP proxy."""

import io
import json
import sys
from http.client import IncompleteRead
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from proofmesh import mcp_stdio


def test_truncated_remote_reply_preserves_following_request(monkeypatch):
    requests = [dict(jsonrpc="2.0", id=i, method="ping") for i in (1, 2)]
    source = io.BytesIO(b"".join((json.dumps(item) + "\n").encode() for item in requests))
    output = io.BytesIO()
    calls = []

    def remote(url, token, message):
        calls.append(message["id"])
        if message["id"] == 1:
            raise IncompleteRead(b'{"jsonrpc":', 30)
        return dict(jsonrpc="2.0", id=message["id"], result={"ok": True}), {"tools_hash": None}

    monkeypatch.setattr(mcp_stdio, "remote", remote)
    monkeypatch.setattr(sys, "argv", ["mcp_stdio", "--url", "http://127.0.0.1:8765/mcp"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(source, encoding="utf-8"))
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(output, encoding="utf-8"))

    mcp_stdio.main()

    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert calls == [1, 2]  # The uncertain first request is never replayed.
    assert replies[0]["id"] == 1 and replies[0]["error"]["code"] == -32603
    assert "outcome unknown" in replies[0]["error"]["message"]
    assert replies[1] == dict(jsonrpc="2.0", id=2, result={"ok": True})


@pytest.mark.parametrize("body", [b'{"error":"connection limit reached"}', b"Service Unavailable"])
def test_other_unavailable_responses_are_not_upgrades(monkeypatch, body):
    def unavailable(request, timeout):
        raise HTTPError(request.full_url, 503, "Service Unavailable", {"Retry-After": "2"}, io.BytesIO(body))

    monkeypatch.setattr(mcp_stdio, "build_opener", lambda *handlers: SimpleNamespace(open=unavailable))
    with pytest.raises(HTTPError) as exc:
        mcp_stdio.remote("http://127.0.0.1/mcp", "fixture-token", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert exc.value.code == 503


def test_truncated_upgrade_notice_keeps_request_outcome_unknown(monkeypatch):
    body = json.dumps({"error": mcp_stdio.HOST_UPGRADE_MESSAGE}).encode()

    def truncated(request, timeout):
        raise HTTPError(request.full_url, 503, "Service Unavailable", {"Content-Length": str(len(body) + 5)},
                        io.BytesIO(body))

    monkeypatch.setattr(mcp_stdio, "build_opener", lambda *handlers: SimpleNamespace(open=truncated))
    with pytest.raises(IncompleteRead) as exc:
        mcp_stdio.remote("http://127.0.0.1/mcp", "fixture-token", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert exc.value.expected == 5


@pytest.mark.parametrize("failure", ["overloaded", "truncated", "rpc_error"])
def test_other_proxy_failures_still_spend_the_call(monkeypatch, failure):
    packet = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "verify_draft", "arguments": {}}}
    source = io.BytesIO(b"".join((json.dumps(dict(packet, id=i)) + "\n").encode() for i in (1, 2)))
    output = io.BytesIO()
    forwarded = []

    def remote(url, token, message):
        forwarded.append(message["id"])
        if failure == "overloaded":
            raise HTTPError(url, 503, "Service Unavailable", {}, None)
        if failure == "truncated":
            raise IncompleteRead(b"", 30)
        return mcp_stdio.error(message["id"], -32011, mcp_stdio.HOST_UPGRADE_MESSAGE), {"tools_hash": None}

    monkeypatch.setattr(mcp_stdio, "remote", remote)
    monkeypatch.setattr(sys, "argv", ["mcp_stdio", "--url", "http://127.0.0.1/mcp", "--max-calls", "1"])
    monkeypatch.setenv("PROOFMESH_TOKEN", "fixture-token")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(source, encoding="utf-8"))
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(output, encoding="utf-8"))
    mcp_stdio.main()
    first, retry = map(json.loads, output.getvalue().splitlines())
    assert first["error"]["code"] == (-32011 if failure == "rpc_error" else -32603)
    assert retry["error"]["code"] == -32010
    assert forwarded == [1]
