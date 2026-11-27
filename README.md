# Personal AI OS

[中文](#zh) · [English](#en) · [架构图 / Architecture](#architecture) · [本地试跑 / Getting started](#start)

<a id="zh"></a>

## 中文

Personal AI OS 是一个运行在 Linux 上的本地多智能体任务控制器。你可以用一条请求分配角色、指定可用资源，并约定怎样核对结果。

- 使用**浏览器操作（Browser Use）**时，操作员可以在 Chromium 中打开项目授权的网页，填写表单，再通过页面快照核对填写结果。
- 使用**桌面操作（Computer Use）**时，操作员可以在隔离的 Linux 桌面打开文本编辑器，点击编辑区、输入中文，并保留操作前后的截图供复核。
- 处理**编程与审核**任务时，可以让 Codex 修复一个 Python 函数，交给 Claude 审核补丁，再由控制器运行项目的原始回归测试。

### 一次任务怎样运行

1. **提交与规划。** 从 `tools.team` 提交目标，可给每个角色指定 Worker 和允许的模型，也可让 Hermes 通过受限的模型上下文协议（MCP）查询可用 Worker 并提交计划。控制器按用户、项目和请求绑定任务，检查角色能力、数据权限和预算。
2. **调度与执行。** 调度器领取任务租约并锁定所需资源，LangGraph 按依赖推进各阶段。Codex、Claude 和 Gemini 通过各自的 CLI 工作。每个 Worker 使用专用 HOME，每个协作阶段使用独立 Git 副本。获授权的操作员可使用 Playwright MCP 驱动 Chromium，或在私有 Xvfb/XFCE 桌面上截图、点击和输入。
3. **验证与恢复。** 控制器保存 Worker 输出和补丁，在独立 Git worktree 中复跑工程任务的原始测试，并在读取完成结果时重新核对成果哈希。MongoDB 保存检查点、租约、角色消息和版本化项目记忆。重启后可用同一请求 ID 查询或恢复进度；执行结果不明的阶段会暂停，等待核对。

**协作模式**包括单 Worker（Single）、按顺序交接（Pipeline）、独立并行后汇总（Parallel）、交叉质疑与仲裁（Debate），以及有轮数上限的审核与修复（Review & Repair）。例如，修复模式要求审核和 QA 均通过，达到轮数上限仍有问题时返回 `changes_required`。

**当前进度。** 已完成至第 48 步的本地验收。测试使用实际安装的 CLI、Chromium 和临时认证 MongoDB，模型响应来自本机模拟服务或脚本化 Worker。第 49–52 步涵盖审批与账号发布、Web/API 与 Telegram、服务运维，以及常驻数据库和真实外部账号接入。[实施排期](doc/Personal_AI_OS_Implementation_v1.4.md#delivery-plan)

<a id="en"></a>

## English

Personal AI OS is a local multi-agent task controller for Linux. In one request, you can assign roles, specify which resources workers may use, and define how to check the result.

- **Browser Use.** An operator opens a project-approved page in Chromium, fills out a form, and checks the entered values against a page snapshot.
- **Computer Use.** On an isolated Linux desktop, an operator opens a text editor, clicks into the document, and types Chinese text. Before-and-after screenshots let a reviewer check what appeared on screen.
- **Coding and review.** Codex fixes a Python function, Claude reviews the patch, and the controller runs the project's original regression test.

### How a task runs

1. **Submit and plan.** Submit an objective through `tools.team`. You can assign a worker and an allowed model to each role, or have Hermes discover eligible workers and submit a plan through a restricted Model Context Protocol (MCP) gateway. The controller binds the task to its user, project, and request, then checks capabilities, data permissions, and budgets.
2. **Schedule and execute.** The scheduler claims a lease and reserves the required resources. LangGraph runs stages in dependency order. Codex, Claude, and Gemini use their native CLIs. Each worker has a dedicated home directory, and each collaboration stage gets its own Git clone. An authorized operator can drive Chromium through Playwright MCP or use screenshots, mouse, and keyboard on a private Xvfb/XFCE desktop.
3. **Verify and recover.** The controller saves worker output and patches, runs the original engineering tests in a separate Git worktree, and rechecks artifact hashes whenever a completed result is read. MongoDB stores checkpoints, leases, role messages, and versioned project memory. The same request ID can retrieve or resume a run after restart. A stage with an uncertain outcome pauses for reconciliation.

**Collaboration modes** include Single for one worker, Pipeline for ordered handoffs, Parallel for independent work followed by aggregation, Debate for competing analyses and arbitration, and Review & Repair for bounded revision cycles. A repair must pass both review and QA. Exhausting its rounds returns `changes_required`.

**Project status.** Local acceptance is complete through step 48. Tests use installed CLIs, Chromium, and a temporary authenticated MongoDB instance, with model responses supplied by loopback services or scripted workers. Steps 49–52 cover approvals and account publishing, Web/API and Telegram interfaces, service operations, and integration with a persistent database and live external accounts. [Implementation roadmap (Chinese)](doc/Personal_AI_OS_Implementation_v1.4.md#delivery-plan)

<a id="architecture"></a>

## 架构图 / Architecture

```mermaid
flowchart TD
    CLI["本地终端 / Local CLI"] --> Controller["任务控制器 / Task controller"]
    CLI --> Hermes["Hermes · 可选规划 / Optional planner"]
    Hermes -->|MCP| Controller
    Controller --> Scheduler["调度器 / Scheduler"]
    Scheduler --> Graph["LangGraph"]
    Graph --> Workers["Codex · Claude · Gemini"]
    Workers -->|Operator MCP| GUI["Chromium / Xvfb desktop"]
    Workers --> Verify["控制器验证 / Controller verification"]
    GUI -->|Tool receipts| Verify
    Graph <--> DB[("MongoDB")]
    Scheduler <--> DB
    Verify --> Artifacts["本地成果 / Local artifacts"]
    Verify --> DB
```

| 组件 / Component | 源码 / Source |
| --- | --- |
| 任务入口与 Hermes 网关 / Task entry and Hermes gateway | [tools/team.py](tools/team.py) · [tools/team_gateway.py](tools/team_gateway.py) |
| 能力注册与模型预算 / Worker registry and model budgets | [core/agent_registry.py](core/agent_registry.py) · [core/model_manager.py](core/model_manager.py) |
| 调度、工作流与项目记忆 / Scheduling, workflows, and project memory | [workflows/scheduling.py](workflows/scheduling.py) · [workflows/collaboration.py](workflows/collaboration.py) · [workflows/team_store.py](workflows/team_store.py) |
| CLI 隔离、浏览器与桌面 / CLI isolation, browser, and desktop | [workers/native_runtime.py](workers/native_runtime.py) · [tools/browser/](tools/browser/) · [tools/computer_use/](tools/computer_use/) |

[架构与协议设计 / Technical reference (Chinese)](doc/Personal_AI_OS_Technical_Reference.md)

<a id="start"></a>

## 本地试跑 / Getting started

在 Linux 仓库根目录，用 Python 3.10 创建项目环境，安装锁定依赖，查看入口并运行单元测试。

From the repository root on Linux, create the project environment with Python 3.10, install the pinned dependencies, inspect the CLI, and run the unit tests.

```bash
python3.10 -m venv .venv
.venv/bin/python -m pip install -r requirements-recovery.lock -r requirements-gateway.lock
.venv/bin/python -B -m tools.team --help
.venv/bin/python -B -m unittest discover
```

运行实际任务时，先安装所选 Worker CLI、Git 和 Bubblewrap，配置项目文件、Worker 专用 HOME 及带数据库名的认证连接 `AIOS_MONGO_URI`。实施手册中的 `demo` 示例可直接沿用，依次运行 `submit`、`run`、`result` 查看成果。[控制器配置](doc/Personal_AI_OS_Implementation_v1.4.md#local-controller) · [团队策略示例](config/team.example.json) · [完整任务示例](doc/Personal_AI_OS_Implementation_v1.4.md#local-team)

To run a task, install the selected worker CLI, Git, and Bubblewrap. Configure the project files, dedicated worker homes, and an authenticated `AIOS_MONGO_URI` that includes the database name. The guide's `demo` project shows how to submit a task, run it, and retrieve its verified result with `submit`, `run`, and `result`. [Controller setup (Chinese)](doc/Personal_AI_OS_Implementation_v1.4.md#local-controller) · [Example team policy](config/team.example.json) · [Worked example (Chinese)](doc/Personal_AI_OS_Implementation_v1.4.md#local-team)
