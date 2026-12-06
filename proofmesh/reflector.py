"""Deterministic read-only route reflector for ProofMesh planners.

Builds on Issue #66 and PR #103: gives a Planner a formal, atomic, callable
module (via MCP, REST, CLI, or Python service) to roughly assess route
feasibility, surface falsifiable risk items with verifiable platform evidence,
identify preservable verified subtrees, and suggest non-destructive next steps.

Design invariants:
- Strictly read-only: never mutates the proof tree, routing, leases, or dispatch.
- Atomic snapshot: reads node versions, live statuses, explicit dependencies,
  failures, counterexamples, and proposals in one read transaction, closing the
  version/status race window of offline two-file exports.
- Privacy and trust boundary: never returns peer-authored prose, claimed_by
  identifiers, or raw model family names; only aggregates, enums, frozen
  statements/imports, and planner-authored [meta] fields.
- Honest epistemology: feasibility scores and levels are rough heuristics over
  observable platform state, never mathematical proofs or disproofs.
"""

from __future__ import annotations

import json
import time
from collections import Counter, defaultdict

from .metacognition import ACTIVE_STATUSES, CLOSED_STATUSES, STUCK_CLASSES, parse_guidance_meta
from .model_tiers import TIER_RANKS

POLICY = (
    "Read-only deterministic route reflector over atomic platform state. "
    "It estimates rough route feasibility from observable evidence (failures, "
    "counterexamples, dependencies, replan churn, imports, and planner [meta] "
    "predictions), includes no peer-authored text, does not prove or disprove "
    "mathematical statements, and never mutates the proof tree: the Planner "
    "and human lead decide."
)

FEASIBILITY_BASIS = (
    "Rough heuristic over observable platform state only; high score means no "
    "observed blockers yet, not mathematical proof, and low score is a triage "
    "signal rather than a formal disproof."
)

FEASIBILITY_LEVELS = ("blocked", "low", "medium", "high", "resolved", "pruned")
RISK_CATEGORIES = ("mathematical", "formalization", "structural", "progress")
CATEGORY_PRIORITY = {name: idx for idx, name in enumerate(RISK_CATEGORIES)}
SEVERITY_RANK = {"info": 0, "warn": 1, "high": 2}
MATH_FAILURE_CLASSES = frozenset({"STATEMENT_FALSE", "HYPOTHESIS_WEAK", "MISSING_HYPOTHESIS"})


def _parse_json_list(raw):
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return list(data) if isinstance(data, list) else []


def _parse_disposition(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("disposition") or "PENDING"


def _explicit_dependents(nodes_by_id, target_id):
    """Return sorted transitive reverse closure of explicit depends_on edges."""
    users = defaultdict(set)
    for node in nodes_by_id.values():
        for dep in node["depends_on"]:
            users[dep].add(node["node_id"])
    seen = {target_id}
    frontier = [target_id]
    while frontier:
        newly_seen = users[frontier.pop()] - seen
        seen.update(newly_seen)
        frontier.extend(newly_seen)
    return sorted(seen - {target_id})


def _subtree_nodes(children_by_parent, root_id):
    """Return sorted proper descendants of root_id in the decomposition tree."""
    seen = set()
    stack = list(children_by_parent.get(root_id, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(children_by_parent.get(current, ()))
    return sorted(seen)


def _node_failure_summary(rows):
    """Aggregate privacy-safe current-version failure and counterexample counts."""
    classes = Counter()
    families = set()
    members = set()
    math_families = set()
    import_families = set()
    compiler_verified = 0
    counterexamples = Counter()
    for row in rows:
        disposition = _parse_disposition(row["count_counterexample"])
        if disposition is not None:
            counterexamples["total"] += 1
            counterexamples[disposition.lower()] += 1
            if disposition == "CONFIRMED":
                classes["STATEMENT_FALSE"] += 1
            continue
        cls = row["failure_class"]
        classes[cls] += 1
        family = row["model_family"] or ""
        if family not in ("", "unknown"):
            families.add(family)
            if cls in MATH_FAILURE_CLASSES:
                math_families.add(family)
            if cls == "MISSING_MATHLIB_LEMMA":
                import_families.add(family)
        if row["member_key"]:
            members.add(row["member_key"])
        if row["compiler_digest"]:
            compiler_verified += 1
    return {
        "total": sum(classes.values()),
        "by_class": dict(classes),
        "family_count": len(families),
        "distinct_members": len(members),
        "compiler_verified": compiler_verified,
        "math_family_count": len(math_families),
        "import_family_count": len(import_families),
        "counterexamples": {
            "total": counterexamples["total"],
            "confirmed": counterexamples["confirmed"],
            "pending": counterexamples["pending"],
            "dismissed": counterexamples["dismissed"],
        },
    }


def _risk(code, category, severity, node, claim, evidence, affected_nodes, minimal_check, unknowns, confidence):
    return {
        "code": code,
        "category": category,
        "severity": severity,
        "node_id": node["node_id"],
        "version": node["version"],
        "claim": claim,
        "evidence": evidence,
        "affected_nodes": list(affected_nodes),
        "minimal_check": minimal_check,
        "unknowns": list(unknowns),
        "confidence": confidence,
    }


def _rank_risks(risks, max_findings):
    ordered = sorted(
        risks,
        key=lambda item: (
            -SEVERITY_RANK[item["severity"]],
            CATEGORY_PRIORITY[item["category"]],
            -len(item["affected_nodes"]),
            item["node_id"],
            item["code"],
        ),
    )
    return ordered[:max_findings]


def _assess_node(node, *, task, nodes_by_id, children_by_parent, failures_by_node,
                 pending_proposals_by_node, now, max_findings):
    """Build a complete route feasibility assessment and handoff packet for one node."""
    node_id = node["node_id"]
    status = node["status"]
    dependents = _explicit_dependents(nodes_by_id, node_id)
    descendants = _subtree_nodes(children_by_parent, node_id)
    direct_children = children_by_parent.get(node_id, [])
    verified_descendants = [nid for nid in descendants if nodes_by_id[nid]["status"] == "VERIFIED"]
    preservable_children = [nid for nid in direct_children if nodes_by_id[nid]["status"] == "VERIFIED"]
    active_descendants = [nid for nid in descendants if nodes_by_id[nid]["status"] in ACTIVE_STATUSES]
    affected_scope = sorted(set(dependents) | set(active_descendants))

    fstats = _node_failure_summary(failures_by_node.get(node_id, ()))
    pending_proposals = pending_proposals_by_node.get(node_id, 0)
    prediction = parse_guidance_meta(node["planner_guidance"])
    stale_lease = (
        status == "LEASED"
        and node["lease_expires_at"] is not None
        and node["lease_expires_at"] < now
    )

    handoff_packet = {
        "task_id": task["task_id"],
        "backend": task["backend"],
        "generated_at": now,
        "node": {
            "node_id": node_id,
            "version": node["version"],
            "status": status,
            "statement": node["statement"],
            "imports": list(node["imports"]),
            "depends_on": list(node["depends_on"]),
            "difficulty": node["difficulty"],
            "min_tier": node["min_tier"],
            "preferred_tier": node["preferred_tier"],
            "replan_count": node["replan_count"],
        },
        "explicit_dependents": [
            {
                "node_id": dep_id,
                "version": nodes_by_id[dep_id]["version"],
                "status": nodes_by_id[dep_id]["status"],
            }
            for dep_id in dependents
        ],
        "verified_subtree": {
            "preservable_direct_children": preservable_children,
            "verified_descendants": verified_descendants,
        },
        "monitoring": {
            "failures": {
                "total": fstats["total"],
                "by_class": fstats["by_class"],
                "family_count": fstats["family_count"],
                "distinct_members": fstats["distinct_members"],
                "compiler_verified": fstats["compiler_verified"],
            },
            "counterexamples": fstats["counterexamples"],
            "pending_proposals": pending_proposals,
            "prediction": prediction,
        },
        "stale_check_hint": (
            "After any external review, re-check both node.version and node.status "
            "before acting; pruning keeps version unchanged."
        ),
    }

    if status == "VERIFIED":
        return {
            "node_id": node_id,
            "version": node["version"],
            "status": status,
            "stale_target": True,
            "feasibility": {
                "level": "resolved",
                "score": 100,
                "confidence": "high",
                "factors": [{"code": "ALREADY_VERIFIED", "delta": 0, "detail": "Node is already VERIFIED."}],
                "basis": FEASIBILITY_BASIS,
            },
            "risks": [],
            "recommended_action": "no_action_needed",
            "recommendations": [{
                "action": "no_action_needed",
                "priority": "low",
                "rationale": "Target node is already VERIFIED; no route change is needed.",
                "tool_hints": [],
                "exit_condition": None,
                "preserve_verified_nodes": [node_id],
            }],
            "handoff_packet": handoff_packet,
            "blast_radius": len(affected_scope),
        }

    if status == "PRUNED":
        return {
            "node_id": node_id,
            "version": node["version"],
            "status": status,
            "stale_target": True,
            "feasibility": {
                "level": "pruned",
                "score": 0,
                "confidence": "high",
                "factors": [{"code": "ALREADY_PRUNED", "delta": 0, "detail": "Node has already been PRUNED."}],
                "basis": FEASIBILITY_BASIS,
            },
            "risks": [],
            "recommended_action": "discard_pruned_route",
            "recommendations": [{
                "action": "discard_pruned_route",
                "priority": "high",
                "rationale": "Target node is PRUNED; mark any in-flight review stale and do not dispatch on this route.",
                "tool_hints": ["get_task_overview"],
                "exit_condition": None,
                "preserve_verified_nodes": [],
            }],
            "handoff_packet": handoff_packet,
            "blast_radius": 0,
        }

    # Check upstream explicit dependencies for blockers.
    blocked_upstream = []
    for dep_id in node["depends_on"]:
        dep = nodes_by_id.get(dep_id)
        if dep is None or dep["status"] in ("VERIFIED", "DECOMPOSED"):
            continue
        dep_f = _node_failure_summary(failures_by_node.get(dep_id, ()))
        if (
            dep["status"] in ("NEEDS_REPLAN", "PRUNED")
            or dep_f["counterexamples"]["confirmed"] > 0
            or dep_f["total"] >= 2
        ):
            blocked_upstream.append(dep_id)

    score = 100
    factors = []
    risks = []
    by_class = fstats["by_class"]
    cx = fstats["counterexamples"]

    def deduct(code, delta, detail):
        nonlocal score
        score -= delta
        factors.append({"code": code, "delta": -delta, "detail": detail})

    # 1. Mathematical / statement validity risks.
    hard_math_block = False
    if cx["confirmed"] > 0:
        hard_math_block = True
        deduct("CONFIRMED_COUNTEREXAMPLE", 90,
               f"{cx['confirmed']} confirmed count counterexample(s) on current version.")
        risks.append(_risk(
            "CONFIRMED_COUNTEREXAMPLE", "mathematical", "high", node,
            "Current-version count counterexample has been confirmed; this statement cannot close as frozen.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "confirmed_counterexamples": cx["confirmed"]},
            affected_scope,
            "Inspect the confirmed counterexample bounds and verify whether weakening/reformulating this lemma preserves parent glue.",
            ["Whether an alternative decomposition can reuse already-verified sibling/child lemmas."],
            "high",
        ))
    elif cx["pending"] > 0:
        deduct("PENDING_COUNTEREXAMPLE", 35,
               f"{cx['pending']} unreviewed count counterexample(s) awaiting confirmation.")
        risks.append(_risk(
            "PENDING_COUNTEREXAMPLE", "mathematical", "high", node,
            "An unreviewed count counterexample has been filed against the current version.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "pending_counterexamples": cx["pending"]},
            affected_scope,
            "Independently reproduce the counterexample instance and call review_count_counterexample before dispatching dependent work.",
            ["Counterexample is peer-reported until independently reproduced and confirmed."],
            "medium",
        ))

    math_total = sum(by_class.get(cls, 0) for cls in MATH_FAILURE_CLASSES)
    false_or_weak = by_class.get("STATEMENT_FALSE", 0) + by_class.get("HYPOTHESIS_WEAK", 0)
    if cx["confirmed"] == 0 and math_total > 0:
        if fstats["math_family_count"] >= 2 and false_or_weak >= 2:
            hard_math_block = True
            deduct("CROSS_FAMILY_MATH_RISK", 75,
                   f"{fstats['math_family_count']} model families reported statement/hypothesis failure ({math_total} total).")
            severity = "high"
            conf = "high"
        elif fstats["math_family_count"] >= 2 or math_total >= 2:
            deduct("REPEATED_MATH_RISK", 45,
                   f"Statement or hypothesis risk reported {math_total} time(s) across {fstats['math_family_count']} family/families.")
            severity = "high"
            conf = "high" if fstats["compiler_verified"] >= 1 else "medium"
        else:
            deduct("SINGLE_MATH_RISK", 30,
                   f"Single statement/hypothesis failure reported ({', '.join(sorted(c for c in by_class if c in MATH_FAILURE_CLASSES))}).")
            severity = "warn"
            conf = "medium"
        risks.append(_risk(
            "STATEMENT_OR_HYPOTHESIS_RISK", "mathematical", severity, node,
            "Failure reports indicate the frozen statement may be false, over-strengthened, or missing a hypothesis.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "math_failures": {k: by_class[k] for k in sorted(MATH_FAILURE_CLASSES) if by_class.get(k)},
             "family_count": fstats["math_family_count"],
             "compiler_verified_failures": fstats["compiler_verified"]},
            affected_scope,
            "Test boundary/small concrete cases and check whether any hypothesis was dropped or over-tightened during splitting.",
            ["Failure classes are member-reported; a Lean compilation failure alone does not prove falsity."],
            conf,
        ))

    # 2. Formalization / import / library risks.
    import_gaps = by_class.get("MISSING_MATHLIB_LEMMA", 0)
    if import_gaps > 0:
        delta = 56 if (import_gaps >= 2 or fstats["import_family_count"] >= 2) else 26
        deduct("IMPORT_OR_LIBRARY_GAP", delta,
               f"MISSING_MATHLIB_LEMMA reported {import_gaps} time(s).")
        risks.append(_risk(
            "IMPORT_OR_LIBRARY_GAP", "formalization",
            "high" if delta >= 56 else "warn", node,
            "Current imports or Mathlib declarations appear insufficient for the planned formalization.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "missing_lemma_reports": import_gaps, "imports_count": len(node["imports"])},
            affected_scope,
            "Run search_task_imports / get_allowed_import_signatures to confirm whether the needed theorem exists in allowed imports; if absent, split out an explicit helper lemma or reformulate.",
            ["Whether an equivalent Mathlib declaration exists under a different name or namespace."],
            "high" if import_gaps >= 2 else "medium",
        ))

    # 3. Cross-family impasse, repeated failure chains, and replan churn.
    stuck_total = sum(by_class.get(cls, 0) for cls in STUCK_CLASSES)
    family_spread = fstats["family_count"] >= 2 and (stuck_total > 0 or by_class.get("MISSING_HYPOTHESIS", 0) > 0)
    if family_spread:
        deduct("CROSS_FAMILY_IMPASSE", 60,
               f"{fstats['family_count']} distinct model families stalled on current version ({fstats['total']} failures).")
        risks.append(_risk(
            "CROSS_FAMILY_IMPASSE", "formalization", "high", node,
            "Multiple model families have stalled on this route, pointing to a route/formulation obstacle rather than a one-off tactic miss.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "total_failures": fstats["total"], "by_class": by_class,
             "family_count": fstats["family_count"], "compiler_verified_failures": fstats["compiler_verified"]},
            affected_scope,
            "Run a minimal Lean check on the key intermediate step or split a smaller testable subgoal before spending more prover leases.",
            ["Whether a different mathematical method (not just a different model) unlocks the step."],
            "high",
        ))
    elif fstats["total"] >= 3:
        deduct("REPEATED_FAILURE_CHAIN", 56,
               f"{fstats['total']} failures accumulated on current version.")
        risks.append(_risk(
            "REPEATED_FAILURE_CHAIN", "formalization", "high", node,
            "Repeated failures on the current version suggest diminishing returns from retrying the same guidance.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "total_failures": fstats["total"], "by_class": by_class,
             "distinct_members": fstats["distinct_members"]},
            affected_scope,
            "Review failure classes in list_failure_history and test an alternative sub-lemma decomposition.",
            ["Model families may overlap or be self-reported as unknown."],
            "high" if fstats["compiler_verified"] >= 2 else "medium",
        ))
    else:
        repeated = [(cls, cnt) for cls, cnt in by_class.items() if cnt >= 2]
        if repeated and not (math_total >= 2 or import_gaps >= 2):
            cls, cnt = max(repeated, key=lambda item: item[1])
            deduct("SAME_CLASS_REPEAT", 26, f"{cls} repeated {cnt} times on current version.")
            risks.append(_risk(
                "SAME_CLASS_REPEAT", "formalization", "warn", node,
                f"Failure class {cls} has recurred on the current version without route adjustment.",
                {"node_id": node_id, "version": node["version"], "status": status,
                 "failure_class": cls, "count": cnt},
                affected_scope,
                "Revise planner guidance with a different strategy or isolate the failing tactic into a smaller lemma.",
                ["Whether the second attempt tried a genuinely distinct proof idea."],
                "medium",
            ))

    if node["replan_count"] >= 2:
        delta = 30 if node["replan_count"] >= 3 else 20
        deduct("HIGH_REPLAN_CHURN", delta, f"Node has been replanned {node['replan_count']} times.")
        risks.append(_risk(
            "HIGH_REPLAN_CHURN", "structural", "high" if node["replan_count"] >= 3 else "warn", node,
            f"Node has undergone {node['replan_count']} replans, indicating unstable decomposition or an unsuitable intermediate target.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "replan_count": node["replan_count"], "preservable_verified_children": len(preservable_children)},
            affected_scope,
            "Pause further local resplitting, audit parent/ancestor assumptions, and escalate to the lead mathematician if needed.",
            ["Whether prior replans addressed mathematical flaws or only Lean syntactic friction."],
            "high",
        ))

    # 4. Structural dependencies and blast radius.
    if blocked_upstream:
        deduct("BLOCKED_UPSTREAM_DEPENDENCY", 26,
               f"{len(blocked_upstream)} explicit upstream dependency/dependencies are struggling or blocked.")
        risks.append(_risk(
            "BLOCKED_UPSTREAM_DEPENDENCY", "structural", "warn", node,
            "This node explicitly depends on upstream node(s) that are currently struggling or blocked.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "blocked_upstream": blocked_upstream},
            [node_id, *affected_scope],
            "Reflect on and stabilize the blocked upstream dependency before investing further prover effort here.",
            ["Implicit mathematical dependencies outside depends_on are not tracked automatically."],
            "medium",
        ))

    high_blast = len(dependents) >= 2 or len(active_descendants) >= 3
    if high_blast and (not prediction["present"] or not prediction["falsification"] or not prediction["exit_condition"]):
        deduct("UNVERIFIED_BLAST_RADIUS", 12,
               f"{len(affected_scope)} downstream node(s) depend on this unverified target without full [meta] falsification/exit criteria.")
        risks.append(_risk(
            "UNVERIFIED_BLAST_RADIUS", "structural", "warn" if fstats["total"] > 0 else "info", node,
            "Multiple downstream nodes depend on this unverified lemma while falsification or exit criteria are unset.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "explicit_dependent_count": len(dependents),
             "active_descendant_count": len(active_descendants),
             "meta_present": prediction["present"]},
            affected_scope,
            "Write a [meta] line with explicit falsification check and exit condition via set_node_guidance, and validate this bottleneck before expanding downstream.",
            ["Implicit mathematical dependencies not encoded in depends_on may enlarge true blast radius."],
            "medium",
        ))

    # 5. Progress / execution health.
    if status == "NEEDS_REPLAN":
        deduct("NEEDS_REPLAN", 25, "Host has flagged this node as NEEDS_REPLAN.")
        risks.append(_risk(
            "NEEDS_REPLAN", "progress", "warn", node,
            "Host circuit-breaker marked this node NEEDS_REPLAN; normal dispatch is halted on it.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "pending_proposals": pending_proposals},
            affected_scope,
            "Inspect pending replan proposals or call replan_node while keeping verified children.",
            ["Whether a pending proposal already resolves the root cause."],
            "high",
        ))
    if stale_lease:
        deduct("STALE_LEASE", 10, f"Lease expired {int(now - node['lease_expires_at'])}s ago without reclaim.")
        risks.append(_risk(
            "EXECUTION_STALL", "progress", "warn", node,
            "Active lease is expired, causing a pure execution delay rather than a mathematical failure.",
            {"node_id": node_id, "version": node["version"], "status": status,
             "expired_seconds": int(now - node["lease_expires_at"])},
            [node_id],
            "Call force_release_node (which preserves any saved checkpoint) so another prover can continue.",
            ["Whether the holder saved a usable partial proof in the checkpoint."],
            "high",
        ))
    if status == "OPEN" and not task["dispatch_enabled"]:
        deduct("DISPATCH_PAUSED", 10, "Task dispatch is paused while this node is OPEN.")
        risks.append(_risk(
            "DISPATCH_PAUSED", "progress", "info", node,
            "Automatic dispatch is paused on this task, delaying progress on open nodes.",
            {"node_id": node_id, "version": node["version"], "status": status, "dispatch_enabled": False},
            [node_id],
            "Confirm whether dispatch pause is intentional; resume via update_task_policy if ready.",
            ["Whether the human lead paused dispatch pending offline review."],
            "high",
        ))
    if (
        prediction["expected_tier"]
        and node["min_tier"]
        and TIER_RANKS[prediction["expected_tier"]] < TIER_RANKS[node["min_tier"]]
    ):
        deduct("TIER_MISMATCH", 5,
               f"[meta] predicted tier {prediction['expected_tier']} is below min_tier {node['min_tier']}.")

    score = max(0, min(100, score))
    if hard_math_block or score < 15:
        level = "blocked"
    elif score < 45:
        level = "low"
    elif score < 75:
        level = "medium"
    else:
        level = "high"

    if cx["confirmed"] > 0 or fstats["family_count"] >= 2 or fstats["compiler_verified"] >= 2 or fstats["total"] >= 3:
        confidence = "high"
    elif fstats["total"] >= 1 or cx["pending"] > 0 or node["replan_count"] >= 1 or prediction["present"] or blocked_upstream:
        confidence = "medium"
    else:
        confidence = "low"

    top_risks = _rank_risks(risks, max_findings)
    recommendations = _build_node_recommendations(
        node=node,
        level=level,
        top_risks=top_risks,
        preservable_children=preservable_children,
        verified_descendants=verified_descendants,
        affected_scope=affected_scope,
        pending_proposals=pending_proposals,
        stale_lease=stale_lease,
        blocked_upstream=blocked_upstream,
        task_dispatch_enabled=bool(task["dispatch_enabled"]),
    )
    recommended_action = recommendations[0]["action"]

    return {
        "node_id": node_id,
        "version": node["version"],
        "status": status,
        "stale_target": False,
        "feasibility": {
            "level": level,
            "score": score,
            "confidence": confidence,
            "factors": factors,
            "basis": FEASIBILITY_BASIS,
        },
        "risks": top_risks,
        "recommended_action": recommended_action,
        "recommendations": recommendations,
        "handoff_packet": handoff_packet,
        "blast_radius": len(affected_scope),
        "failure_total": fstats["total"],
    }


def _build_node_recommendations(*, node, level, top_risks, preservable_children, verified_descendants,
                                affected_scope, pending_proposals, stale_lease, blocked_upstream,
                                task_dispatch_enabled):
    codes = {r["code"] for r in top_risks}
    preserve = preservable_children or verified_descendants
    recs = []

    if "CONFIRMED_COUNTEREXAMPLE" in codes or (level == "blocked" and "STATEMENT_OR_HYPOTHESIS_RISK" in codes):
        recs.append({
            "action": "route_pivot",
            "priority": "high",
            "rationale": "Strong mathematical blocker on the current statement; pivot or reformulate the route instead of continuing prover attempts.",
            "tool_hints": ["replan_node", "post_note"],
            "exit_condition": "Confirm revised lemma passes small-case check and parent glue before opening downstream work.",
            "preserve_verified_nodes": preserve,
        })
    elif "HIGH_REPLAN_CHURN" in codes and level in ("blocked", "low"):
        recs.append({
            "action": "escalate_to_lead",
            "priority": "high",
            "rationale": "Repeated replans have not resolved failures; stop local resplitting and escalate to the human lead or merge upward.",
            "tool_hints": ["post_note", "update_task_policy"],
            "exit_condition": "Await lead decision on route direction before creating new child nodes.",
            "preserve_verified_nodes": preserve,
        })
    elif "PENDING_COUNTEREXAMPLE" in codes:
        recs.append({
            "action": "pause_downstream_expansion",
            "priority": "high",
            "rationale": "Hold downstream expansion until the pending count counterexample is reproduced and disposed.",
            "tool_hints": ["review_count_counterexample", "list_failure_history"],
            "exit_condition": "Resolve counterexample disposition (confirm -> pivot; dismiss -> resume).",
            "preserve_verified_nodes": preserve,
        })
    elif level == "low" or "CROSS_FAMILY_IMPASSE" in codes or "REPEATED_FAILURE_CHAIN" in codes or "NEEDS_REPLAN" in codes:
        hints = ["list_replan_proposals", "replan_node"] if pending_proposals else ["replan_node", "set_node_guidance"]
        recs.append({
            "action": "local_replan",
            "priority": "high",
            "rationale": "Observable failure pattern indicates the current local formulation is stalled; reshape or shrink the subgoal while preserving verified work.",
            "tool_hints": hints,
            "exit_condition": "Define a smaller verifiable milestone or bounded check with an explicit [meta] exit condition.",
            "preserve_verified_nodes": preserve,
        })
    elif "IMPORT_OR_LIBRARY_GAP" in codes:
        recs.append({
            "action": "bounded_experiment",
            "priority": "medium",
            "rationale": "Verify import availability before spending more prover leases; missing library lemmas often require a helper split or alternative proof.",
            "tool_hints": ["search_task_imports", "get_allowed_import_signatures", "set_node_guidance"],
            "exit_condition": "If required lemma is absent from allowed imports, split out an explicit helper or switch approach.",
            "preserve_verified_nodes": preserve,
        })
    elif "BLOCKED_UPSTREAM_DEPENDENCY" in codes:
        recs.append({
            "action": "pause_downstream_expansion",
            "priority": "medium",
            "rationale": f"Upstream dependencies ({', '.join(blocked_upstream[:4])}) are unstable; stabilize them before expanding this branch.",
            "tool_hints": ["reflect_route", "get_task_overview"],
            "exit_condition": "Resume downstream expansion once upstream dependencies are verified or replanned.",
            "preserve_verified_nodes": preserve,
        })
    elif "STATEMENT_OR_HYPOTHESIS_RISK" in codes or "SAME_CLASS_REPEAT" in codes or "UNVERIFIED_BLAST_RADIUS" in codes:
        recs.append({
            "action": "bounded_experiment",
            "priority": "medium",
            "rationale": "Run a focused check or time-boxed trial with explicit falsification/exit criteria before committing broader cluster capacity.",
            "tool_hints": ["set_node_guidance", "list_failure_history"],
            "exit_condition": "If 2 distinct families fail on the same obstacle or a concrete counterexample appears, trigger local_replan.",
            "preserve_verified_nodes": preserve,
        })

    if stale_lease:
        recs.append({
            "action": "continue",
            "priority": "medium",
            "rationale": "Reclaim the expired lease so work resumes with the preserved checkpoint.",
            "tool_hints": ["force_release_node"],
            "exit_condition": None,
            "preserve_verified_nodes": [],
        })
    if node["status"] == "OPEN" and not task_dispatch_enabled:
        recs.append({
            "action": "continue",
            "priority": "low",
            "rationale": "Task dispatch is paused; verify whether the pause is intentional.",
            "tool_hints": ["update_task_policy"],
            "exit_condition": None,
            "preserve_verified_nodes": [],
        })

    if not recs:
        note = (
            "No observable blockers detected yet; route looks healthy so far, though untested branches carry low epistemic confidence."
            if affected_scope
            else "No observable blockers detected on this node; continue normal execution."
        )
        recs.append({
            "action": "continue",
            "priority": "low",
            "rationale": note,
            "tool_hints": ["set_node_guidance"] if not parse_guidance_meta(node["planner_guidance"])["present"] else [],
            "exit_condition": None,
            "preserve_verified_nodes": preserve,
        })
    return recs


def reflect_route(conn, task_id, *, node_id=None, max_findings=3, now=None, tier_overrides=None):
    """Build a deterministic, read-only route reflection report from SQLite."""
    del tier_overrides  # Reserved for future tier-aware heuristics; kept aligned with metacognition signature.
    if isinstance(max_findings, bool) or not isinstance(max_findings, int) or not 1 <= max_findings <= 10:
        raise ValueError("max_findings must be an integer between 1 and 10")
    now = time.time() if now is None else now
    task_row = conn.execute(
        "SELECT task_id,module_name,backend,status,dispatch_enabled,allowed_imports FROM tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if task_row is None:
        raise KeyError(task_id)
    task = dict(task_row)
    task["allowed_imports"] = _parse_json_list(task["allowed_imports"])

    raw_nodes = conn.execute(
        """SELECT node_id,parent_node_id,statement,imports,version,replan_count,status,
                  difficulty,min_tier,preferred_tier,claimed_by,lease_expires_at,
                  planner_guidance,depends_on,model_id,model_family
           FROM nodes WHERE task_id=? ORDER BY rowid""",
        (task_id,),
    ).fetchall()
    nodes = []
    nodes_by_id = {}
    children_by_parent = defaultdict(list)
    for row in raw_nodes:
        item = dict(row)
        item["imports"] = _parse_json_list(item["imports"])
        item["depends_on"] = _parse_json_list(item["depends_on"])
        nodes.append(item)
        nodes_by_id[item["node_id"]] = item
        if item["parent_node_id"] is not None:
            children_by_parent[item["parent_node_id"]].append(item["node_id"])

    failures_by_node = defaultdict(list)
    for row in conn.execute(
        """SELECT c.node_id,c.failure_class,c.model_family,c.member_key,c.compiler_digest,c.count_counterexample
           FROM negative_cache c JOIN nodes n ON n.node_id=c.node_id
           WHERE n.task_id=? AND c.version=n.version""",
        (task_id,),
    ):
        failures_by_node[row["node_id"]].append(dict(row))

    pending_proposals_by_node = Counter()
    for row in conn.execute(
        "SELECT target_node_id FROM replan_proposals WHERE task_id=? AND status='PENDING'",
        (task_id,),
    ):
        pending_proposals_by_node[row["target_node_id"]] += 1

    # Single-node reflection mode.
    if node_id is not None:
        target = nodes_by_id.get(node_id)
        if target is None:
            raise KeyError(node_id)
        assessment = _assess_node(
            target,
            task=task,
            nodes_by_id=nodes_by_id,
            children_by_parent=children_by_parent,
            failures_by_node=failures_by_node,
            pending_proposals_by_node=pending_proposals_by_node,
            now=now,
            max_findings=max_findings,
        )
        return {
            "task_id": task_id,
            "scope": "node",
            "node_id": node_id,
            "backend": task["backend"],
            "generated_at": now,
            "available": True,
            "degraded": False,
            "policy": POLICY,
            "stale_target": assessment["stale_target"],
            "feasibility": assessment["feasibility"],
            "recommended_action": assessment["recommended_action"],
            "risks": assessment["risks"],
            "recommendations": assessment["recommendations"],
            "handoff_packet": assessment["handoff_packet"],
        }

    # Task-wide reflection mode: evaluate all non-closed nodes (active leaves + decomposed hubs).
    active_or_decomposed = [n for n in nodes if n["status"] not in ("VERIFIED", "PRUNED")]
    verified_total = sum(1 for n in nodes if n["status"] == "VERIFIED")
    pruned_total = sum(1 for n in nodes if n["status"] == "PRUNED")
    active_leaves = sum(1 for n in nodes if n["status"] in ACTIVE_STATUSES)

    if not active_or_decomposed:
        all_pruned = verified_total == 0 and pruned_total > 0
        level = "pruned" if all_pruned else "resolved"
        action = "discard_pruned_route" if all_pruned else "no_action_needed"
        return {
            "task_id": task_id,
            "scope": "task",
            "node_id": None,
            "backend": task["backend"],
            "generated_at": now,
            "available": True,
            "degraded": False,
            "policy": POLICY,
            "summary": {
                "nodes": len(nodes),
                "active": active_leaves,
                "verified": verified_total,
                "pruned": pruned_total,
                "pending_proposals": sum(pending_proposals_by_node.values()),
                "blocked_nodes": 0,
                "low_feasibility_nodes": 0,
                "medium_feasibility_nodes": 0,
            },
            "feasibility": {
                "level": level,
                "score": 0 if all_pruned else 100,
                "confidence": "high",
                "factors": [{"code": "NO_ACTIVE_NODES", "delta": 0,
                             "detail": "All nodes are already closed (VERIFIED or PRUNED)."}],
                "basis": FEASIBILITY_BASIS,
            },
            "recommended_action": action,
            "risks": [],
            "hotspots": [],
            "recommendations": [{
                "action": action,
                "priority": "low",
                "rationale": "No active routes remain in this task.",
                "tool_hints": ["get_merged_proof"] if not all_pruned else [],
                "exit_condition": None,
                "preserve_verified_nodes": [],
            }],
        }

    assessments = [
        _assess_node(
            node,
            task=task,
            nodes_by_id=nodes_by_id,
            children_by_parent=children_by_parent,
            failures_by_node=failures_by_node,
            pending_proposals_by_node=pending_proposals_by_node,
            now=now,
            max_findings=max_findings,
        )
        for node in active_or_decomposed
    ]

    # Prioritize active leaves over decomposed parents when ranking hotspots.
    hotspots_ordered = sorted(
        assessments,
        key=lambda a: (
            a["feasibility"]["score"],
            0 if a["status"] in ACTIVE_STATUSES else 1,
            -a["blast_radius"],
            -a["failure_total"],
            a["node_id"],
        ),
    )
    worst = hotspots_ordered[0]
    all_risks = [risk for a in assessments for risk in a["risks"]]
    top_risks = _rank_risks(all_risks, max_findings)

    level_counts = Counter(a["feasibility"]["level"] for a in assessments)
    pending_total = sum(pending_proposals_by_node.values())

    # Task feasibility is anchored by the worst active bottleneck.
    overall_score = worst["feasibility"]["score"]
    overall_level = worst["feasibility"]["level"]
    overall_factors = list(worst["feasibility"]["factors"])
    if pending_total > 0 and overall_level == "high":
        overall_score = max(0, overall_score - 10)
        overall_level = "medium" if overall_score < 75 else "high"
        overall_factors.append({
            "code": "PENDING_REPLAN_PROPOSALS",
            "delta": -10,
            "detail": f"{pending_total} pending replan proposal(s) awaiting planner review.",
        })

    confidences = {a["feasibility"]["confidence"] for a in assessments}
    if "high" in confidences:
        overall_confidence = "high"
    elif "medium" in confidences:
        overall_confidence = "medium"
    else:
        overall_confidence = "low"

    hotspot_summaries = [
        {
            "node_id": a["node_id"],
            "version": a["version"],
            "status": a["status"],
            "feasibility_level": a["feasibility"]["level"],
            "feasibility_score": a["feasibility"]["score"],
            "failure_total": a["failure_total"],
            "blast_radius": a["blast_radius"],
            "recommended_action": a["recommended_action"],
        }
        for a in hotspots_ordered[:max_findings]
    ]

    recommendations = list(worst["recommendations"])
    if pending_total > 0 and all("list_replan_proposals" not in r["tool_hints"] for r in recommendations):
        recommendations.append({
            "action": "local_replan",
            "priority": "medium",
            "rationale": f"{pending_total} pending replan proposal(s) exist on this task and should be reviewed.",
            "tool_hints": ["list_replan_proposals", "review_replan_proposal"],
            "exit_condition": None,
            "preserve_verified_nodes": [],
        })

    return {
        "task_id": task_id,
        "scope": "task",
        "node_id": None,
        "backend": task["backend"],
        "generated_at": now,
        "available": True,
        "degraded": False,
        "policy": POLICY,
        "summary": {
            "nodes": len(nodes),
            "active": active_leaves,
            "verified": verified_total,
            "pruned": pruned_total,
            "pending_proposals": pending_total,
            "blocked_nodes": level_counts["blocked"],
            "low_feasibility_nodes": level_counts["low"],
            "medium_feasibility_nodes": level_counts["medium"],
        },
        "feasibility": {
            "level": overall_level,
            "score": overall_score,
            "confidence": overall_confidence,
            "factors": overall_factors,
            "basis": FEASIBILITY_BASIS,
        },
        "recommended_action": recommendations[0]["action"],
        "risks": top_risks,
        "hotspots": hotspot_summaries,
        "recommendations": recommendations,
    }
