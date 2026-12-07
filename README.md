# Personal AI OS

[中文](#zh) · [English](#en) · [架构图 / Architecture](#architecture) · [本地运行 / Getting started](#start)

<a id="zh"></a>

## 中文

Personal AI OS 把一台 Linux 主机变成可以通过 **Telegram** 指挥的多智能体工作站。你在私聊中交代目标，由不同角色操作网页、使用桌面软件、研究资料或编写代码。你可以在同一会话里查看任务进展、审批具体动作并收到成果，也可以打开 Web 控制台查看任务时间线或接管桌面。每项成果都能追溯到产生它的任务、Worker 和执行记录。

### 用 Telegram 管理任务

例如，你可以在手机上交代“从项目报表站点下载上月报表，整理三项主要变化”，再用 `/tasks` 查看任务，或用 `/screenshot` 查看任务获准访问的桌面。

修复代码时，可在授权私聊中发送 `/fix 修复减法函数处理负数时的错误`。网关核对 Telegram 用户和项目，将消息绑定到一个请求。Telegram 重投同一条消息时，控制器沿用原请求。你先收到受理状态，随后可以查询执行情况，或用 `/stop <run_id>` 停止这次运行。补丁、原始测试结果和审核意见通过校验后，以附件发回原私聊。如果 Worker 不可用或校验失败，回复会说明任务停在哪里。

| 在 Telegram 中要做的事 | 私聊命令 |
| --- | --- |
| 查看私聊命令和用法 | `/help`（首次使用时，`/start` 也会打开帮助） |
| 选择项目、Worker、角色和协作模式 | `/projects`、`/use <project_id>`、`/agents`、`/agent <Worker> [角色]`、`/mode <模式>` |
| 管理项目的网站与桌面应用权限（管理员） | `/permissions`、`/permissions allow <资源> <值>`、`/permissions deny <资源> <值>` |
| 查看任务、现场和成果 | `/tasks`、`/status <task_id>`、`/logs <task_id>`、`/screenshot`、`/result <task_id>` |
| 查看并决定一项待审批动作 | `/approvals`、`/approval <引用>`、`/approve <引用>`、`/reject <引用>` |
| 干预执行 | `/pause <task_id>`、`/resume <task_id>`、`/stop <task_id>`。管理员可用 `/stopall` 全局急停 |

用 `/new <项目名>` 或控制台的「创建项目」会在部署用户的 `~/work/agentWorks/` 下新建独立目录。`workspace/` 存放项目文件和 Git 仓库，`artifacts/` 存放任务产物和执行日志。创建回执显示实际目录。

Telegram 按用户 ID 白名单接受私聊。Web 控制台显示项目、任务时间线、桌面、审批队列及模型用量。管理员可配置 Hermes 的主备规划模型，为各项目选择 Worker 和模型，并管理允许访问的网站和桌面应用。项目的每日调用、每日事件和磁盘限额默认不限。FastAPI 和本地 CLI 也可提交任务和取回结果，各入口执行相同的项目权限。[交互与命令设计](doc/Personal_AI_OS_Technical_Reference.md#ref-8)

### 智能体能做什么

- **Browser Use（浏览器操作）**让智能体在 Linux 上使用 Chromium，通过 Playwright MCP 访问项目授权的网站和 Web 应用。例如，在报表页面选择日期范围、查询数据并下载报表。Worker 根据任务决定需要访问的网站。首次访问未列入白名单的公开 HTTPS 来源时，任务暂停。任务发起人或管理员可通过 Telegram 或控制台批准，原任务随后继续。同一项目浏览器以后访问该来源时可直接使用，管理员可随时撤销。页面快照和工具回执可供复核，各项目的浏览器配置相互隔离。
- **Computer Use（虚拟桌面操作）**让智能体在隔离的 Xvfb/XFCE 桌面上看屏幕、操作鼠标和键盘。交互方式与人在 Windows 或 macOS 上使用图形软件相似，具体应用由 Linux 环境和任务授权决定。它可以通过菜单打开文档、编辑并保存。需要人处理对话框时，你可以通过 VNC 或 noVNC 接管，接管期间由你独占输入。
- **研究、编程与审核。** 两名智能体可以分别分析资料、交换质疑，并在汇总中保留分歧。工程任务可以指定 Codex 实现、Claude 审核、QA 验收。控制器冻结补丁，在独立 Git worktree 中运行项目的原始测试，把结论与对应的代码版本一并保存。
- **外部账号与发布。** 智能体按指定账号和内容风格起草帖子。你核对账号、正文和附件后，批准这个具体版本。账号凭证存放在加密凭证库，由相应的网站或 API 适配器使用。需要发布到 X 时，可选用官方 API 适配器。改稿需要重新审批，发布后保存平台回执。若提交结果不明，先与平台记录核对，再决定后续动作。[账号与发布设计](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

### 任务怎样执行和恢复

1. **规划与委派。** Hermes 通过受限的模型上下文协议（MCP）查询可用 Worker 并提交结构化计划。控制器检查角色能力、数据权限、模型健康、并发和共享配额。每个请求都能指定角色、Worker 和允许的模型。备用模型须经策略授权。Hermes 离线时，已批准的确定性流程仍可执行，需要新决策的任务会等待。
2. **协作与隔离。** LangGraph 按任务选择 Single（单人）、Pipeline（顺序交接）、Parallel（独立并行后汇总）、Debate（交叉质疑与仲裁）、Review & Repair（限轮修复）或 Study（综合研究与交付）。选择 `/mode study` 后可一次提交完整目标，例如比较三家供应商并写出采购建议。两名 Worker 分头工作，报告通过审核和 QA 后按原任务 ID 交付。调度器按依赖和优先级分派任务，通过租约独占所需桌面或浏览器。达到项目限额时可查看原因，额度恢复后可继续任务。Codex、Claude、Gemini 使用各自的原生 CLI 和专用 HOME。Worker 在独立副本中工作，通过持久消息交接证据。
3. **记忆与交付。** MongoDB 保存检查点、租约、消息和版本化项目记忆。需求、设计决策、风险和验收条件可供后续任务使用。补丁、测试日志与截图保存在项目成果目录。控制器对照执行记录核验成果哈希，再向请求者交付。
4. **人工控制与恢复。** 暂停在安全检查点生效。重启后可按原运行 ID 继续，执行结果不明时先核对。运维设计包括 systemd 服务、独立于模型的全局急停，以及数据库、配置和成果的备份恢复。急停标记跨重启保留，由管理员明确恢复调度。[运行与恢复设计](doc/Personal_AI_OS_Technical_Reference.md#ref-9)

<a id="en"></a>

## English

Personal AI OS turns a Linux host into a multi-agent workstation you can direct from **Telegram**. Send a goal in a private chat and assign agents to operate websites, use desktop software, research a question, or change code. The same chat carries task updates, approval requests, and results. The web dashboard offers a task timeline and desktop takeover. Each deliverable is tied to the task, worker, and execution record that produced it.

### Managing work from Telegram

From your phone, for example, you can ask the team to download last month’s report from a project website and summarize the three largest changes. Use `/tasks` to check the job or `/screenshot` to inspect a desktop you are authorized to view.

For a coding task, send `/fix Correct the subtraction function for negative inputs` in an authorized private chat. The gateway checks the Telegram user and project and binds the message to one request. If Telegram delivers the same message again, the controller reuses the request. You receive an acknowledgment, can check progress, and can stop that run with `/stop <run_id>`. Once verified, the patch, original test results, and review are returned as an attachment to the originating chat. If a worker is unavailable or verification fails, the reply identifies the blocker.

| What you want to do in Telegram | Private-chat commands |
| --- | --- |
| See private-chat commands and how to use them | `/help` (on first use, `/start` also opens help) |
| Choose a project, worker, role, and collaboration mode | `/projects`, `/use <project_id>`, `/agents`, `/agent <worker> [role]`, `/mode <mode>` |
| Manage permitted websites and desktop apps (admin) | `/permissions`, `/permissions allow <resource> <value>`, `/permissions deny <resource> <value>` |
| Inspect a task, its desktop, or its results | `/tasks`, `/status <task_id>`, `/logs <task_id>`, `/screenshot`, `/result <task_id>` |
| Inspect and decide a pending action | `/approvals`, `/approval <reference>`, `/approve <reference>`, `/reject <reference>` |
| Intervene in execution | `/pause <task_id>`, `/resume <task_id>`, `/stop <task_id>`. Administrators can issue a global emergency stop with `/stopall` |

Use `/new <name>` or **Create project** in the dashboard to create a directory under the deployment user’s `~/work/agentWorks/`. Its `workspace/` contains the project files and Git repository. Task outputs and execution logs go in `artifacts/`. The creation response shows the directory used.

The Telegram bot accepts private messages from allowlisted user IDs. The web dashboard shows projects, timelines, desktops, approvals, and model usage. Administrators configure the primary and fallback planning models for Hermes, choose workers and models per project, and manage permitted websites and desktop apps. Project limits on daily calls, daily events, and disk space default to unlimited. FastAPI and the local CLI also support task submission and result retrieval under the same project permissions. [Interface and command design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-8)

### What agents can do

- **Browser Use.** An agent drives Chromium on Linux through Playwright MCP to work in project-authorized websites and web apps. For example, it can select a date range, run a query, and download the report. The worker chooses the sites its task needs. On the first visit to a public HTTPS origin outside the allowlist, the task waits for its owner or an administrator to approve in Telegram or the dashboard. The task then resumes. Later tasks using the same project browser can visit the origin until an administrator revokes access. Page snapshots and tool receipts provide evidence, and browser profiles are isolated by project.
- **Computer Use.** An agent observes an isolated Xvfb/XFCE desktop and operates its mouse and keyboard, much as a person uses graphical software on Windows or macOS. The available applications depend on the Linux environment and the task grant. The agent can open a document from a menu, edit it, and save it. You can take over through VNC or noVNC to handle a dialog, with exclusive control of input during takeover.
- **Research, coding, and review.** Two workers can analyze material independently, challenge each other's findings, and preserve disagreements in the summary. For engineering work, you can assign Codex to implement, Claude to review, and QA to verify. The controller freezes the patch, runs the project's original tests in a separate Git worktree, and records the revision behind the verdict.
- **External accounts and publishing.** An agent drafts a post for a particular account and editorial voice. You review the account, text, and attachments and approve that exact revision. Credentials stay in an encrypted vault for use by the relevant website or API adapter. Projects that publish to X can use the optional adapter for its official API. Edits require fresh approval. The adapter records the platform receipt and reconciles an uncertain outcome before another action is taken. [Account and publishing design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

### How work runs and recovers

1. **Planning and delegation.** Hermes discovers eligible workers and submits structured plans through a restricted Model Context Protocol (MCP) gateway. The controller checks capabilities, data permissions, model health, concurrency, and shared quotas. Each request can specify roles, workers, and allowed models. Model fallback requires policy approval. If Hermes goes offline, approved deterministic work can continue while tasks that need a new decision wait.
2. **Collaboration and isolation.** LangGraph runs Single for one worker, Pipeline for ordered handoffs, Parallel for independent work and aggregation, Debate for challenges and arbitration, Review & Repair for bounded revisions, and Study for a complete research deliverable. Select `/mode study` to submit a goal such as comparing three suppliers. Two workers handle separate parts, and the reviewed, QA-checked report is delivered under the original task ID. The scheduler respects dependencies and priority, reserving browsers and desktops with leases. Operators can see which project limit a task reached and resume it when capacity is available. Codex, Claude, and Gemini use their native CLIs and dedicated home directories. Workers use separate clones and hand off evidence through durable messages.
3. **Memory and delivery.** MongoDB stores checkpoints, leases, messages, and versioned project memory. Later tasks can reuse requirements, design decisions, risks, and acceptance criteria. Patches, test logs, and screenshots live in the project's artifact directory. Before delivery, the controller checks artifact hashes against the execution record.
4. **Intervention and recovery.** A pause takes effect at a safe checkpoint. After a restart, the controller can resume under the original run ID or hold an uncertain execution for reconciliation. The operations design includes systemd services, a model-independent emergency stop, and backup and restore of the database, configuration, and artifacts. The stop flag survives a restart and requires an administrator to resume scheduling. [Operations and recovery design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-9)

<a id="architecture"></a>

## 架构图 / Architecture

```mermaid
flowchart TD
    TG["Telegram · 私聊 / Private chat"] <--> Gateway["Telegram 网关 / Gateway"]
    Gateway --> Control["任务控制器 / Task controller"]
    UI["Web Dashboard · FastAPI · CLI"] --> Control
    Control -->|Planning| Hermes["Hermes · 主备规划模型 / Primary and fallback models"]
    Hermes -->|Scoped MCP plan| Control
    Control --> Schedule["调度器 / Scheduler"]
    Schedule --> Graph["LangGraph"]
    Graph --> Worker["Workers · Codex / Claude / Gemini"]
    Worker -->|Browser MCP| Browser["Chromium · Web apps"]
    Worker -->|Desktop MCP| Desktop["Xvfb / XFCE · Linux apps"]
    Graph -->|Draft| Approval["人工审批 / Human approval"]
    Gateway -->|Approval decision| Approval
    UI -->|Approval decision| Approval
    Approval -->|Approved revision| Platform["账号与平台适配器 / Account adapters"]
    Worker --> Verify["成果验证 / Verification"]
    Browser -->|Tool receipts| Verify
    Desktop -->|Tool receipts| Verify
    Platform -->|Platform receipt| Verify
    Schedule <--> DB[("MongoDB")]
    Graph <--> DB
    Verify <--> Files["成果文件 / Artifacts"]
    Verify --> DB
    Control -->|Recorded status| Gateway
    Verify -->|Verified result| Gateway
```

| 组件 / Component | 源码与设计 / Source and design |
| --- | --- |
| Telegram 请求绑定与结果回复 / Request binding and replies | [Bot API gateway](tools/telegram_bot.py) · [Ingress](tools/telegram_ingress.py) · [Reply verification](tools/telegram_reply.py) · [Telegram commands](doc/Personal_AI_OS_Technical_Reference.md#ref-8-3) |
| Web、API 与审批 / Dashboard, API, and approvals | [FastAPI](api/main.py) · [Dashboard](dashboard/src/App.tsx) · [Approvals](core/approvals.py) |
| 外部账号与运维 / Accounts and operations | [Account policies](core/accounts.py) · [Publishing](workflows/publishing.py) · [Services](tools/services.py) · [Backup and restore](tools/operations.py) |
| 任务入口与 Hermes / Task entry and planning | [CLI](tools/team.py) · [Hermes integration](tools/hermes_team.py) · [MCP gateway](tools/team_gateway.py) |
| Worker 能力与模型预算 / Capabilities and budgets | [Agent registry](core/agent_registry.py) · [Model manager](core/model_manager.py) · [Project budgets](core/project_budget.py) |
| 调度、工作流与记忆 / Scheduling, workflows, and memory | [Scheduler](workflows/scheduling.py) · [Collaboration](workflows/collaboration.py) · [Project store](workflows/team_store.py) |
| 隔离与图形操作 / Isolation and GUI tools | [Worker runtime](workers/native_runtime.py) · [Browser](tools/browser/) · [Computer Use](tools/computer_use/) |

<a id="start"></a>

## 本地运行 / Getting started

在 Linux 仓库根目录用 Python 3.10 创建项目环境，安装锁定依赖，查看本地 CLI 并运行单元测试。

From the repository root on Linux, create the Python 3.10 environment, install the pinned dependencies, inspect the local CLI, and run the unit tests.

```bash
python3.10 -m venv .venv
.venv/bin/python -m pip install -r requirements-control.lock
npm --prefix dashboard ci
npm --prefix dashboard run build
.venv/bin/python -B -m tools.team --help
.venv/bin/python -B -m unittest discover
```

上面的命令运行基础单元测试。运行实际任务需要 Git、Bubblewrap、所选 Worker CLI 和经过认证的 MongoDB 连接。将包含数据库名的 URI 放入控制器环境变量 `AIOS_MONGO_URI`，在项目配置中指定工作目录、Worker 专用 HOME 和成果目录。管理员可在「项目 Worker」选择实例并分别指定模型。部署用户已登录的 Codex 和 Claude CLI 可直接供多个实例使用，各自的任务会话保存在实例目录中。手册中的 `demo` 示例演示如何依次执行 `submit`、`run` 和 `result`。[控制器配置](doc/Personal_AI_OS_Implementation_v1.4.md#local-controller) · [团队策略示例](config/team.example.json) · [完整任务示例](doc/Personal_AI_OS_Implementation_v1.4.md#local-team)

The commands above run the basic unit tests. To run a task, install Git, Bubblewrap, and the selected worker CLI. Set `AIOS_MONGO_URI` in the controller environment to an authenticated MongoDB URI with a database name. Configure the project workspace, dedicated worker homes, and artifact directory. In the dashboard, administrators select workers and set a model for each project. Multiple Codex or Claude workers can use the deployment user’s existing CLI sign-in while keeping their sessions in separate directories. The guide's `demo` project walks through `submit`, `run`, and `result`. [Controller setup (Chinese)](doc/Personal_AI_OS_Implementation_v1.4.md#local-controller) · [Example team policy](config/team.example.json) · [Worked example (Chinese)](doc/Personal_AI_OS_Implementation_v1.4.md#local-team)

完整集成测试、本机部署、Web 登录、Telegram 身份绑定、审批、急停和灾难恢复的操作说明见[部署手册](doc/Local_Acceptance_and_Deployment.md)。

For the full integration suite, local deployment, console access, Telegram identity binding, approvals, emergency stop, and disaster recovery, see the [operations guide (Chinese)](doc/Local_Acceptance_and_Deployment.md).
