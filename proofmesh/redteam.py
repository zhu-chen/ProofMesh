"""Deterministic red-team audit for decomposition shape and proof hygiene.

The red team never re-proves anything: Lean remains the authority on proof
validity.  This module audits what the kernel cannot see:

- statement fidelity between the frozen task statement and the root node;
- split shape: duplicate or self-similar children, single-child splits,
  missing glue, children the glue never uses;
- dependency references and cycles between siblings;
- hygiene of stored proof text (``sorry``, ``axiom``, ``opaque``,
  ``unsafe``, ``native_decide`` and friends) in verified bodies and glue.

Findings are deterministic and reproducible; the report is read-only and
never changes the proof tree.  ``high`` findings are hard invariants, the
rest are advisory for a planner or reviewer.
"""

from __future__ import annotations

import json
import re
import time

POLICY = ("Red team is a hard gate for structural invariants and advisory for "
          "judgment: it audits what Lean does not see and never replaces Lean.")

SEVERITY_RANK = {"info": 0, "warn": 1, "high": 2}

_BLOCK_COMMENT = re.compile(r"/-.*?-/", re.S)
_LINE_COMMENT = re.compile(r"--[^\n]*")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_FORBIDDEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:sorry|admit|axiom|opaque|unsafe|native_decide|implemented_by|extern)"
    r"(?![A-Za-z0-9_])")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CLOSED_STATES = ("DECOMPOSED", "NEEDS_REPLAN")


def _finding(code, severity, node_id, detail, action):
    return {"code": code, "severity": severity, "node_id": node_id, "detail": detail,
            "suggested_action": action}


def _clean(source):
    """Strip comments and string literals so hygiene hits are real code."""
    if not isinstance(source, str):
        return ""
    text = _BLOCK_COMMENT.sub(" ", source)
    text = _LINE_COMMENT.sub(" ", text)
    return _STRING.sub('""', text)


def _norm(statement):
    return " ".join(str(statement or "").split())


def _hygiene(source, node_id, where):
    hits = sorted(set(_FORBIDDEN.findall(_clean(source))))
    if not hits:
        return []
    return [_finding("PROOF_HYGIENE", "high", node_id,
                     f"{where} 含有不允许的构造：{', '.join(hits)}",
                     "移除 sorry/admit/axiom/opaque/unsafe/native_decide 等后重新提交严格证明")]


def _depends_list(raw):
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError("depends_on is not valid JSON") from exc
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("depends_on must be a list of node IDs")
    return raw


def _dependency_findings(entries):
    """entries: iterable of (node_id, depends_on list) for one task or split."""
    findings = []
    ids = {node_id for node_id, _ in entries}
    graph = {node_id: [dep for dep in deps if dep in ids] for node_id, deps in entries}
    for node_id, deps in entries:
        for dep in deps:
            if dep not in ids:
                findings.append(_finding("DEPENDS_ON_MISSING", "high", node_id,
                                         f"depends_on 引用了不存在的节点 {dep}",
                                         "修正依赖引用或删除该条目"))
            elif dep == node_id:
                findings.append(_finding("DEPENDS_ON_CYCLE", "high", node_id,
                                         "节点依赖自身", "删除自依赖"))
    color = {}

    def visit(node, stack):
        state = color.get(node, 0)
        if state == 1:
            findings.append(_finding("DEPENDS_ON_CYCLE", "high", node,
                                     "depends_on 形成循环：" + " -> ".join([*stack, node]),
                                     "打破循环，改为真正的先后依赖"))
            return
        if state == 2:
            return
        color[node] = 1
        for dep in graph.get(node, []):
            visit(dep, [*stack, node])
        color[node] = 2

    for node in list(graph):
        visit(node, [])
    return findings


def _split_findings(parent_statement, children, glue_proof, node_id):
    """Audit one parent's children and glue; children are dicts with node_id/statement."""
    findings = []
    if not children:
        return findings
    seen = {}
    for child in children:
        key = _norm(child.get("statement"))
        if key in seen:
            findings.append(_finding("DUPLICATE_CHILD", "warn", child.get("node_id"),
                                     f"与 {seen[key]} 的陈述完全相同", "删除重复子引理或合并为一个"))
        else:
            seen[key] = child.get("node_id")
        if key and key == _norm(parent_statement):
            findings.append(_finding("CHILD_EQUALS_PARENT", "high", child.get("node_id"),
                                     "子引理陈述与父命题相同（没有缩小目标）",
                                     "改写成真正更小的子命题"))
    if len(children) == 1:
        findings.append(_finding("SINGLE_CHILD_SPLIT", "warn", node_id,
                                 "分解只有一个子节点，通常没有缩小目标",
                                 "拆成 2–8 个闭合子引理，或直接证明该节点"))
    glue = _clean(glue_proof or "")
    if not glue.strip():
        findings.append(_finding("GLUE_MISSING", "high", node_id,
                                 "分解节点没有胶水证明", "补充 glue_proof 并重新校验"))
        return findings
    tokens = set(_TOKEN.findall(glue))
    for child in children:
        child_id = child.get("node_id")
        if child_id not in tokens:
            findings.append(_finding("GLUE_UNUSED_CHILD", "warn", node_id,
                                     f"胶水证明没有引用子节点 {child_id}",
                                     "确认胶水确实使用该子引理，或删除无用子节点"))
    return findings


def _report(task_id, scope, findings, nodes, extra=None):
    counts = {"info": 0, "warn": 0, "high": 0}
    for finding in findings:
        counts[finding["severity"]] += 1
    highest = max((finding["severity"] for finding in findings),
                  key=SEVERITY_RANK.get, default=None)
    report = {
        "task_id": task_id, "generated_at": time.time(), "policy": POLICY,
        "scope": scope, "summary": {
            "nodes": nodes, "findings": len(findings), "by_severity": counts,
            "highest_severity": highest or "none", "ok": counts["high"] == 0,
        },
        "findings": findings,
    }
    if extra:
        report.update(extra)
    return report


def _normalize_specs(child_specs):
    if not isinstance(child_specs, list) or not 1 <= len(child_specs) <= 8:
        raise ValueError("child_specs must contain 1-8 items")
    specs = []
    for item in child_specs:
        if not isinstance(item, dict):
            raise ValueError("each child spec must be an object")
        node_id, statement = item.get("node_id"), item.get("statement")
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("child spec needs a node_id")
        if not isinstance(statement, str) or not statement.strip():
            raise ValueError(f"child {node_id} needs a statement")
        deps = _depends_list(item.get("depends_on", []))
        specs.append({"node_id": node_id, "statement": statement, "depends_on": deps})
    return specs


def audit_task(conn, task_id, node_id=None, child_specs=None, glue_proof=""):
    """Audit a stored task tree, or a proposed decomposition for ``node_id``."""
    row = conn.execute("SELECT task_id, frozen_statement, shared_prelude FROM tasks WHERE task_id=?",
                       (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    task = dict(row)
    if child_specs is not None:
        return _audit_proposed(conn, task, node_id, child_specs, glue_proof)
    return _audit_stored(conn, task)


def _audit_proposed(conn, task, node_id, child_specs, glue_proof):
    parent_id = node_id or _root_id(conn, task["task_id"])
    if parent_id is None:
        raise KeyError(task["task_id"])
    parent = conn.execute("SELECT node_id, statement FROM nodes WHERE node_id=? AND task_id=?",
                          (parent_id, task["task_id"])).fetchone()
    if parent is None:
        raise KeyError(parent_id)
    specs = _normalize_specs(child_specs)
    findings = []
    findings += _split_findings(parent["statement"], specs, glue_proof, parent["node_id"])
    findings += _dependency_findings([(spec["node_id"], spec["depends_on"]) for spec in specs])
    findings += _hygiene(glue_proof, parent["node_id"], "胶水证明")
    return _report(task["task_id"], "proposed", findings, len(specs),
                   extra={"parent_node_id": parent["node_id"]})


def _root_id(conn, task_id):
    row = conn.execute("SELECT node_id FROM nodes WHERE task_id=? AND parent_node_id IS NULL",
                       (task_id,)).fetchone()
    return row["node_id"] if row else None


def _audit_stored(conn, task):
    rows = [dict(row) for row in conn.execute(
        """SELECT node_id,parent_node_id,statement,status,glue_proof,verified_body,depends_on
           FROM nodes WHERE task_id=? ORDER BY node_id""", (task["task_id"],))]
    findings = []
    roots = [row for row in rows if row["parent_node_id"] is None]
    if not roots:
        findings.append(_finding("ROOT_MISSING", "high", None, "任务没有根节点", "重建任务或修复节点表"))
    elif len(roots) > 1:
        findings.append(_finding("ROOT_COUNT", "high", None,
                                 f"任务有 {len(roots)} 个根节点", "保证只有一个根节点"))
    if roots:
        root = roots[0]
        if _norm(root["statement"]) != _norm(task["frozen_statement"]):
            findings.append(_finding("STATEMENT_MISMATCH", "high", root["node_id"],
                                     "根节点陈述与冻结原题不一致",
                                     "恢复冻结陈述，或说明为何需要重新冻结"))
    ids = {row["node_id"] for row in rows}
    by_parent = {}
    for row in rows:
        if not _norm(row["statement"]):
            findings.append(_finding("EMPTY_STATEMENT", "high", row["node_id"],
                                     "节点陈述为空", "补全陈述并重新校验"))
        if row["parent_node_id"] is not None and row["parent_node_id"] not in ids:
            findings.append(_finding("ORPHAN_NODE", "high", row["node_id"],
                                     f"父节点 {row['parent_node_id']} 不存在", "修复父子关系或删除孤立节点"))
        findings += _hygiene(row["glue_proof"], row["node_id"], "胶水证明")
        findings += _hygiene(row["verified_body"], row["node_id"], "已验证证明")
        by_parent.setdefault(row["parent_node_id"], []).append(row)
    findings += _hygiene(task.get("shared_prelude"), None, "共享前置代码")
    for parent_id, children in by_parent.items():
        if parent_id is None:
            continue
        parent = next((row for row in rows if row["node_id"] == parent_id), None)
        if parent is None:
            continue
        findings += _split_findings(parent["statement"], children, parent["glue_proof"], parent_id)
        if parent["status"] not in _CLOSED_STATES:
            findings.append(_finding("SPLIT_STATE", "info", parent_id,
                                     f"有子节点的节点状态是 {parent['status']}",
                                     "确认节点已完成分解（DECOMPOSED）或标记重拆（NEEDS_REPLAN）"))
    findings += _dependency_findings(
        [(row["node_id"], _depends_list(row["depends_on"])) for row in rows])
    return _report(task["task_id"], "task", findings, len(rows))
