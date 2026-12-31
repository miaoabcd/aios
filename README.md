# Personal AI OS

[中文](#zh) · [English](#en) · [用户手册 / User manual (中文)](doc/User_Manual.md) · [架构图 / Architecture](#architecture) · [本地运行 / Getting started](#start)

<a id="zh"></a>

## 中文

Personal AI OS 把一台 Linux 主机变成可以通过 **Telegram** 指挥的多智能体工作站。你在私聊中交代目标，由不同角色操作网页、使用桌面软件、研究资料或编写代码。你可以在同一会话里查看任务进展、审批具体动作并收到成果，也可以打开 Web 控制台查看任务时间线或接管桌面。每项成果都能追溯到产生它的任务、Worker 和执行记录。

**第一次使用。** 在 Telegram 私聊发 `/help`、`/projects`，用 `/use 项目名` 选择已分配的项目，再发送目标和交付要求。在 Web 控制台选同一项目，打开「任务」即可跟踪运行。两个入口登记为同一主体时可查同一批任务。[完成第一项任务](doc/User_Manual.md#first-task) · [控制台导航](doc/User_Manual.md#access)

### 用 Telegram 管理任务

绑定全局 Supervisor 后，指定超级用户可在 Bot 私聊中发 `/sv`，直接续接本机的 Codex 对话。也可以用 `/sv <内容>` 直接开始持续对话。工作期间可补充文字，用 `/sv_exit` 返回项目。它独立于项目 Worker 池，沿用该 Codex 会话的权限。详见[使用与审批](doc/User_Manual.md#supervisor)。

例如，你可以在手机上发送 `/task internal 在项目报表网站选择上月，读取合计数并整理三项主要变化`，再用 `/tasks` 查看任务，或用 `/screenshot` 查看任务获准访问的桌面。

在已登记源码、原始测试并绑定修复身份的项目中，可在授权私聊发送 `/fix 修复减法函数处理负数时的错误`。网关核对 Telegram 用户和项目，将消息绑定到一个请求。Telegram 重投同一条消息时，控制器沿用原请求。你先收到受理状态，随后可以查询执行情况，或用 `/stop <run_id>` 停止这次运行。补丁、原始测试结果和审核意见通过校验后，以文字发回原私聊。用 `/json /result <run_id>` 可取原始回执。如果 Worker 不可用或校验失败，回复会说明任务停在哪里。

| 在 Telegram 中要做的事 | 私聊命令 |
| --- | --- |
| 查看私聊命令和用法 | `/help`（首次使用时，`/start` 也会打开帮助） |
| 选择项目、Worker、角色和协作模式 | `/projects`、`/use <project_id>`、`/agents`、`/agent <Worker> [角色]`、`/mode <模式>` |
| 设置每日工作、查上次成果 | `/schedule daily morning-report 09:00 Asia/Shanghai 整理公开资料日报`。用 `/schedules` 查看计划，`/schedule show morning-report` 获取上次受理的运行 ID |
| 安装项目技能（所有项目成员） | `/skills` 查看，`/skill_install <GitHub 地址>` 安装，也可发送带 `/skill_install` 说明的 `SKILL.md` 或 ZIP 附件 |
| 分配或收回项目（超级用户） | `/members <项目>`、`/assign <项目> <用户ID>`、`/unassign <项目> <用户ID>` |
| 管理项目的网站与桌面应用权限（管理员） | `/permissions`、`/permissions allow <资源> <值>`、`/permissions deny <资源> <值>` |
| 查看任务、现场和成果 | `/tasks`、`/status <task_id>`、`/logs <task_id>`、`/screenshot`、`/result <task_id>` |
| 查看并决定一项待审批动作 | `/approvals`、`/approval <引用>`、`/approve <引用>`、`/reject <引用>` |
| 干预执行 | `/pause <task_id>`、`/resume <task_id>`、`/stop <task_id>`。管理员可用 `/stopall` 全局急停 |

只有超级用户可以创建项目，并在控制台「项目设置 → 项目成员」或 Telegram 分配给已登记的普通用户。普通用户通过项目选择器或 `/use` 选择已分配的项目。用 `/new <项目名>` 或控制台的「创建项目」会在部署用户的 `~/work/agentWorks/` 下新建独立目录。`workspace/` 存放项目文件和 Git 仓库，`artifacts/` 存放任务产物和执行日志。创建回执显示实际目录。项目设置和运行数据分布在 MongoDB 与项目目录中。新项目的 Git 只管理 `workspace/`，该仓库的忽略规则由项目自行添加。[项目目录与版本控制](doc/User_Manual.md#projects)

项目成员可在控制台「团队 → 项目技能」上传技能文件或从公开 GitHub 安装。Telegram 在后台下载技能，最终回执会写明原项目和技能名。项目成员共用安装清单。编辑成品可按撰稿、审核和设计阶段分配技能，每个阶段只加载分给它的已安装技能。单独委托的素材包也可使用自己的技能清单。管理员可按成品指定必须加载的技能版本。派工时发现缺失或版本不符，任务会暂停，恢复原版本后可继续。安装人或超级用户可发 `/skill_remove <名称>` 卸载，全局技能按角色加载。白名单用户可用 `/skills` 查看全局技能，选中项目后还会列出该项目的技能。

Claude 和 Codex Worker 可复用宿主登录。若 CLI 在开始工作前报告令牌过期，AIOS 会按需续期并重试一次。续期失败时暂停任务，通过 Telegram 通知项目超管。

Telegram 按用户 ID 白名单接受私聊。Web 控制台显示项目、任务时间线、桌面、审批队列及模型用量。管理员可配置 Hermes 的主备规划模型，为各项目的每个 Worker 分别选择执行模型和推理强度，并管理允许访问的网站和桌面应用。超级用户可以为每个项目限定可用的主备规划模型，以及规划器和 Worker 可接收的任务资料等级。新协作任务默认按公开资料（`public`）处理。内部或受限任务可在 Web 显式选择等级，或在 Telegram 发送 `/task internal <说明>`、`/task restricted <说明>`。Telegram 为每位用户分别记住各项目的协作模式，发 `/mode auto` 可恢复自动选择。项目的每日调用、每日事件和磁盘限额默认不限。自动化客户端可用个人令牌通过 FastAPI 提交和查询任务。部署者也可在可信主机用本地 CLI 按控制器配置操作。[交互与命令设计](doc/Personal_AI_OS_Technical_Reference.md#ref-8)

项目可给每周选题指定策划技能。各系列可由撰稿人调研，或另选独立 Worker 和临时浏览器，在写作期间并行核实近期事件与关注度。主控据此提出候选。同一期的调研会累计合格素材并剔除重复项，自动重试用尽后通过 Telegram 通知项目成员。换一批后仍能翻看和选择本期旧题，每个系列只按首个有效选择开写。项目也可在每轮短帖、长文送审前强制独立润色。启用工作区副本后，已上传的成品会另存到项目 Git 忽略的 `workspace/交付/`。

项目可为短帖、长文等成品设置独立审核。撰稿 Worker 提交正文与来源，另一名 Worker 在浏览器复核，提出修改或放行。项目可单独设定长文审核上限。任一轮通过后，设计 Worker 即可制作封面，并根据核准的数据绘制图表。项目可为长文启用图文 PDF，在正文相应段落后插入图表、单位与来源链接，文末附参考资料。PDF 可与 Markdown 原稿及 PNG 素材一起交付到项目 Drive 日期目录。也可单独启用离线 HTML 发布稿，按插图位置分段复制富文本，下载配图和标注图位的 Markdown。长文把实际参考的写作样本交给独立审核员核对。证据不足时优先收窄论点，审核员确认无法成文后，启用归档的项目只保存标明退稿原因的研究说明。短帖批次可以逐篇审核，已通过的稿件保留版本，退稿可按编号单独重试。项目可要求每篇 X 短帖在正文后空一行，附上一个直接来源链接。控制器检查链接是否与该篇来源记录一致，并按 X 的加权规则计算长度。Telegram 可只发送最终汇总，Drive 日期目录区分通过稿和退稿。项目也可按成品启用退稿归档，在最终退稿的文件名和正文中标明审核失败，并附审核员给出的原因。每周计划可先发候选，数量和语言由项目设置。首次有效选择触发工作，已获分配的 Telegram 成员收到私聊凭证。项目可在日期前后分别设置成品栏目和系列目录，例如 `项目/周报/YYYY-MM-DD/市场观察/`。工作区副本沿用相同层级。

部署者可在可信主机上为项目启用 Google Drive 交付。首次授权时，AIOS 在个人网盘根目录创建固定文件夹（默认名为「AIOS 交付」）。每个启用交付的项目都有以项目名命名的子目录。部署者可复用既有 Google 授权，并按项目启用日期子目录。项目可预先登记成品及文件要求。成员可直接交办“写一篇短帖”，定时计划也可绑定成品。Drive 只接收通过核验的项目交付物。没有预设成品的项目可在 Telegram 用 `/deliver files <要求>` 交付最终文件，或用 `/deliver report <要求>` 交付 Markdown 报告。Web 在任务或计划中设置「项目交付物」。私聊问答、日志和运行回执留在系统内。用 `/status <任务ID>` 或控制台可查看上传状态和文件链接。[配置 Google Drive](doc/Local_Acceptance_and_Deployment.md#google-drive)

在 Telegram 选择项目后，可直接问项目用途、Worker 分工和定时任务，也可发送 `/project`。回复默认显示正文，`/json /project` 查看原始数据。

**聊天和命令可以混用。** 先说「只讨论，给我两个短片创意」，再说「把第二个做成三镜头分镜」。也可以回复某条旧方案要求修改，随时用 `/studio list` 查进度。自然对话按用户、私聊和项目工作区隔离，默认按公开资料处理。聊天发起计费开拍或修改共享配置时，先核对确认卡片。视频开拍卡片不设固定时限，点击时会重新核对当前项目、权限、分镜和费用。发「新话题」或 `/chat_reset` 重新开始。[对话示例与确认规则](doc/User_Manual.md#telegram-dialogue)

项目成员可通过 Web 或 Telegram 创建每日或按星期执行的任务，指定当地时间、时区、任务说明和资料等级，并查看下次提交时间及上次运行成果。配好长文计划后，已分配该项目的普通成员和项目超级用户可在 Telegram 用 `/topics` 查看共享主题位，发送 `/topic weekly-reading` 后直接描述主题。项目超管可用 `/manage worker` 和 `/manage schedule` 调整实例、职责、工作流及共享计划，包括其他创建者共享给项目的计划。每次触发都按创建者的项目权限进入普通任务队列。[定时任务操作指南](doc/User_Manual.md#daily-schedules)

### 智能体能做什么

- **Browser Use（浏览器操作）**让智能体在 Linux 上使用 Chromium，通过 Playwright MCP 访问项目授权的网站和 Web 应用。例如，在报表页面选择日期范围、查询数据并读取报表。Worker 根据任务决定需要访问的网站。默认情况下，首次访问未列入白名单的公开 HTTPS 来源时，任务暂停。任务发起人或管理员可通过 Telegram 或控制台批准，原任务随后继续。同一项目浏览器以后访问该来源时可直接使用，管理员可随时撤销。超级用户也可为一个项目浏览器开启公开 HTTPS 自动放行，供 Worker 自主检索。页面快照和工具回执可供复核，各项目的浏览器配置相互隔离。
- **Computer Use（虚拟桌面操作）**让智能体在隔离的 Xvfb/XFCE 桌面上看屏幕、操作鼠标和键盘。交互方式与人在 Windows 或 macOS 上使用图形软件相似，具体应用由 Linux 环境和任务授权决定。它可以通过菜单打开文档、编辑并保存。需要人处理对话框时，你可以通过 VNC 或 noVNC 接管，接管期间由你独占输入。
- **研究、编程与审核。** 两名智能体可以分别分析资料、交换质疑，并在汇总中保留分歧。工程任务可以指定 Codex 实现、Claude 审核、QA 验收。控制器冻结补丁，在独立 Git worktree 中运行项目的原始测试，把结论与对应的代码版本一并保存。
- **外部账号与发布。** 智能体按指定账号和内容风格起草帖子。你核对账号、正文和附件后，批准这个具体版本。账号凭证存放在加密凭证库，由相应的网站或 API 适配器使用。需要发布到 X 时，可选用官方 API 适配器。改稿需要重新审批，发布后保存平台回执。若提交结果不明，先与平台记录核对，再决定后续动作。[账号与发布设计](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

### 任务怎样执行和恢复

1. **规划与委派。** Hermes 通过受限的模型上下文协议（MCP）查询可用 Worker 并提交结构化计划。控制器检查角色能力、数据权限、模型健康、并发和共享配额。每个请求都能指定角色、Worker 和允许的模型。备用模型须经策略授权。Hermes 离线时，已批准的确定性流程仍可执行，需要新决策的任务会等待。
2. **协作与隔离。** LangGraph 按任务选择 Single（单人）、Pipeline（顺序交接）、Parallel（独立并行后汇总）、Debate（交叉质疑与仲裁）、Review & Repair（限轮修复）或 Study（综合研究与交付）。登记成品还可绑定 Editorial（撰稿、独立审核和可选配图）。选择 `/mode study` 后可一次提交完整目标，例如比较三家供应商并写出采购建议。两名 Worker 分头工作，报告通过审核和 QA 后按原任务 ID 交付。调度器在同一主体和项目的队列内按依赖和优先级分派任务，通过租约独占所需桌面或浏览器。达到项目限额时可查看原因，额度恢复后可继续任务。部署可启用 Codex、Claude 或 Gemini。Gemini 订阅通过 [Antigravity CLI](doc/User_Manual.md#gemini-subscription) 执行纯文本任务。多个实例可以复用同一份登录，分别选择模型和推理强度。各实例的运行环境相互隔离，通过持久消息交接证据。
3. **记忆与交付。** MongoDB 保存检查点、租约、消息和版本化项目记忆。需求、设计决策、风险和验收条件可供后续任务使用。补丁、测试日志与截图保存在项目成果目录。控制器对照执行记录核验成果哈希，再向请求者交付。
4. **人工控制与恢复。** 暂停在安全检查点生效。重启后可按原运行 ID 继续，执行结果不明时先核对。运维设计包括 systemd 服务、独立于模型的全局急停，以及可选的数据库、配置和成果快照工具。单机部署可单独关闭快照与预检。急停标记跨重启保留，由管理员明确恢复调度。[运行与恢复设计](doc/Personal_AI_OS_Technical_Reference.md#ref-9)

<a id="en"></a>

## English

Personal AI OS turns a Linux host into a multi-agent workstation you can direct from **Telegram**. Send a goal in a private chat and assign agents to operate websites, use desktop software, research a question, or change code. The same chat carries task updates, approval requests, and results. The web dashboard offers a task timeline and desktop takeover. Each deliverable is tied to the task, worker, and execution record that produced it.

Projects can assign a planning skill to weekly topic proposals. Each series can use its writer for research or assign a separate worker with a temporary browser to check recent events and public interest while writing continues. Research retries carry forward verified, distinct sources for the same issue. Telegram alerts members if retries run out. Members can request fresh options and still choose from earlier batches of that issue. Only the first valid pick starts an article. The selected event and its sources follow the draft into review. Projects can require a separate copy edit before each review of short posts or long articles. An optional local copy of each uploaded deliverable goes into the project's Git-ignored `workspace/交付/` folder.

Source packs can have their own skill list. Projects can assign separate workers to write and fact-check publications. The checker reads the actual draft and opens its sources. Projects can set a separate review limit for long articles. As soon as an article passes, its designer can create a cover and charts from verified data. Projects can request an illustrated PDF with a cover, charts alongside the relevant passages, linked captions and a source appendix. The PDF, original Markdown files and PNG assets can be delivered together to the project's dated Drive folder. An optional offline HTML file lets you copy rich text in sections, save the images and export Markdown with chart positions. The checker receives the writing samples the author used. If a narrower article still lacks evidence, the checker can close the issue early. Projects with rejection archiving then save only the research note with the reason. Products can group files by collection, date and series, for example `Project/Reports/YYYY-MM-DD/Market Watch/`. Workspace copies use the same layout. Batches support individual review and retries. Projects can require each X post to end with a blank line and one direct source URL. The controller checks the URL against the reviewed sources for that post and measures its weighted length. A weekly schedule can ask project members to select a topic before work starts. The project chooses the candidate count and language. The bot privately confirms the first accepted choice with eligible members, and subsequent issues carry forward the series history.

**Your first task.** In a private chat, send `/help`, then `/projects` and `/use PROJECT`. Describe your goal and what you want delivered. In the web dashboard, select that project and open Tasks to follow the run. Both interfaces show your tasks when registered to the same principal. [First task walkthrough (Chinese)](doc/User_Manual.md#first-task) · [Dashboard guide (Chinese)](doc/User_Manual.md#access)

### Managing work from Telegram

The optional global Supervisor lets one designated administrator continue a pinned local Codex conversation in a private bot chat. Send `/sv` or `/sv <message>` to stay in that conversation. You can add instructions while the Supervisor works. Send `/sv_exit` to return to project chat. The Supervisor uses the session’s existing permissions and runs independently of project worker pools. See the [operator guide](doc/User_Manual.md#supervisor).

From your phone, for example, send `/task internal Read last month’s figures on the project website and summarize the three largest changes.` Use `/tasks` to check the job or `/screenshot` to inspect a desktop you are authorized to view.

On a project with registered source files, original tests, and a chat identity enabled for the repair workflow, send `/fix Correct the subtraction function for negative inputs` in an authorized private chat. The gateway checks the Telegram user and project and binds the message to one request. If Telegram delivers the same message again, the controller reuses the request. You receive an acknowledgment, can check progress, and can stop that run with `/stop <run_id>`. The originating chat receives the verified patch, test results and review as text. Use `/json /result <run_id>` for the raw receipt. If a worker is unavailable or verification fails, the reply identifies the blocker.

| What you want to do in Telegram | Private-chat commands |
| --- | --- |
| See private-chat commands and how to use them | `/help` (on first use, `/start` also opens help) |
| Choose a project, worker, role, and collaboration mode | `/projects`, `/use <project_id>`, `/agents`, `/agent <worker> [role]`, `/mode <mode>` |
| Schedule daily work and find the last run | `/schedule daily morning-report 09:00 Asia/Shanghai Summarize yesterday’s public news`. Use `/schedules` to list plans and `/schedule show morning-report` to find the last run ID after submission. |
| Install a project skill (any project member) | `/skills`, `/skill_install <GitHub URL>`, or send a `SKILL.md` or ZIP attachment with the caption `/skill_install` |
| Assign or withdraw a project (superuser) | `/members <project>`, `/assign <project> <user_id>`, `/unassign <project> <user_id>` |
| Manage permitted websites and desktop apps (admin) | `/permissions`, `/permissions allow <resource> <value>`, `/permissions deny <resource> <value>` |
| Inspect a task, its desktop, or its results | `/tasks`, `/status <task_id>`, `/logs <task_id>`, `/screenshot`, `/result <task_id>` |
| Inspect and decide a pending action | `/approvals`, `/approval <reference>`, `/approve <reference>`, `/reject <reference>` |
| Intervene in execution | `/pause <task_id>`, `/resume <task_id>`, `/stop <task_id>`. Administrators can issue a global emergency stop with `/stopall` |

Only superusers can create projects. In **Project settings → Project members**, or via Telegram `/members <project>`, `/assign <project> <user_id>` and `/unassign <project> <user_id>`, they can manage access for registered users. Regular users select an assigned project in the dashboard or with `/use`. Use `/new <name>` or **Create project** in the dashboard to create a directory under the deployment user’s `~/work/agentWorks/`. Its `workspace/` contains the project files and Git repository. Task outputs and execution logs go in `artifacts/`. The creation response shows the directory used.

Each managed project’s Git repository covers only `workspace/`. Add ignore rules there for files specific to the project. MongoDB and sibling directories hold project settings and runtime data. [Project storage (Chinese)](doc/User_Manual.md#projects)

Project members can install skills in **Team → Project skills** by uploading a `SKILL.md` or ZIP package, or by pasting a public GitHub repository or skill directory URL. On Telegram, use `/skills` and `/skill_install <GitHub URL>`, or send a file with the caption `/skill_install`. Telegram downloads the package in the background and replies with the original project and skill name when installation completes. Members share a project skill library. Editorial products can assign installed skills separately to writing, review and design, so each stage loads its own selection. Administrators can pin required skill versions per product. A missing or mismatched pin pauses the task until the correct package is restored and the task is resumed. The installer or a superuser can remove one with `/skill_remove <name>`. Allowlisted users can list global skills with `/skills`. The reply also lists project skills when a project is selected. Global skills load according to each worker’s role.

Claude and Codex workers can share the host login for their respective CLI. If a CLI reports an expired token before work begins, AIOS attempts to renew the login and retries the call once. If renewal fails, it pauses the task and alerts project administrators on Telegram.

The Telegram bot accepts private messages from allowlisted user IDs. The web dashboard shows projects, timelines, desktops, approvals, and model usage. Administrators configure the primary and fallback planning models for Hermes, choose each project worker’s execution model and reasoning effort independently, and manage permitted websites and desktop apps. Administrators can narrow the eligible planning profiles and the task data classes that planners and workers may receive for each project. New collaboration tasks default to the `public` data class. For internal or restricted material, select its class in the dashboard or send `/task internal <objective>` or `/task restricted <objective>` on Telegram. Telegram remembers each user’s collaboration mode separately per project. Use `/mode auto` to return that project to automatic selection. Project limits on daily calls, daily events, and disk space default to unlimited. Automation clients submit and retrieve tasks through FastAPI using a personal bearer token. Operators use the local CLI with trusted host configuration. [Interface and command design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-8)

A deployment operator can enable Google Drive delivery for a project from the trusted host. On first authorization, AIOS creates a fixed folder in My Drive named `AIOS 交付` by default. Each connected project gets its own subfolder named after the project. The operator can reuse an existing Google authorization and enable dated delivery folders per project. A project can register its finished products and expected filenames once. A request such as “draft a short post” or a schedule bound to that product uses those requirements. Drive receives only verified deliverables. For projects without a catalog, use `/deliver files <brief>` for final files or `/deliver report <brief>` for a standalone Markdown report. Chat answers, logs and execution receipts stay in AIOS. Check the upload status and file links in the dashboard or with `/status <task_id>`. [Google Drive setup (Chinese)](doc/Local_Acceptance_and_Deployment.md#google-drive)

After selecting a project in Telegram, ask about its purpose, workers and schedules or send `/project`. Replies appear as text. Use `/json /project` to request raw data.

**Use conversation and commands in the same chat.** Ask for two ideas, follow up with “Storyboard the second one in three shots,” then use `/studio list` to check progress. Reply to an earlier proposal to revise it. Context stays within your private chat, identity and project workspace. Conversation uses the public data policy. Review the confirmation card before a paid shoot or a shared configuration change requested in chat. Video shoot cards have no fixed deadline. The bot rechecks the project, permissions, storyboard and cost terms before starting a shoot. Use `/chat_reset` for a fresh topic.

Project members can schedule work daily or on selected weekdays from the dashboard or Telegram, select a local time, time zone and data class, and inspect the next submission and previous run. Assigned members and project administrators share the topic schedules configured for their project. In Telegram, send `/topics` to see them, then `/topic weekly-reading` followed by a plain-language brief to set or replace that topic. Each occurrence enters the regular task queue under its creator’s current project permissions. For example, `/schedule daily digest 09:00 Asia/Shanghai Summarize yesterday’s public news` creates a daily briefing. [Scheduling guide (Chinese)](doc/User_Manual.md#daily-schedules)

### What agents can do

- **Browser Use.** An agent drives Chromium on Linux through Playwright MCP to work in project-authorized websites and web apps. For example, it can select a date range, run a query, and read the report. The worker chooses the sites its task needs. By default, on the first visit to a public HTTPS origin outside the allowlist, the task waits for its owner or an administrator to approve in Telegram or the dashboard. The task then resumes. Later tasks using the same project browser can visit the origin until an administrator revokes access. A superuser can also enable automatic access to public HTTPS sites for an individual project browser. Page snapshots and tool receipts provide evidence, and browser profiles are isolated by project.
- **Computer Use.** An agent observes an isolated Xvfb/XFCE desktop and operates its mouse and keyboard, much as a person uses graphical software on Windows or macOS. The available applications depend on the Linux environment and the task grant. The agent can open a document from a menu, edit it, and save it. You can take over through VNC or noVNC to handle a dialog, with exclusive control of input during takeover.
- **Research, coding, and review.** Two workers can analyze material independently, challenge each other's findings, and preserve disagreements in the summary. For engineering work, you can assign Codex to implement, Claude to review, and QA to verify. The controller freezes the patch, runs the project's original tests in a separate Git worktree, and records the revision behind the verdict.
- **External accounts and publishing.** An agent drafts a post for a particular account and editorial voice. You review the account, text, and attachments and approve that exact revision. Credentials stay in an encrypted vault for use by the relevant website or API adapter. Projects that publish to X can use the optional adapter for its official API. Edits require fresh approval. The adapter records the platform receipt and reconciles an uncertain outcome before another action is taken. [Account and publishing design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-8a)

### How work runs and recovers

1. **Planning and delegation.** Hermes discovers eligible workers and submits structured plans through a restricted Model Context Protocol (MCP) gateway. The controller checks capabilities, data permissions, model health, concurrency, and shared quotas. Each request can specify roles, workers, and allowed models. Project administrators can ask the planning model to change a worker or a shared schedule through `/manage`, including shared schedules owned by another project member. Model fallback requires policy approval. If Hermes goes offline, approved deterministic work can continue while tasks that need a new decision wait.
2. **Collaboration and isolation.** LangGraph runs Single for one worker, Pipeline for ordered handoffs, Parallel for independent work and aggregation, Debate for challenges and arbitration, Review & Repair for bounded revisions, and Study for a complete research deliverable. A registered publication can use Editorial for drafting, independent review, and optional artwork. Select `/mode study` to submit a goal such as comparing three suppliers. Two workers handle separate parts, and the reviewed, QA-checked report is delivered under the original task ID. Within each user’s project queue, the scheduler respects dependencies and priority, reserving browsers and desktops with leases. Operators can see which project limit a task reached and resume it when capacity is available. Deployments can enable Codex, Claude, or Gemini. Gemini subscriptions use [Antigravity CLI](doc/User_Manual.md#gemini-subscription) for text tasks. Instances can share a login while using separate models and reasoning levels. Workers run in isolated environments and hand off evidence through durable messages.
3. **Memory and delivery.** MongoDB stores checkpoints, leases, messages, and versioned project memory. Later tasks can reuse requirements, design decisions, risks, and acceptance criteria. Patches, test logs, and screenshots live in the project's artifact directory. Before delivery, the controller checks artifact hashes against the execution record.
4. **Intervention and recovery.** A pause takes effect at a safe checkpoint. After a restart, the controller can resume under the original run ID or hold an uncertain execution for reconciliation. The operations design includes systemd services, a model-independent emergency stop, and optional snapshots of the database, configuration, and artifacts. A single-host deployment can disable snapshots and backup preflight checks independently of routine health checks. The stop flag survives a restart and requires an administrator to resume scheduling. [Operations and recovery design (Chinese)](doc/Personal_AI_OS_Technical_Reference.md#ref-9)

<a id="architecture"></a>

## 架构图 / Architecture

```mermaid
flowchart TD
    TG["Telegram · 私聊 / Private chat"] <--> Gateway["Telegram 网关 / Gateway"]
    Gateway --> Control["任务控制器 / Task controller"]
    UI["Web Dashboard · FastAPI · CLI"] --> Control
    Daily["项目定时计划 / Project schedules"] -->|Due occurrence| Control
    Control -->|Planning| Hermes["Hermes · 主备规划模型 / Primary and fallback models"]
    Hermes -->|Scoped MCP plan| Control
    Control --> Schedule["调度器 / Scheduler"]
    Schedule --> Graph["LangGraph"]
    Graph --> Worker["Workers · Codex / Claude / Gemini"]
    Skills["全局与项目技能 / Global and project skills"] --> Worker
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
    Files -->|Verified final documents| Delivery["Drive 交付 / Delivery worker"]
    Delivery -->|If bound for this run| Drive["个人 Drive / Project folder"]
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
| 项目成员与技能 / Project membership and skills | [Project control](core/control.py) · [Skill packages](core/project_skills.py) · [GitHub installer](tools/skill_sources.py) |
| 文档交付 / Document delivery | [Verification](workflows/deliverables.py) · [Delivery worker](workflows/drive_delivery.py) · [Drive binding](tools/google_drive.py) |
| 隔离与图形操作 / Isolation and GUI tools | [Worker runtime](workers/native_runtime.py) · [Browser](tools/browser/) · [Computer Use](tools/computer_use/) |

<a id="start"></a>

## 本地运行 / Getting started

以下命令用于首次安装，在新检出的 Linux 仓库中创建 Python 3.10 环境并构建控制台。锁定的 Vite 版本要求 Node.js 20.19 及以上的 20.x，或 22.12 及以上。日常在部署机验收改动时，使用[隔离的全量回归](doc/Local_Acceptance_and_Deployment.md#full-regression)。

For a first installation, run these commands in a fresh Linux checkout to create the Python 3.10 environment and build the dashboard. The pinned Vite version requires Node.js 20.x from 20.19, or 22.12 and later. For routine testing on a deployment host, use the [isolated regression suite (Chinese)](doc/Local_Acceptance_and_Deployment.md#full-regression).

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
