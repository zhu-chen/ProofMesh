# 红队审计（Red Team）

红队审计是一个**确定性的、只读的**审查层：它不重新证明任何东西——Lean 仍然是证明正确性的唯一权威——它审的是 Lean 看不到的东西：

- 冻结原题与根节点陈述是否一致（有没有偷换命题）；
- 拆题形状是否合理：重复子引理、子引理等于父命题、单子节点拆分、缺胶水、胶水没用到某个子节点；
- `depends_on` 是否引用不存在的节点、是否成环；
- 已存证明文本（`verified_body`、`glue_proof`、`shared_prelude`）里是否夹带 `sorry` / `admit` / `axiom` / `opaque` / `unsafe` / `native_decide` / `implemented_by` / `extern`。

报告只读，不改变证明树。`high` 是硬性不变式，其余是给 Planner / 审查者的建议。

## 入口

- MCP：`run_red_team_audit(task_id, node_id=None, child_specs=None, glue_proof="")`（Planner/Admin）。
  - 只传 `task_id`：审计已存证明树；
  - 传 `node_id` + `child_specs` + `glue_proof`：在**不写树**的前提下审计一个拟议拆解。
- CLI：`proofmesh red-team --db team.sqlite3 <task_id> [--json]`。
- REST：`GET /api/tasks/<task_id>/red-team`（Planner/Admin）。

## 报告

```json
{
  "task_id": "even_sum_bound",
  "scope": "task",
  "policy": "Red team is a hard gate for structural invariants ...",
  "summary": {"nodes": 3, "findings": 1, "by_severity": {"info": 0, "warn": 0, "high": 1},
              "highest_severity": "high", "ok": false},
  "findings": [
    {"code": "STATEMENT_MISMATCH", "severity": "high", "node_id": "demo_root",
     "detail": "根节点陈述与冻结原题不一致",
     "suggested_action": "恢复冻结陈述，或说明为何需要重新冻结"}
  ]
}
```

## 检查项

| code | 级别 | 含义 |
| :--- | :--- | :--- |
| `ROOT_MISSING` / `ROOT_COUNT` | high | 没有根节点 / 根节点不唯一 |
| `STATEMENT_MISMATCH` | high | 根节点陈述与 `frozen_statement` 不一致 |
| `EMPTY_STATEMENT` | high | 节点陈述为空 |
| `ORPHAN_NODE` | high | 父节点不存在 |
| `DUPLICATE_CHILD` | warn | 兄弟子引理陈述完全相同 |
| `CHILD_EQUALS_PARENT` | high | 子引理与父命题相同（没有缩小目标） |
| `SINGLE_CHILD_SPLIT` | warn | 只有一个子节点的拆分 |
| `GLUE_MISSING` | high | 分解节点没有胶水证明 |
| `GLUE_UNUSED_CHILD` | warn | 胶水证明没有引用某个子节点 |
| `DEPENDS_ON_MISSING` | high | `depends_on` 引用了不存在的节点 |
| `DEPENDS_ON_CYCLE` | high | `depends_on` 成环或自依赖 |
| `PROOF_HYGIENE` | high | 已存证明文本含禁止构造（`sorry`/`axiom`/…） |
| `SPLIT_STATE` | info | 有子节点的节点状态不是 `DECOMPOSED`/`NEEDS_REPLAN` |

## 与 Lean、Planner 的分工

| 层 | 谁负责 |
| :--- | :--- |
| 证明在 kernel 层是否正确 | Lean（编译 + 验证器） |
| 形式化是否忠实、拆题是否合理、有没有夹带公理 | 红队审计（硬门 + 建议） |
| 是否采纳、是否重拆、是否合并 | Planner / 负责人 |

红队**不是裁判**：它给出可复现的证据与建议动作；`high` 项应在合并前修复，其余由 Planner 结合上下文裁决。

## 边界

- 确定性检查不判断"数学上是否优雅/是否最优拆法"，这需要人工或 LLM 评审；
- `GLUE_UNUSED_CHILD` 依赖"子节点 ID 作为假设名出现在胶水里"的命名约定，改写风格可能产生误报；
- 审计不会自动修复任何东西，也不会阻断普通认领与提交（是否把 `high` 变成合并硬门由 Host 策略决定）。
