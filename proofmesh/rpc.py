"""Shared stateless JSON-RPC dispatcher for HTTP and stdio."""

import hashlib
import inspect
import json
import sqlite3
import time
from functools import lru_cache

from . import __version__
from .attribution import canonical_member
from .db import FAILURE_CLASSES, NOTE_KINDS, REPLAN_PROPOSAL_STATUSES, touch_presence
from .exploration import REPORT_CATEGORIES, handoff_only, research_session
from .model_tiers import MODEL_TIERS, NODE_DIFFICULTIES
from .service import ProofMeshService, agent_identifier, authenticated_as

HOST_UPGRADE_MESSAGE = "Host upgrade in progress"

PROVER_TOOLS = {
    "propose_replan": "Submit checked replacement glue with 1–8 retained and new children for planner review.",
    "list_replan_proposals": "List a task's replan proposals, optionally filtered by review status.",
    "get_model_tiers": "Read the Host math-capability catalog and optionally classify a model_id.",
    "post_note": "Share a task-wide mathematical hint, blocker or question. Planners and admins can broadcast guidance.",
    "list_notes": "Read chronological task notes, optionally filtered by kind, node and exclusive note ID cursor.",
    "get_allowed_import_signatures": "Read public declaration names and types in registered task imports. Pass next_offset as offset to continue.",
    "search_task_imports": "Search declaration names or types across the task's registered imports and return up to five matches. Same fields as the paged reader.",
    "list_failure_history": "Read retained task-scoped failure evidence across nodes and versions; reference only, never a vote.",
    "list_open_nodes": "List open nodes in a task before model-specific claim checks.",
    "claim_next_node": "Lease the highest ranked eligible open node. Tiers C and U can only fill holes from S/A submit_skeleton submissions or existing B-tier skeletons.",
    "claim_node": "Lease an open node and fetch its standalone template, failure history and checkpoint. Tiers C and U can only fill holes from S/A submit_skeleton submissions or existing B-tier skeletons.",
    "verify_draft": "Check a proof term against the frozen signature and renew the lease. Drafts may use sorry.",
    "submit_proof": "Strictly check a complete proof term and commit a leaf.",
    "submit_skeleton": "S/A only. Before proving independent sub-lemmas, consider submitting a leased node’s skeleton to dispatch 1–8 named, closed have-holes (no free local variables) as async child nodes. Best for medium-granularity sub-lemmas (avoid splitting trivial 1–2 line tactics); set keep_hole to retain one hard hole immediately while chore holes run asynchronously. Use a full proof when no lower-tier capacity is available.",
    "submit_refinement": "S/A only. Commit 2–4 closed child propositions and a proof term using their node IDs as hypotheses.",
    "save_checkpoint": "Save a partial proof and handoff note. For release=true, send lease_epoch and submission_id for safe retries.",
    "report_failure": "Record a failure and release the lease. For a finite count-bound counterexample, pass STATEMENT_FALSE, lease_epoch and count_counterexample. A task planner can review the evidence.",
    "renew_lease": "Renew the rolling lease without spending a draft attempt. Until verification starts or a nonempty checkpoint is saved, the initial deadline still applies.",
}
PLANNER_TOOLS = {
    "get_metacognition_report": "Read the deterministic metacognition monitor for a task: planner predictions, same-class repeats, cross-family impasses, stale leases, replan churn and suggested actions.",
    "reflect_route": "Read-only deterministic route reflector for planners: estimates rough route feasibility for a task or specific node from atomic platform state, surfaces up to max_findings falsifiable risks (mathematical, formalization, structural, progress), identifies preservable verified subtrees, and recommends non-destructive next actions.",
    "review_replan_proposal": "Review new child statements independently of glue. Approval with new children requires small_case and review_note; a counterexample requires rejection.",
    "set_node_routing": "Set difficulty, minimum and preferred model tier. Omitted fields are preserved.",
    "get_cluster_verifiers": "Inspect verifier workers, capacity and verification jobs.",
    "get_dispatch_queue": "Inspect the host dispatch ranking for a model family and tags.",
    "update_task_policy": "Update task ownership, collaboration and dispatch settings.",
    "get_task_overview": "Inspect the proof DAG, leases, authoritative guidance and current failure history.",
    "create_task": "Create a frozen theorem, optionally with 1–8 children and checked glue.",
    "review_count_counterexample": "Confirm or dismiss a current-version count counterexample after independent reproduction. Confirmation stops dispatch for that version.",
    "replan_node": "Retain active direct children with keep_children, or replace a subtree with an open node, 1–8 children and glue, or a strictly checked proof.",
    "force_release_node": "Release a leased node immediately, preserving its checkpoint.",
    "set_node_guidance": "Set or clear authoritative mathematical guidance on a node (4096 UTF-8 bytes).",
    "get_merged_proof": "Fetch the assembled proof, merge status and diagnostics.",
    "get_leaderboard": "Fetch cross-task member contribution rankings, active time, and self-reported token totals.",
    "get_task_credits": "Fetch contributor credits for the current proof tree.",
}
RESEARCH_TOOLS = {
    "list_exploration": "Read enabled tasks, orders and peer evidence. Page orders with after_work_id and events with since_id. For the planner inbox, use decisions_only and page by first_event. Each work item's results page uses delivery_event as its since_id cursor. A former lease can read its own reported obstacle results during final handoff.",
    "claim_next_exploration": "Lease the next eligible planner order, then a focused Goldbach order. Pass your actual model_id (tier B or higher). Optionally restrict to one task. Use the returned work_id with list_exploration to read orders[0].direction.",
    "claim_exploration": "Claim an alternative research direction with your actual model_id (tier B or higher) and get a short-lived work-only bearer for a separate agent.",
    "read_exploration_context": "Read the active work holder's frozen Lean template, imports and hypotheses for node_id (default: work root). Page the subtree index with next_after_node_id as after_node_id.",
    "guide_exploration_node": "Update guidance or routing inside a preauthorized subtree at the expected version.",
    "renew_exploration": "Renew an active exploration within its original deadline.",
    "publish_exploration": "Record research findings or raise an obstacle for the Planner. Use handoff to release the current lease. Token usage is optional and recorded for statistics. The task owner or an Admin can end the entire order with close_exploration.",
    "check_exploration": "Run a budgeted Lean check against the research target without claiming a proof node.",
    "submit_exploration_candidate": "Preserve an immutable candidate decomposition for review.",
    "apply_exploration_candidate": "With epoch, apply your own candidate to an open leaf under an explicit execution grant. Without epoch, manager approval requires the Host approval policy.",
}
RESEARCH_PLANNER = {
    "resume_exploration": "Task owner or Admin: reopen a closed non-gateway research order. Preserves work history and requires a current target. Give a reason.",
    "close_exploration": "Task owner or Admin: close one non-gateway research order and record the reason. Ends dispatch and pending candidate review for this order.",
    "delegate_exploration": "Delegate 1–8 alternative research directions without changing the proof tree.",
    "review_exploration_candidate": "Return the latest candidate to its original work order for revision or reject it, recording the reason.",
    "resolve_exploration": "Record a decision on a shared research obstacle.",
}
SCOPED_TOOLS = RESEARCH_TOOLS.keys() - {"claim_exploration", "claim_next_exploration"}
DESCRIPTIONS = {**PROVER_TOOLS, **PLANNER_TOOLS, **RESEARCH_TOOLS, **RESEARCH_PLANNER}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
ROUTING_SCHEMA = {
    "difficulty": {"type": "string", "enum": list(NODE_DIFFICULTIES)},
    "min_tier": {"type": ["string", "null"], "enum": [*MODEL_TIERS, None]},
    "preferred_tier": {"type": ["string", "null"], "enum": [*MODEL_TIERS, None]},
}
HYPOTHESIS_CHANGES_SCHEMA = {
    "type": "array", "maxItems": 8,
    "description": "Author-supplied changes to parent conditions in this child. Explain intentional generalizations.",
    "items": {"type": "object", "required": ["kind"], "additionalProperties": False,
              "properties": {"kind": {"enum": ["added", "removed", "weakened"]},
                             **{key: {"type": "string", "maxLength": 512}
                                for key in ("before", "after", "generalization_reason")}}},
}
CHILD_SCHEMA = {
    "type": "object", "required": ["node_id", "statement"], "additionalProperties": False,
    "properties": {**ROUTING_SCHEMA, "node_id": {"type": "string"}, "statement": {"type": "string"},
                   "hypothesis_changes": HYPOTHESIS_CHANGES_SCHEMA,
                   "imports": {"type": "array", "items": {"type": "string"}},
                   "depends_on": {"type": "array", "items": {"type": "string"}}},
}


def tool_definition(name):
    params = inspect.signature(getattr(ProofMeshService, name)).parameters
    fields, required = {}, []
    for key, param in params.items():
        if key in ("self", "catalogue_paused"):  # Catalogue policy is managed by the admin gateway.
            continue
        schema = {"type": "string"}
        if key in ("work_id", "target_work", "epoch", "candidate_id", "source_event", "decision_id",
                   "exploration_active_limit", "exploration_draft_limit", "after_work_id"):
            maximum = {"exploration_active_limit": 100, "exploration_draft_limit": 10000}.get(key, 2**63 - 1)
            schema = {"type": "integer", "minimum": 0 if key in ("after_work_id", "exploration_draft_limit") else 1,
                      "maximum": maximum}
        elif key == "overlay_pins":
            schema = {"type": "object", "additionalProperties": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}
        elif key in ("allow_apply", "decisions_only", "strict", "exploration_enabled"):
            schema = {"type": "boolean"}
        elif key == "operations":
            schema = {"type": "array", "items": {"type": "string", "enum": ["adopt", "guide", "route"]},
                      "maxItems": 3, "uniqueItems": True}
        elif key == "directions":
            schema = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8}
        elif key == "category":
            schema["enum"] = list(REPORT_CATEGORIES)
            schema["description"] = (
                "conjecture: tentative idea; observation: finding or replication; question: request for input; "
                "checkpoint: interim progress; blocked: current obstacle (use obstacle to request a decision); "
                "complete: report a completed investigation. These six categories keep the lease active. "
                "handoff: release the lease for candidate review or reassignment if budget and permissions allow."
            )
        elif key == "child_specs":
            bounds = (2, 4) if name == "submit_refinement" else (0 if name in ("propose_replan", "replan_node") else 1, 8)
            schema = {"type": "array", "items": CHILD_SCHEMA, "minItems": bounds[0], "maxItems": bounds[1]}
        elif key == "keep_children":
            schema = {"type": "array", "items": {"type": "string"}, "maxItems": 8, "uniqueItems": True}
        elif name == "review_exploration_candidate" and key == "action":
            schema["enum"] = ["return", "reject"]
        elif key in ("small_case", "counterexample"):
            schema.update(maxLength=2048, description="Record inputs, observed result and proposed bound, or a direct check for a non-numeric statement.")
        elif key == "failure_id":
            schema = {"type": "integer", "minimum": 1}
        elif key == "count_counterexample":
            evidence_fields = {
                "instance": {"type": "string", "maxLength": 2048},
                "reproduction": {"type": "string", "maxLength": 2048},
                **{key: {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}
                   for key in ("lhs_lower_bound", "rhs_upper_bound")},
            }
            schema = {"type": "object", "properties": evidence_fields, "required": list(evidence_fields),
                      "additionalProperties": False}
        elif key == "decision":
            schema["enum"] = ["confirm", "dismiss"] if name == "review_count_counterexample" else ["approve", "reject"]
        elif key == "detail":
            schema["enum"] = ["summary", "full"]
        elif key == "max_findings":
            schema = {"type": "integer", "minimum": 1, "maximum": 10,
                      "description": "Maximum number of prioritized risk findings to return (1-10, default 3)."}
        elif name == "reflect_route" and key == "node_id":
            schema = {"type": ["string", "null"],
                      "description": "Optional target node ID. Omit to reflect across all active routes in the task."}
        elif key == "status":
            schema["enum"] = list(REPLAN_PROPOSAL_STATUSES)
        elif key in ("imports", "allowed_imports", "task_ids", "exclude_task_ids", "tags", "required_tags", "co_planners"):
            schema = {"type": "array", "items": {"type": "string"}}
            if key == "imports" and name == "submit_skeleton":
                schema["description"] = "Additional allowed imports shared by all holes. Parent imports are inherited."
        elif key == "hole_hypothesis_changes":
            schema = {"type": "object", "maxProperties": 8, "additionalProperties": HYPOTHESIS_CHANGES_SCHEMA}
        elif key == "hole_dependencies":
            schema = {"type": "object", "maxProperties": 8,
                      "additionalProperties": {"type": "array", "items": {"type": "string"}},
                      "description": "Map hole names to selected node IDs from the parent claim's depends_on. "
                                     "Unlisted holes have no upstream hypotheses."}
        elif key == "skeleton_proof":
            schema["description"] = ("Lean proof term containing 1–8 distinct have name : closed_prop := by sorry "
                                     "or := sorry holes. Other sorry occurrences are forbidden.")
        elif key == "submission_id":
            schema.update(pattern=r"^[A-Za-z0-9_.-]{1,96}$", description="Persist this client-generated ID before "
                          "sending. Supply lease_epoch too. Retry with the same arguments to recover a successful submission.")
        elif key == "lease_epoch":
            schema = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1,
                      "description": ("Epoch returned by claim. Required for count_counterexample." if name == "report_failure"
                                      else "Epoch returned by claim. Supply together with submission_id.")}
        elif key == "keep_fallback":
            schema.update(enum=["rollback", "open"], description="If routing prevents keeping the hole, "
                          "roll back or commit and leave the hard child open under the new minimum tier.")
        elif key == "keep_hole":
            schema = {"type": ["string", "null"], "description": "Optional hole name to lease immediately to the "
                      "submitting agent as a hard child. Set available_minutes and max_verify_attempts for the new lease; omitted limits use claim defaults. Read kept_claim for its template."}
        elif key == "default_difficulty":
            schema.update(enum=["chore", "normal"], description="Dispatch difficulty for every generated child.")
        elif key == "shared_prelude":
            schema["description"] = "Task-wide Lean declarations in the ProofMesh.Shared namespace."
        elif key == "helpers":
            schema["description"] = "Node-local Lean declarations available to the proof term."
        elif key in ROUTING_SCHEMA:
            schema = dict(ROUTING_SCHEMA[key])
            if key in ("min_tier", "preferred_tier"):
                schema["enum"] = [*MODEL_TIERS, "", None]
        elif key == "owner_planner":
            schema = {"type": ["string", "null"]}
        elif key == "kind":
            schema["enum"] = list(NOTE_KINDS)
        elif key == "offset":
            schema = {"type": "integer", "minimum": 0, "maximum": 2**63 - 1}
        elif key == "since_id":
            schema = {"type": "integer", "minimum": 0}
        elif key == "version" or (name == "list_failure_history" and key == "before_id"):
            schema = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}
        elif name == "list_failure_history" and key in ("task_id", "node_id", "strategy_fingerprint"):
            schema["maxLength"] = {"task_id": 512, "node_id": 80, "strategy_fingerprint": 96}[key]
        elif name == "search_task_imports" and key == "query":
            schema.update(maxLength=256, description="Declaration name or type fragment, up to 256 UTF-8 bytes.")
        elif name == "search_task_imports" and key == "limit":
            schema = {"type": "integer", "minimum": 1, "maximum": 5}
        elif key in ("priority", "limit"):
            schema = {"type": "integer", "minimum": 1}
            if key == "priority":
                schema["maximum"] = 100
            elif name in ("list_exploration", "read_exploration_context"):
                schema["maximum"] = 100
            elif name in ("list_notes", "list_failure_history"):
                schema["maximum"] = 50
        elif key in ("release", "dispatch_enabled"):
            schema = {"type": "boolean"}
        elif key in ("available_minutes", "max_verify_attempts"):
            schema = {"type": "integer", "minimum": 1, "maximum": 10080 if key == "available_minutes" else 10000}
        elif key in ("tokens_used", "input_tokens", "output_tokens"):
            schema = {"type": "integer", "minimum": 0, "maximum": 2**62,
                      "description": "Optional self-reported token count for contribution accounting."}
        elif key == "token_budget":
            schema = {"type": "integer", "deprecated": True,
                      "description": "Legacy parameter. Accepted and ignored while token budgeting is disabled."}
        elif key == "failure_class":
            schema["enum"] = list(FAILURE_CLASSES)
        if param.default is inspect.Parameter.empty:
            required.append(key)
        elif param.default is not None and key not in ("owner_planner", "min_tier", "preferred_tier"):
            schema["default"] = param.default
        if name in RESEARCH_TOOLS or name in RESEARCH_PLANNER:
            if key == "available_minutes":
                schema["maximum"] = 1440
            if key == "tokens_used":
                schema["maximum"] = 2**31 - 1
        fields[key] = schema
    return dict(name=name, description=DESCRIPTIONS[name], inputSchema=dict(
        type="object", properties=fields, required=required, additionalProperties=False))


def discovery_role(role, scope, final_handoff):
    if final_handoff:
        return "research_handoff"
    return "research_session" if scope else role


def tools_for_role(role, allow_agent_approve_replan=False, exploration=False, can_create_tasks=True):
    if role == "research_handoff":
        return ["list_exploration", "publish_exploration"]
    if role == "research_session":
        names = sorted(SCOPED_TOOLS)
    else:
        names = list(PROVER_TOOLS)
        if role in ("planner", "admin"):
            names.extend(PLANNER_TOOLS)
        if exploration in ("resolve", "inbox"):
            names.append("list_exploration")
            if exploration == "resolve":
                names.append("resolve_exploration")
        elif exploration:
            names.extend(RESEARCH_TOOLS)
            if role in ("planner", "admin"):
                names.extend(RESEARCH_PLANNER)
    if not can_create_tasks and "create_task" in names:
        names.remove("create_task")
    if not allow_agent_approve_replan:
        names = [n for n in names if n != "review_replan_proposal"]
    return names


@lru_cache(maxsize=16)
def tools_fingerprint(role="planner", allow_agent_approve_replan=False, exploration=False, can_create_tasks=True):
    definitions = [tool_definition(name) for name in sorted(tools_for_role(role, allow_agent_approve_replan, exploration, can_create_tasks))]
    encoded = json.dumps(definitions, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def error(rpc_id, code, message):
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def record_tool_presence(service, member, role, roles, action):
    with service.db.transaction() as conn:
        if research_session.get():
            # The claim established the operator's membership; a work bearer conveys no membership roles.
            conn.execute("UPDATE member_presence SET last_seen_at=?,last_action=? WHERE member_key=?",
                         (time.time(), action, member))
        else:
            touch_presence(conn, member, role=role, roles=roles, action=action)


def dispatch(service, message, *, member_id=None, role="planner", roles=None, allow_agent_approve_replan=False,
             exploration_enabled=None, allow_planner_adopt=None, instance=None):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return error(None, -32600, "Invalid Request")
    method = message["method"]
    if "id" not in message:
        return None
    rpc_id = message["id"]
    if type(rpc_id) not in (int, str):
        return error(None, -32600, "Invalid request id")
    if role in ("verifier", "trusted_verifier", "draft_verifier"):
        return error(rpc_id, -32003, "verifier role cannot access MCP")
    params = message.get("params", {})
    if not isinstance(params, dict):
        return error(rpc_id, -32602, "Expected object params")
    if method in ("initialize", "ping", "tools/list") and member_id:
        record_tool_presence(service, member_id, role, roles, method)
    if method == "initialize":
        version = params.get("protocolVersion")
        result = dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                      capabilities={"tools": {"listChanged": True}}, serverInfo={"name": "ProofMesh", "version": __version__})
        if instance:
            result["instructions"] = "Use your assigned agent_id for Prover tools: " + instance["agent_id"]
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        if instance:
            exploration_enabled = False
        elif exploration_enabled is None:
            exploration_enabled = service.exploration_discovery(role, member_id)
        names = tools_for_role(discovery_role(role, research_session.get(), handoff_only.get()),
                               allow_agent_approve_replan, exploration_enabled,
                               role != "planner" or member_id is None or service.planner_can_create_tasks)
        result = {"tools": [tool_definition(name) for name in names]}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in DESCRIPTIONS or not isinstance(args, dict):
            return error(rpc_id, -32602, "Unknown tool or invalid arguments")
        if instance and name not in PROVER_TOOLS:
            return error(rpc_id, -32003, "instance credential restricted to Prover tools")
        scope = research_session.get()
        if handoff_only.get() and name != "list_exploration" and (name != "publish_exploration" or args.get("category") != "handoff"
                                   or args.get("epoch") != scope[1]):
            return error(rpc_id, -32003, "former lease permits only reading its decisions and final handoff")
        if scope and (name not in SCOPED_TOOLS or args.get("work_id") != scope[0]):
            return error(rpc_id, -32003, "delegated credential restricted to its work item")
        approval = name == "apply_exploration_candidate" and args.get("epoch") is None
        if scope and approval:
            return error(rpc_id, -32003, "delegated execution requires its lease epoch")
        if allow_planner_adopt is None:
            allow_planner_adopt = allow_agent_approve_replan
        if (name == "review_replan_proposal" and not allow_agent_approve_replan) or (approval and not allow_planner_adopt):
            return error(rpc_id, -32003, f"{name} requires human approval via Web Console "
                         "under the current Host approval policy")
        if (name in PLANNER_TOOLS or name in RESEARCH_PLANNER) and role not in ("planner", "admin"):
            return error(rpc_id, -32003, "planner role required")
        tool = getattr(service, name)
        if instance and "agent_id" in inspect.signature(tool).parameters:
            if args.get("agent_id", instance["agent_id"]) != instance["agent_id"]:
                return error(rpc_id, -32003, "agent_id does not match this Prover instance")
            args = {**args, "agent_id": instance["agent_id"]}
        try:
            inspect.signature(tool).bind(**args)
        except TypeError as exc:
            return error(rpc_id, -32602, str(exc))
        if "agent_id" in args:
            agent = args["agent_id"]
            if not isinstance(agent, str):
                return error(rpc_id, -32602, "agent_id must be a string")
            if member_id is not None and agent != member_id and not agent.startswith(member_id + ":"):
                return error(rpc_id, -32003, "agent_id does not belong to authenticated member")
            if member_id is not None:
                # Multi-member deployments store this suffix in nodes.claimed_by and
                # re-serve it to other agents; local and single-token callers keep the
                # legacy free-form label.
                try:
                    agent_identifier(agent)
                except ValueError as exc:
                    if not service.active_legacy_lease(args.get("node_id"), agent, args.get("lease_epoch")):
                        return error(rpc_id, -32602, str(exc))
        try:
            service.check_submission_credentials(args)
            agent = args.get("agent_id")
            member = member_id or (canonical_member(agent) if isinstance(agent, str) else None)
            if member and name != "post_note":
                record_tool_presence(service, member, role if member_id else "prover",
                                     roles if member_id else None, name)
            with authenticated_as(role, member_id, roles, agent_view=True,
                                  instance_session=instance["session_hash"] if instance else None):
                value = tool(**args)
            result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": False}
            if isinstance(value, dict) and value.get("ok") is False:
                result["isError"] = True
        except PermissionError as exc:
            return error(rpc_id, -32003, str(exc))
        except (KeyError, ValueError, TypeError, sqlite3.IntegrityError) as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    else:
        return error(rpc_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
