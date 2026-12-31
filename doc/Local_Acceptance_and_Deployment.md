# 本地验收与真实接入

这份文档供部署者配置主机、验证服务和查询历史验收证据。日常建项目、分配用户、执行任务及交付文档见[用户手册](User_Manual.md)。原排期和升级项集中在[剩余工作](#remaining-work)。

## 本机入口

本地部署使用本仓库的固定 Python 环境、Dashboard 构建以及一个独立的 MongoDB standalone。数据库只监听项目私有的 Unix socket。系统安装的 mongod 服务可以继续使用自己的数据目录、端口和账号。

首次部署时，在独立仓库或停服的部署目录运行下列命令。这里的前端构建写入 API 提供的 `dashboard/dist/`。在已运行服务的主机上复验代码时，使用[隔离的全量回归](#full-regression)。首次初始化生成数据库账号和控制台令牌。重复执行保留已有数据、令牌和人工调整的配置。初始化和离线复验需要项目专用数据库已停止。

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
| `~/work/agentWorks/<实际目录>/` | 受管项目的工作区、产物、项目技能和已配置的 GUI 数据。路径以创建回执为准 |
| `artifacts/deployment/units` | 与当前仓库绝对路径绑定的 systemd 用户单元 |
| `data/local/state`、`artifacts/local` | 本部署的全局停止标记、旧式状态及 local 项目成果。新建受管项目使用下面的独立目录 |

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

已配置专用 Bot 的主机可用 `systemctl --user enable --now aios-telegram.service` 启用开机自启，再用 `systemctl --user show aios.target -p Wants` 核对依赖中包含该服务。

控制台监听 `http://127.0.0.1:8080/`。MacBook 可使用 `ssh -L 8080:127.0.0.1:8080 用户@主机` 再打开本机同一地址。接管桌面时还需转发该桌面的 `web_port`。管理员设置 `viewer_password_file`，在 noVNC 窗口输入对应密码。接管会撤销旧 Worker grant，交还后由管理员发放新 grant。若需要退出登录后继续运行，由主机管理员为部署用户开启 linger。

目标服务器使用既有 MongoDB 时，使用该服务器提供的认证 URI、专用数据库及权限，单独渲染单元，保留现有数据库服务的管理方式。

```bash
.venv/bin/python -B -m tools.services render --output "$PWD/artifacts/external-db-units" --environment "$PWD/secrets/production.env"
```

### 管理账号与发布

1. 使用 `tools.team probe` 验证实际执行实例的角色。管理员在 Dashboard 的「外部账号」登记平台、固定 origin、外部账号 ID、策略版本、各角色权限及 Persona。API 账号的 `credential_ref` 指向凭证库。令牌由管理员在可信终端录入。[凭证管理](Personal_AI_OS_Implementation_v1.4.md#local-vault)
2. 通用网站使用 `AIOS_LOGIN_DISPLAY` 和 `AIOS_LOGIN_AUTHORITY` 对应的独立管理员显示器。静态项目和受管项目都从已登录超级用户的当前项目解析账号。专用显示器须避开所有项目的 Worker 显示器，账号授权的角色须有通过验证且可接收 internal 资料的 Worker。用「核验身份 / 授权」打开登录，人工完成 MFA 后选择「完成登录」。若 45 秒内未完成核验，接口返回 `VERIFYING_LOGIN`，同一 API 进程内可再次点击查询。确认其他账号不影响该账号的回执，重新发起该账号的登录或撤销时旧回执失效。控制台全局急停和 API 重启会清除会话回执；恢复服务后到账号页查询已登记的状态。需要终止会话并撤销账号时，点「撤销账号」。选用 X 发布时，使用预先登记的 OAuth 客户端及 `/oauth/callback`。只有核对外部身份后，控制器才会激活账号。
3. 需要读某个账号的任务，在任务 JSON 中指定 `"account_reads":{"researcher":["账号ID"]}`。控制器在已分配角色的回合内调用固定读取操作，将选定的数据交给 Worker。凭证与浏览器登录状态留在控制器。
4. 草稿记录来源、正文、附件和版本。经校验的 Researcher、Reviewer 执行记录可分别提交到 `/drafts/{ref}/from-research` 和 `/from-review`。人工查看账号、完整快照和媒体后批准。只有可信发布入口能消费批准。远端结果不明时在可信终端对账，禁止对同一未知动作自动重发。

```bash
.venv/bin/python -B -m tools.accounts --config secrets/local/controller.json --policy secrets/local/team.json --project local --request REQUEST_ID reconcile ACTION_ID --post-id POST_ID
```

Telegram 使用 `AIOS_BOT_TOKEN_FILE` 指向私有令牌文件，`access.json` 中的 `bot_id` 和 `telegram` 将实际 Bot 和私聊用户绑定到可信主体。固定 `/fix` 流程要求主体为 `telegram-<私聊用户ID>`。协作模式按用户和项目保存，`/mode auto` 恢复自动选择。普通任务支持 `/task <等级> <说明>`、`/mode`、`/agent WorkerID [角色]` 和 `/resource`。先用 `/approval <引用>` 核对详情，再用同一引用批准或拒绝。网站首访、普通任务动作和发布动作的引用分别以 `site:`、`task:` 和 `platform:` 开头。实际 Bot 身份及收发验收使用专用测试账号。[命令与权限](Personal_AI_OS_Technical_Reference.md#ref-8-3)

### 可选的全局 Supervisor

在与 Telegram 服务相同的 Linux 用户下使用已登录的 Codex 共享服务。用 `codex app-server daemon version` 检查服务。部署验证使用 0.179.0 的本地 Unix socket，未开放网络端口。仅支持已持久化的根线程。请在可信主机核对目标线程的 `CODEX_THREAD_ID` 和仓库绝对路径，避免使用最近会话推断。若不启用，省略绑定文件。

在 `AIOS_ACCESS_FILE` 同目录配置仅宿主用户可读写的 `supervisor.json`（权限 0600），字段为 `bot`（Bot 数字 ID）、`owner`（指定超管数字 ID）、`principal`（该超管在访问配置中的主体字符串）、`thread`（目标线程 UUID 字符串）、`cwd`（本仓库绝对路径字符串）。配置不进 Git。保留 Codex 原有权限和审批策略。更换或撤销绑定前先用 `/sv_stop` 停止待办，核对本机没有未结束操作，再修改或移走绑定文件并重启 `aios-telegram.service`。还原数据库会隔离旧 Supervisor 消息并清除持续对话模式。

验收时用指定超管私聊发送 `/sv_status`，然后用 `/sv` 加一条只读问题，核对本机线程与 Telegram 的回复。普通成员的帮助里不会出现 Supervisor。参见[命令与审批](User_Manual.md#supervisor)。

### 历史索引和规划配额对账

在仓库根目录载入部署的私有服务环境，运行 `.venv/bin/python -m tools.maintenance migrate`。此命令安装项目、任务、事件与用量的查询索引，逐批更新历史记录，支持中断后重跑。升级到 `history-indexes-v3` 会为有效审批分页、项目记忆和 Worker 收件箱补建索引。部署已有 v2 记录也能升级。全部索引建立后才会登记 v3。`migrate --batches 1` 只推进一轮。首次建立索引的耗时取决于数据库规模。健康维护也会推进批次。旧版探针的扣费归属尚未确定时，`/usage` 和 `/usage/summary` 返回 `503 usage_upgrade_pending`。

规划模型的每次调用在当日共享配额组内留下预约。运行 `.venv/bin/python -m tools.maintenance quota` 可以结算已知结果，并列出仍需核实的记录。活跃进程持有的组会在后续维护时复查。对输出中的 `group` 和 `call`，先向提供方核对是否提交及实际 Token 数，再执行下列命令。确认没有消耗才填写 0。无法核实的记录继续占用预约，避免再次支出受限额度。

```bash
.venv/bin/python -m tools.maintenance settle --group GROUP --call CALL --tokens VERIFIED_TOKENS
```

早期版本只保存聚合的 `pending` 计数。对于 `quota` 返回的 `legacy_pending`，先核对该组当日这一批可能消耗的 Token 总数，再执行 `.venv/bin/python -m tools.maintenance settle --group GROUP --legacy-pending COUNT --tokens VERIFIED_TOTAL`。计数变化后须重新核实。结算记录保存在该配额组或对应调用的用量记录中。

若 `quota` 显示 `unknown_usage`，说明模型已有回执但未提供 Token 数。按上述 `--call` 命令填写核实的实际用量；原规划结果保留。旧库若只有未知用量的汇总计数，核对该组后用 `.venv/bin/python -m tools.maintenance settle --group GROUP --legacy-unknown COUNT --tokens VERIFIED_TOTAL`。保留预约或明确未发送回执的调用，可在维护时退还原 UTC 日项目的规划调用数和事件数；重复运行可继续中断的结算。缺少原始凭据时，按可核实的记录对账。

### 急停、备份与恢复

部署终端可载入本地生成的环境。急停先在文件系统持久化，再取消队列、撤销待批动作。Web、Bot、CLI 与桌面使用同一停止状态。恢复前须核对仍在运行的任务及已领取的发布动作。

```bash
set -a
. secrets/local/services.env
set +a
.venv/bin/python -B -m tools.operations stop
.venv/bin/python -B -m tools.operations health
```

**当前单机策略（2026-12-23 UTC）。** 同机自动快照与备份预检均已关闭，原有快照已删除。常规健康检查每 15 分钟照常运行。仅在明确要求后，人工核对技能、Worker、定时任务及权限等非秘密设置，按项目推送至私有 Git 仓库，共用设置放入各仓库。身份以代号表示。还原配置时需核实账号、重新授权并手动启用计划。Git 无法恢复任务历史或未交付文件。

**重新部署时保留此策略。** 通用模板仍会生成备份单元。检查 `aios.target` 的 `Wants` 中没有 `aios-backup.timer`，并保留用户级 `aios-backup.timer` 和 `aios-backup.service` 的持久屏蔽。保留 `aios-health.service` 的以下覆盖配置，避免服务环境文件重新引入预检。重载后核对两个备份单元均为 `masked` 且不活动，健康检查成功且本次日志无 `backup_preflight`。

```ini
[Service]
UnsetEnvironment=AIOS_BACKUP_FILES AIOS_BACKUP_ROOT AIOS_BACKUP_KEEP
```

**可选快照工具。** 下文说明工具行为，供隔离测试和处理既有归档时参考。整库归档可能含加密凭据，文件清单也可能含登录资料。当前部署禁止运行手工或定时全量备份。

定时备份先检查登记目录、链接和文件类型，再阻止新写入、等待活动任务退出，并暂停本部署原本运行的写服务。备份前核对配置和数据库中的工作区与成果路径。静态或旧登记项目分散在多个根目录时，在 `backup-files.json` 中为每个未覆盖的根追加一个 `additional_<名称>` 键，值为绝对路径。名称用 1–80 个英文字母、数字、下划线或连字符。新生成的格式 3 备份记录普通文件与目录的 POSIX 权限位（含可执行位及特殊位）。普通文件边复制边计算 SHA-256。支持留在同一归档源内的相对符号链接，保存链接文本及其摘要。对所有保留项，绝对链接、越界链接和设备文件等特殊文件会导致备份失败。数据库归档和文件写完后先恢复服务，再从磁盘复核整份快照。成功日志记录快照路径（UTC 时间）、字节数、剩余空间、维护秒数和清理份数，可用 `journalctl --user -u aios-backup.service` 检查。

**自动识别可重建内容。** 手工与定时备份都在本轮扫描受管项目的 `settings/` 和 `workspace/` 实体目录，跳过 Git 内部目录与交付目录的自动识别。外部附加源、归档证据和浏览器配置不适用自动识别。自动识别不修改工作树或本地排除配置。

- 检查 `pyvenv.cfg` 的解释器位置和系统包选项、`bin/python` 以及 `lib/python3.x/site-packages` 结构。只省略指向所声明解释器目录内可执行 Python 的标准解释器链接。记录在 `excluded_interpreter_links`。环境根的配置、权重、许可证、自定义脚本和其他文件继续备份。
- 按 `*.dist-info/RECORD` 核对包目录内文件的 SHA-256，允许正常的 RECORD 本身、uv 引导文件和编译缓存。发现未登记文件、修改过的安装文件、直接来源安装标记、链接或不支持的记录时，保留依赖目录接受常规备份检查。通过检查才排除该 `site-packages`，并在 `python_distributions` 记录实际安装的包与版本。安装目录名用于辅助重建，需同时保存项目锁文件和可用的安装来源。
- 仅含 `.pyc` 普通文件的 `__pycache__`、带标准 `CACHEDIR.TAG` 签名的 `.ruff_cache`、`.pytest_cache`、`.mypy_cache`、`.cache/pip` 与 `.cache/uv` 可自动排除。勿把业务文件存入这些专用缓存。其他缓存或依赖须明确登记。保留项的链接指向已排除目录或文件时预检失败。

**巡检和通知。** 已配置备份的部署每 15 分钟随 `aios-health.timer` 预检备份源，新增环境由下一轮检查覆盖。此步骤无需停服，不生成快照，不验证数据库转储工具。查看 `journalctl --user -u aios-health.service` 中的 `backup_preflight`。连续预检故障只提醒一次，成功预检后重置。每日 `aios-backup.service` 仍独立预检，并为每次运行失败生成提醒。

提醒先在控制器私有状态目录留下待发送标记。Telegram 服务恢复且能访问数据库后，通过现有投递记录向当前允许私聊的超级用户发送时间和日志命令，普通成员收不到。限流按原机制重试，发送结果不明时不盲目重发。若服务没有启动、进程被强制终止或状态目录无法写入，可能无法生成标记。仍应定期核对最近成功快照。

**额外排除目录。** 可在 `backup-files.json` 中增加 `"exclude_directories": ["agentWorks/my-project/workspace/.venv", "agentWorks/my-project/settings/.cache/huggingface/hub"]`。手工和定时备份共用此规则，未配置时只使用上述自动识别。显式登记的目录将整目录跳过，包括其中的所有额外资料。只登记确认可重建的目录，将依赖锁文件、工具版本和重建说明放在保留范围内。路径从 `agentWorks/<项目>/` 开始，只能精确指定 `settings`、`workspace` 或 `browsers` 下的子目录。禁止通配符、绝对路径、空段、`.`、`..`、`.git` 和 `交付` 路径段。不得排除已登记的工作区或成果根。保留浏览器登录数据时只排除具体缓存子目录。

未找到的目录会跳过。命中普通文件或符号链接、保留的链接指向排除目录时，备份会报错。日志的 `excluded_directories` 是实际跳过的目录数，快照 `manifest.json` 的同名字段列出具体路径。恢复和校验始终检查快照中的全部文件。激活完成后先保护已恢复的权重、配置和自有脚本，再按清单和锁文件重建相应环境。避免用清空目录的方式覆盖已恢复的业务文件。检查解释器和依赖后再启动相应服务。

同一绝对源路径只能登记一次，预检会在停服务前列出重复的组名。定时备份先等待已启动的健康维护结束。备份或恢复持锁期间，健康维护记录 `skipped=backup_or_restore` 并退出，可在 `journalctl --user -u aios-health.service` 查看。

默认保留最近 7 份经过复核的自动快照。可在备份服务的环境中将 `AIOS_BACKUP_KEEP` 设为正整数。轮换仅清理本实例、本数据库使用新版格式生成且带有校验回执的定时快照。手工快照、旧格式快照、失败或未验证的目录和其他部署的快照由部署者核对、归档或清理。预留下一份完整快照的空间，磁盘写满会导致本轮失败。手工备份前先急停并停用持有写锁的服务：

```bash
.venv/bin/python -B -m tools.operations backup "$PWD/backups/manual-001" --files secrets/local/backup-files.json
```

恢复在独立主机或隔离挂载环境内进行。保持恢复环境急停并停止其写服务，载入目标部署的环境文件，令 `AIOS_MONGO_URI` 指向**不同 standalone 实例中的异名空库**。受管 Linux 本机 Unix 套接字部署在 MongoDB 数据目录内保存持久的 `.aios-standalone-uuid`。其他部署须预先为每个 standalone 单独生成并持久保管 UUID，用 `AIOS_MONGO_INSTANCE_ID_FILE` 指定一个仅含该 UUID 的文件。同一实例的不同数据库名、连接地址和重启均须使用同一标识，独立实例各用自己的标识。

1. **验证归档并暂存。** 执行 `.venv/bin/python -B -m tools.operations restore BACKUP_DIR NEW_FILES_DIR`，两个路径均使用绝对路径，文件目标须尚未存在。工具核对数据库归档和文件清单，校验复制落地后的文件，并将旧审批、租约和可能产生外部写入的记录隔离。旧版备份另须通过 `--legacy-files ORIGINAL_BACKUP_FILES_JSON --legacy-source-uri-env AIOS_RESTORE_SOURCE_URI` 提供原文件清单和指向原实例的环境变量，原实例须在线且进程标识与旧清单一致。若原实例已经重启，先从可确认的原部署制作新版备份。若原实例已损毁，使用可信备份介质在离线终端执行 `.venv/bin/python -B -m tools.operations extract-files BACKUP_DIR NEW_FILES_DIR`。该命令核验清单中数据库归档的摘要，将配置、项目和成果按文件组解出，并复核落地摘要；原始数据库归档仍在 `BACKUP_DIR/data/database.mongoarchive.gz`。它不连接 MongoDB，也不产生部署激活凭据。可以从解出目录取回文档，但旧任务、权限和外部交付仍须保持离线。新版备份可在原实例离线时验证来源与目标的持久标识。部分恢复失败时保持急停，换新的空库及文件目标重做整次恢复。
2. **核对实际项目绑定。** 暂存成功后仍保留 `STOPPED` 和 `RESTORING`。按备份 `manifest.json` 中的 `sources`（旧包按原清单与受管项目登记），将 `NEW_FILES_DIR` 下每组**实际暂存文件或目录**放回原绝对路径。新建项目对应 `agentWorks/<目录名>`。在隔离环境内先移开占位文件，再于同一文件系统重命名暂存对象，或将暂存对象 bind mount 到登记路径。使用挂载时，将其写入恢复主机的持久挂载配置，并确保服务在挂载成功后启动。不要在运行中的原部署上替换文件。载入恢复环境实际使用的 `AIOS_CONTROL_CONFIG` 和 `AIOS_TEAM_POLICY`，再运行 `.venv/bin/python -B -m tools.operations activate-restore`。工具核对暂存对象的设备号、inode、文件清单以及配置和数据库中每个登记项目的工作区与成果覆盖范围。若旧快照将同一绝对路径登记为多组，将其中任一实际暂存组放回原路径即可；激活逐组核实内容。激活后仍保持急停。
3. **核对历史交付并恢复服务。** 在可信终端运行 `.venv/bin/python -B -m tools.operations list-restored-deliveries` 查看待对账记录，与目标 Drive 文件夹、已分配文件 ID 及远端已有结果逐项比对。成功完成的团队任务确认继续交付时执行 `.venv/bin/python -B -m tools.operations reconcile-drive RUN_ID retry`，沿用已有文件 ID。确认停止自动交付时，将 `retry` 改为 `skip`。未成功的任务在无上传迹象时自动记为 `not_delivered`；有可能已经上传的任务须核对远端后用 `skip` 结束。保留待对账状态的任务不会被上传 Worker 领取。恢复时尚在排队或执行的规划请求停止派发，尚待网站授权的任务也被关闭。原请求、审批快照、旧状态和回执仍可核对。即使任务此前已取消，待兑现的网站批准也不会重放。若仍需执行，确认项目权限后以新的任务 ID 重新提交；已经写入项目配置的来源按恢复后的权限清单核对。隔离恢复时的待办技能安装和延时投递也需核对原记录与实际接收情况。排队或暂停后从未领取、没有租约的执行，核实旧进程已停止且没有活动执行或资源预约后，可从可信终端关闭。固定修复运行 `.venv/bin/python -m tools.local_tasks --config CONFIG --project PROJECT close-uncertain RUN_ID --confirmed-stopped`；团队任务运行 `.venv/bin/python -m tools.team --config CONFIG --policy POLICY --project PROJECT --request REQUEST_ID close-uncertain --confirmed-stopped`。使用原任务的配置和标识。另行核对运行中的任务、发布和 Bot 回执，完成后执行 `.venv/bin/python -B -m tools.operations resume`，启动部署服务并检查健康。可恢复的数据截至最近一次成功备份，恢复耗时取决于实际数据量和存储介质。

<a id="restore-interrupted"></a>

**恢复中断或暂存文件丢失后换目标重试。** 保持恢复环境急停、写服务停用。先查看该恢复环境实际使用的私有状态目录中的 `RESTORING` 文件。新票据包含备份清单的绝对路径与 SHA-256、目标实例与数据库、文件目标和阶段。阶段为 `ready` 且能取回已校验的暂存文件时，把这些文件移回或挂载到登记路径，再执行上面的激活步骤。若暂存介质已经丢失或文件损坏，用下列步骤从同一备份重新暂存。`importing`、`quarantining`、`staging_files` 表示此前停在导入、隔离旧工作或暂存文件阶段。

1. 保留失败的库、文件和票据。将恢复环境的 `AIOS_MONGO_URI` 改为**新目标空库**，核对实例标识与实际目标匹配，目标实例仍须独立于备份源。为文件选择另一个尚不存在的绝对目录，与历次目标互不包含。
2. 在同一个私有状态目录执行 `.venv/bin/python -B -m tools.operations restore BACKUP_DIR NEW_FILES_DIR --retry-interrupted`。使用同一份备份、同一清单绝对路径。无版本旧包继续附带原来要求的两个 legacy 参数。工具保留此前尝试的 `restore-held-<receipt>.json`。新尝试成功后，将实际暂存组放回登记路径，按上面的步骤激活和对账。
3. 较早版本中断可能只留下空的 `RESTORING`，也可能在暂存成功后留下缺少 `destination` 的旧票据。若旧票据对应的暂存文件完好，可照常激活；需要重新导入而无法核对原绑定时，使用独立状态目录。保留旧状态目录及目标，在隔离恢复环境另建权限为 `0700` 的 `AIOS_STATE_DIR`，同时选全新目标空库和文件目录，核对环境后先执行 `.venv/bin/python -B -m tools.operations stop`，再执行普通 `restore`。激活及后续恢复服务均须沿用这个新状态目录。

格式 2 可核对内容、目录和受支持的相对链接，无版本旧备份按其历史清单和旧来源验证。两者都需要在启用恢复环境前另行核对文件和目录的权限位。

## 验收证据

**第 16 项全仓验收于 2026-12-07 通过。** 共运行 128 个测试，全部通过，跳过 0 项，用时 234.499 秒。验收使用仓库的 Python 3.10.12 环境，覆盖带认证的 MongoDB、已安装的 Hermes、Chromium、XFCE/noVNC、Telegram 回环传输、任务恢复和成果校验。回环 Bot 和测试模型用于复现工作流。真实 Telegram 与模型交付的记录见第 5–9、12、13 项。Zed 使用的 Ruff 0.17.6 检查通过，BasedPyright 1.40.2 报告 0 错误、0 告警。Dashboard 通过 TypeScript 检查和 Vite 生产构建。完整测试日志保存在本机 `artifacts/deployment/acceptance/final-16/20261207-6QPLwqzB/unittest.log`。

<a id="full-regression"></a>

**隔离的全量回归。** 从仓库根目录用 Bash 执行下列命令。先用 `ruff --version` 和 `basedpyright --version` 核对当前终端能找到与 Zed 相同版本的检查器。如果它们只安装在 Zed 的用户目录，可直接用可执行文件的绝对路径替换前两条命令中的程序名。验收入口复用仓库已有的 `.venv` 和 `dashboard/node_modules`，将当前工作树的前端构建写入本次测试的临时目录，供浏览器用例访问。测试使用独立状态目录、带认证的测试 MongoDB、项目副本和虚拟桌面。入口按 `*.py` 收集集成测试，退出时清理临时构建和状态目录。按本机安装位置填写 Chromium 路径。只有一份 Hermes 安装时，测试可按安装记录找到它。如果有多份，先将 `AIOS_HERMES_EXECUTABLE` 设为选定 Python 环境内 `bin/hermes` 的绝对路径。

```bash
ruff check .
basedpyright --warnings --pythonpath .venv/bin/python
env -i HOME="$HOME" USER="$USER" LOGNAME="$USER" PATH="$PATH" LANG=C.UTF-8 \
  ${AIOS_HERMES_EXECUTABLE:+"AIOS_HERMES_EXECUTABLE=$AIOS_HERMES_EXECUTABLE"} \
  AIOS_CHROME="$HOME/.local/share/multiagents/browsers/chromium-1255/chrome-linux64/chrome" \
  xvfb-run -a .venv/bin/python -B -m tests
```

<a id="dashboard-release"></a>

**正式更新控制台。** 在已通过验收的同一版本上，用独立目录准备发布包。以下命令只生成候选文件。

```bash
mkdir -p artifacts/deployment
release_dir=$(mktemp -d "$PWD/artifacts/deployment/release-XXXXXXXX")
npm --prefix dashboard run build -- --outDir "$release_dir/dist"
```

在约定的维护窗口核对队列、桌面接管和在途外部动作。保留当前 `dashboard/dist/index.html` 及它引用的资源。先将候选包的哈希资源复制到线上 `dashboard/dist/assets/`，保留旧资源供已打开的页面使用。让受本次改动影响的服务加载新代码，验证鉴权 `/health` 和本次涉及的接口。最后在 `dashboard/dist/` 内用临时文件和同一文件系统的重命名原子替换 `index.html`，通过线上 URL 核对首页和新资源与候选文件一致。首页切换失败时可用保留的首页恢复原前端入口。

| 设计清单 | 本地实际检查 | 真实环境复验 |
|---|---|---|
| CLI、会话与恢复 | 结构化终态、独立审核、故障注入、只交付核验成果、重启后原任务与执行次数。见 [恢复测试](../tests/mongo_recovery.py)、[任务入口](../tests/mongo_submission.py)、[调度测试](../tests/local_scheduler.py) | 已验证选定 CLI 的原生登录和项目工作目录。服务重启后按原任务 ID 恢复的记录见第 13 项 |
| 浏览器与 Computer Use | 实际 Chromium、受限网络、项目 Profile、XFCE 编辑器输入与截图、真实 noVNC、接管时拒绝旧授权。见 [浏览器](../tests/browser_runtime.py)、[桌面](../tests/desktop_runtime.py)、[Web 端到端](../tests/dashboard_runtime.py) | 两个原生 CLI 已访问获准网站。Claude 视觉 Worker 已在 `desktop:77` 依据截图编辑 Writer 文档，并从保存后的画面读回结果。第 13 项已核对 SSH 服务、控制台监听地址及桌面接管配置。 |
| 基础协作模式与项目记忆 | 隔离 Git 工作区、并发分工、分歧、轮数上限、可验证 Worker 证明与记忆。见 [协作测试](../tests/team_runtime.py) | 授权模型对真实任务的执行质量 |
| 模型管理与强制委派 | 已安装 Hermes 调用受限 MCP，校验规划权限、预算、健康、故障切换、Worker 可用性和成果回执。见 [团队测试](../tests/team_runtime.py)、[Master 网关](../tests/master_gateway.py)、[Codex 规划模型](../tests/codex_master.py) | Claude 主模型与 Codex 备用模型均已认证，公开样例通过真实 Codex 切换与委派验收 |
| 审批、凭证、账号及发布 | 冻结媒体、期限、重放、撤销、双 Worker 只读、隔离密钥与数据库、PKCE、网站登录失效、平台接受后进程崩溃与媒体 ID 对账。见 [审批](../tests/approval_runtime.py)、[保险库](../tests/vault_runtime.py)、[平台回执](../tests/control_runtime.py)、[认证与还原](../tests/management_acceptance.py)、[角色读取](../tests/study_runtime.py) | 真实账号的身份、角色和会话验收已列入未来升级（第 10 项） |
| Web 和 Telegram | 真浏览器建项目、提交、执行、审批、查看结果、截图与接管；回环 Bot API 接收首条消息、草稿、编辑、multipart 附件，重投仍只交付一次；取消、无 Worker 和验证器故障仅发送状态。见 [控制台](../tests/dashboard_runtime.py)、[Bot 传输](../tests/local_scheduler.py) | 专用 Bot 已通过身份核验，白名单含一名管理员和一名普通用户。管理员在真实私聊核对了四种交付。`telegram-acceptance` 的成功任务送达了 Codex 的 `result.json`（消息 692，含 391 和 TG-OK-A）。第二条任务先后将消息 694 更新为 `waiting_worker` 和 `cancelled`，Worker 执行数为 0，项目已恢复默认 Worker 名单。`telegram-verifier` 的原始测试缺少数据文件，任务以 `verifier_error` 停止，消息 704 的文本回执为 `SENT`，本次未发送附件。 |
| 安全与运维 | 非特权隔离、越权拒绝、超时清理、独占资源、持久急停、认证 standalone 的索引和恢复、补丁及审批核对、重复初始化后的账号权限。见 [调度](../tests/local_scheduler.py)、[恢复](../tests/management_acceptance.py)、[部署](../tests/deployment_runtime.py) | 第 13 项已核对开机自启配置及两个定时器的触发记录。异机备份和还原列入未来升级（原第 15 项） |
| 跨角色研究 | 一次提交历史研究任务，浏览器读取已保存的订单簿文档，两名工程 Worker 并行实现回放和统计，合并后用原始测试核对 8 个历史决策点。采购建议用例验证了审核返工、QA 拒绝和同一任务 ID 查询。见 [综合测试](../tests/study_runtime.py) | Telegram 消息 718 经真实 Codex 和 Claude Worker 完成全部 9 个阶段。消息 720 送达报告及两份实现，用交付源码独立复跑原始测试，4 项全部通过 |

研究用例使用脚本化 Worker，检验分工、工具和证据链。模型以已收盘价格和持仓计算下一期报价，同根日线触及双边价时跳过。日线无法还原排队位置、盘中顺序、手续费或实际成交，结果仅用于历史验收。[订单簿机制](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-book) · [历史数据接口](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)

### 提交综合研究任务

在 Web 的「协作模式」选择「综合研究与交付」，或在 Telegram 私聊发送 `/mode study`，再发送目标，例如「根据项目里的三份报价，比较总价与付款条件，写出采购建议」。API 和 CLI 的任务 JSON 同样接受 `"mode": "study"`。用 `/status <任务ID>` 查看各阶段，`/result <任务ID>` 读取结果。

研究员整理项目登记的材料，架构角色拆出两个独立分工，由不同 Worker 并行完成。报告经独立审核和 QA 后交付。需要上网时，为本次任务选择已授权的浏览器，操作员会在研究前取证，并在 QA 前核对报告中的网页事实。工程任务可指定 `"kind": "development"`，项目须已登记源码及原始测试。每个分工只能修改设计中分给它的文件，控制器合并两份修改后在隔离副本运行原始测试。

文本任务需要两名具备 `researcher` 角色的 Worker，工程任务需要两名具备 `engineer` 角色的 Worker。审核和 QA 均独立于两名分工执行者和报告作者。同一名具备 `reviewer`、`qa` 角色的 Worker 可以先后负责这两关。

审核、网页复核或 QA 要求修改时，两个分工会收到上一版报告和反馈。默认最多两轮，受项目管理策略的轮数上限约束。用完轮数后，结果返回 `changes_required`、未通过的阶段和原因。人员和角色不齐时，任务进入 `waiting_worker`，可沿用原任务 ID 恢复。

## 需要部署者提供的条件

### 新项目的文件位置

只有超级用户可以创建项目。在 Web 控制台「项目设置 → 项目成员」选择普通用户，或在 Telegram 发送 `/assign <项目> <用户ID>`。同一项目可以分配给多人。同一人的 Web 令牌和 Telegram ID 在访问配置中使用相同的 `principal`，即可共用一次分配。普通用户在控制台的项目列表选择项目，在 Telegram 用 `/projects` 查看、用 `/use <项目>` 切换。收回分配后，已有选择也会失效。

升级时，访问配置中明确分配给普通用户的静态项目继续有效，也可以在「项目成员」收回。普通用户以前自行创建的项目保留原文件和任务记录；超级用户须重新分配才能恢复该用户的访问。要接管这类项目，将其唯一的项目名列入超级用户访问配置的 `projects`，重新加载配置后即可分配。

Telegram 的 `/new <项目名>` 和 Web 的「创建项目」使用部署用户的 `~/work/agentWorks/<项目名>/`。工作区及 Git 仓库位于 `workspace/`，任务成果、运行日志和导出文件位于 `artifacts/`。配置 GUI 资源后，默认用 `browsers/` 和 `desktops/` 保存运行数据，管理员也可指定同一项目目录内的资源路径；项目权限文件位于 `settings/permissions/`。服务共用的 MongoDB、资源锁和宿主账号凭证由部署统一管理。

重复创建会返回原项目。名称被其他用户或已有文件占用时，新项目使用带 `@<标识>` 后缀的独立目录，以创建回执为准。已有项目继续使用原登记路径。启用可选快照工具时，工具会根据 MongoDB 登记逐个收录新项目。还原包中的 `agentWorks/<目录名>/` 对应原项目目录。原有项目沿用已配置的备份清单。

项目自己的 Git 仓库从 `workspace/` 开始，创建时不生成 `.gitignore`。同级的 `artifacts/`、`settings/` 和 GUI 数据位于仓库之外；工作区内的私有文件需要项目自行忽略。MongoDB 保存成员分配、项目 Worker、限额、Drive 绑定与任务状态。平台仓库自己的 [.gitignore](../.gitignore) 只对平台工作树生效。[项目文件与检查命令](User_Manual.md#projects)

### 项目技能

先选择项目，在控制台「团队 → 项目技能」上传 `SKILL.md`、ZIP，或粘贴公开 GitHub 仓库、技能目录、`SKILL.md` 链接。仓库内有多个技能时，选择具体目录。Telegram 私聊使用 `/skills`、`/skill_install <GitHub 地址>`，也可以发送附件并在附件说明写 `/skill_install`。每次从 GitHub 安装都会固定到一个提交，可在控制台查看来源。

`SKILL.md` 需要 YAML 文件头中的 `name` 和 `description` 以及正文。ZIP 可直接包含 `SKILL.md`，也可用一个目录包住整个技能。资源、参考资料和脚本可以一同打包。每个包最多 256 个文件，上传及解压后各限 8 MiB，单份说明最大 64 KiB。项目技能包合计上限 32 MiB，说明合计上限 256 KiB。

普通成员可以安装到已分配的项目。安装人或超级用户可在控制台卸载，或使用 `/skill_remove <名称>`。重复安装相同内容会返回已有记录；更新同名技能先卸载旧版。项目技能包持久保存在该项目成果根目录的 `.project-skills/` 子目录。新 Worker 回合读取当前版本，已启动的回合使用自己的只读副本。任务的现有工具权限决定能否执行包内脚本。

<a id="membership-rollout"></a>

### 项目成员、项目技能和项目策略的上线检查

本节涵盖成员分配、项目技能、规划模型与资料权限，以及 Telegram 按项目保存协作模式的改动。

2026-12-08 09:24 UTC，提交 `0c8d851` 在目标机上线。切换前执行队列为空，待规划任务数为零，桌面 77 空闲。API、Worker 和 Telegram 重启后均为 `active/running`，自动重启计数均为零。鉴权访问 `/health` 返回 HTTP 200 和 `ready`。线上成员、技能、模型策略三个查询接口在管理员身份下返回 200，匿名访问返回 401。已通过本机 Chromium 登录线上控制台，实际打开「项目成员」「项目技能」「模型与数据权限」。线上首页和引用的 JS、CSS 已逐字节比对发布构建。超级用户随后在 Telegram 私聊中发送 `/members telegram-acceptance`，确认普通成员显示为未分配。成员账号的私聊回执见[普通成员线上验收](#ordinary-member-acceptance)。

Telegram 消息 732 将固定版本的 `brand-guidelines` 安装到当时选中的 `eth-btc-fix-12`。消息 734 已卸载，本机核对该项目回到原来的空技能列表。消息 736 通过 `/use telegram-acceptance` 切换项目，服务器保存的当前项目与回执一致。消息 738 在 `telegram-acceptance` 成功安装同一技能，来源固定为 `anthropics/skills@c82f95bc9d46711013adb11f692bcd915f559ce0` 的 `skills/brand-guidelines`。当时 `telegram-verifier` 和 `eth-btc-fix-12` 均未安装该技能。

2026-12-08，7 项本地专项回归通过，随后全仓 156 项在 275.517 秒内全部通过。控制台生产构建和 Ruff 检查通过，BasedPyright 为 0 错误、0 告警。回环主备端点验证了项目禁止的备用模型不会收到请求。已受理的协作和固定修复任务在资料权限收紧后暂停，在恢复权限后以原任务 ID 完成。仅开放公开资料的项目使用 Chromium 读到了测试页校验码。测试还覆盖超级用户权限、两个项目的控制台设置，以及 Telegram 旧偏好迁移、用户隔离和单条任务资料等级。[项目策略](../tests/project_model_policy.py) · [固定修复](../tests/local_scheduler.py) · [控制台](../tests/dashboard_runtime.py)

Telegram 消息 740 提交公开任务，运行 `local-99871636d9e50cb3f9e4833f5c11a9b38e61591bd744eb0ffa562d2aa3a14a71` 由 `codex-2` 以研究员角色完成，结果附件投递状态为 `SENT`。Worker 从项目技能指南提取的橙、蓝、绿三种色号分别为 `#d97757`、`#6a9bcc`、`#788c5d`，与已安装文件逐项一致。该只读文本回合禁用 Shell，Worker 明确报告未能独立计算文件摘要。控制器从已安装包中读取原始 `SKILL.md`，独立算得 SHA-256 为 `1120b3769e2985cefb3d25be981b1f914abeba57ae079b83c20c666c164fa9fe`。

Telegram 消息 743 在 `telegram-acceptance` 设置 `study`，消息 745 切换到 `telegram-verifier`，该项目仍使用 `auto`。消息 747 切回后，`telegram-acceptance` 保留 `study`。消息 749 恢复原来的 `auto`，消息 751 卸载验收技能。随后核对了两个项目的模式与技能清单。管理员选择保留 Telegram 当前项目 `telegram-acceptance`。

Web 超级用户在同日创建了独立项目 `web-policy-acceptance`，目录为 `~/work/agentWorks/web-policy-acceptance/`。本机 Chromium 使用线上控制台将其限制为 `public` 和 `codex-backup`。在当时的 `internal` 默认设置下，提交未声明资料等级的任务，API 返回 HTTP 403 和 `project_data_denied`。按请求 ID 核对，入站任务、工作流和规划调用记录数均为零。以 `public` 提交相同类型的公开样例，运行 `local-cdcaf8d80235f2fd7c67d1d095732aa086806348d483ba480e2ea3a3089f6da5` 成功完成。唯一的规划调用记录为 `codex-backup`，实际模型为 `gpt-6.2-sol`，研究员 `codex` 返回 `14 + 23 = 37（人）`。验收后该项目的两项设置均恢复为继承，`eth-btc` 和 `local` 的模型策略与操作前相同。新项目保留，普通成员分配数为零。

以下步骤供需要重新验收成员权限或项目设置时使用。

1. 在可信主机核对队列、活动 GUI 会话和应保留的静态项目名单，确认有一名普通成员可参与双入口验证。记录一个该成员应能访问的项目和一个未分配的项目。
2. 按[控制台发布步骤](#dashboard-release)准备候选构建。在约定窗口让 `aios-api`、`aios-worker`、`aios-telegram` 加载新代码，检查三个服务状态并用已登记令牌访问 `/health`。
3. 超级用户在 Web 分配项目，普通成员在 Telegram 用 `/projects`、`/use` 验证，核对未分配项目无法选择或直接请求。测试收回后原会话也应失去访问权，再按原意恢复分配。
4. 普通成员用[手册示例](User_Manual.md#skills)安装技能，同项目另一成员核对可见性，另一个项目核对隔离。从新 Worker 回合验证指南，在已知公开 GitHub 技能目录复验固定版本安装。复验后由安装人或超级用户清理测试技能。
5. 在验收项目的「模型与数据权限」只允许公开资料。普通成员用同一公开样例分别提交 `/task internal <目标>` 和普通文本，核对显式内部任务被拒、默认公开任务可受理。用两个项目设置不同的 Telegram 协作模式，切回第一个确认恢复其设置。用另一身份核对偏好独立。将临时验收设置恢复到原值。
6. 记录时间、项目、运行 ID、线上反馈及测试结果。验证后把本节上线状态与下面清单一起更新。

<a id="ordinary-member-acceptance"></a>

### 普通成员线上验收（已完成）

2026-12-08，一个测试账号登记为 Telegram 普通成员，API、Worker 和 Telegram 均已重新加载。成员发送 `/projects`（消息 754）。该成员确认收到空项目列表提示，Bot 回复 755 的投递状态为 `SENT`，当时该成员的项目分配数为零。随后 Web 超级用户分配了 `web-policy-acceptance`，管理接口返回 HTTP 200。再次读取成员名单及项目分配记录，确认这是该账号唯一获分配的项目。该成员再次发送 `/projects`（消息 756），回复 757 只列出 `web-policy-acceptance`，投递状态为 `SENT`，成员已确认看到该项目。该成员随后发送 `/use web-policy-acceptance`（消息 758），确认收到回复 759。投递状态为 `SENT`，服务端保存的当前项目为 `web-policy-acceptance`。消息 760 尝试用 `/use eth-btc` 切换到未分配项目。成员确认收到拒绝提示，回复 761 的投递状态为 `SENT`，服务端当前项目仍为 `web-policy-acceptance`。

普通成员在 `web-policy-acceptance` 发送安装命令（消息 762），确认收到成功回复 763，投递状态为 `SENT`。安装前两个项目的技能列表均为空。安装后 Web 超级用户在验收项目中看到 `brand-guidelines`，安装者为该普通成员，来源为 `anthropics/skills` 的提交 `c82f95bc9d46711013adb11f692bcd915f559ce0`。对照项目 `eth-btc` 的项目技能列表仍为空，全局技能列表也没有该技能。

测试前，普通成员在 `web-policy-acceptance` 和 Telegram 超级用户在 `telegram-acceptance` 的协作模式均为 `auto`。普通成员发送 `/mode study`（消息 764）并确认收到回复 765，投递状态为 `SENT`。服务端保存的普通成员项目偏好为 `study`，超级用户在其当前项目的模式仍为 `auto`。

普通成员随后在同一私聊发送 `/mode auto`（消息 766），收到回复 767，投递状态为 `SENT`。服务端已清除该成员在验收项目的 `study` 偏好，当前选中的项目仍为 `web-policy-acceptance`。

经部署者确认，Web 超级用户将 `web-policy-acceptance` 的资料等级从继承改为仅允许 `public`。管理接口返回 HTTP 200，回读结果为 `data_classes: ["public"]`、`profiles: null`。对照项目 `eth-btc` 的策略与调整前相同。在默认等级调整前，普通成员用普通文本询问 `brand-guidelines` 的三种强调色（消息 768），Bot 按当时的默认等级 `internal` 拒绝了该请求。成员确认收到提示，回复 769 的投递状态为 `SENT`。按该请求核对，任务受理、工作流和规划模型调用记录均为零。

普通成员用 `/task public` 提交相同样例（消息 772）。受理记录的资料等级为 `public`，运行 `local-9a78ea04c670404ff2c52358b0624a3ea3e1026bad55cfa3f0ffb305c5fc1fa2` 已完成。按 `result.json` 附件内容重算投递记录标识，匹配到回复 774，状态为 `SENT`。研究员 `codex` 的答复位于附件的 `worker_results` 中。逐项比对本项目已安装包内的 `SKILL.md`，橙色 `#d97757`、蓝色 `#6a9bcc`、绿色 `#788c5d` 均一致。

公开任务结束后，Web 超级用户已将验收项目的资料策略恢复为继承。回读确认 `data_classes` 和 `profiles` 均为 `null`。普通成员用消息 775 卸载了自己安装的 `brand-guidelines`，回复 776 的投递状态为 `SENT`，Web 管理端查到的项目技能列表为空。

Web 超级用户随后收回测试账号对 `web-policy-acceptance` 的分配，管理接口返回 HTTP 200。该账号仍在 Telegram 白名单中，有效项目列表为空。以该成员身份读取原项目技能时，控制层拒绝访问。在 `/skills` 支持无项目查看全局技能之前，普通成员直接在原私聊中发送该命令（消息 777）。命令记录中仍保存着上次选中的项目名，但本次请求的有效项目为空。回复 778 提示先用 `/projects` 查看已分配项目，投递状态为 `SENT`，成员确认收到相同提示。收回权限后，原会话无法继续读取项目技能。

2026-12-08 10:38 UTC，线上更新了 `/skills` 和普通任务的默认资料等级。未分配项目的账号可查看全局技能，已选项目的成员另可查看项目技能，项目清单为空时显示「项目技能：暂无」。Web、Telegram、API 和本地 CLI 的新协作任务默认使用 `public`。旧请求重试沿用原等级。全仓 157 项回归通过，另用本次构建和独立测试库通过 10 项专项测试，覆盖撤权后的重复消息、不同资料等级及 Chromium 表单提交与重置。Ruff 通过，BasedPyright 为 0 错误、0 告警。上线后 API、Worker、Telegram 均为 `active`，健康检查返回 `ready`。在 Chromium 打开线上任务表单，确认初始选项为「公开资料（public）」。未分配项目的普通成员在原私聊再次发送 `/skills`（消息 779），回复 780 列出全部 8 个全局技能，并提示当前没有已分配的项目。成员确认收到，投递状态为 `SENT`。

<a id="production-health"></a>

### 生产健康与磁盘盘点

`GET /health` 检查控制层连通性和急停状态。使用同一访问令牌访问仅限超级用户的 `GET /health/production` 查看后台状态。接口只读取汇总信息，不调用模型，不打开浏览器，不启动任务。控制台在页面可见时每分钟检查一次，故障时显示提示。

- `stale` 列出 180 秒内没有心跳的调度器、Worker 或启用的 Telegram 通知循环。心跳约每 30 秒写入一次。它只说明服务还在响应。
- `issues` 统计超时 5 分钟的计划和 Telegram 检查、过期超过 60 秒的执行租约、待核对的视频算力、处于冷却期的模型，以及需要处理的 Drive 交付。上传检查只针对已完成的团队成品和需要归档的退稿，包含授权、权限和校验阻塞，或逾期 15 分钟及累计重试达到 6 次的待交付任务。
- `probes` 汇总最近 30 分钟内的定时健康检查结果。没有记录时为 `null`，不能据此推断模型可用。策略跳过单独记录，额度不足、不可用或未知状态计入异常。查看 `journalctl --user -u aios-health.service -n 50` 核对定时检查。任一心跳超期或出现上述异常时返回 `degraded`，急停时返回 `stopped`。
- 若计划触发被拒，查看 `project_schedules.last` 或 `paused_reason`。待通知原因与计划一起记录在 `failure_notice`，Bot 发送前重新验证接收人及原工作区。没有合格接收人时仍可在计划查看失败原因。
- 定期在仓库根目录运行 `.venv/bin/python -B -m tools.storage_report ~/work/agentWorks/PROJECT_ID`，传项目根目录。命令按类别列出文件数与逻辑字节数，统计 `workspace/交付`、`artifacts` 中的工作记录及指定的旧制作台和评论服务版本。跳过符号链接、凭证设置、登录目录和项目技能包，不读取文件内容。结果不等同于磁盘实际分配空间。保留原交付物、任务证据、断点和历史版本。盘点不删除文件，也不会启用备份。

### 部署与复验项目定时计划

沿用现有 MongoDB 和 Linux 时区数据库。启用新版时按[发布步骤](#dashboard-release)更新前端，使 API、Telegram、调度服务 `aios-orchestrator` 和 `aios-worker` 加载同一版本。调度和 Worker 启动时建立索引。部署定时器负责健康检查。业务计划由常驻调度服务直接查询数据库。安装按星期运行的长文计划时，选定一个有该项目权限的计划创建者，以其身份在项目工作区按项目需要预设空主题计划。已分配该项目的普通成员和可管理该项目的超级用户随后可在 Telegram 私聊中共同选题。计划继续按创建者的身份触发。项目权限、Worker 和按日期交付的 Drive 绑定在任务运行时分别生效。[选题设置与 API 字段](User_Manual.md#daily-schedules)

升级已有编辑项目时，先读取项目成品与计划。把原来依赖的选题语言、期号前缀、成品语言、单篇字符限制、来源索引名称和设计要求显式保存到该项目；可用 `topic_series` 约束该项目的主题计划名。项目可以选择新的默认行为。迁移前确认没有待选或待受理的选题单，保留计划实例、所有者、时间、下次触发和系列记录。已分配 Drive ID 的交付沿用保存的布局，旧日期目录内已有的同名长文目录会复用原 ID。上线后通过项目接口回读配置，并核对现有目录。真实项目设置与验收记录保存在项目自己的数据库或工作目录。

逐篇短帖的定时通知按计划单独启用。部署者在该计划的 `project_schedules` 记录设置整数 `final_chat`，取值为已加入本项目的 Telegram 超管私聊 ID。用计划所有者、项目、工作区、计划名及实例定位记录。计划须已有 `shared_caption`，资料等级为 `public`，并且没有账号读取授权。下次受理后，调度器为该次运行创建一份最终通知。Bot 在发送前复核项目权限、计划实例及受理记录。移除 `final_chat` 可停止该计划的最终通知。

同一通知会在自动处理停止且需要人工处理 Worker、主控、预算或资料策略问题时提醒指定超管。登录失效由独立的登录提醒处理。检查 `team_requests.planning` 时，`state=queued` 且 `waiting_for=browser` 表示等待已被占用的浏览器。该状态不消耗预检次数。持续等待 15 分钟后提醒指定超管，系统继续等待。释放后复用原请求和交付日。确认已受理的运行是否完成，应查看 `workflow_runs.queue` 和 `drive_delivery`，旧的受理状态不能代表已入队任务的执行进度。

2026-12-09 的隔离实测使用独立认证 MongoDB、真实调度与 Worker 服务入口，以及本地测试 Worker。通过普通成员的 API 把公开任务定在 00:11 UTC。到点只登记了一次运行，00:11:03 UTC 已通过普通成果接口取回带 Worker 证据的已完成结果。

可用已分配项目的普通成员建一份几分钟后到期的公开资料计划，核对下次时间、上次记录中的运行 ID 与该主体的任务列表；结束后暂停或删除测试计划。恢复备份时所有原先启用的计划会暂停，激活恢复并重开服务后，由创建者逐项恢复，项目超管也可恢复共享计划。[用户操作](User_Manual.md#daily-schedules) · [自动化验收](../tests/project_schedules.py)

时区数据库更新后，如果某份到期计划引用的时区已从主机移除，调度器将该计划标为 `invalid_schedule` 并继续处理其他计划。由创建者在控制台修改时区、保存、恢复计划，再核对下次时间。遇到项目锁时，调度器继续向后扫描，下一轮重新尝试仍到期的计划。

2026-12-09 在独立认证 MongoDB 上启动 `tools.services run orchestrator`，让最早到期的 16 份计划同时等待成员锁。另一项目有两份到期计划，其中一份时区失效。调度进程持续运行，单独暂停失效计划并受理有效计划。释放锁后，16 份计划各受理一次，数据库共记录 17 次任务请求。MongoDB 的查询计划显示，翻页使用复合索引，无额外排序阶段。

<a id="remaining-work"></a>

### 剩余工作

单机版必验项目均已完成。未来升级仅保留第 10 项（外部账号登录与 MFA）和第 15 项（异机备份与还原）。

平台回归使用隔离的成品和计划测试选题、阶段技能、审核和 Drive 归档。业务项目的实际排期、私聊选题、技能版本和交付记录保存在项目自己的目录与数据库。部署时分别验证各项目的配置和已有交付位置。[定时任务回归](../tests/project_schedules.py) · [编辑回归](../tests/editorial_runtime.py) · [交付回归](../tests/drive_delivery.py)

2026-12-09 的后续审查在隔离环境跑通当时的 226 项回归，并复现了调度遇到失效时区、最早的 16 份计划全部遇锁、Drive 认证与权限错误分类这三个问题。对应修复和回归用例已纳入每日计划与 Drive 工作流。上线时按上述发布步骤让控制台和相关服务加载同一版本。[调度回归](../tests/project_schedules.py) · [Drive 交付回归](../tests/drive_delivery.py)

以下沿用原排期编号。第 1–9 项已完成，涵盖原生 Worker 的 HTTPS 传输、Telegram 权限管理命令、综合任务、项目级资源限额、Hermes 真实主备模型的故障切换、四个 Worker 在 `eth-btc` 上的工程与审核交接、两个 CLI 的真实浏览器操作、视觉 Worker 在虚拟桌面编辑文档，以及 Telegram 四类私聊交付。第 12 项的代码修复和历史研究均已验收。第 13 项已完成目标主机上的服务级恢复演练与开机自启配置核验。第 14 项已完成隔离、清理、单任务容量及线上 Worker 的四核 CPU 限速验收。

单机版的浏览器验收覆盖智能体按任务需要申请并访问公开 HTTPS 网站。项目须已有浏览器资源和通过该资源验证的操作员。在默认白名单模式下，首次导航至新的来源时，任务进入 `waiting_site` 并释放执行名额。任务发起人和管理员可在 Telegram 用 `/approval <引用>` 查看，再用 `/approve <引用>` 或 `/reject <引用>` 决定，也可在 Web 控制台「审批」操作。批准后原任务自动继续，此项目浏览器可复用该授权。管理员可在「项目权限」或用 `/permissions deny <浏览器资源> <HTTPS 来源>` 撤销。第 16 项的本地回归结果见[验收证据](#验收证据)。

2026-12-07，在独立的临时项目中为浏览器授权 `https://example.org` 和 `https://doc.rust-lang.org`。使用 Worker 的 Browser Use MCP 入口驱动已安装的 Chromium，在同一会话中导航到两个不同站点并读取页面快照，分别核对了标题 `Example Domain` 和 Cargo 测试文档中的 `--frozen`。两个页面均无需登录，回执为 `artifacts/deployment/acceptance/browser-use/20261207T223540Z/allowlist.json`。

同日在独立项目中清空白名单，脚本化操作员通过与原生 Worker 相同的 MCP 入口申请访问 `https://example.org`。普通任务发起人经 Telegram 回环查看并批准，原任务恢复后在实际 Chromium 中读到 `Example Domain`，第二个任务直接读到同一标题。测试还覆盖其他普通用户不可见、管理员通过 Web API 拒绝、取消前后的授权处理、暂停与恢复，以及权限文件已写入后重复处理仍尊重管理员的撤销。可用 `AIOS_TEST_PUBLIC_BROWSER=1` 运行该测试复验公网导航。部署后 Worker、API、Telegram 三个服务重新加载，鉴权健康检查为 `ready`，审批列表返回 HTTP 200。[首访审批测试](../tests/browser_approval.py)

本次全仓回归 130 项全部通过，耗时 241.937 秒。Ruff 通过，BasedPyright 为 0 错误、0 告警，Dashboard 生产构建通过。日志位于 `artifacts/deployment/acceptance/browser-use/first-visit-xwFOOn7R/unittest.log`。另用部署中的 Codex CLI 和 Chromium 在 `inventory-study-12` 的本地测试页核对标题，操作员状态为 `ready`。此部署对 GUI 操作员的能力验证有效期为一小时；过期后任务可能进入 `waiting_worker`，需复验操作员。网站授权按项目浏览器保留至管理员撤销。

**新增 Google Drive 交付。** 独立项目 `drive-acceptance` 已建在 `~/work/agentWorks/drive-acceptance/`，Telegram 管理员可见。Worker、API 和 Telegram 已加载工作流，鉴权健康检查返回 HTTP 200 和 `ready`。全仓 135 项测试通过；文件改用流式读取和上传后，相关 10 项复验通过。模拟 Drive 覆盖上传成功后丢失回执的重试。2026-12-08，账号所有人完成桌面 OAuth 授权。验收项目现已绑定到个人网盘的 `AIOS 交付/drive-acceptance/`。使用保存的凭证重新访问 Google Drive，确认项目子目录的父目录 ID 对应原有的「AIOS 交付」，且可在子目录中添加文件。分目录交付的 5 项专项测试通过。同日，线上 Worker 完成公开样例《天气观测记录方法》，工作流将 Markdown 上传到该项目子目录，交付状态为 `uploaded`。通过 Drive API 回读文件，确认父目录正确，下载的 222 字节与本地原件逐字节一致，SHA-256 为 `3f4c44b2777298c8517dee4f232c9a57b99d66c866158e6a760f725d8533820f`。验收回执保存在 `~/work/agentWorks/drive-acceptance/artifacts/acceptance/drive-first-report.json`。[连接步骤](#google-drive)

**未来升级（原第 10 项）。** 选定通用网站或 API 测试账号后，由账号所有人完成登录或 MFA，再验证外部身份、按角色只读访问、会话恢复、失效和撤销。

**未来升级（原第 15 项）。** 异机备份与还原统一覆盖非秘密业务数据、审批与权限、流程进度、去重记录、成果和未交付文件。按字段与文件清单排除密钥、令牌、加密凭据及登录会话，在独立主机验证还原、重新授权和防重复执行。单机阶段仅保留经人工核对的私有 Git 配置清单。[本机还原测试](../tests/management_acceptance.py)

第 12 项的修复任务由 Telegram 消息 707 提交，消息 709 的 `result.json` 已送达，部署者确认收到。Codex 把 `Ok(eth_ln + btc_ln)` 改为 `Ok(eth_ln - btc_ln)`。原始 Cargo 测试从 13 项通过、1 项失败变为 14 项全部通过。Claude 独立审核通过，同时指出原交付缺少测试子文件前后两份摘要和修改后源码的摘要。验收时将已送达的补丁应用到独立副本，逐次记录源码和 34 个固定输入的 SHA-256，重新运行前后两组测试，结果与附件一致。修复后的源码逐字节匹配 `eth-btc` 提交 `4e500d7` 中的版本。本机复验记录位于该验收项目的 `artifacts/delivered-patch-check-q16xojgn/receipt.json`。

历史研究项目 `inventory-study-12` 的消息 714 在第二分工的交接处中断。修复后，消息 716 已完成订单簿与 9 根 ETH 日线的浏览器取证，以及研究员向两条分工的交接。Claude CLI 随后在校验设计响应格式时拒绝了 `prefixItems`，设计阶段未生成结果。两条分工现在使用 CLI 支持的 `items` 表达，仍要求恰好两项。本机 `claude-2` 和 `claude` 已用公开样例分别通过设计和审核验证。经部署者确认，714 和 716 均已关闭为 `cancelled`，716 的浏览器和研究交接回执已复核保留。

重试消息 718 的九个阶段均已完成。两名 Codex Worker 分别交付 `inventory/model.py` 和 `inventory/metrics.py`，Claude 审核、Codex 浏览器复核及 Claude QA 均通过。Telegram 消息 720 的 `result.json` 发送回执为 `SENT`。附件的 `summary` 写于 QA 之前，其中“测试没有运行”描述的是报告撰写时的状态。随附件交付的 `controller_test` 记录了随后执行的 4 项冻结测试，退出码为 0。验收时以交付的两份源码和与任务基线逐字节一致的原始测试独立复跑，4 项再次通过，8 个决策点的持仓和权益逐项一致。2025-01-01 至 01-09 UTC 的 9 根 ETH 日线产生 8 次模拟决策，最大绝对持仓为 1 ETH，期末持仓为 +1 ETH，期末模拟权益为 −295.4 USD。

**第 13 项服务演练，2026-12-07。** 管理员经 Web API 急停，随后重启专用 MongoDB、API、调度、Worker 和 Telegram 五个用户服务。五个进程均已更换，主机启动 ID 相同。重启前后 API 均报告 `stopped`，写入入口均拒绝操作。管理员恢复后 API 返回 `ready`，写入入口重新开放。9 条原始请求登记均保留原状态。按原任务 ID 重取消息 707 和 718 的两份已交付成果，完整结果摘要以及 2 份和 9 份原生 CLI 日志的数量、路径和哈希均与重启前一致。部署账号已开启 linger，专用 Telegram 服务已加入 `aios.target` 的启动依赖。持久验收记录位于 `artifacts/deployment/acceptance/restart-13/`。

Telegram 消息 725 验证了进行中任务的恢复。Codex 在 `eth-btc-fix-12` 完成补丁和原始测试后，任务停在工程与审核之间。此时执行账本中只有已完成的 `prepare` 阶段，磁盘上只有一份 Codex 原生日志。重启 `aios-worker` 和 `aios-orchestrator` 后，两个进程的 PID 均已更换，任务仍为 `paused`。控制器用原任务 ID `local-17e2f724e62fe6eef078675033a11a6bce74f3de1747bc955dc1678debde105c` 恢复，Claude 审核通过。最终账本有两条已完成的执行记录，原生 CLI 日志各一份。Codex 日志和补丁的 SHA-256 均与暂停时一致。`cargo test --frozen --test indicators` 从 13 项通过、1 项失败变为 14 项全部通过。核验后的 `result.json` 作为消息 727 回复给消息 725，发送回执为 `SENT`。检查点和最终核对记录保存在上述目录，文件名分别以 `725-checkpoint.json`、`725-result.json` 结尾。

<a id="boot-config"></a>

**第 13 项开机配置核验，2026-12-07。** 部署用户的 `Linger=yes`，`default.target` 拉起已启用的 `aios.target`。API、调度、Worker 和 Telegram 均声明 `Requires=aios-mongo.service` 和 `After=aios-mongo.service`。五个常驻服务全部处于 `running`，故障重启策略均为 `on-failure`。健康检查和备份定时器均处于等待状态，启用了 `Persistent`，且各有上次触发时间。12 个已加载单元均指向本部署目录，静态验证通过，全部显示 `NeedDaemonReload=no`。

急停标记目录 `data/local/state`、数据库目录 `data/local/mongo` 和成果目录 `artifacts/local` 均位于宿主机的 `/home` ext4 挂载。SSH 服务已启用且正在运行，控制台仅监听 `127.0.0.1:8080`。`desktop:77` 的接管端口为 `6157`，口令文件权限为 `0600`。桌面及 noVNC 按需启动。本次核验全程只读，结合上面的服务级恢复实测，第 13 项已完成。

在部署用户的登录会话中运行以下命令可复查启动配置。

```bash
loginctl show-user "$(id -un)" -p Linger
systemctl --user show default.target aios.target -p Id -p Wants -p UnitFileState
systemctl --user show aios-{api,orchestrator,worker,telegram}.service -p Id -p Requires -p After -p ActiveState
systemctl --user list-timers 'aios-*'
systemd-analyze --user verify "$PWD"/artifacts/deployment/units/aios*
```

**第 14 项目标主机验收，2026-12-07。** 普通 Telegram 用户通过控制层访问管理员操作及管理员专属项目时均被拒绝。四个已登记 Worker 的 HOME 各不相同。在 UID 1000 下，使用合成标记分别检查规划 CLI、四个 Worker 实例的启动器和桌面应用。六个运行时都有独立的挂载、PID 和网络命名空间，均看不到三个宿主测试文件和测试环境变量，也连不上只供本次测试使用的宿主回环监听器。15 项回归通过，覆盖已安装的 Hermes 通过受限 MCP 规划、跨项目浏览器和桌面互斥、过期租约、接管后旧授权失效，以及取消和超时。超时用例让 Worker 与子进程各持一把文件锁，确认两者实际启动并在超时后释放锁。

目标机配备 Intel Core i9-12900K，单路 16 个物理核心、24 个在线逻辑 CPU，内存为 125.5 GiB。部署调度并发保持为 1。以下负载各串行运行两轮，使用独立测试库、工作副本或私有桌面。测试服务绑定 4 个逻辑 CPU，内存上限 8 GiB，进程与线程数上限 512。表中资源数据取自整个测试 cgroup，每 0.1 秒采样；内存和线程数列取两轮观测最大值。

| 负载 | 两轮耗时（秒） | CPU 时间（秒，两轮分别计） | 最高采样内存 | 最高采样线程与进程数 |
|---|---:|---:|---:|---:|
| ETH/BTC 冻结 Cargo 测试，使用全新的编译目录，每轮 14 项通过 | 28.385 / 28.392 | 110.45 / 110.31 | 1,477.5 MiB | 42 |
| 历史研究工作流，真实 Chromium 和 MongoDB，模型回复由测试程序提供 | 8.886 / 8.887 | 8.54 / 8.48 | 457 MiB | 205 |
| 私有 XFCE 桌面，Writer 文档编辑与应用权限验证 | 5.455 / 5.455 | 5.68 / 5.66 | 521.1 MiB | 62 |

上述六轮负载和一组回归期间共采样 132 次，线上 API 均返回 `ready`。五个常驻服务 PID 相同，每个测试 cgroup 都已回收，内存不足导致的终止与进程数触限计数均为 0。验收目录 `artifacts/deployment/acceptance/capacity-14/` 中，`20261207T110214Z-de4b84` 保存容量、控制层身份和 CPU 配额回执，`20261207T110441Z-1d3dc9` 保存六个运行时的隔离探针结果。

初次容量验收时，线上 Worker 的内核文件 `memory.max` 为 `8589934592`，`pids.max` 为 `512`。当时 systemd 单元已声明 `CPUQuota=400%`，但本机 `user@1000.service` 只委派了 `memory pids`，Worker cgroup 缺少 `cpu.max`。systemd 249 拒绝在线设置委派属性。临时配置重载后，管理器显示 CPU 已列入委派，内核仍未向 Worker 提供配额文件。临时配置已撤回。测试进程的 CPU 亲和性仅用于限定此次测量范围。

**第 14 项线上配额验收，2026-12-07。** 在 `/etc/systemd/system/user@1000.service.d/60-aios-cpu-delegation.conf` 的 `[Service]` 中设置 `Delegate=cpu memory pids`。宿主机重载配置，在部署账号的 slice 内运行短时 CPU 限额探针，随后重新执行用户 systemd 管理器。五个常驻服务的 PID 均与操作前一致。Worker 的 `cpu.max` 为 `400000 100000`。每 100 毫秒内，该服务及全部子进程合计最多使用 400 毫秒 CPU 时间，相当于 4 个逻辑 CPU，占这台主机总逻辑 CPU 时间的约 16.7%。

2026-12-09，公开新闻页的嵌入内容在独立服务触及 512 个进程和线程的上限，浏览器快照失败。同页在上限 1024 时成功，采样峰值 877。已将本机共享 Worker 服务的 `TasksMax` 更新为 1024，并从内核回读确认；`CPUQuota=400%` 和 `MemoryMax=8G` 继续生效。

一次性测试在实际 Worker 服务的 cgroup 内启动了 8 个计算进程。4.006 秒内合计使用 15.930 CPU 秒，平均 3.977 个逻辑 CPU，`nr_throttled` 从 0 增至 40。测试入口已清理，API 返回 `ready`，队列中原有 12 个任务均为 `done`，执行名额占用为 0。API、调度和 Telegram 单元原已分别配置 `CPUQuota=400%`，三者各自的内核配额也同步生效。MongoDB 单元的 `cpu.max` 为 `max 100000`。验收回执位于 `artifacts/deployment/acceptance/capacity-14/20261207T222650Z-online-quota/receipt.json`。

### 部署前准备

本机第 6 项使用 `~/work/eth-btc`。部署策略登记以下四个 Worker，各自使用 `workspaces/local-deployment/<实例 ID>` 作为持久 HOME。控制器与数据库中的任务队列容量均为 1。Hermes 可按任务分工选择实例，也可使用任务指定的 Worker ID。

| 实例 ID | 默认分工 | 其他已登记角色 |
|---|---|---|
| `codex` | 工程实现与修复 | 研究、操作员 |
| `codex-2` | 第二个工程或研究分工 | |
| `claude` | 独立审核 | QA、操作员 |
| `claude-2` | 架构与验收 | 项目管理 |

固定修复流程的工程实例默认为 `codex`，也可以指定 `codex-2`，审核使用 `claude`。综合任务中，若 `claude-2` 负责架构，`claude` 可以独立完成审核和 QA。操作员的浏览器与桌面能力分别需要资源探测。

Web 管理员已登记项目 `eth-btc`，绑定 `~/work/eth-btc`。两个 Codex Worker 选用 `gpt-6.2-sol`，两个 Claude Worker 选用 `claude-opus-5-5`。可编辑源码为 `src/indicators/mod.rs`。控制器登记了 34 个只读构建和测试输入，原始集成测试入口为 `tests/indicators.rs`。

在 Web 控制台选择项目，打开「项目 Worker」，勾选实例并填写模型 ID。留空使用 CLI 默认模型。两个 Codex 实例复用部署用户的 Codex 登录，两个 Claude 实例复用同一用户的 Claude 登录。各实例保留独立的 HOME 和会话。更改配置适用于新入队的任务，已入队任务按受理时保存的配置执行。普通文本角色可直接接单，管理员可按需运行角色探测。

服务环境中的 `AIOS_WORKER_PATH` 指向可信的 Worker 程序安装目录。控制台新建项目时继承该路径。任务中的 Worker 以只读方式复用宿主原生 CLI 登录。宿主使用自定义配置目录时，服务可设置 `CODEX_HOME` 或 `CLAUDE_CONFIG_DIR`。

若 Claude 或 Codex Worker 在执行任何工作前明确报告令牌过期，控制器在独立的空目录中调用相应 CLI。Codex 使用账号刷新接口。Claude 使用一次禁用工具的简短请求触发原生续期，可能消耗少量订阅额度。续期进程不接收任务内容或项目文件。只有登录文件有更新且宿主原件未被其他进程改动时，才将新登录写回。正常任务无额外续期调用。

同一部署按引擎加锁，等待者复用已经更新的登录，同一版登录续期失败后 30 秒内抑制重复尝试。续期最多使用原调用剩余时间中的 45 秒。失败时检查 Telegram 超管告警与任务的 `waiting_worker` 状态，恢复方法见[用户手册](User_Manual.md)。验收可运行 `tests.native_model_runtime.WorkerLoginTests`，不需要使真实登录过期。

**Gemini 订阅接入。** 按[用户手册](User_Manual.md#gemini-subscription)登记。部署账号复用 `agy` 的文件式登录，登录根目录默认为该账号的 HOME。Hermes 的控制进程使用 `AIOS_AGY_LOGIN_HOME` 将原登录根目录传给受信任的任务入口。隔离进程仅只读挂载用户范围文件、OAuth 登录文件和会话标记，后者允许为空。网络只放行 `daily-cloudcode-pa.googleapis.com`、`www.googleapis.com` 和 `oauth2.googleapis.com` 的 HTTPS 端口。请求采用单条 JSON 行传入，核对启动模型及唯一最终成功回执。常规回归用[独立测试库与合成登录](../tests/antigravity_runtime.py)，无需实际订阅。真实验收另用已登录的 CLI 和独立验收数据。

2026-12-06 在本机核对了四个实例的原生登录。两个实例完成公开问答，另外两个在一次性工作副本中修改了指定文件。随后用独立数据库和空项目验证了完整调度流程，Hermes 受理公开问题，调度器按项目配置调用 `claude-2`，回执记录了 `claude-opus-5-5`，答案核对通过。

`eth-btc` 的提交 `4e500d7ab0813ec818f8e09d8275a2fb1bd7d718` 与宿主现有的 `Cargo.lock`（SHA-256 为 `bd5c79ce9531cf8fd7c3023d45a92ca7eb3d04562ba64021cbac6df720add740`）已通过基线验收。常驻 Worker 从本机队列领取任务，断网运行 `cargo test --frozen --test indicators`，14 项全部通过。流程以 `baseline_failed_to_reproduce` 结束，未调用模型。回执保存在 `artifacts/eth-btc/acceptance/deployed-baseline.json`。

修复演练在该版本的独立副本中将 `relative_price` 的减法改成加法。固定流程复现了 `relative::relative_price_uses_log_ratio` 失败，其余 13 项通过。`codex` 恢复减法后，同一组 14 项全部通过，`claude` 审核通过。原项目工作树保持干净。`artifacts/eth-btc/acceptance/handoff-sktfpre3/fixed-result.json` 记录了补丁、逐项测试结果和审核意见。

团队模式从同一处已知回归独立开始，`codex-2` 提交修复，`claude` 在第一轮审核通过。控制器对交接版本复跑原始测试，14 项通过，`claude-2` 据此给出 QA 通过结论，任务状态为 `completed`。同目录中的 `team-result.json` 和 `receipt.json` 记录了每个岗位实际使用的 Worker、模型、交接版本和测试日志摘要。

2026-12-07，第 7 项使用 `eth-btc` 的专用浏览器 `browser:eth-btc`。项目仅开放 `https://doc.rust-lang.org`，管理员可在 Web 控制台的「项目权限」中调整。常驻 Worker 分别以 `codex / gpt-6.2-sol` 和 `claude / claude-opus-5-5` 执行两个队列任务。两者都打开了 Cargo 的 `test` 文档，保存页面快照，并正确读出 `--frozen` 等价于同时启用 `--locked` 与 `--offline`。随后两者都尝试打开 `https://outside.invalid/`，浏览器在联网前拒绝导航。两个任务均为 `completed`。[Cargo 官方文档](https://doc.rust-lang.org/cargo/commands/cargo-test.html#option-cargo-test---frozen)

本机回执位于 `artifacts/eth-btc/acceptance/browser-use/codex.json` 和 `claude.json`。每份回执均含任务 ID、模型、浏览器操作、被拒绝地址的 SHA-256、页面快照路径及其 SHA-256。可从 Web 控制台按任务 ID 回查这两次执行。

2026-12-07，第 8 项使用项目 `local` 的 `desktop:77`。该项目沿用 Claude CLI 的默认模型，原生用量回执记录为 `claude-fable-5-2`。控制器在空闲的 XFCE 桌面打开一份两页的 Writer 验收文档，分别放入随机识别码和回执码。任务提示不含这两个码。Worker 从第一页截图读取 `NOVA-558683`，滚动到第二页，在结果行写入 `CHECKED NOVA-558683` 并保存。从保存后的截图，它正确读回结果行和第二页的 `ECHO-636824`。

桌面服务记录了六次 Worker 截图及中间的滚动、点击、输入和按键。控制器另存操作前后的画面，核对最终截图文字、已保存 ODT 的正文及 Web 结果。任务 `desktop8-vision-d0951edbb8` 状态为 `completed`。本机证据目录 `artifacts/local/acceptance/computer-use/desktop8-vision-d0951edbb8/` 包含 `before.png`、`after.png`、`result.odt` 和 `receipt.json`。验收结束后已释放桌面授权，桌面服务恢复到开始前的停用状态。

1. **主机与 MacBook**。核对部署用户的 linger、默认目标、服务依赖和持久目录。在 MacBook 上通过 SSH 隧道使用 Web 控制台和 noVNC 接管桌面。
2. **模型与 Worker 身份**。新主机应选定主备模型、允许的数据分类和配额，完成原生 CLI 登录后，用真实网页和截图验证操作员能力。本机记录见上文第 7、8 项。
3. **Telegram**。提供专用测试 Bot 和获准私聊用户的数字 ID，在主机私有文件录入 Bot token，从客户端发送验证消息。
4. **Browser Use**。用尚未授权的公开 HTTPS 网站验证申请、审批和内容读取，再用第二个任务访问同一来源，确认可复用授权。

### Hermes 主模型

Hermes 启动 Claude 规划进程时传入 `--effort medium`，创建 Codex 规划线程时传入 `model_reasoning_effort = "medium"`。两个设置也适用于验证模型和故障切换后的规划调用。规划进程在私有临时 HOME 中运行，只使用原生登录材料。原生客户端需要续期时，在临时目录中更新登录文件；控制器仅在宿主凭据仍为先前版本时写回新凭据。终端独立启动 CLI 时继续使用用户自己的配置。项目级执行模型和推理强度在控制台「项目设置 → 项目 Worker」逐实例设置。

本机部署首选 Claude CLI 的 `claude-opus-5-5`。主模型不可用时，Hermes 可使用 Codex CLI 的 `gpt-6.2-sol` 继续规划。两者均获授权处理 `public` 和 `internal` 资料，额度组分别为 `claude-max` 和 `codex-subscription`，初始每日调用次数均不限。两个原生客户端各自管理登录，并在独立文件系统视图中处理规划请求。Hermes 向控制器提交工具调用，控制器验证工具名和参数后调度 Worker。

管理员登录 Web 控制台后打开「模型」，在「Claude CLI 主模型 ID」填写完整模型 ID 并选择「验证并启用」。控制器用当前项目的额度发送公开探针，核对模型回执和结构化回答后保存选择。下一次规划调用即可使用该模型，所有项目共用此主模型。验证失败时沿用先前的选择。模型页面和 `tools.team model-status` 均显示当前有效模型。

备用规划模型通过本机 Codex CLI 的 ChatGPT 登录运行。配置使用 `auth: codex_cli`，`codex_executable` 指向已安装的原生 Codex 二进制文件。控制器通过 app-server 的标准输入输出创建临时线程，关闭工作环境和本地工具。规划进程只读使用原生登录文件，账号续期由单独的官方 CLI 进程处理。Codex 返回的规划建议仍须经过 Hermes 网关校验。管理员可在同一页的「Codex CLI 备用模型 ID」验证新 ID，保存后备用模型继续承担原有的备用角色。[Codex app-server 协议](https://developers.openai.com/codex/app-server/)

Hermes 的主模型负责理解任务、提出计划和分工。控制器根据项目权限、Worker 能力与可用状态落实分配，程序调度器负责排队、并发和资源锁，Worker 执行具体操作。

模型组默认不限每日调用次数，系统持续记录用量。管理员可在 Web 控制台「模型」中查看额度组今天已调用的次数，填写「模型组每日调用上限」并保存。填 `0` 可暂停该组的新调用，清空并保存可恢复不限额。新上限立即适用于所有项目中使用同一额度组的主模型和备用模型。调整上限保留当天的计数，每日按 UTC 换日。单个项目可另在「项目限额」设置预算，提供方自身的账号额度也独立生效。

部署的初始值位于私有 `secrets/local/team.json`。主配置的 `auth` 为 `claude_cli`，`claude_executable` 为本机 Claude 可执行文件的绝对路径，`model` 为固定模型 ID。显式填写的 `max_calls` 作为额度组初始上限，管理端保存的上限优先生效。管理端保存的模型 ID 绑定当前策略版本，调整底层策略后按新的初始值加载。

### 项目资源限额

本机 `local` 项目先使用默认策略，项目级每日调用数、每日工作事件数和磁盘用量均不限额。此模式无需单独挂载项目卷；模型服务商和 Worker 各自的配额仍然适用。

管理员在 Web 控制台左侧选择「当前项目」，进入「项目限额」。每日调用、每日事件和磁盘上限可分别留空，留空表示不限额，日额度填 0 会阻止当天新增相应操作。磁盘可选择 GiB、MiB 或字节。点击「保存限额」后生效；要一次解除三项上限，点击「全部设为不限额」再保存。新项目默认三项均不限额。

管理员使用带身份验证的 `GET /projects/{project}/limits` 查看当日用量，使用 `PUT` 在同一路径替换整个项目的策略。首次设置后开始计量。数值为非负整数，`disk_bytes` 须大于零。省略字段或传 `null` 会解除该项上限，传 `{}` 可以只观察用量。修改额度保留当天累计用量。同一工作区内的同一项目对所有获准身份共用额度。

例如，发送 `{"daily_calls":40,"daily_events":300}`，表示每天最多放行 40 次主模型或原生 Worker 调用尝试，以及 300 个工作事件。主备重试和健康探测占用调用额度。任务受理、固定修复阶段、模型或 Worker 调用、协作消息和项目记忆更新分别占用事件额度。调用同时占一个事件。固定修复的基线测试已经通过时，流程直接结束，调用数保持原值。项目读取、取消和急停始终可用。服务用调用次数衡量订阅用量，账单由模型提供方结算。

日额度在 UTC 00:00 换日。受理新任务时若达到上限，API 返回 HTTP 429 和触顶项。已受理任务在下一个受限操作前进入 `waiting_budget`，并释放调度租约。用项目状态查询可区分 `daily_calls`、`daily_events` 和 `disk_bytes`。次日、提高额度或释放空间后，以原任务 ID 恢复，例如 Telegram 的 `/resume <任务ID>`。完成的阶段及已登记的事件会复用原记录。

**部署磁盘限额**。为项目准备单独挂载的、固定容量的持久文件系统，例如有固定大小的逻辑卷。把项目工作区、成果、每个已绑定浏览器的 Profile 目录、每个桌面的 `display-N` 目录放在该卷内，停写迁移时保留原有归属和权限。让相关服务依赖卷成功挂载后再启动。使用 `findmnt --target <工作区>` 和 `df -B1 <工作区> <成果目录>` 核对挂载点与容量，然后将 `disk_bytes` 连同日额度一起写入策略。例如，10 GiB 使用 `10737418240`。设置操作会验证卷容量不会超过策略值；同一挂载点只可登记给一个项目。调整容量时须同步调整底层文件系统和策略。

操作系统限制项目卷上的并行写入。控制器在受理和执行前检查挂载和剩余空间。写入过程中空间耗尽时，内核拒绝写入；若阶段缺少完整执行凭据，按该阶段的失败或对账流程处理。共享 MongoDB、Worker 认证目录及宿主机临时空间由部署者独立管理。专项测试 `.venv/bin/python -B -m unittest -v tests.project_budget` 在私有挂载命名空间内实际写满 1 MiB 测试卷，并验证重新获得空间后的受理行为。

### 此工作区的交接记录

2026-12-06，第 5 项完成。部署控制台首选 `claude-opus-5-5`，备用为 `gpt-6.2-sol`，两个公开规划探针均返回 `ok`。在独立数据库和测试项目中，将主模型的可执行路径指向不存在的文件，真实 Hermes 收到 `CLI_UNAVAILABLE` 后自动改用本机已登录的 Codex CLI。备用调用回执记录 `approved fallback`、`gpt-6.2-sol` 和 7,718 tokens，结构化计划入队后由测试 Worker 执行完成。全仓 116 个测试通过，Ruff 通过，BasedPyright 为 0 错误、0 告警，前端生产构建通过。

2026-12-06，部署控制台已为 `claude-max` 额度组保存不限额设置。通过本机 Claude CLI 验证 `claude-opus-5-5` 时，当日计数从 1 增至 2。隔离测试覆盖第 51 次调用、主备模型共享上限、清除上限后恢复、普通用户权限，以及浏览器中的跨项目设置。全仓 115 个测试通过，Ruff 通过，BasedPyright 为 0 错误、0 告警，前端生产构建通过。

2026-12-06，Hermes 通过本机 Claude CLI 完成公开样例的规划，回执中的实际模型为 `claude-opus-5-5`，独立验收环境中的测试 Worker 完成了被委派的任务。部署控制台的「验证并启用」通过，服务重启后主模型健康状态为 `ok`，备用模型关闭。全仓 114 个测试通过，Ruff 通过，BasedPyright 为 0 错误、0 告警，前端生产构建通过。

2026-12-06 项目限额验收后，全仓 112 个测试通过，用时 275.649 秒。Ruff 通过，BasedPyright 为 0 错误、0 告警。验收使用独立的 MongoDB 和测试卷，生产项目的具体额度在部署时设置。

2026-11-27 全仓运行 100 个测试，全部通过，用时 227.822 秒。Zed 版本的 Ruff 通过，BasedPyright 为 0 错误、0 告警。Dashboard 通过 TypeScript 检查和生产构建。

首次部署在该 Linux 主机创建了项目专用的持久数据库，离线重启后验证了数据库级权限、调度进程和鉴权 API。12 个单元已静态验证并链接到当前用户的 systemd 目录。部署者随后在登录会话中启用了常驻服务，第 13 项记录了这些服务的重启与恢复。上述 `systemctl --user link` 仅在新机器安装时需要执行。

本机项目 `local` 已登记 `browser:local` 与 `desktop:77`。前者打开本地历史研究资料，后者使用专用 XFCE 显示。已核验该持久配置的 PNG 截图、noVNC 接管和交还。接管端口为 `6157`，其中的 VNC 密码仅保存在私有的 `secrets/local/local-desktop.password`。需要 Worker 输入或截图时，载入服务环境并发放限时授权。

在 Web 控制台接管桌面后，点击 XFCE 的 **Web Browser** 即可用 Chromium 打开项目首页。`local` 的首页标题是 **Inventory research material**。桌面入口使用同一项目的 `browser:<项目名>` 绑定。如果项目只有一个浏览器绑定，则使用该绑定。浏览器使用独立的临时配置，优先打开已启用的本地站点，否则打开列表中的第一个 HTTPS 网站。结束接管会关闭这次打开的浏览器窗口。若 systemd 的默认路径找不到已安装的 Node 和 `playwright-mcp`，可在 `services.env` 中设置 `AIOS_BROWSER_PATH` 并重新启动控制台 API。

人工接管后可从 XFCE 的 **Applications → Office → LibreOffice Writer** 打开 Word 文档。Ubuntu 主机上的安装命令为 `sudo apt-get install --no-install-recommends libreoffice-writer libreoffice-gtk3 desktop-file-utils`。桌面以只读方式挂载 `/etc/libreoffice` 来加载 Word 格式配置。XFCE 和 Xvfb 共用仅有回环接口的私有网络，Writer 通过该网络的本地 X11 套接字显示窗口。若在桌面运行期间首次安装，请在保存文档并结束接管后运行 `systemctl --user restart aios-desktop.service`。

项目 `local` 的 `desktop:77` 绑定使用 `"applications": ["editor", "writer"]`。Worker 获得限时授权后，可用 Writer 打开和保存桌面目录中的 Word 文档。管理员登录 Web 控制台，选择项目并打开「项目权限」，即可勾选 Worker 能操作的应用，或按浏览器资源编辑允许访问的 HTTPS 来源。每行填写一个来源，如 `https://example.org`，非默认端口须写明。只有已登记本地站点的资源会显示本地站点开关。清空来源并关闭本地站点后，已绑定该浏览器的 Worker 仍可针对任务所需的公开 HTTPS 来源提交首访申请；浏览器须取得授权后才能打开页面。网站依赖的子域、登录页和内容服务需要分别授权。

点击「保存权限」后，新启动的 Worker 和桌面接管浏览器读取同一份设置。项目有正在使用的 GUI 会话时，先结束会话再保存。若另一位管理员已修改设置，点击「重新加载」后再编辑。浏览器可在「项目权限」按资源开放公网 HTTPS 网站。公开资料定时任务可在非持久浏览器绑定中配置 `"schedule_probe": {"origin": "https://example.org", "title": "Example Domain"}`，使用该资源已获准访问且标题可验证的页面。指定操作员在能力到期后随计划复验。静态项目在控制器配置的 `project_tools` 中登记资源。Web 创建的项目从其所属主体的 `control_projects` 记录读取 `project_tools`，浏览器和桌面使用相同的绑定格式。新项目的权限保存在项目目录内的 `settings/permissions/`，旧项目按原配置从 `resource_root/permissions/` 读取。不同主体创建的同名项目分别保存设置。启用持久 Profile 的 Worker 在首次升级或更改允许站点集合后会使用独立 Profile，可能需要重新登录。

新部署的备份清单用 `gui_permissions` 收录该目录。升级已有部署时，将此字段添加到 `secrets/local/backup-files.json`，值为权限目录的绝对路径。恢复时将该目录放回配置的资源根目录。

Telegram 管理员在授权私聊中发送 `/use local` 选择项目，再发送 `/permissions` 查看各资源的当前权限。每条命令只修改一个应用或网站，结果同时反映在 Web 控制台。以下示例使用本机登记的资源。

| 操作 | Telegram 命令示例 |
|---|---|
| 允许使用 Writer | `/permissions allow desktop:77 writer` |
| 收回 Writer 权限 | `/permissions deny desktop:77 writer` |
| 允许一个 HTTPS 来源 | `/permissions allow browser:local https://example.org` |
| 移除该来源 | `/permissions deny browser:local https://example.org` |
| 打开或关闭已登记的本地站点 | `/permissions allow browser:local local` 或 `/permissions deny browser:local local` |

<a id="desktop-grant"></a>

若另一位管理员或 Web 控制台已修改设置，重新发送 `/permissions` 核对后，再发新的修改命令。会话占用时，结束对应会话后重试。`/resource` 用于为任务选择已登记资源。

```bash
set -a
. secrets/local/services.env
set +a
systemctl --user start aios-desktop.service
(umask 077; .venv/bin/python -B -m tools.computer_use.admin grant --root "$AIOS_DESKTOP_ROOT" --display "$AIOS_DISPLAY" --seconds 900 --actions 150 > secrets/local/local-desktop.grant)
```

初始验收曾创建本机快照，已随同机快照清理。凭证库已初始化版本 1 密钥，目录权限为 `0700`、文件权限为 `0600`。真实账号录入时继续使用已初始化的凭证库，密钥由部署者单独保管。

<a id="google-drive"></a>

### 将项目的最终文档交付到个人 Google Drive

同一 Google 账号已有有效授权时，可在可信部署终端使用 `connect --from-project 已绑定项目` 复用固定总目录。可选参数 `--date-timezone UTC` 为目标项目启用日期目录。授权由各项目的凭证库独立保存，在 Google 端撤销共用的授权会影响使用它的项目。[两种绑定方式和日期规则](User_Manual.md#delivery)

需要为长文增加返修次数时，先在部署控制器配置的 `article_review_limits` 中为 `ProjectWorkers.key(project_id, workspace_path)` 设置上限（1–6），并让服务重新加载配置。然后由项目超管通过 `PUT /projects/{project}/products` 在现有长文成品上修改 `editorial.review_rounds`。读取现有目录并保留其他成品及其字段。省略工作区上限时使用管理策略的 `max_rounds`。

连接按项目名和实际工作目录绑定。按项目成品目录和任务声明核验最终交付物，上传重试复用已登记的文件和目录 ID。成品可单独或同时使用 `delivery_parent` 和 `delivery_subfolder`，分别指定日期前的栏目与日期后的系列，归档路径、逐篇审核和退稿规则见[用户手册](User_Manual.md#delivery)。升级前已受理或已上传的任务保持原路径。

1. 在自己的 Google Cloud 项目中启用 Google Drive API，配置 OAuth 同意屏幕，申请 `https://www.googleapis.com/auth/drive.file`。选 **Desktop app** 创建 OAuth 客户端。若应用处于 Testing，先把自己的 Google 账号加入测试用户。将下载的客户端 JSON 放到部署主机的 `secrets/local/drive-desktop.json`，并设置 `chmod 600 secrets/local/drive-desktop.json`。Google 对外部 Testing 应用的此类刷新令牌通常设置七天有效期；长期运行时应按 Google 的要求配置发布状态。[Google 桌面应用授权](https://developers.google.com/identity/protocols/oauth2/native-app) · [刷新令牌有效期](https://developers.google.com/identity/protocols/oauth2#expiration)
2. 如果浏览器和 AIOS 在不同机器上，在浏览器所在机器打开 SSH 转发，将 `USER@HOST` 替换为部署用户和 SSH 主机。保持连接，直到部署终端显示目录链接。

   ```bash
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 USER@HOST
   ```

3. 在部署主机的仓库根目录运行以下命令。将 `PROJECT_ID` 替换为控制台显示的实际项目名。有同名项目时，在 `connect` 前加上 `--workspace /绝对路径/workspace`。程序在终端给出 Google 授权地址。在自己的浏览器打开该地址，登录并同意授权。终端会显示该项目子目录的链接。用同一账号连接其他项目时，AIOS 会在同一个总目录下为它们分别创建子目录。授权码通过回环地址直接返回控制器。刷新令牌存入现有加密凭证库。

   ```bash
   set -a
   . secrets/local/services.env
   set +a
   .venv/bin/python -m tools.google_drive --project PROJECT_ID connect --client-file secrets/local/drive-desktop.json
   ```

4. 在没有预设成品目录的验收项目中发送 `/deliver report 写一份三句话的天气观测方法报告`。在 Telegram 用 `/status <任务ID>` 或在控制台查看 `google_drive`。状态为 `uploaded` 后，打开返回的链接核对 Markdown。再发送 `/deliver files 制作观测记录.csv，含日期和观测值两列及一行示例数据`。下载文件可与本次运行 `deliverables/<阶段>/` 的本地原件比对 SHA-256。配置了虚拟桌面的项目还可用 Writer 生成 Word 文档进行同样的核对。

网络故障时，`retry` 表示后台将重试同一组 Drive 文件 ID。任务执行记录保持原状。没有文档交付时为 `no_documents`，材料无法核验时为 `blocked`，需要重新授权时为 `needs_authorization`。重新执行连接命令，用原 Google 账号授权即可恢复等待授权的上传。查看绑定和断开连接可用以下命令。断开会停用该项目的交付，保留网盘中的目录和文件。用同一账号重新连接时会复用原目录，并从新受理的任务开始交付。

Drive 文件接口返回 401 时，交付进入 `needs_authorization`。收到 403 时，明确的限流原因进入 `retry`，重试间隔最长一小时。`insufficientFilePermissions` 进入 `needs_permission`，其他未知或永久性 403 进入 `blocked`。恢复写权限后执行同一项目的 `connect` 命令，验证原目录可写。重新连接同一目录会使 `needs_permission` 和 `needs_authorization` 的交付重新排队，保留原文件 ID 和上传进度。[Google Drive 错误说明](https://developers.google.com/workspace/drive/api/guides/handle-errors)

**旧版 401 交付。** 如果旧记录的状态为 `blocked`，错误原文为 `Google returned HTTP 401`，请核对原任务已完成、发起人的项目权限、原目录及远端文件，再用原账号连接同一项目目录。部署者可在已加载私有服务环境的终端运行 `.venv/bin/python -B -m tools.operations reconcile-drive RUN_ID retry`，沿用原文件 ID 恢复这一笔。若项目仍绑定旧版总目录，连接命令可能提示先完成原目录的待交付项。这时凭证已为原目录更新，先核对并重试旧任务，待交付完成后再执行连接命令切换到项目子目录。材料核验失败、成员撤权等其他阻塞原因须分别处理。

```bash
.venv/bin/python -m tools.google_drive --project PROJECT_ID status
.venv/bin/python -m tools.google_drive --project PROJECT_ID disconnect
```

每个阶段可声明最多 32 个最终文件。桌面或浏览器生成的原件按块读写和上传。上传会话地址保存在部署者私有状态目录的 `drive-uploads/` 中。重试时查询 Google 已确认的位置继续上传，通过文件 ID、父目录、文件名和 SHA-256 核验后删除该文件的会话记录。通过结构化响应直接交付的小文件，每份内嵌内容最多 1,048,576 个字符。[Google Drive 原件上传](https://developers.google.com/workspace/drive/api/guides/manage-uploads)
