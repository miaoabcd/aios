# Personal AI OS

[中文](#zh) · [English](#en) · [架构图 / Architecture](#architecture) · [本地试跑 / Getting started](#start)

<a id="zh"></a>

## 中文

Personal AI OS 是一个运行在 Linux 上的本地多智能体任务控制器。你可以用一条请求分配角色、指定可用资源，并约定怎样核对结果。

- **浏览器操作（Browser Use）**让智能体直接使用 Linux 上的 Chromium，在项目授权的网站和 Web 应用里完成任务。例如，它可以在报表页面选择日期范围、查询数据，再点击下载按钮取得报表。
- **虚拟桌面操作（Computer Use）**让智能体使用隔离的 Linux 图形桌面，交互方式与人在 Windows 或 macOS 上使用桌面应用相似。智能体通过截图观察界面，用鼠标和键盘操作任务获准使用的 Linux 应用，例如从菜单打开文档、编辑内容，再通过保存对话框选择文件名。
- 处理**编程与审核**任务时，可以让 Codex 修复一个 Python 函数，交给 Claude 审核补丁，再由控制器运行项目的原始回归测试。

### 一次任务怎样运行

1. **提交与规划。** 本地终端、Web 控制台、API 和 Telegram 是系统设计中的四种任务入口。使用终端时，可通过 `tools.team` 指定角色、Worker 和模型，也可让 Hermes 通过受限的模型上下文协议（MCP）查询可用 Worker 并提交计划。各入口共用任务控制器，由它核对用户、项目、角色权限和预算。
2. **调度与执行。** 调度器领取任务租约并锁定所需资源，LangGraph 按依赖推进各阶段。Codex、Claude 和 Gemini 通过各自的 CLI 工作。每个 Worker 使用专用 HOME，每个协作阶段使用独立 Git 副本。执行图形界面任务时，控制器为承担操作员角色的智能体分配浏览器或虚拟桌面。浏览器由 Playwright MCP 驱动，桌面由 Xvfb 和 XFCE 提供。
3. **验证与恢复。** 控制器保存 Worker 输出和补丁，在独立 Git worktree 中复跑工程任务的原始测试，并在读取完成结果时重新核对成果哈希。MongoDB 保存检查点、租约、角色消息和版本化项目记忆。重启后可用同一请求 ID 查询或恢复进度；执行结果不明的阶段会暂停，等待核对。

**协作模式**包括单 Worker（Single）、按顺序交接（Pipeline）、独立并行后汇总（Parallel）、交叉质疑与仲裁（Debate），以及有轮数上限的审核与修复（Review & Repair）。例如，修复模式要求审核和 QA 均通过，达到轮数上限仍有问题时返回 `changes_required`。

**人工审批与发布。** 以发布一篇帖子为例，Worker 起草内容，审核者检查草稿，你确认发布账号、正文和附件。审批绑定这份草稿的具体版本，修改内容后需要重新确认。获准后，平台适配器执行发布并记录回执。[账号与发布设计](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

<a id="en"></a>

## English

Personal AI OS is a local multi-agent task controller for Linux. In one request, you can assign roles, specify which resources workers may use, and define how to check the result.

- **Browser Use.** An agent uses Chromium on Linux to carry out tasks on websites and web apps authorized for the project. For example, it can select a date range on a reporting page, run a query, and download the report.
- **Computer Use.** An agent operates an isolated Linux virtual desktop much as a person uses desktop apps on Windows or macOS. It observes the screen through screenshots and uses the mouse and keyboard in Linux apps authorized for the task. For example, it can open a document from a menu, edit it, and choose a filename in the Save dialog.
- **Coding and review.** Codex fixes a Python function, Claude reviews the patch, and the controller runs the project's original regression test.

### How a task runs

1. **Submit and plan.** The local CLI, web dashboard, API, and Telegram are the four task interfaces in the system design. From the CLI, use `tools.team` to assign roles, workers, and models, or ask Hermes to discover eligible workers and submit a plan through a restricted Model Context Protocol (MCP) gateway. All four interfaces share a controller that checks the user, project, role permissions, and budget.
2. **Schedule and execute.** The scheduler claims a lease and reserves the required resources. LangGraph runs stages in dependency order. Codex, Claude, and Gemini use their native CLIs. Each worker has a dedicated home directory, and each collaboration stage gets its own Git clone. For GUI tasks, the controller assigns a browser or virtual desktop to the agent in the operator role. Playwright MCP drives the browser, while Xvfb and XFCE provide the desktop.
3. **Verify and recover.** The controller saves worker output and patches, runs the original engineering tests in a separate Git worktree, and rechecks artifact hashes whenever a completed result is read. MongoDB stores checkpoints, leases, role messages, and versioned project memory. The same request ID can retrieve or resume a run after restart. A stage with an uncertain outcome pauses for reconciliation.

**Collaboration modes** include Single for one worker, Pipeline for ordered handoffs, Parallel for independent work followed by aggregation, Debate for competing analyses and arbitration, and Review & Repair for bounded revision cycles. A repair must pass both review and QA. Exhausting its rounds returns `changes_required`.

**Human approval and publishing.** To publish a post, a worker drafts the content, a reviewer checks it, and you confirm the account, text, and attachments. Approval covers that specific revision. Editing the post requires fresh approval. Once approved, the platform adapter publishes it and records the receipt. [Account and publishing design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

<a id="architecture"></a>

## 架构图 / Architecture

```mermaid
flowchart TD
    CLI["本地终端 / Local CLI"] --> Controller["任务控制器 / Task controller"]
    Channels["Web Dashboard / API / Telegram"] --> Controller
    CLI --> Hermes["Hermes · 可选规划 / Optional planner"]
    Hermes -->|MCP| Controller
    Controller --> Scheduler["调度器 / Scheduler"]
    Scheduler --> Graph["LangGraph"]
    Graph --> Workers["Codex · Claude · Gemini"]
    Graph -->|草稿 / Draft| Approval["人工审批 / Human approval"]
    Approval -->|已批准版本 / Approved revision| Publish["平台适配器 / Platform adapter"]
    Publish -->|发布回执 / Receipt| DB
    Workers -->|Browser MCP| Browser["Chromium · Web apps"]
    Workers -->|Desktop MCP| Desktop["Xvfb / XFCE · Linux apps"]
    Workers --> Verify["控制器验证 / Controller verification"]
    Browser -->|Tool receipts| Verify
    Desktop -->|Tool receipts| Verify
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
