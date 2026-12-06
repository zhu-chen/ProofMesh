"""Local stdio budget boundary: a verified leaf can still be submitted (issue #139)."""

import json
import os
import subprocess
import sys

from suite_helpers import mock_service
from test_exploration import setup_task
from test_mcp_and_merger import rpc
from test_v02_ops import team_server
from test_v20a_multi_planner_dispatch import roster


def run_proxy(base, token, messages, *extra):
    proc = subprocess.run([sys.executable, "-m", "proofmesh.mcp_stdio", "--url", base + "/mcp", *extra],
                          env={**os.environ, "PROOFMESH_TOKEN": token},
                          input="".join(json.dumps(message) + "\n" for message in messages),
                          text=True, capture_output=True, check=True, timeout=20)
    return [json.loads(line) for line in proc.stdout.splitlines()]


def test_capped_proxy_forwards_submit_proof_after_verify(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "budget.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        claim = rpc("tools/call", {"name": "claim_node",
                                   "arguments": {"node_id": "toyRoot", "agent_id": "alice", "model_id": "gpt-5.4"}})
        submit = rpc("tools/call", {"name": "submit_proof",
                                    "arguments": {"node_id": "toyRoot", "agent_id": "alice", "proof_body": "by trivial",
                                                  "lease_epoch": 1, "submission_id": "leaf-1"}})
        replies = [reply for reply in run_proxy(base, keys["alice"], [claim, submit], "--max-calls", "1")
                   if "id" in reply]
        claimed, submitted = replies
        assert "error" not in claimed
        # The second call is past the local cap, but a final submission must reach the Host.
        assert "error" not in submitted, submitted
        assert submitted["result"]["isError"] in (True, False)
        assert "Local participant budget exceeded" not in json.dumps(submitted, ensure_ascii=False)


def test_budget_error_names_the_exhausted_limit(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "budget.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        claim = rpc("tools/call", {"name": "claim_node",
                                   "arguments": {"node_id": "toyRoot", "agent_id": "alice", "model_id": "gpt-5.4"}})
        renew = rpc("tools/call", {"name": "renew_lease",
                                   "arguments": {"node_id": "toyRoot", "agent_id": "alice"}})
        claimed, blocked = run_proxy(base, keys["alice"], [claim, renew], "--max-calls", "1")
        assert "error" not in claimed
        assert blocked["error"]["code"] == -32010
        assert "calls 2/1" in blocked["error"]["message"]
