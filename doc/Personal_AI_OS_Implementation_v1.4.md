# Personal AI OS 实施手册 v1.4

本文保留 v1.4 的实施顺序、当时的基线和可复验的开发示例。第 43 步的本地基线是提交 `379939e`，已具备双 CLI 修复与审核、按任务分工、MongoDB checkpoint、受限 MCP 及模拟 Telegram 收发与取消。第 44 步起先完成全功能的本地实现，最后统一接入真实服务。

日常操作见[完整用户手册](User_Manual.md)。本机服务、发布窗口及原 16 项清单见[本地验收与真实接入](Local_Acceptance_and_Deployment.md#remaining-work)。下文的阶段编号、软件版本和测试数量对应各自的历史复验。

| 后续功能 | 实现与验收入口 |
|---|---|
| 超级用户建项目、成员分配、工作区与 Git | [项目管理与文件位置](User_Manual.md#projects) · [线上复验](Local_Acceptance_and_Deployment.md#membership-rollout) |
| 受管项目 Worker 池、模型和限额 | [配置和用量](User_Manual.md#workers) |
| 全局技能和成员安装的项目技能 | [包格式与安装过程](User_Manual.md#skills) · [技能存储](../core/project_skills.py) |
| 浏览器首访和虚拟桌面接管 | [网站申请与复用](User_Manual.md#browser) · [桌面操作和重新授权](User_Manual.md#desktop) |
| 综合研究和文档交付 | [Study 流程](User_Manual.md#tasks) · [Google Drive 配置与首次真实交付](Local_Acceptance_and_Deployment.md#google-drive) |

<a id="delivery-plan"></a>

## 实施排期

表中保留最初的工作日估算。第 44–51 步的本地交付和第 52 步的项目专用数据库准备详见[运行手册与验收证据](Local_Acceptance_and_Deployment.md)。第二阶段在目标主机核对开机自启配置，并复验 MacBook 远程接管、授权模型、Telegram 和公开网页浏览。

### 第一阶段 · 本地完成全部功能

开发时使用隔离桌面、本机网页、回环模型服务、模拟 Bot API 和模拟平台账号。涉及唯一键、租约、checkpoint 或备份恢复时，沿用现有临时认证 MongoDB standalone；数据库随测试创建和清理。所有面向真实服务的适配器、配置读取和异常处理也在本阶段实现并测试。

| 步骤 | 交付内容 | 本步验收 | 工作日 |
|---|---|---|---:|
| 44 · Computer Use 与远程桌面 | 记录主机容量与隔离条件。在私有 Xvfb/XFCE 桌面实现截图、鼠标、键盘、Unicode 输入、窗口与应用白名单、操作审计和多桌面独占控制，接通 VNC/noVNC。 | 通过 MCP 在编辑器中输入指定文字，从第二张实际截图读回；两个客户端争用时仅一个可操作，人工接管后原 Worker 的输入被拒绝。保留前后截图。 [桌面验收](Personal_AI_OS_Technical_Reference.md#ref-4) | 4–6 |
| 45 · 浏览器使用 | 复用 Playwright MCP，配置 Codex、Claude 两个 Worker 的浏览器入口；覆盖有头与无头、临时与持久配置、下载以及网络访问限制。 | 在本机测试站完成读取、点击、填表、下载、截图与结果核对；不同项目的浏览器登录状态相互隔离，受限地址访问被拒绝。 [浏览器验收](Personal_AI_OS_Technical_Reference.md#ref-3) | 3–5 |
| 46 · 本地控制与调度 | 复用现有工作流，提供按项目提交、指定 Worker、运行、查询、取成果、暂停、恢复和取消的本地入口。补齐任务队列、优先级、依赖、会话映射、资源锁、续租、并发限制及过期写入保护，将桌面和浏览器资源纳入调度。 | 从终端跑完一项任务；两个控制进程只能领取同一任务一次；重启沿用运行 ID，过期持有者写入被拒绝，执行状态不明时进入对账。 [调度及恢复](Personal_AI_OS_Technical_Reference.md#ref-6) | 5–8 |
| 47 · 模型管理与强制委派 | 完善 Hermes 身份、管理 Skills、Worker Skills、能力注册、Gemini 适配及受限工具网关。实现主备模型配置、认证隔离、健康检查、配额与预算、用量记录、授权切换、任务分类与委派审计。 | 本地注入认证失败、限流、服务异常及主模型掉线；已批准的流程继续，需决策的流程暂停。研究或纯文本任务也须有 Worker 执行证明，工具清单变化可检测，跨请求读取成果被拒绝。 [模型验收](Personal_AI_OS_Technical_Reference.md#ref-5a-6) · [委派验收](Personal_AI_OS_Technical_Reference.md#ref-5b-7) | 5–8 |
| 48 · 五种协作模式与项目记忆 | 保留 Pipeline，补齐 Single、Parallel、Debate、Review & Repair、自动选模式和角色模板。接入版本化共享记忆、Agent 消息、独立工作区与 Git worktree/clone。 | 五种模式各跑一个可复现任务；验证并行隔离与汇总、辩论保留分歧、修复达到轮数上限会停止；重启可找回项目决策、未消费消息和成果。 [协作与记忆](Personal_AI_OS_Technical_Reference.md#ref-7) | 4–7 |
| 49 · 审批、外部账号与发布 | 建立绑定动作的人工审批、加密凭证库、账号权限与租约、Persona、登录和撤销。通过网站和 API 适配器串起草稿、复核、审批、发布记录与对账。X 官方 API 是可选适配器。 | 使用模拟网站和平台 API 跑完草稿到发布回执；覆盖过期、重放、审批后改稿、账号撤销，以及平台已接收而控制器崩溃的情形，核对平台请求次数。 [账号专项验收](Personal_AI_OS_Technical_Reference.md#ref-8a-10) | 6–10 |
| 50 · API、Dashboard 与 Telegram 适配器 | 实现带鉴权的 FastAPI、Web Dashboard 和设计中的 Telegram 命令。覆盖项目、任务、会话、桌面、审批、账号、模型用量、实时状态、脱敏日志与紧急停止入口。实现真实 Bot API 对应的收发客户端，在本机模拟端点测试。 | 从 Web 完成建项目、运行、接管、审批及查看成果；向模拟 Bot API 重投消息并注入取消或验证器故障，核对首条消息、草稿、编辑、附件及目标用户。 [管理界面与命令](Personal_AI_OS_Technical_Reference.md#ref-8) · [账号界面](Personal_AI_OS_Technical_Reference.md#ref-8a-9) | 5–8 |
| 51 · 服务运维与本地总验收 | 完成 systemd 服务与定时器、资源及网络隔离、独立全局急停、管理员恢复、备份和灾难恢复。整合前面各步，包括 Web 急停入口和账号授权撤销。 | 在隔离环境执行故障注入；全局停止标记跨重启保留。将数据库、配置、会话元数据与成果恢复到另一临时实例，核对补丁哈希与审批状态。跑通固定修复任务及跨角色的浏览器、并行和桌面综合任务。 [运维清单](Personal_AI_OS_Technical_Reference.md#ref-9-7) · [端到端场景](Personal_AI_OS_Technical_Reference.md#ref-9-8) | 5–8 |

第 51 步结束时，把模型管理、强制委派、生产验收和账号专项清单逐项关联到测试记录。进入第 52 步的条件是全部功能已有实现、本地可执行项已通过，剩余项目只需用真实设备、服务或身份复验。模拟传输和脚本化模型的结果标明来源；真实模型是否能读懂截图，用实际视觉任务确认。

### 第二阶段 · 真实服务接入与最终验收

| 步骤 | 接入顺序 | 验收与完成条件 | 工作日 |
|---|---|---|---:|
| 52 · 真实接入 | ① 常驻 MongoDB standalone、专用库和最小权限账号，启动已验收的服务。② 连接已授权的 Hermes 主备模型及 Worker 原生认证，核验两个主要 CLI 的网页操作、至少一个 CLI 的截图理解，以及 MacBook 远程接管。③ 连接专用 Telegram 测试 Bot。④ 通过 Browser Use 首访申请、任务发起人或管理员审批、读取公开网页以及后续任务复用授权，验证公开网站访问。通用网站与 API 的真实账号验收列入未来升级。 | 在实际客户端复验成功交付、无可用 Worker、取消、验证器异常四种结果。核对目标机开机自启配置，演练服务重启、急停、恢复和本机备份还原，按原任务 ID 核对成果哈希及 Worker 启动次数。外部账号沿用逐次动作审批。某项缺少凭证或设备时记录为待实测，其余接入照常验收；全项通过后记录最终交付。 | 3–6 |

<a id="local-controller"></a>

## 第 44–46 步 · 本地运行与验收

宿主机为 Ubuntu 22.04，当前环境可见 24 个逻辑 CPU、125 GiB 内存，验收时文件系统约有 3.4 TiB 可用。CPU 有 VMX 标志，当前环境未提供 `/dev/kvm`。本轮实测使用非特权用户命名空间、Bubblewrap 和私有 X 显示。桌面程序和 VNC 工具由 APT 安装，Playwright MCP 0.0.86 安装在当前 Node 的全局目录，Chromium 1255 及其配套组件位于 `~/.local/share/multiagents/browsers`。项目 Python 依赖保存在仓库的 `.venv`。[桌面启动与接管](Personal_AI_OS_Technical_Reference.md#ref-4) · [浏览器安装与双 CLI 配置](Personal_AI_OS_Technical_Reference.md#ref-3)

### 启动一个本地任务

控制入口是 `tools.local_tasks`。控制进程从 `AIOS_MONGO_URI` 读取包含数据库名的认证 URI；Worker 子进程只收到专用 HOME 和可信 PATH。控制器配置可放在已被 Git 忽略的 `secrets/controller.json`。使用前，将示例中的 `/path/to/multiagents` 和 `/home/DEPLOY_USER` 分别替换为仓库和部署用户主目录的实际绝对路径，并填写已安装的 CLI、Chromium 路径。准备项目源码、回归测试和两个专用 Worker HOME。JSON 中的路径按字面读取。项目配置与原始源码保持独立，补丁和复测结果写入成果目录。

```json
{
  "principal_id": "local-operator",
  "capacity": 2,
  "lease_seconds": 15,
  "projects": {
    "demo": {
      "project_id": "demo",
      "project": "/path/to/multiagents/projects/demo",
      "source_files": ["calculator.py"],
      "test_file": "test_calculator.py",
      "worker_path": "/home/DEPLOY_USER/.nvm/versions/node/v22.21.1/bin:/home/DEPLOY_USER/.local/bin:/usr/bin:/bin",
      "artifact_root": "/path/to/multiagents/artifacts/demo"
    }
  },
  "workers": {
    "codex": {"engine": "codex", "home": "/path/to/multiagents/workspaces/codex-home", "roles": ["engineer", "reviewer"]},
    "claude": {"engine": "claude", "home": "/path/to/multiagents/workspaces/claude-home", "roles": ["engineer", "reviewer"]}
  },
  "project_tools": {
    "demo": {
      "browser:demo": {
        "root": "/path/to/multiagents/browser_profiles",
        "chrome": "/home/DEPLOY_USER/.local/share/multiagents/browsers/chromium-1255/chrome-linux64/chrome",
        "site": "/path/to/multiagents/projects/browser-demo",
        "persistent": true
      },
      "desktop:10": {
        "root": "/path/to/multiagents/desktops",
        "grant_file": "/path/to/multiagents/secrets/desktop10.grant"
      }
    }
  }
}
```

Python 项目在 `test_file` 登记原始 unittest 文件。Rust 单 crate 项目可登记一个标准 Cargo 集成测试，例如 `tests/indicators.rs`。将允许修改的 `src/*.rs` 或 `src` 子目录中的 Rust 文件列入 `source_files`。在同一项目的 `cargo_inputs` 中，以项目相对路径为键、文件的 SHA-256 为值，登记 `Cargo.toml`、`Cargo.lock`、测试入口、入口引用的测试模块，以及构建目标所需的其他只读文件。可用 `sha256sum <文件>` 取得摘要。可编辑文件只列入 `source_files`。依赖或原始测试有意更新后，应从受信的项目版本更新对应摘要。

部署用户须已安装 Rust 工具链，并在宿主持久 Cargo 缓存中备齐锁文件指定的 crates.io 依赖。控制器先核对登记的文件，再从只读工作副本断网运行 `cargo test --frozen --test <目标名>`。固定修复要求先复现用例失败，再以同一组原始用例验证补丁。如果基线全绿，任务以 `baseline_failed_to_reproduce` 结束，省去工程和审核调用。编译错误、缺少依赖或没有实际运行的用例会报告验证器错误。团队 QA 对交接的源码版本运行同一个目标，并记录用例名称、结果、锁文件和日志摘要。

在 Bash 中执行。示例提交时指定两个岗位，并要求分配本项目登记的浏览器。桌面任务改用或追加 `--resource desktop:10`，先按技术参考启动显示并签发授权。指定资源按项目登记后，调度器给本次实现者的 CLI 显式传入对应 MCP 配置，审核者继续使用验证过的补丁和只读材料。仅声明资源名也可以用于工作流之间的互斥。

```bash
ctl=(.venv/bin/python -B -m tools.local_tasks --config "$PWD/secrets/controller.json" --project demo)
receipt=$("${ctl[@]}" submit --request signed-difference --task '修复带符号减法，使原测试通过' \
  --engineer codex --reviewer claude --priority 10 --resource browser:demo)
run_id=$(jq -r .run_id <<< "$receipt")
"${ctl[@]}" work --once
"${ctl[@]}" status "$run_id"
"${ctl[@]}" result "$run_id"
```

- `work` 持续领取当前项目的就绪任务。`work --once` 处理一个，`run ID` 尝试运行指定任务。`list` 列出当前项目的任务。优先级范围为 −100 到 100，同优先级按入队时间排序；重复的 `--depends-on ID` 要求同项目的所有前置任务已通过验证并收到审核。就绪检查发现前置任务以不满足要求的结果结束时，后续任务以 `dependency_failed` 结束，状态和结果中的 `failed_dependency` 标识该前置运行。
- `pause ID` 会在实现与审核的安全边界暂停，`resume ID` 沿用原运行 ID 和已完成的阶段。`cancel ID` 会请求中止当前执行，`result ID` 可查最终状态。旧 MCP 入口提交的待办可在确认原控制器停止后用 `adopt ID` 纳入队列。
- 提交时指定 `--reuse-sessions`，可按主体、项目、岗位、Worker 实例绑定原生会话。控制器校验引擎、专用 HOME、稳定工作区和 CLI 回传的会话 ID，重复任务从干净源码开始。`sessions` 可查会话映射。默认每个任务使用新会话。
- MongoDB 原子预留全局并发槽、会话和 GUI 资源。GUI 入口与调度器另共享宿主机文件锁。已占用的资源会使任务留在队列；持有者过期后无法发布成果。执行状态不明时保留对账记录和队列资源。管理员核实旧进程停止以及已有成果后，可用 `close-uncertain ID --confirmed-stopped` 关闭未完成的任务。从未领取的还原任务也可关闭，控制器先确认没有活动执行或资源预约。该操作记录取消决定，需要重做时使用新的请求 ID。

### 复验命令

从仓库根目录执行。图形验收需要可创建本地 Unix socket 和用户命名空间；调度验收使用已安装的 `mongod` 建立独立的认证 standalone。测试结束后清理会话和测试数据，显式指定的证据目录会保留。

```bash
AIOS_DESKTOP_EVIDENCE="$PWD/artifacts/desktop44" AIOS_BROWSER_EVIDENCE="$PWD/artifacts/browser45" \
  .venv/bin/python -B -m unittest -v tests.desktop_runtime tests.browser_runtime
.venv/bin/python -B -m unittest -v tests.local_scheduler
.venv/bin/python -B -m unittest discover
.venv/bin/python -B -m unittest tests.master_gateway tests.mongo_submission tests.mongo_recovery
```

桌面验收保留 `before.png`、`after.png` 和 OCR 文本。浏览器验收由实际 Codex 解析配置，Claude CLI 连接到 MCP；协议客户端操作真实 Chromium，核对表单、下载内容、PNG、持久状态和网络隔离。调度验收使用脚本化 Worker 响应，以及真实 Chromium、MongoDB、工作区和验证进程。真实模型的视觉判断、MacBook 端接管及长期服务接入按第 52 步复验。

<a id="local-team"></a>

## 第 47–48 步 · 模型、委派与协作

项目配置管理使用发指令者的工作区绑定。Telegram 的 `/manage worker` 和 `/manage schedule` 把单一目标及允许调整的字段交给本项目规划模型。控制层复核权限、版本和 Worker 配置后应用变更。计划仍以创建者的身份提交。工作区的成品目录供临时制作请求和定时计划复用，文件范围在受理时保存，Drive 交付时按阶段回执和文件名再次核对。[管理和交付手册](User_Manual.md#daily-schedules)

工作区成品可选择 `editorial` 模式。临时交办和定时触发都使用成品登记的撰稿人与独立审核员。要求配图的长文增加一名设计 Worker，审核通过后才生成封面及可选数据图。项目可设置 `editorial.illustrated_pdf=true`，在设计阶段合排正文、封面、带来源的图表及文末参考资料，并保留原稿和独立图片。也可独立设置 `editorial.publish_html=true`，按同一图表位置生成用于手动发布的离线富文本页面。[成品配置、工作分配与文件命名](User_Manual.md#delivery)

`tools.team` 是协作任务的本地入口，沿用上一节的项目、文件清单、数据库连接和资源登记。`config/team.example.json` 定义 Worker、可用角色、模型与预算。复制到 `secrets/team.json` 后，将每个 Worker 的 `home` 改成已为该实例准备的绝对路径，再填写模型等本机参数。需要 Gemini 时，安装并登录 Antigravity CLI（`agy`）。只使用 Codex 和 Claude 的部署不需要安装它。项目的八个技能位于 `skills/`，以下命令把适用的技能和 Hermes 身份写入专用持久目录。

```bash
.venv/bin/python -B -m tools.team_skills --policy secrets/team.json \
  --master-home "$PWD/workspaces/team-profiles/hermes"
team=(.venv/bin/python -B -m tools.team --config secrets/controller.json \
  --policy secrets/team.json --project demo --request signed-difference)
"${team[@]}" refresh-health
"${team[@]}" agents
"${team[@]}" model-status
```

每个 Worker 使用独立 HOME。需要模型连接时，在 Worker 的 `model_origin` 登记一个 HTTPS 来源或明确的 IPv4 回环服务端口。Gemini 个人订阅使用 [Antigravity CLI](User_Manual.md#gemini-subscription) 复用部署用户的文件式登录。Gemini 的服务地址固定，控制器拒绝自定义端点。规划 profile 可配置本机 Claude CLI、Codex CLI，或兼容 Chat Completions 的端点。以下端点型 profile 的`auth` 可选 `local`、`api_key` 或 `oauth`。后两种使用各自的 `credential_file`。管理员以 `approved_fallback` 指定允许的备用模型，并在启用前使用 `probe-model PROFILE` 分别验证主备。每个项目可在控制台「项目设置 → 模型与数据权限」收紧主备规划配置和任务资料等级。有效范围取项目与部署许可的交集。新协作任务的 `data_class` 默认为 `public`，提交内部或受限资料时显式指定 `internal` 或 `restricted`。[配置和恢复步骤](User_Manual.md#workers)

`refresh-health` 检查到期的规划模型和使用独立模型端点的文本角色。本机订阅 CLI 的文本角色直接按项目配置接单，手动角色探测可用于诊断。检查结果的有效期由 `health_seconds` 决定。操作员须在指定资源上完成观察探针。使用本地测试站点时可运行 `probe claude operator --resource browser:demo --expect 页面上的校验文字`。使用公开 HTTPS 文档时可指定页面并核对标题，例如 `probe codex operator --resource browser:eth-btc --url https://doc.rust-lang.org/cargo/commands/cargo-test.html --expect "cargo test - The Cargo Book"`。GUI 探测默认按内部资料处理。仅当测试页面、会话及可能看到的内容均为公开资料时，可加 `--data-class public` 验证只允许公开资料的项目。探测和正式任务遵循同一份项目网站权限。桌面探针使用 `desktop:编号`，以实际截图上的文字作为期望值。资源探测记录 CLI 版本，操作员须持有该资源有效的验证记录。模型探针和实际决策共用额度，按 UTC 日期和 `quota_group` 记录调用次数。令牌数缺失记为 unknown；启用令牌预算时，未知用量会暂停该额度组后续调用。

以下任务示例保存到 `secrets/task.json`。纯文本项目可省略项目配置中的 `source_files` 和 `test_file`。工程师任务需要授权源码和原始回归测试。任务可只填 `objective`，由控制器匹配模式，或让 Hermes 建议计划。指定的角色、Worker、模型允许列表、数据分类及 GUI 资源均由控制器校验。

```json
{
  "objective": "修复带符号减法，使原始回归测试通过",
  "assignments": {"engineer": "codex", "reviewer": "claude", "qa": "claude"},
  "rounds": 2
}
```

```bash
"${team[@]}" submit --task-file secrets/task.json
"${team[@]}" run
"${team[@]}" result
"${team[@]}" export-context
```

使用 Hermes 规划时用 `hermes --task-file secrets/task.json` 提交。控制器从已安装的 Hermes 环境启动独立挂载的进程，检查其实际提交给推理接口的工具清单，并验证 MCP 提交的回执。多套 Hermes 安装并存时，通过 `hermes_executable` 指定环境中的 `bin/hermes`。持续派发已有任务时，在上一节的控制器 JSON 中设置 `team_policy` 为策略文件的绝对路径，即可使用 `tools.local_tasks work`。每次新任务使用新的 `--request`，从终端重查或恢复沿用原值。

| 输入任务 | 默认执行方式 | 可核对的成果 |
|---|---|---|
| 问答、小修改 | Single，可用 `single_role` 指定一个岗位 | Worker 原文；单工程师修改另有控制器原始测试结果 |
| 完整开发 | Pipeline，设计 → 实现 → 复核 → QA，可指定 PM 提供验收条件 | 冻结的补丁、交接记录、原始测试 |
| 多来源调研 | Parallel，两个不同 Worker 独立工作 | 各自 Git 副本、带来源的汇总 |
| 数学分析、安全审核 | Debate，Codex 与 Claude 交叉质疑，Master 仲裁；安全审核追加复核 | 每一轮意见、仲裁摘要、保留的分歧 |
| Bug 修复 | Review & Repair | 复核和 QA 均通过才能交付，达到上限返回 `changes_required` |
| 网页或桌面 | 绑定浏览器的 Single，或绑定桌面的 Pipeline | 对应工具服务记录的快照或截图操作及内容哈希 |

已接单的确定性流程可在 Master 离线期间继续。需新决策时，`status` 返回 `waiting_master`；没有合格 Worker 时返回 `waiting_worker`。恢复条件后，已有计划使用 `resume`，待接单请求使用原任务文件重新提交。无法确认已启动 Worker 的结果时，状态为 `needs_reconciliation`。运行日志与补丁位于项目成果目录的 `teams/<run_id>/`，每次读取完成结果均重新验证哈希。

`context` 读取项目记忆及版本，`context --version N` 可复查历史快照，`remember 版本 decisions 文本` 带版本写入。`send 收件角色 幂等键 消息类型 正文` 和 `messages 收件角色` 操作当前任务的持久消息。Worker 可在结构化结果中发出问题、回答或审核意见。控制器验证角色来源、收件岗位与成果，等并行分支全部结束后才投递该轮消息。下游阶段在结果验证后确认消费，重启可继续读取。并行工作各用独立 clone，控制器在自己的 Git worktree 检验原始测试。原项目是否已经初始化 Git 不影响使用。

本地复验使用真实的 Hermes、Chromium、私有 MongoDB 和 Git。常规回归使用回环服务和可重复的 Worker 输出，Gemini 订阅通过独立环境中的 Antigravity CLI 单独实测。实际厂商认证和视觉理解列入第 52 步。全仓回归通过 29 项单元测试和 48 项集成测试，Ruff 通过，BasedPyright 零错误、零告警。第 47–48 步的专项复验命令如下。

```bash
.venv/bin/python -B -m unittest -v tests.native_model_runtime tests.team_runtime
```


## 已有流程复验 · 本地补丁、测试结果和审核意见

选一个能用一条测试复现的问题。手册以减法函数算错负数为例，需要 Python、已认证的 Codex 和 Claude，以及不含真实业务数据的受限工作区。技术参考中的手工命令使用 Git 生成补丁。[CLI 安装与认证](Personal_AI_OS_Technical_Reference.md#ref-2) · [运行时隔离](Personal_AI_OS_Technical_Reference.md#ref-9-1)

1. 先跑测试，看到预期的失败。让 Codex 修复函数，只开放本次测试工作区的写权限。
2. 人工用原测试复跑，保存补丁和测试输出。将同一版本交给只读的 Claude，取得独立审核意见。整个过程串行，直接使用两个 CLI。
3. 核对三份成果是否对应同一次改动。空输出、测试失败或审核有未解决问题，都要如实记录。中断后由人检查已有成果再继续。

**完成标志**是能打开补丁、看到测试从失败变为通过，并读到 Claude 对这份补丁的结论。到这里就可以用同样的方法处理下一个本地测试任务。

本地 Python 回归任务也可以调用 [`run_local_fix`](../workflows/pipeline.py)。传入任务说明、项目目录、日志目录、要修改的源码文件和一份原始 `unittest` 测试，以及两个 CLI 各自的 HOME 和可信 PATH。在预先隔离的 Linux 环境中运行。流程在临时副本中工作，样例目录无需初始化 Git。每次运行独立保存补丁和前后测试日志，复测通过后才会发送审核。返回值的 `run_dir` 指向本次产物，`review_received` 表示已收到意见，是否采纳由人决定。

在框架根目录执行 `python3 -B -m unittest tests.test_local_pipeline -v` 可复验这条流程。该测试模拟两个模型 CLI，减法用例由独立 Python 进程实际执行。

审核者可在 `review-input.json` 中对照两份测试快照。`baseline_test.content` 是启动实现者前保存的原测试，`baseline_test.sha256` 根据原始字节计算。`files[test_file]` 是从实现者的工作副本读回、用于复测的测试内容。控制层逐字节核对两份快照，一致后才复测。

复测通过后，控制层重读 `fix.patch`，对磁盘补丁和审核材料中的补丁正文分别计算 SHA-256，并按 UTF-8 对基线和复测两份测试正文复算。每项的声明值、各来源实测值和比对结果都写入 `controller_sha256_checks`。摘要不符时流程停在审核前。审核者引用这份记录时注明“控制层实测”，单独给出对代码的静态判断。只有实际运行哈希工具才能报告独立复算值。

**按任务指定 Worker。** `run_local_fix` 默认由 Codex 实现、Claude 只读审核。要让 Claude 写、Codex 审，在本次调用中传入 `engineer="claude", reviewer="codex"`。也可以只指定一个岗位，或通过 `workers` 传入本地实例表并按实例名选择。每次调用独立取默认值，控制层始终用原测试验证补丁。运行目录中的 `workers.json` 记录两个岗位实际选定的实例和引擎。[任务分工规则](Personal_AI_OS_Technical_Reference.md#ref-6-2a)

## 已有流程复验 · 模拟私聊、持久化与断点恢复

以下是第 43 步基线的复验方法，使用一个测试项目和一条串行的“实现 → 验证 → 审核”流程。真实 Bot 与常驻数据库的接入见第 52 步。

1. **接入执行与恢复。** 把两条 CLI 调用封装为受限 Adapter，用 LangGraph 串起固定流程。MongoDB standalone 保存 checkpoint 和稳定的执行 ID。让控制进程在补丁与测试结果落盘后重启，验证下一步能直接进入审核。[Worker 输出验证](Personal_AI_OS_Technical_Reference.md#ref-6-3) · [持久化实验](Personal_AI_OS_Technical_Reference.md#ref-6-9) · [重启对账](Personal_AI_OS_Technical_Reference.md#ref-6-10)
2. **复验可信收发。** Hermes 通过受限 MCP 委派任务。使用模拟收发端验证成功、无可用 Worker、取消和验证器异常四种情况。[最小工具清单](Personal_AI_OS_Technical_Reference.md#ref-5b-3) · [收发验收](Personal_AI_OS_Technical_Reference.md#ref-5b-7)
3. **复验控制器重启。** 用原任务 ID 取回补丁、测试和独立审核意见，核对重启前后的补丁哈希与 Codex 启动次数。[重启对账](Personal_AI_OS_Technical_Reference.md#ref-6-10)

**复验审核前的断点恢复。** 在有 `mongod` 的 Linux 机器上，从框架根目录执行以下命令。演练会建立启用认证的临时 standalone，在私有目录内监听 Unix socket，临时控制账号仅有测试库的 `readWrite` 权限。测试结束后会关闭实例并清理临时目录。

```bash
uv venv --python 3.10 .venv
uv pip install --python .venv/bin/python -r requirements-recovery.lock
.venv/bin/python -B -m unittest -v tests.mongo_recovery
```

已有项目虚拟环境时，从安装依赖这一步开始。[恢复入口](../workflows/mongo_recovery.py) 用 `start(run_id, ...)` 创建任务，控制进程重启后用 `resume(run_id)` 继续。两个进程连接同一测试库，使用同一成果目录和 Worker 配置。MongoDB 保存 LangGraph checkpoint、执行状态和文件哈希，补丁、测试日志及审核材料保存在成果目录中。演练会在实现与验证记录已写入、图尚未进入审核时强制终止控制进程。恢复时校验原文件，审核者读取同一份材料。若记录只能证明 Worker 已启动，或文件缺失、校验失败，流程会停下等待核对。

**复验 MCP 白名单。** 在仓库根目录用项目虚拟环境运行以下命令。测试用官方 MCP 客户端启动本地网关子进程，通过标准输入输出枚举和调用工具，可在接入 Hermes 前独立运行。

```bash
uv pip install --python .venv/bin/python -r requirements-gateway.lock
.venv/bin/python -B -m unittest -v tests.master_gateway
```

[本地策略](../config/master_tools.yaml) 初始只开放 `list_agents`。它返回已登记的 Worker ID、引擎和角色。该清单只描述配置，运行健康状态另行验证。[网关入口](../tools/orchestrator_mcp/server.py) 可用 `.venv/bin/python -m tools.orchestrator_mcp.server` 启动，管理员可用 `--codex-home`、`--claude-home` 登记内置实例，两项均省略时清单为空。网关启动时核对策略与已绑定的处理函数，配置中出现缺少实现的操作即退出。管理员修改策略后重启子进程即可生效。Hermes 的 `multiagents` 配置已实测可枚举 Codex 和 Claude，两者均支持实现与审核。[工具白名单设计](Personal_AI_OS_Technical_Reference.md#ref-5b-3)

**从本地提交计划。** 可信调用方为每条用户请求启动一个 stdio 网关，并在重试时使用原绑定。启动环境通过 `AIOS_MONGO_URI` 提供带数据库名的 MongoDB 连接串。启动参数在两个 Worker 的 HOME 之外增加 `--config config/submission_tools.yaml --request-context /path/to/request.json`。[提交策略](../config/submission_tools.yaml)

绑定文件由控制层提供。以下路径应替换为本地测试项目和受信任的 CLI 目录。

```json
{
  "request_id": "request-001", "principal_id": "local-operator", "project_id": "project-001",
  "project": "/srv/aios/subtraction", "source_files": ["calculator.py"],
  "test_file": "test_calculator.py", "worker_path": "/srv/aios/worker-bin",
  "artifact_root": "/srv/aios/results"
}
```

调用 `submit_plan` 时传入[结构化计划示例](Personal_AI_OS_Technical_Reference.md#ref-6-2a)。省略两个子任务的 `engine` 和 `worker_id` 时，默认由 Codex 实现、Claude 审核。每个岗位都可单独指定。返回的 `accepted` 表示已持久化，回执包含 `run_id`、`thread_id`、计划哈希与分工。同一绑定并发提交或重启后重试同一计划，均返回原回执。同一绑定换计划会被拒绝。执行由控制层使用原 `run_id` 单独调用 `resume`。[提交实现](../workflows/plans.py)

**查询本次请求的任务状态。** 在绑定请求的网关调用 `get_task_status({})`，或传入提交回执中的 `run_id`。工具从 MongoDB 读取提交记录和执行记录，返回 `request_id`、`run_id` 和 `status`。网关同时核对用户、项目和请求。其他绑定的任务和不存在的任务返回同一个错误。若使用 Hermes，还需在该请求会话的工具白名单中包含 `get_task_status`。

| `status` | 控制层已记录的事实 |
|---|---|
| `worker_unavailable` | 本次 Telegram 请求的计划因岗位检查失败而未受理。`role` 指出实现或审核岗位，`reason` 给出失败原因。 |
| `accepted` | 计划已受理，尚无执行记录。 |
| `prepare_started`、`review_started` | 控制层已领取相应阶段，尚无结束记录。控制进程中断后也可能停在这里，需另行核对进程是否存活。 |
| `cancel_requested` | 已记录取消请求，已领取的阶段尚未确认停止。原私聊可继续查询。 |
| `cancelled` | 任务已取消。后续恢复和查询均返回此状态。 |
| `ready_for_review` | 实现和复测已结束，已生成审核材料。 |
| `baseline_failed_to_reproduce`、`implementation_failed`、`tests_failed`、`verification_failed` | 实现与验证阶段已经结束，状态标明了停止的原因。 |
| `verifier_error` | 执行期间的验证器抛出异常，或回归进程缺少与退出码匹配的回执。本次任务已停止。再次恢复同一任务时沿用此状态。 |
| `review_received`、`review_failed` | 前者表示已收到审核意见，具体结论见意见正文。后者表示审核调用失败。 |
| `needs_reconciliation` | 已有记录的阶段顺序、状态或结果不一致，需由控制层核对。 |

**取回已审核的结果。** 在同一请求会话的 Hermes 白名单中启用 `get_task_result`，调用 `get_task_result({})` 或传入回执的 `run_id`。绑定文件的 `artifact_root` 填控制层运行 `MongoFixWorkflow` 时使用的成果目录绝对路径。查询可使用该数据库的只读账号。

收到审核意见前或流程失败时，查询返回与 `get_task_status` 相同的状态信息。状态为 `review_received` 时，网关核对执行记录、磁盘文件的 SHA-256，以及审核意见对应的那一版输入。核对通过后返回补丁正文与摘要、原测试文件名与修复前后的退出码，以及审核者的实例、引擎与意见正文。退出码从 `1` 变为 `0` 表示本次复现和复测通过，是否采纳补丁由调用方结合审核意见决定。文件缺失、内容变更或旧审核记录缺少摘要时，结果查询报错，仍可单独查询任务状态。

安装上面的两个依赖锁文件后，运行 `.venv/bin/python -B -m unittest -v tests.mongo_submission tests.mongo_recovery`，可在临时认证数据库中复验并发去重、角色校验，以及受理后单独执行的流程。

**用模拟 Telegram 私聊提交任务。** 本地入口从标准输入读取一条 Bot API Update。已配置用户在本人私聊中用 `/fix 任务说明` 提交请求，用 `/stop <run_id>` 取消已受理的任务。管理员给每个数字用户 ID 绑定一个项目。接真实 Bot 时，Update 必须来自已验证的 Telegram 传输。消息 ID 在聊天内唯一，入口用本地 Bot ID、聊天 ID 和消息 ID 组成请求标识。[Telegram 消息字段](https://core.telegram.org/bots/api#message)

在控制层准备 `routes.json`。以下 ID 用于模拟，路径与前面的测试项目配置一致。

```json
{
  "bot_id": 9001,
  "users": {
    "101": {
      "project_id": "project-001", "project": "/srv/aios/subtraction",
      "source_files": ["calculator.py"], "test_file": "test_calculator.py",
      "worker_path": "/srv/aios/worker-bin", "artifact_root": "/srv/aios/results"
    }
  }
}
```

在已设置 `AIOS_MONGO_URI` 的终端输入这条模拟消息。

```bash
.venv/bin/python -B -m tools.telegram_ingress --routes routes.json <<'JSON'
{"update_id":20,"message":{"message_id":7,"from":{"id":101,"is_bot":false},"chat":{"type":"private","id":101},"text":"/fix 修复负数减法"}}
JSON
```

`received` 表示 MongoDB 已保存请求。控制层将回执中的 `objective` 交给 Hermes，并用 `--telegram-request tg-9001-101-7` 代替原来的 `--request-context` 启动该请求的 MCP 会话。Hermes 调用 `submit_plan` 成功后，计划状态为 `accepted`，两份回执中的 `run_id` 相同。并发投递或重启后重投同一消息、提交同一计划，都会沿用原回执。同一消息的任务说明或项目绑定发生变化时，入口拒绝重投。可用以下命令复验入站和任务受理的完整链路。

```bash
.venv/bin/python -B -m unittest -v tests.mongo_submission.SubmissionTests.test_telegram_redelivery_through_ingress_and_mcp tests.mongo_submission.SubmissionTests.test_telegram_rejects_unauthorized_input_and_conflicting_replays
```

**模拟 Telegram 回复。** 控制层使用同一份管理员路由配置和入站回执的 `request_id` 生成一次回复。下面的命令把模拟发送端收到的一条消息写到标准输出，可以使用 MongoDB 只读账号，无需 Bot Token。

```bash
.venv/bin/python -B -m tools.telegram_reply --routes routes.json --request tg-9001-101-7
```

**取消正在执行的任务。** 在原 Bot 的同一私聊中，以新消息发送 `/stop <run_id>`，其中 `run_id` 取自原任务回执。入口核对发送者和当前项目绑定，直接将取消请求写入 MongoDB。取消回执包含原 `/fix` 的 `request_id`，可直接用于上面的回复命令。已经结束的任务保留原结果。

尚未执行的任务可立即确认取消。执行中的控制器发现取消请求时，会终止当前 Worker 或回归测试的进程组，关闭该阶段的执行记录。原消息的回复随之从“已请求取消”变为“任务已取消”。重复发送取消消息或重启后恢复任务，都只会得到状态，不会再次启动 Worker 或生成成果附件。若控制器异常退出并留下尚未关闭的执行记录，状态会停留在 `cancel_requested`，需先核对原进程。

回复目标由原私聊和消息 ID 决定。刚收到请求时显示“已收到任务请求”。提交计划时，如果指定的 Worker 未注册、岗位未获授权、引擎配置无效、运行目录不可访问或 CLI 不可执行，控制层会在原请求上记录失败的岗位和原因。网关重启或同一消息重投后，原私聊仍可查询这条记录。恢复 Worker 后可重新提交计划，受理成功后沿用原 `run_id` 并显示执行进度。

收到审核意见后，控制层重新校验本次成果，Telegram 默认发送审核、测试和补丁的文字内容。显式请求原始 JSON 时，可取得补丁全文、SHA-256、原测试文件及前后退出码、审核者和意见正文。固定流程的原始模拟回执将这些字段放在 UTF-8 附件 `result.json` 中。审核者要求修改时，附件保留其原文。模拟发送记录的 `document.content` 是完整附件内容。[Telegram 文本消息](https://core.telegram.org/bots/api#sendmessage) · [Telegram 文件消息](https://core.telegram.org/bots/api#senddocument)

每次运行都会重新读取状态和核验证据。成果被更改时只生成“已暂缓交付”的状态消息。请求不存在、Bot 不匹配或管理员已变更绑定时，命令返回非零，标准输出为空。

若在交付时验证器自身抛出异常，原私聊只收到“成果验证器运行异常，已暂缓交付”。控制层保留已收到的审核意见。验证器恢复后，可用原请求再次查询，全部材料重新核验通过才会生成附件。

```bash
.venv/bin/python -B -m unittest -v tests.mongo_submission.SubmissionTests.test_simulated_sender_only_replies_to_the_bound_private_message tests.mongo_recovery.MongoRecoveryTests.test_telegram_reply_delivers_only_the_verified_result
.venv/bin/python -B -m unittest -v tests.mongo_submission.SubmissionTests.test_telegram_worker_blocker_survives_restart_and_allows_retry
.venv/bin/python -B -m unittest -v tests.mongo_recovery.MongoRecoveryTests.test_stop_running_worker_from_original_chat tests.mongo_recovery.MongoRecoveryTests.test_stop_is_bound_to_original_chat_and_unfinished_run tests.mongo_recovery.MongoRecoveryTests.test_stop_with_unconfirmed_execution_remains_pending_across_restart
.venv/bin/python -B -m unittest -v tests.mongo_recovery.MongoRecoveryTests.test_regression_verifier_fault_is_durable_and_stops_review tests.mongo_recovery.MongoRecoveryTests.test_review_input_verifier_fault_stops_before_reviewer_launch tests.mongo_recovery.MongoRecoveryTests.test_telegram_reply_delivers_only_the_verified_result
```

本次复验通过时，从模拟私聊提交一次请求，中途重启控制器，仍能用原任务 ID 取得同一份结果，Codex 对该工作项只启动一次。

### 49.1 · 在本机审批一个具体动作

从可信控制终端操作。选择已由 `tools.team submit` 受理的项目和请求，使用该项目的控制器配置、协作策略和已配置的 `AIOS_MONGO_URI`。控制器从配置读取审批人身份。Worker 和 Hermes 的工具清单不提供人工决定或领取命令。

例如，为账号 A 的稳定外部用户 ID `account-101` 准备一份草稿。把附件 `poster.png` 放在已绑定的项目根目录，并在终端准备以下 `draft.json` 文件。

```json
{
  "operation": "publish",
  "task_id": "editorial",
  "account_id": "A",
  "external_user_id": "account-101",
  "draft_id": "event-notice",
  "draft_version": 1,
  "text": "活动周五开始。请从南门入场。",
  "media": ["poster.png"]
}
```

将以下示例的配置路径、项目名和请求 ID 替换为该任务的实际值。创建动作后，用同一标识查看账号、完整正文、按顺序列出的附件路径、大小、SHA-256 和 UTC 截止时间。附件总量上限为 8 MiB。若需打开原件，`attachment` 返回冻结时的字节，索引从 0 开始。

```bash
team=(.venv/bin/python -B -m tools.team --config controller.json --policy config/team.example.json --project project-001 --request event-request)
"${team[@]}" approval request platform:event-v1 --action-file draft.json --ttl 900
"${team[@]}" approval show platform:event-v1
mkdir -p artifacts/approval
set -o pipefail
"${team[@]}" approval attachment platform:event-v1 0 | jq -er '.base64' | base64 --decode > artifacts/approval/reviewed-poster.png
```

核对内容后，将下方的 `REVIEWED_SHA256` 替换为刚查看的 `action_hash`。批准后，领取命令会重新读取当前草稿与附件，匹配后返回获准的快照并将状态置为 `EXECUTING`。本地领取的回执记录消费状态。

```bash
"${team[@]}" approval approve platform:event-v1 --action-hash REVIEWED_SHA256
"${team[@]}" approval claim platform:event-v1 --action-file draft.json
```

要拒绝待审稿，使用 `approval reject platform:event-v1 --action-hash REVIEWED_SHA256`。要修改待审或已获批的稿件，先用 `approval invalidate platform:event-v1 --action-hash REVIEWED_SHA256` 作废旧动作，再更新草稿版本，并以新标识（例如 `platform:event-v2`）请求审批。遇到终端断线，用 `approval show` 查询已保存的状态。看到 `EXECUTING` 表示原执行者已领取。

普通任务使用 `task:<id>`，动作文件包含 `task_id`、`operation` 和完整 `parameters` 对象，同样通过 `request`、`show`、人工决定和 `claim` 操作。发布动作和审批决定保存在同一条 `platform_actions` 记录中，普通任务审批保存在 `approvals`。

本地验收使用已安装的 `mongod`，以独立数据目录启动经过认证的测试实例。在仓库根目录执行以下命令即可复验。

```bash
.venv/bin/python -B -m unittest -v tests.approval_runtime
```

<a id="local-vault"></a>

### 49.2 · 在本机保管账号凭证

本步使用模拟凭证。管理员在可信终端选择项目、账号和凭证引用，控制器从配置读取主体身份。`credentials` 集合保存密文，密钥单独存放在控制器用户的 `~/.config/aios/vault/`。该目录权限为 `0700`，每个版本的密钥文件权限为 `0600`。

**录入和验证。** 示例假定已设置 `AIOS_MONGO_URI`，项目 `demo` 已登记在 `secrets/controller.json`。首次使用时初始化版本 1，然后在 `store` 的隐藏提示中输入测试值。重开终端后可用 `verify` 核对密文是否仍能用对应密钥解密。

```bash
vault=(.venv/bin/python -B -m tools.vault)
binding=(--config secrets/controller.json --project demo --account A --reference api-token)
"${vault[@]}" init-key 1
"${vault[@]}" store "${binding[@]}" --version 1
"${vault[@]}" status "${binding[@]}"
"${vault[@]}" verify "${binding[@]}"
```

**轮换和撤销。** 初始化更高版本，然后按引用运行 `rotate`。中断后可用 `status` 查看版本，并以相同目标版本重试。保留旧密钥，直至相关凭证全部轮换并通过验证。

```bash
"${vault[@]}" init-key 2
"${vault[@]}" rotate "${binding[@]}" --version 2
"${vault[@]}" verify "${binding[@]}"
```

确定停用该凭证时，执行 `"${vault[@]}" revoke "${binding[@]}"`。这会清除该引用的本地密文，后续读取会失败。需要重新录入时使用新引用。外部平台上的令牌另由该平台撤销。

**凭证与恢复。** 密钥、`credentials` 密文、令牌和浏览器会话均不备份、不进入 Git。当前单机部署停用整库快照。异机恢复列入[原第 15 项](Local_Acceptance_and_Deployment.md#remaining-work)，重建时按最新权限重新登记账号并授权。

以下集成测试在独立目录生成测试密钥，使用认证 MongoDB 及 `mongodump`、`mongorestore` 复验恢复，并从协作 Worker 的 Bubblewrap 环境检查密钥和数据库连接信息的可见性。固定补丁流水线和协作 Worker 均使用 `workers.native_runtime` 的隔离挂载。通用网站与 API 的真实账号接入和验收安排在未来升级。

```bash
.venv/bin/python -B -m unittest -v tests.vault_runtime
```

### 第 49.3–52 步 · 账号、管理界面与部署

账号登记、审核发布、Web 与 Telegram 入口、systemd、急停、备份还原和真实接入顺序见[本地验收与真实接入](Local_Acceptance_and_Deployment.md)。

项目每日计划扩展使用第 51 步的常驻调度服务提交到期工作，由现有 Worker 消费后台规划队列。计划按创建者及项目工作区持久化，管理入口为 Web、Telegram 和 FastAPI。[成员操作](User_Manual.md#daily-schedules) · [接口与架构](Personal_AI_OS_Technical_Reference.md#ref-8) · [集成验证](../tests/project_schedules.py)
