"""stdio proxy releases an active node lease on exit when --auto-release is set (issue #141)."""

import json
import os
import subprocess
import sys

from suite_helpers import mock_service
from test_exploration import setup_task
from test_v02_ops import team_server
from test_v20a_multi_planner_dispatch import roster


def start_proxy(base, token, auto_release):
    arguments = [sys.executable, "-m", "proofmesh.mcp_stdio", "--url", base + "/mcp"]
    if auto_release:
        arguments.append("--auto-release")
    return subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", env={**os.environ, "PROOFMESH_TOKEN": token})


def read_reply(process, identifier):
    while True:
        line = process.stdout.readline()
        assert line, process.stderr.read()
        reply = json.loads(line)
        if reply.get("id") == identifier:
            return reply


def claim_and_exit(base, token, auto_release):
    process = start_proxy(base, token, auto_release)
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "claim_node",
                              "arguments": {"node_id": "toyRoot", "agent_id": "alice", "model_id": "gpt-5.4"}}}
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        reply = read_reply(process, 1)
        assert "error" not in reply and not reply["result"]["isError"], reply
    finally:
        process.stdin.close()
        process.wait(timeout=30)
        process.stdout.close()
        process.stderr.close()


def node_state(svc):
    with svc.db.transaction(write=False) as conn:
        row = conn.execute("SELECT status,claimed_by FROM nodes WHERE node_id='toyRoot'").fetchone()
    return row["status"], row["claimed_by"]


def test_auto_release_returns_the_lease_on_exit(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "release.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        claim_and_exit(base, keys["alice"], auto_release=True)
        assert node_state(svc) == ("OPEN", None)


def test_lease_stays_without_auto_release(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "release.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        claim_and_exit(base, keys["alice"], auto_release=False)
        assert node_state(svc) == ("LEASED", "alice")
