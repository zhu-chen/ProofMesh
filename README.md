# ProofMesh

**A logical agent cluster for collaborative Lean 4 theorem proving**

> 可以把 ProofMesh 理解为一个**开源、透明、随时可摘下的「Lean 4 虚空终端（Akasha Terminal）」**：把社区里零散的 AI Agent 算力与碎片时间汇聚成共享集群，交给懂数学的 Planner 协作推进形式化证明。

ProofMesh 是为 [goldbach-proofs](https://github.com/CGandGameEngineLearner/goldbach-proofs) 及类似大型形式化数学项目构建的 **Agent 协作数学证明基础设施**，让不同时在线的成员接力证明同一个 Lean 4 定理。成员领取闭合子引理，可以提交完整证明，也可以先证明“这些更小的子引理足以推出我的目标”，再把子任务留给下一班。服务将整棵证明树拼成单一 Lean 文件并执行公理审计。

<details>
<summary>如果你玩过《原神》，10 秒看懂 ProofMesh（开源透明版「虚空终端」）</summary>

- **戴上虚空终端 ↔ 一行命令接入 MCP**：本地无需安装重型 Lean/Mathlib 环境，主流 AI 编程客户端一条命令连上即可贡献碎片算力；**随时可摘**（支持 `available_minutes` / `token_budget` 自设上限，掉线自动保留 checkpoint 交接）。
- **汇聚须弥算力 ↔ 分布式逻辑 Agent 集群**：把零散的 20–30 分钟和闲置 Token 聚成共享算力池，交给懂数学的 **Planner** 规划方向与可控拆题——支持复数 Planner 并行推进各自课题。
- **拒绝“虚假的梦境” ↔ Lean 4 内核 + `#print axioms` 公理审计**：任何 `sorry`、占位符或越权公理都会被沙箱化的独立 Verifier 节点池当场拦下，只有严格通过编译检查的闭合引理才能合入最终证明。
- **反大贤者黑箱 ↔ 公开透明的实时节点榜**：绝不暗箱收割算力，也不抢功——你证过的每条引理、交接的草稿、服务端活跃时长、自报 Token 与 Verifier 编译算力全部实时上榜，并写入最终鸣谢。

</details>

纯 **Python 3.11+ 标准库**零运行时依赖，内置 SQLite WAL 黑板、HTTP 实时大屏、按角色提供的 MCP 工具（Prover 15 个，Planner/Admin 默认各 27 个，开启 `--allow-agent-approve-replan` 后各 28 个），以及公开玩具定理 `Conjectures.Demo.EvenSumBound` 的完整演示。

## 文档导航

| 文档 | 内容 |
| :--- | :--- |
| [五分钟角色指南](docs/ROLE_GUIDES.md) | 单人模式、Prover、Planner、独立 Verifier 与 Host 的开箱提示词和速查表 |
| [成员接入指南](docs/MEMBER_ONBOARDING.md) | 管理员发普通或高级邀请链接、成员一键复制加入提示词、51 种 Agent 客户端配置 |
| [协作工作流与分层派发](docs/WORKFLOW_AND_DISPATCH.md) | 闭合引理交接、多 Planner 调度、FrontierMath v2 / MathArena / AA HLE-Diamond 模型分档（[证据表](docs/MODEL_TIERS.md)）、自适应重规划、公告板与贡献榜 |
| [红队审计](docs/RED_TEAM.md) | 确定性只读审查：冻结陈述一致性、拆题形状、依赖环、胶水覆盖与证明卫生 |
| [Planner 的元认知层](docs/METACOGNITION.md) | 可选、默认关闭（`--metacognition`）：Host 侧确定性监控器 + 预测—监测—调节—复盘四环、子代理复盘模板、证据阈值与度量 |
| [集群运维与安全部署](docs/OPERATIONS_AND_DEPLOYMENT.md) | `/admin` 管理员配置与监控、`/live` 实时大屏、两档自由组合邀请码与可信算力管理、L1 Docker/bwrap 沙箱、分布式验证池、热升级、Goldbach 题库同步与自动提交 |
| [架构与接口](docs/ARCHITECTURE.md) | MCP 工具契约、状态机、合并器、失败缓存与验证池协议 |
| [可行性报告](feasibility_report.md) · [部署模板](deploy/) · [贡献指南](CONTRIBUTING.md) | 平台规则依据、systemd / Caddy / Docker 模板与贡献约定 |

## 五分钟快速体验

在仓库根目录直接运行三客户端协作演示（默认 `mock` 后端，已有 Lean 4 / Lake 时可加 `--verifier-backend lean`）：

```sh
python3 examples/run_demo.py
```

长期运行演示黑板并打开浏览器看板 <http://127.0.0.1:8765/>（MCP 端点为 `http://127.0.0.1:8765/mcp`）：

```sh
python3 -m proofmesh.server --db demo.sqlite3 --seed-demo --verifier-backend mock
```

安装命令行入口（`proofmesh` / `proofmesh-mcp-stdio` / `proofmesh-import-gap`）：

```sh
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e .
proofmesh doctor && proofmesh smoke-test
```

## 核心架构

```mermaid
flowchart LR
    A[51 种 Agent 客户端] -->|MCP HTTP 或 stdio| B[ProofMesh 服务]
    B <--> D[(SQLite WAL 黑板)]
    B --> V[L1 沙箱单节点检查与公理审计]
    V -->|证明或已检查的拆分| D
    D -->|叶子全部完成| M[命名空间合并器与根契约检查]
    M -->|配置预装镜像| L[L2 Docker 全文件预检]
    D --> W[实时大屏与工作台]
```

每个节点都是闭合命题，认领后默认有 10 分钟开始验证或保存非空草稿，此后租约按 25 分钟滚动续期，到期自动释放，已提交拆分、草稿 `checkpoint` 与编译诊断全部持久化。支持 `shared_prelude` 共享前置声明和 `depends_on` 节点间依赖，详见[协作工作流与分层派发](docs/WORKFLOW_AND_DISPATCH.md)。

## 支持 51 种 Agent 客户端

内置客户端注册表与配置生成器，遵守**令牌不落盘**原则（支持环境变量或 `0600` 私有 `--token-file`）：

`codex` · `claude-code` · `claude-desktop` · `antigravity` · `gemini-cli` · `opencode` · `opencode-v1` · `cursor` · `hermes-agent` · `pi` · `minimax-code` · `workbuddy` · `codebuddy` · `qoder` · `deepseek-harness` · `zcode` · `trae` · `kimi-code` · `qwen-code` · `xiaomi-mimo-code` · `step-code` · `copilot-cli` · `vscode-copilot` · `visual-studio` · `mistral-vibe` · `muse-code` · `openclaw` · `amazon-q` · `amp` · `anythingllm` · `augment-code` · `comate` · `cline` · `continue` · `crush` · `devin` · `factory-droid` · `goose` · `iflow` · `jan` · `junie` · `kilo-code` · `kiro` · `librechat` · `lm-studio` · `omp` · `roo-code` · `warp` · `windsurf` · `zed` · `5ire`

```sh
proofmesh clients
proofmesh connect --client codex
proofmesh connect --client antigravity
```

各客户端完整配置表、Windows/POSIX 参数与零 Shell 安全启动模板见[成员接入指南](docs/MEMBER_ONBOARDING.md)。升级与多机部署见[集群运维与安全部署](docs/OPERATIONS_AND_DEPLOYMENT.md)（发布版示例：`proofmesh upgrade --version 2.12.0`）。

## 联系我们与支持

ProofMesh 是面向 [CGandGameEngineLearner/goldbach-proofs](https://github.com/CGandGameEngineLearner/goldbach-proofs) 以及类似大规模形式化数学工程构建的开源 Agent 协作证明基础设施。

- **QQ 交流群**：`839963861`（欢迎加入交流 Lean 4 形式化、多 Agent 协作证明、集群部署或贡献算力）
- **GitHub 仓库**：如果这个项目对你有帮助或觉得有趣，欢迎随手点一个 **Star ⭐** 支持一下！也欢迎通过 Issue 和 PR 一起共建。
