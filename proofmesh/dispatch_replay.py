"""Read-only, single-snapshot comparison of Prover dispatch rankings.

The input is a saved ``get_dispatch_queue`` response.  Its queue has already
passed the Host's eligibility checks.  This module neither grants a role nor
claims a node; it only compares the captured order with a critical-path-first
ordering of the same candidates.
"""

import math


def replay_dispatch(snapshot, task_id, budget=1):
    """Compare at most ``budget`` choices for one task in one queue snapshot.

    The baseline is the order emitted by the Host.  No later lease, feedback,
    or task completion is simulated, so these are selections, not outcomes.
    """
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("queue"), list):
        raise ValueError("snapshot must be a get_dispatch_queue response")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a nonempty string")
    if type(budget) is not int or budget < 1:
        raise ValueError("budget must be a positive integer")

    candidates = []
    seen = set()
    for position, row in enumerate(snapshot["queue"]):
        if not isinstance(row, dict) or not isinstance(row.get("task_id"), str):
            raise ValueError("queue entries must have a task_id")
        if row["task_id"] != task_id:
            continue
        node_id = row.get("node_id")
        if not isinstance(node_id, str) or not node_id or node_id in seen:
            raise ValueError("task queue has a missing or duplicate node_id")
        seen.add(node_id)
        # Older snapshots predate the optional family retry policy.
        row = {"family_retry_deferred": False, **row}
        for key in ("deps_ready", "has_checkpoint", "family_retry_deferred"):
            if type(row.get(key)) is not bool:
                raise ValueError(f"task queue has an invalid {key}")
        for key in ("unblock_count", "tier_distance", "diversity_rank", "fair_share_load", "priority"):
            if type(row.get(key)) not in (int, float):
                raise ValueError(f"task queue has an invalid {key}")
            if isinstance(row[key], float) and not math.isfinite(row[key]):
                raise ValueError(f"task queue has an invalid {key}")
        candidates.append((position, row))

    # Preserve readiness and retry policy while moving unblock count ahead of model fit.
    def critical_path_key(item):
        position, row = item
        return (-int(row["deps_ready"]), row["family_retry_deferred"], -row["unblock_count"], row["tier_distance"],
                -row["diversity_rank"], row["fair_share_load"], -int(row["has_checkpoint"]),
                -row["priority"], position)

    baseline = [row["node_id"] for _, row in candidates[:budget]]
    proposed = [row["node_id"] for _, row in sorted(candidates, key=critical_path_key)[:budget]]
    details = {row["node_id"]: {key: row[key] for key in
               ("deps_ready", "family_retry_deferred", "unblock_count", "tier_distance", "diversity_rank",
                "fair_share_load", "has_checkpoint", "priority")}
               for _, row in candidates}
    return {"task_id": task_id, "budget": budget, "captured_candidates": len(candidates),
            "coverage": "captured_queue_only", "baseline": baseline, "critical_path": proposed,
            "changed": baseline != proposed,
            "reasons": {node_id: details[node_id] for node_id in dict.fromkeys(baseline + proposed)}}
