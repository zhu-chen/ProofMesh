import json
import subprocess
import sys
from pathlib import Path

from examples.reflector_packet import build_packet
from proofmesh.demo_task import TASK, seed_demo
from suite_helpers import mock_service

import pytest


def test_cli_reads_real_exports_without_copying_peer_metadata(tmp_path):
    with mock_service(tmp_path / "demo.sqlite3") as service:
        seed_demo(service)
        service.metacognition_enabled = True
        overview = service.get_task_overview(TASK)
        report = service.get_metacognition_report(TASK, detail="full")
    target = next(node for node in overview["nodes"] if node["node_id"] == "sub_1")
    target["planner_guidance"] = "planner-private-example"
    target["negative_cache"] = ["peer-note-example"]
    for name, payload in (("overview", overview), ("report", report)):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8-sig")
    script = Path(__file__).resolve().parents[1] / "examples" / "reflector_packet.py"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "overview.json"), "sub_1",
         "--report", str(tmp_path / "report.json")],
        capture_output=True, encoding="utf-8", check=True, timeout=15,
    )
    packet = json.loads(result.stdout)
    assert packet["node"]["statement"] == "2 + 2 ≤ 6"
    assert packet["node"]["status_at_export"] == target["status"]
    assert packet["backend"] == "mock"
    assert packet["monitoring"]["failures"]["total"] == 0
    assert "planner-private-example" not in result.stdout
    assert "peer-note-example" not in result.stdout
    assert build_packet(overview, "sub_1")["monitoring"] is None

    next(node for node in report["nodes"] if node["node_id"] == "sub_1")["version"] += 1
    with pytest.raises(ValueError, match="version changed"):
        build_packet(overview, "sub_1", report)
    with pytest.raises(ValueError, match="different tasks"):
        build_packet(overview, "sub_1", {**report, "task_id": "other"})


def test_transitive_explicit_dependents_are_deduplicated():
    nodes = [
        dict(node_id=name, version=1, status="OPEN", statement="True", depends_on=deps)
        for name, deps in (("a", []), ("b", ["a"]), ("c", ["b", "a"]), ("unrelated", []))
    ]
    packet = build_packet({"task_id": "example", "backend": "mock", "nodes": nodes}, "a")
    assert [node["node_id"] for node in packet["explicit_dependents"]] == ["b", "c"]
