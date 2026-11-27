# 本地验收与真实接入

## 本机入口

本地部署使用本仓库的固定 Python 环境、Dashboard 构建以及一个独立的 MongoDB standalone。数据库只监听项目私有的 Unix socket。系统安装的 mongod 服务可以继续使用自己的数据目录、端口和账号。

在仓库根目录运行下列命令。首次初始化生成数据库账号和控制台令牌。重复执行保留已有数据、令牌和人工调整的配置。初始化和离线复验需要项目专用数据库已停止。

```bash
uv venv --allow-existing --python 3.10 .venv
uv pip install --python .venv/bin/python -r requirements-control.lock
npm --prefix dashboard ci
npm --prefix dashboard run build
.venv/bin/python -B -m tools.local_deployment init
.venv/bin/python -B -m tools.local_deployment verify
```

| 路径 | 用途 |
|---|---|
| `data/local/mongo`、`data/local/socket` | 持久数据库文件和私有 socket。库名为 `personal_ai_os` |
| `secrets/local/services.env` | 服务的本机环境。控制器仅使用该库的 `readWrite` 身份 |
| `secrets/local/database.json` | 仅供管理员使用的初始化凭证，另含该库的只读账号 |
| `secrets/local/admin.token`、`access.json` | 在可信本机打开令牌文件登录控制台。访问表用 SHA-256 摘要匹配令牌，并绑定项目、主体与管理权限 |
| `secrets/local/controller.json`、`team.json` | 项目、Worker HOME、角色和模型策略。新部署的 Worker 初始禁用，完成对应认证和探测后启用 |
| `artifacts/deployment/units` | 与当前仓库绝对路径绑定的 systemd 用户单元 |
| `data/local/state`、`artifacts/local` | 全局停止标记、动态项目与控制器成果 |

`verify` 独立启动已初始化的数据库，验证控制器权限，启动调度恢复进程和 API，分别检查匿名拒绝及授权成功，随后关闭本轮进程。它适用于启动常驻服务前的离线复验。

### 启动常驻服务

在登录了该 Linux 用户、可以访问其 systemd 用户管理器的终端执行。目标默认启动专用数据库、API、调度、Worker 服务及两个定时器。桌面、noVNC 和 Telegram 可在各自配置就绪后分别启用。

```bash
systemctl --user link "$PWD"/artifacts/deployment/units/aios*
systemctl --user daemon-reload
systemctl --user enable --now aios.target
systemctl --user status aios-mongo aios-api aios-orchestrator aios-worker --no-pager
systemctl --user list-timers 'aios-*'
```

控制台监听 `http://127.0.0.1:8080/`。MacBook 可使用 `ssh -L 8080:127.0.0.1:8080 用户@主机` 再打开本机同一地址。接管桌面时还需转发该桌面的 `web_port`。管理员设置 `viewer_password_file`，在 noVNC 窗口输入对应密码。接管会撤销旧 Worker grant，交还后由管理员发放新 grant。若需要退出登录后继续运行，由主机管理员为部署用户开启 linger。

目标服务器使用既有 MongoDB 时，使用该服务器提供的认证 URI、专用数据库及权限，单独渲染单元，保留现有数据库服务的管理方式。

```bash
.venv/bin/python -B -m tools.services render --output "$PWD/artifacts/external-db-units" --environment "$PWD/secrets/production.env"
```

### 管理账号与发布

1. 使用 `tools.team probe` 验证实际执行实例的角色。管理员在 Dashboard 的「外部账号」登记平台、固定 origin、外部账号 ID、策略版本、各角色权限及 Persona。API 账号的 `credential_ref` 指向凭证库。令牌由管理员在可信终端录入。[凭证管理](Personal_AI_OS_Implementation_v1.4.md#local-vault)
2. 通用网站使用 `AIOS_LOGIN_DISPLAY` 和 `AIOS_LOGIN_AUTHORITY` 对应的独立管理员显示器。用「核验身份 / 授权」打开登录，人工完成 MFA 后选择「完成登录」。X 的 OAuth 使用预先登记的客户端及 `/oauth/callback`。只有核对外部身份后，控制器才会激活账号。
3. 需要读某个账号的任务，在任务 JSON 中指定 `"account_reads":{"researcher":["账号ID"]}`。控制器在已分配角色的回合内调用固定读取操作，将选定的数据交给 Worker。凭证与浏览器登录状态留在控制器。
4. 草稿记录来源、正文、附件和版本。经校验的 Researcher、Reviewer 执行记录可分别提交到 `/drafts/{ref}/from-research` 和 `/from-review`。人工查看账号、完整快照和媒体后批准。只有可信发布入口能消费批准。远端结果不明时在可信终端对账，禁止对同一未知动作自动重发。

```bash
.venv/bin/python -B -m tools.accounts --config secrets/local/controller.json --policy secrets/local/team.json --project local --request REQUEST_ID reconcile ACTION_ID --post-id POST_ID
```

Telegram 使用 `AIOS_BOT_TOKEN_FILE` 指向私有令牌文件，`access.json` 中的 `bot_id` 和 `telegram` 将实际 Bot 和私聊用户绑定到可信主体。固定 `/fix` 流程要求主体为 `telegram-<私聊用户ID>`。普通任务支持 `/mode`、`/agent WorkerID [角色]` 和 `/resource`。先查看 `/approval task:ID` 或 `/approval platform:ID`，再用同一引用批准或拒绝。实际 Bot 身份及收发验收使用专用测试账号。[命令与权限](Personal_AI_OS_Technical_Reference.md#ref-8-3)

### 急停、备份与恢复

部署终端可载入本地生成的环境。急停先在文件系统持久化，再取消队列、撤销待批动作。Web、Bot、CLI 与桌面使用同一停止状态。恢复前须核对仍在运行的任务及已领取的发布动作。

```bash
set -a
. secrets/local/services.env
set +a
.venv/bin/python -B -m tools.operations stop
.venv/bin/python -B -m tools.operations health
```

定时备份通过维护标记关闭新写入，等活动任务退出，暂停本部署的写服务，完成数据库归档和文件校验后恢复之前运行的服务。直接调用 `tools.operations backup` 时先急停，再停用持有写锁的 API、Worker、调度等服务。密钥单独加密保管。将备份与密钥复制到另一存储介质属于部署者的保管责任。

```bash
.venv/bin/python -B -m tools.operations backup "$PWD/backups/manual-001" --files secrets/local/backup-files.json
```

恢复命令为 `tools.operations restore BACKUP_DIR NEW_FILES_DIR`。在独立的恢复环境保持急停，把 `AIOS_MONGO_URI` 指向另一 standalone 上新建的空库，库名也须不同。恢复会核对 SHA-256，重新封锁旧授权、临时租约和结果不明的发布。运行中断产生的部分恢复不能直接开放，改用新的空目标完成恢复并核实成果。确认后用 `tools.operations resume` 恢复调度。可恢复的数据截至最近一次成功备份，恢复耗时取决于实际数据量和存储介质。

## 验收证据

完整回归从仓库根目录执行。扫描模式覆盖显式命名的认证 MongoDB、图形和运维测试模块。

```bash
ruff check .
basedpyright --warnings --pythonpath .venv/bin/python
npm --prefix dashboard run build
AIOS_CHROME="$HOME/.local/share/multiagents/browsers/chromium-1255/chrome-linux64/chrome" xvfb-run -a .venv/bin/python -B -m unittest discover -v -s tests -t . -p '*.py'
```

| 设计清单 | 本地实际检查 | 真实环境复验 |
|---|---|---|
| CLI、会话与恢复 | 结构化终态、独立审核、故障注入、只交付核验成果、重启后原任务与执行次数。见 [恢复测试](../tests/mongo_recovery.py)、[任务入口](../tests/mongo_submission.py)、[调度测试](../tests/local_scheduler.py) | 选定的 CLI 原生登录、生产工作目录及宿主机重启 |
| 浏览器与 Computer Use | 实际 Chromium、受限网络、项目 Profile、XFCE 编辑器输入与截图、真实 noVNC、接管时拒绝旧授权。见 [浏览器](../tests/browser_runtime.py)、[桌面](../tests/desktop_runtime.py)、[Web 端到端](../tests/dashboard_runtime.py) | 从 MacBook 连接，实际视觉模型根据截图完成指定操作 |
| 五种协作模式与项目记忆 | 隔离 Git 工作区、并发分工、分歧、轮数上限、可验证 Worker 证明与记忆。见 [协作测试](../tests/team_runtime.py) | 授权模型对真实任务的执行质量 |
| 模型管理与强制委派 | 已安装 Hermes 调用受限 MCP，校验模型与数据权限、预算、健康、故障、fallback、无 Worker 及伪造成果；原生客户端在隔离环境中的版本与绑定端点。见 [团队测试](../tests/team_runtime.py)、[Master 网关](../tests/master_gateway.py)、[原生模型](../tests/native_model_runtime.py) | 所选真实主备 profile 的授权、配额和流量 |
| 审批、凭证、账号及发布 | 冻结媒体、期限、重放、撤销、双 Worker 只读、隔离密钥与数据库、PKCE、网站登录失效、平台接受后进程崩溃与媒体 ID 对账。见 [审批](../tests/approval_runtime.py)、[保险库](../tests/vault_runtime.py)、[平台回执](../tests/control_runtime.py)、[认证与还原](../tests/management_acceptance.py)、[角色读取](../tests/study_runtime.py) | 真实 OAuth/MFA、平台的角色与应用能力、逐条获批的测试帖 |
| Web 和 Telegram | 真浏览器建项目、提交、执行、审批、查看结果、截图与接管；回环 Bot API 接收首条消息、草稿、编辑、multipart 附件，重投仍只交付一次；取消、无 Worker 和验证器故障仅发送状态。见 [控制台](../tests/dashboard_runtime.py)、[Bot 传输](../tests/local_scheduler.py) | 专用 Bot 在真实客户端的可见状态、编辑及文件 |
| 安全与运维 | 非特权隔离、越权拒绝、超时清理、独占资源、持久急停、认证 standalone 的索引和恢复、补丁及审批核对、重复初始化后的账号权限。见 [调度](../tests/local_scheduler.py)、[恢复](../tests/management_acceptance.py)、[部署](../tests/deployment_runtime.py) | 主机登录与重启、systemd 计时器实际触发、异机离线备份介质 |
| 跨角色研究 | 保存的 Hyperliquid 文档与 2025-01-01 至 01-09 的 9 根 ETH 日线，实际浏览器读取、独立研究/审查、两个工程 Worker 并行实现回放与统计、隔离 QA、8 个历史决策点与因果性检查，Operator 在浏览器核对结果标识。见 [综合测试](../tests/study_runtime.py) | 使用专用测试 Bot 和真实模型重做同一任务 |

研究用例使用脚本化 Worker，检验分工、工具和证据链。模型以已收盘价格和持仓计算下一期报价，同根日线触及双边价时跳过。日线无法还原排队位置、盘中顺序、手续费或实际成交，结果仅用于历史验收。[订单簿机制](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-book) · [历史数据接口](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)

## 需要部署者提供的条件

1. **主机与 MacBook**。部署用户的 systemd 会话，必要时由管理员设置 linger。随后在 MacBook 上实际连接 SSH 和 noVNC，演练接管与宿主机重启。
2. **模型与 Worker 身份**。选定主备 provider/model、允许的数据分类和配额，通过提供方的可信界面完成原生登录，再启用对应 Worker。用真实网页和截图演练能力探测。
3. **Telegram**。提供专用测试 Bot 和获准私聊用户的数字 ID，在主机私有文件录入 Bot token，从客户端发送验证消息。
4. **网站与 X**。提供获准的站点、外部身份、OAuth 应用及回调地址；由账号所有人完成登录或 MFA，并核准每一条真实测试帖。

### 此工作区的交接记录

2026-11-27 全仓运行 100 个测试，全部通过，用时 227.822 秒。Zed 版本的 Ruff 通过，BasedPyright 为 0 错误、0 告警。Dashboard 通过 TypeScript 检查和生产构建。

在该 Linux 主机创建了项目专用的持久数据库，离线重启后验证了数据库级权限、调度进程和鉴权 API。12 个单元已静态验证并链接到当前用户的 systemd 目录。当前执行会话缺少用户总线，常驻启动和主机重启演练留给真实登录会话。上述 `systemctl --user link` 仅在新机器安装时需要执行。

本机项目 `local` 已登记 `browser:local` 与 `desktop:77`。前者打开本地历史研究资料，后者使用专用 XFCE 显示。已核验该持久配置的 PNG 截图、noVNC 接管和交还。接管端口为 `6157`，其中的 VNC 密码仅保存在私有的 `secrets/local/local-desktop.password`。需要 Worker 输入或截图时，载入服务环境并发放限时授权。

```bash
set -a
. secrets/local/services.env
set +a
systemctl --user start aios-desktop.service
(umask 077; .venv/bin/python -B -m tools.computer_use.admin grant --root "$AIOS_DESKTOP_ROOT" --display "$AIOS_DISPLAY" --seconds 900 --actions 150 > secrets/local/local-desktop.grant)
```

首份本机备份位于 `backups/initial-20261127T230818Z`，包含数据库归档、配置、项目和成果校验清单。凭证库已初始化版本 1 密钥，目录权限为 `0700`、文件权限为 `0600`。将密钥备份到由部署者掌管的独立介质，真实账号录入时继续使用已初始化的库。
