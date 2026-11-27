# Personal AI OS 实施手册 v1.4

在家用 Linux 服务器上，先用两个 CLI 完成一个真实可检查的小改动，再把同一任务接到 Telegram 并支持断点恢复。已有可用的 CLI 和隔离工作区，就可以直接从修复示例开始。[修复示例](Personal_AI_OS_Technical_Reference.md#ref-2-7)

## 阶段一 · 在本地拿到补丁、测试结果和审核意见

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

## 阶段二 · 从 Telegram 提交同一个任务，重启后继续

复用阶段一的测试、角色分工和成果格式。只开放一个测试项目、一个主模型和一条“实现 → 验证 → 审核”的固定流程，并发设为 1。

1. **接入执行与恢复。** 把两条 CLI 调用封装为受限 Adapter，用 LangGraph 串起固定流程。MongoDB standalone 保存 checkpoint 和稳定的执行 ID。让控制进程在补丁与测试结果落盘后重启，验证下一步能直接进入审核。[Worker 输出验证](Personal_AI_OS_Technical_Reference.md#ref-6-3) · [持久化实验](Personal_AI_OS_Technical_Reference.md#ref-6-9) · [重启对账](Personal_AI_OS_Technical_Reference.md#ref-6-10)
2. **接入可信收发。** Hermes 只通过受限 MCP 委派任务。Telegram 从第一条可见消息起只发送可信状态或已验证成果。用测试 Bot 验证成功、无可用 Worker、取消和验证器异常四种情况。[最小工具清单](Personal_AI_OS_Technical_Reference.md#ref-5b-3) · [收发验收](Personal_AI_OS_Technical_Reference.md#ref-5b-7)
3. **验收常驻服务。** 用原任务 ID 取回补丁、测试和独立审核意见，核对重启前后的补丁哈希与 Codex 启动次数。开放生产任务前验证权限隔离、独立紧急停止及备份恢复。[生产验收](Personal_AI_OS_Technical_Reference.md#ref-9-7)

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

收到审核意见后，控制层重新校验本次成果，将补丁全文、SHA-256、原测试文件及前后退出码、审核者和意见正文放在一份 UTF-8 附件 `result.json` 中。审核者要求修改时，附件保留其原文。模拟发送记录的 `document.content` 是完整附件内容。[Telegram 文本消息](https://core.telegram.org/bots/api#sendmessage) · [Telegram 文件消息](https://core.telegram.org/bots/api#senddocument)

每次运行都会重新读取状态和核验证据。成果被更改时只生成“已暂缓交付”的状态消息。请求不存在、Bot 不匹配或管理员已变更绑定时，命令返回非零，标准输出为空。

若在交付时验证器自身抛出异常，原私聊只收到“成果验证器运行异常，已暂缓交付”。控制层保留已收到的审核意见。验证器恢复后，可用原请求再次查询，全部材料重新核验通过才会生成附件。

```bash
.venv/bin/python -B -m unittest -v tests.mongo_submission.SubmissionTests.test_simulated_sender_only_replies_to_the_bound_private_message tests.mongo_recovery.MongoRecoveryTests.test_telegram_reply_delivers_only_the_verified_result
.venv/bin/python -B -m unittest -v tests.mongo_submission.SubmissionTests.test_telegram_worker_blocker_survives_restart_and_allows_retry
.venv/bin/python -B -m unittest -v tests.mongo_recovery.MongoRecoveryTests.test_stop_running_worker_from_original_chat tests.mongo_recovery.MongoRecoveryTests.test_stop_is_bound_to_original_chat_and_unfinished_run tests.mongo_recovery.MongoRecoveryTests.test_stop_with_unconfirmed_execution_remains_pending_across_restart
.venv/bin/python -B -m unittest -v tests.mongo_recovery.MongoRecoveryTests.test_regression_verifier_fault_is_durable_and_stops_review tests.mongo_recovery.MongoRecoveryTests.test_review_input_verifier_fault_stops_before_reviewer_launch tests.mongo_recovery.MongoRecoveryTests.test_telegram_reply_delivers_only_the_verified_result
```

**完成标志**是从 Telegram 提交一次请求，中途重启一次，仍能用原任务 ID 取得同一份结果，Codex 对该工作项只启动一次。

## 按需启用

| 遇到的实际需求 | 再接入的能力 |
|---|---|
| 任务需要操作网页或桌面 | 先用一个测试页面或一个桌面完成“观察、操作、复核”。[浏览器](Personal_AI_OS_Technical_Reference.md#ref-3) · [桌面](Personal_AI_OS_Technical_Reference.md#ref-4) |
| 单条流水线已无法满足协作需求 | 增加并行、修复循环或共享记忆。[协作模式](Personal_AI_OS_Technical_Reference.md#ref-7-2) |
| 需要可视化管理或模型切换 | 增加 Dashboard 或备用模型。[管理界面](Personal_AI_OS_Technical_Reference.md#ref-8-2) · [模型管理](Personal_AI_OS_Technical_Reference.md#ref-5a) |
| 业务确实需要登录或对外发布 | 接入账号 Handler，先通过模拟账号的审批、撤销与故障恢复测试，再单独授权真实账号。[账号上线条件](Personal_AI_OS_Technical_Reference.md#ref-8a-10) |

配置、命令、数据模型和各模块的详细验收项收在[技术参考](Personal_AI_OS_Technical_Reference.md)。
