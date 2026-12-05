"""Prepare one read-only Reflector handoff from exported ProofMesh JSON."""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


def build_packet(overview, node_id, report=None):
    task_id = overview["task_id"]
    nodes = {node["node_id"]: node for node in overview["nodes"]}
    if node_id not in nodes:
        raise ValueError(f"node {node_id!r} is absent from task {task_id!r}")
    target = nodes[node_id]

    # Follow explicit depends_on edges in reverse. Tree parentage and implicit
    # mathematical dependencies carry different meanings and are not inferred.
    users = defaultdict(set)
    for node in nodes.values():
        for dependency in node["depends_on"]:
            users[dependency].add(node["node_id"])
    seen = {node_id}
    frontier = [node_id]
    while frontier:
        newly_seen = users[frontier.pop()] - seen
        seen.update(newly_seen)
        frontier.extend(newly_seen)

    monitoring = None
    if report is not None:
        if report["task_id"] != task_id:
            raise ValueError("overview and metacognition report refer to different tasks")
        if report.get("enabled") is False or report.get("available") is False:
            raise ValueError("monitoring unavailable; omit --report to proceed without counters")
        evidence = next((item for item in report["nodes"] if item["node_id"] == node_id), None)
        if evidence is None:
            raise ValueError("report lacks the node; export detail='full'")
        if evidence["version"] != target["version"]:
            raise ValueError("node version changed between exports; export both again")
        failures = evidence["failures"]
        monitoring = {
            "generated_at": report["generated_at"],
            "failures": {key: failures[key] for key in ("total", "by_class", "family_count")},
            "signals": [
                {"code": signal["code"], "severity": signal["severity"]}
                for signal in evidence["signals"]
            ],
        }

    return {
        "task_id": task_id,
        "backend": overview["backend"],
        "node": {**{key: target[key] for key in ("node_id", "version", "statement", "depends_on")},
                 "status_at_export": target["status"]},
        "explicit_dependents": [
            {"node_id": nodes[other]["node_id"], "version": nodes[other]["version"],
             "status_at_export": nodes[other]["status"]}
            for other in sorted(seen - {node_id})
        ],
        "monitoring": monitoring,
    }


def read_json(path):
    with path.open(encoding="utf-8-sig") as source:
        return json.load(source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("overview", type=Path, help="JSON object returned by get_task_overview")
    parser.add_argument("node_id", help="node to review")
    parser.add_argument("--report", type=Path, help="JSON object returned by get_metacognition_report(detail='full')")
    args = parser.parse_args()
    try:
        packet = build_packet(
            read_json(args.overview),
            args.node_id,
            read_json(args.report) if args.report else None,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Cannot prepare review packet: {error}\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(packet, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
