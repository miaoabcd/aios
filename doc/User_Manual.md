# Personal AI OS 用户手册

这份手册面向用 Telegram 或 Web 控制台交办任务的成员、负责项目设置的超级用户，以及维护 Linux 主机的部署者。第一次使用可从下面的「完成第一项任务」开始。文中的 `PROJECT`、`RUN_ID`、`WORKER_ID` 和 `USER@HOST` 都需要替换为自己的值。界面里的任务 ID 对应下文的运行 ID。

| 我想做什么 | 去哪里看 |
|---|---|
| 登录并看到自己的项目 | [身份与入口](#access) · [完成第一项任务](#first-task) |
| 开项目、分配成员、找到文件 | [项目与 Git](#projects) |
| 选角色、模型、协作方式或设置限额 | [任务与协作](#tasks) · [Worker、模型和限额](#workers) |
| 按日或按星期自动提交固定工作 | [项目定时任务](#daily-schedules) |
| 安装项目专用技能 | [技能安装、更新与卸载](#skills) |
| 让 Worker 操作网页、编辑桌面文档 | [Browser Use](#browser) · [Computer Use](#desktop) |
| 审批新网站或具体动作、查任务卡在哪里 | [审批](#approvals) · [任务状态与证据](#results) |
| 收取文档、上传 Google Drive | [成果交付](#delivery) |
| 修复代码、管理账号或发布草稿 | [工程修复](#fix) · [外部账号与发布](#accounts) |
| 找一条命令、接入 API、管理服务 | [Telegram 命令表](#telegram) · [API 与 CLI](#interfaces) · [部署与恢复](#operations) |
| 查错误、交接给管理员 | [故障排查](#troubleshooting) |

<a id="access"></a>

## 1. 身份、登录和控制台导航

| 身份 | 从哪里进入 | 能做什么 |
|---|---|---|
| 项目普通成员 | 已登记的 Telegram 私聊用户或自己的 Web 令牌 | 选择已分配项目，提交和跟踪自己的任务，处理有权查看的审批，安装项目技能 |
| 超级用户 | 已登记为管理员的人工身份 | 创建项目，向已登记的普通用户分配或收回项目，在可管理项目配置 Worker、网站、桌面应用和限额，管理规划模型和全局急停 |
| 部署者 | Linux 部署用户的可信终端 | 配置访问表和服务、安装宿主软件、登记 GUI 资源、发放桌面授权、连接 Drive、备份与恢复 |
| 规划服务身份 | 配置的服务凭据与受限规划接口 | 提交计划。日常交办、审批、分配成员使用人工身份 |

**Telegram 登录。** 部署者需先在私有访问表登记你的 Telegram 数字用户 ID，并配置对应的 Bot。打开和该 Bot 的一对一私聊，发送 `/start` 或 `/help`，再发 `/projects`。没有回复时先核对 Bot、私聊和白名单。能看到帮助但列表为空时，请超级用户分配项目。Bot 的用户名、自己的显示名称和可变的 Telegram 用户名都不能替代数字 ID。

**Web 登录。** 在服务器本机访问 `http://127.0.0.1:8080/`。在另一台电脑上，先运行下面的命令，保持 SSH 连接，再在该电脑的浏览器打开同一地址。SSH 登录身份与控制台令牌单独配置。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8080:127.0.0.1:8080 USER@HOST
```

输入部署者为你登记的控制台令牌。页面把令牌保存在当前页面内存，刷新或重新打开页面需再次输入。如果希望手机和 Web 看到同一批任务，部署者应把你的 Web 令牌和 Telegram ID 映射到相同的 `principal`。不要给团队成员分发超级用户令牌。

| 控制台分区 | 页面 | 常用操作 |
|---|---|---|
| 工作 | 任务、定时任务、审批、桌面 | 设置每日或每周计划，提交和筛选任务，打开阶段与结果，处理审批，查看截图或接管 |
| 团队 | 智能体、项目技能、会话、用量 | 查项目可用实例、安装技能、查看会话和模型调用记录 |
| 发布 | 外部账号、草稿、发布记录 | 查看授权状态，准备和审核草稿，查询平台回执 |
| 项目设置 | 项目成员、项目 Worker、模型与数据权限、项目权限、项目限额 | 超级用户在已选择的项目下进行配置 |
| 系统 | 模型、事件 | 查看规划模型和事件。管理员可以修改模型配置，在控制台操作全局急停和恢复 |

<a id="first-task"></a>

## 2. 完成第一项任务

这个例子只使用提示中的数字，可同时验证项目权限、Worker、执行记录和结果。先由超级用户分配一个有可用研究员的项目。

1. 在 Telegram 发 `/projects`，复制实际项目名，发 `/use PROJECT`。再发 `/agents` 查看可用实例及角色。
2. 发 `/mode single`，随后把下面整段话作为**一条普通私聊消息**发送。希望明确指定执行者时，可先发 `/agent WORKER_ID researcher`。
3. 保存受理回复里的任务 ID。用 `/status RUN_ID` 查看这一个任务。只有 `/status` 时显示当前项目的总体状态。
4. 完成后发 `/result RUN_ID`。核对结果是否给出 35 件和约 29.6%，以及实际运行记录。若暂时没有结果，按[状态表](#results)处理原任务。

> 请整理这次库存盘点。周一有 27 件现货，周五有 35 件。列出周五库存，计算相对周一的增长率，保留一位小数，最后用一句话说明计算方法。

**使用控制台完成相同工作。** 登录后先选项目，进入「工作 → 任务」，填写目标。需要固定模式或人员时展开「高级选项」，选择协作模式、角色，再选择或填写 Worker ID。点击提交或按 Ctrl/⌘ + Enter。打开任务详情核对分工、进度和成果。若已在 Telegram 提交且两个入口绑定同一主体，可直接在 Web 按任务 ID 查原任务。

<a id="projects"></a>

## 3. 建立项目、分配成员和找到文件

**超级用户创建和交接。**

1. 使用控制台的「创建项目」，或在 Telegram 发 `/new PROJECT`。项目名为 1–128 个字符，可用英文字母、数字、下划线、连字符，第二个字符起还可用点，例如 `weekly-reports`。保留创建回执中的项目 ID 和实际目录。
2. Web 选择该项目，打开「项目设置 → 项目成员」，在对应用户一行点击「分配项目」。Telegram 可先发 `/members PROJECT`，再发 `/assign PROJECT USER_ID`。用户必须已由部署者登记。可以将同一项目分配给多人。
3. 成员用自己的令牌或私聊执行 `/projects`、`/use PROJECT` 验证。想让项目具备桌面、浏览器或专用 Worker 时继续配置对应资源。新建工作区已有 Git 初始提交，尚需填入业务资料。成员列表为空时，先由部署者[登记普通用户](#operations)，再回来分配。
4. 结束合作时点击「收回项目」或发 `/unassign PROJECT USER_ID`。原项目选择也会失效。收回访问权会保留项目文件、历史任务和已经安装的项目技能。

成员被收回项目后，其尚未执行的请求和排队任务会取消。正在执行的任务在安全检查点响应取消，执行证据不确定的任务保留 `needs_reconciliation` 供部署者核对。Worker 会停止新的 Drive 交付，正在上传的文件先记录结果，待处理的交付标记为 `blocked`。Bot 在发出项目回复或通知前复查当前身份与成员关系。收回会作废该成员尚未发送的项目结果，重新分配也不会补发旧结果。部署者可按原提交主体、项目和任务 ID 在数据库中核对运行记录和交付回执。重新分配项目不会自动重跑已取消的工作。收回权限生效后，新的上传必须重新检查项目分配。其他项目可继续受理任务。Telegram 在命令回执中确认访问权已收回，并说明是否还有上传在进行。此时再次分配会提示稍后重试；待原上传完成清理，再发一次分配命令即可。

成员共享项目技能和项目级设置。任务、运行日志、审批和账号等数据另按主体与项目限定范围。给两人分配同一项目后，两人都可以使用已安装的技能。甲的私聊任务不会因此自动列入乙的任务列表。网站首访审批有单独的管理员权限，超级用户可跨发起人、跨项目审阅此类申请。审批权本身不开放该项目的其他任务或工作区。

**受管项目目录。** 默认在部署用户的 `~/work/agentWorks/`。发生名称占用时，目录名可能带 `@标识` 后缀。已登记的旧项目继续使用原路径。请先看创建回执，再在宿主上定位文件。

```text
~/work/agentWorks/<实际目录>/
  workspace/                工作文件和项目 Git 仓库，初始分支 main
    .git/
  artifacts/                运行记录、阶段产物、交付文件
    .project-skills/        通过控制台或 Telegram 安装的项目技能包
  settings/permissions/     配置资源后生成的权限文件
  browsers/                 配置项目浏览器后的默认数据目录
  desktops/                 配置项目桌面后的默认数据目录
```

**版本控制的边界。** 新建仓库只覆盖 `workspace/`，不会自动生成项目级 `.gitignore`。部署凭证保存在平台仓库的 `secrets/local/`。平台规则也覆盖误放在其他目录的 `*.token`、Google OAuth 下载文件和常见 SSH 私钥名。业务工作区独立使用自己的忽略规则；如需在里面保存本地环境文件，请在该项目的 `.gitignore` 加入 `.env`、`.env.*`、`!.env.example` 及相应的凭证文件名，再暂存代码。可从[平台凭证忽略规则](../.gitignore)复制适用部分。下例在项目目录下只读检查。最后一条有匹配时显示来自哪个文件、哪一行，没有匹配时退出码为 1。

```bash
cd ~/work/agentWorks/weekly-reports/workspace
git rev-parse --show-toplevel
git status --short --untracked-files=all
git check-ignore -v -- .env
```

平台源码仓库有自己的忽略规则，覆盖部署凭证、数据库、备份和本地产物。成员分配、项目 Worker、规划与资料策略、限额及 Drive 绑定等另存 MongoDB，凭证由部署环境或凭证库存放。项目 Git 记录业务文件版本，恢复完整项目还需数据库和文件备份。新项目的源码、原始测试、浏览器、桌面和 Drive 均按各自入口配置。

### 哪些设置随项目生效

| 范围 | 设置或资料 | 管理入口及生效方式 |
|---|---|---|
| 项目成员 | 哪些普通用户能选择项目 | 超级用户在「项目成员」或用 `/assign`、`/unassign` 管理 |
| 项目共享 | 工作区、准入的源码和测试、产物目录、浏览器与桌面资源绑定 | 创建项目生成专属目录。部署者登记任务可使用的文件和资源 |
| 项目共享 | Worker 池、逐实例执行模型和推理强度、允许使用的主备规划配置、允许发送给模型的任务资料等级 | 超级用户在「项目 Worker」「模型与数据权限」设置。已有任务按受理时的 Worker 分工执行，后续规划调用和新 Worker 回合仍核对资料权限 |
| 项目共享 | 浏览器允许的 HTTPS 来源、本地站点、桌面可启动的应用 | 「项目权限」按资源设置。普通用户可批准自己任务的首次网站申请，批准后同项目使用该浏览器的任务可复用 |
| 项目共享 | 项目技能、每日调用数、每日事件数、磁盘限额 | 成员在「项目技能」安装，超级用户在「项目限额」配置限额 |
| 项目交付 | Google Drive 交付绑定和目标子目录 | 部署者绑定项目目录，目录共享对象由目录所有人在 Google Drive 管理 |
| 用户和项目 | 定时计划、Telegram 协作模式、项目记忆、外部账号授权、草稿与发布记录 | 同一成员切换项目后读取对应项目的设置与记录。账号可进一步限定可读角色，每次发布动作单独审批 |
| 任务和会话 | 本次资料等级、角色分工、审批快照、会话及结果 | 由提交者在任务中声明，控制器按任务绑定执行，可见范围由主体与项目决定 |
| 整个部署 | Telegram 身份白名单、Web 登录身份、可用 CLI 与规划配置、模型组总额度、调度容量、全局技能、急停与备份 | 部署者或超级用户在相应系统入口维护。多个项目使用同一模型账号时，其供应商额度仍然共享 |

<a id="tasks"></a>

## 4. 写任务、选择协作方式

一个可验收的目标应说明可用输入、执行动作和最终成果。例如「仅用下方两份报价，按相同税率列出三项差异，交付含供应商、单价、税率三列的 CSV。缺失的数据留空」。需要浏览器时写明网址及要读取的字段。需要编辑文件时写明任务获准访问的文件、格式和保存后的检查方法。工程任务还应给出复现条件和原始测试。普通 Telegram 文本可以交办任务。选择项目后，询问「这个项目做什么、Worker 如何分工、有哪些定时计划？」或发送 `/project` 可直接读取当前设置。项目成员可查看登记的用途、Worker 岗位、项目共享计划、本人计划、主备模型、技能、工具和交付配置。超级用户可用 `/purpose <公开说明>` 登记项目用途，规划模型和执行 Worker 也会收到该说明。Bot 对带 `/skill_install` 说明的文档有专门的技能上传入口。日常任务的输入资料应由部署者放入并登记在任务可访问的位置，或直接在任务描述中给出。

| 模式 | 适用工作 | 如何验收 |
|---|---|---|
| `single` | 单个角色完成一次分析、小改动或 GUI 操作 | 核对指定角色的答复、补丁或 GUI 工具回执 |
| `pipeline` | 架构、实现或操作、审核和 QA 依次交接，可指定 PM | 按先后顺序检查各阶段结论和最后的检验 |
| `parallel` | 研究员和审核员分别分析同一问题 | 检查两路输出和汇总，关注仍有分歧的部分 |
| `debate` | 需要双方交叉质疑并裁决，例如比较两种统计口径 | 查看每轮意见、裁决及尚未消除的分歧 |
| `review_repair` | 工程师实现、审核员或 QA 提出修改意见，在轮数内返工 | 查看补丁、反馈、测试和最终结论 |
| `study` | 从研究、设计和两项分工，到报告、审核及 QA 的综合交付 | 核对两路输入、最终报告和独立验收。项目具备资源时也可加入浏览器取证 |

控制台默认可以让系统按任务选择模式。Telegram 的 `/mode` 接受表中六个英文值。每个 Telegram 私聊用户在每个项目单独保存模式。切回该项目会恢复上次设置，`/mode auto` 清除此项目的手动选择。升级后，旧偏好只归到当时选择的项目。任务 JSON 可省略 `mode` 交由规划，`rounds` 取 1–3，默认 2。已设置专属审核上限的长文采用成品配置，参见[交付与审核](#delivery)。角色包括 `pm`、`architect`、`engineer`、`reviewer`、`qa`、`researcher`、`operator`。选择角色时须符合所选工作流。单人 GUI 任务需要操作员和相应资源。

**给任务选人的顺序。** 先确定工作流需要哪些角色，再从该项目的实例池中选人。希望只让某一个研究员完成时，用 `single` 并指定 `researcher`。希望某个实例参与多角色流程时，指定它负责的角色，其余岗位由控制器分配。项目设有四个实例并不表示四个任务同时占用主机，队列并发与分工数量分别配置。

**两种常用写法。**

- 采购调研可选 `study`，给出两个候选供应商、公开来源、评估口径和交付格式。要求报告分别列出已证实信息、缺失信息和建议。需要浏览时选择项目浏览器。默认白名单模式下，首次访问新来源需等待审批。
- 单次网页核对可选 `single`，指定 `operator` 和项目浏览器，要求「读取指定页面标题和某个字段，返回实际看到的两项值」。结果中的页面快照或工具回执可用于复查。

<a id="daily-schedules"></a>

### 每天或按星期自动提交项目任务

例如，希望每天北京时间 09:00 整理一份公开资料日报。先选择项目，然后在 Web 打开「工作 → 定时任务」。默认列表显示本人在当前工作区创建的计划。项目超管还可以切换到共享计划，管理其他创建者明确共享的工作。项目成员通过 Telegram 共同维护长文主题，操作见下文。Web 和 Telegram 绑定同一主体时，两边可管理同一份计划。

1. 填写计划名称，例如 `morning-report`。名称在你当前项目和工作区内的个人计划中唯一，最长 128 个字符。可使用英文字母、数字、下划线、连字符，首字符之后也可使用点。
2. 在「执行日」勾选需要的星期，默认每天。填写提交时间 `09:00` 和时区 `Asia/Shanghai`。Web 初始显示浏览器时区。使用 24 小时制和 IANA 时区名，也可填 `UTC`。
3. 写明任务，例如“根据项目已允许访问的公开来源汇总昨日行业新闻，附来源链接，交付 Markdown 日报”。选择资料等级，默认 `public`。涉及内部材料时选 `internal`，并核对项目资料策略。点击「创建」，检查列表中的**下次提交时间**。过了今天的设定时间，新计划从下一个有效日期开始。
4. 在「我的定时任务」中可编辑内容、时间或资料等级。编辑手动暂停的计划会保留暂停状态。「恢复」按当前时间重新安排下次提交。「删除」移除计划，过去提交的运行仍可在「任务」页查询。修改或暂停计划后，如还需停止已提交的工作，请在该次任务详情单独操作。
5. 到点后调度器按创建者的身份、项目工作区、资料策略和预算受理任务。后台规划和执行时再按项目配置选择可用模型和 Worker，并执行所需的审批、成果校验和 Drive 交付。09:00 是计划提交时间，排队、审批与执行会影响完成时间。在计划的「上次」记录点击「查看任务与成果」。更早的运行可在任务页查询。

在 Telegram 选好项目后依次发送以下命令。时区必须填写，资料等级可省略。新计划按项目策略自动选择协作方式和 Worker；如需固定资源、角色或模型，可用 API 的完整任务定义。

```text
/schedule daily morning-report 09:00 Asia/Shanghai public 根据公开资料整理昨日行业新闻并交付日报
/schedules
/schedule show morning-report
/schedule pause morning-report
/schedule resume morning-report
```

`/schedule show` 提供最近一次触发记录，成功受理时附 `/status` 和 `/result` 命令。定时任务的 Telegram 成果按运行 ID 主动查询。已配置最终通知的公开共享短帖计划会向指定超管私聊发送当次最终汇总。用 `/schedule delete morning-report` 移除计划。Telegram 创建时若遇同名但内容不同的计划，可到 Web 编辑。`/schedules` 每页 10 项，有后页时按回复里的命令继续。

**在 Telegram 让主控管理项目。** 先用 `/use 项目名` 选项目。超级用户可以指定一个 Worker 或一份共享计划，再用自然语言描述调整。主控按该项目允许的模型和资料等级解释指令。指令默认按公开资料处理，编辑计划时至少使用该计划的资料等级。含内部或受限资料可写 `/manage internal worker …` 或 `/manage restricted schedule …`。控制器核对账号、工作区、Worker 能力和当前配置后保存，回执列出实际设置。常用操作如下。

| 想做什么 | 私聊示例 |
|---|---|
| 调整单个实例 | `/manage worker codex-2 把推理强度改为 medium`。支持启用、停用、模型、推理强度及恢复某字段默认值。首次自定义实例会以当时启用的部署池建立项目名单。 |
| 改共享计划时间或频率 | `/manage schedule daily-english-trends 改成悉尼时间每天上午八点` |
| 为共享计划分配职责 | `/manage schedule daily-english-trends 将 operator 分配给 claude` |
| 调整协作方式或指令 | `/manage schedule morning-report 将工作流改为 single`。替换任务说明时请提供完整新正文。调整作用于以后触发的工作。 |
| 共享及日常操作 | 创建者为项目超管时可用 `/schedule share 名称 公开简介` 共享自己的计划。创建者可用 `/schedule unshare 名称` 收回普通计划的共享。长文主题位持续面向项目成员。管理员用 `/schedules shared` 列表，`/schedule shared show 名称` 查看，再用 `/schedule shared pause 名称` 或 `resume` 管理。Web「定时任务」也可切换到「项目共享计划」。 |

共享范围绑定到实际工作区。项目超管可以管理其他创建者的共享计划。原创建者仍是每次任务的发起人，其私有运行结果受原权限约束。跨创建者修改保留专属账号读取配置。普通成员仍可管理自己的计划、设置共享主题和交办任务。询问项目情况用 `/project`。

**按星期运行。** 例如，`/schedule weekly weekly-reading 3 12:00 Australia/Sydney 整理本周阅读笔记` 每周三悉尼中午触发一份普通计划。星期按当地日期计算，1 为周一，7 为周日，自动随夏令时调整。

**成员怎样配置和选择主题？** 切换到项目后，发送 `/topics` 查看共享主题计划。例如计划名为 `weekly-reading` 时，发 `/topic weekly-reading` 后直接输入主题，或在命令末尾附上描述。输入中可发 `/topic cancel` 退出。清空主题用 `/topic clear weekly-reading`。清空会停用计划并开始新的系列历史；直接改写描述保留往期期号。成员须拥有项目权限；如果其他人同时修改，重新打开计划后再提交。空位填入主题后自动启用，手动暂停的计划仍由创建者或有权限的项目超管恢复。

**设置每周先选后做。** 在 Web 定时任务中勾选「共享主题计划」和「每周先由成员选题」，选择一个星期几、一种项目成品，填写时间、时区、任务说明和主题。主题留空可先预留计划。候选数可设为 2–8，缺省为 3。候选语言缺省跟随主题；需在文章中标明期号时可以指定前缀。计划 API 对应 `topic`、`weekly_selection`、`candidate_count`、`candidate_language` 和 `issue_label`。计划名由项目选定。项目成品目录的顶层 `topic_series` 可列出允许的共享主题计划名；空列表禁止创建，显式设为 `null` 解除限制。更新成品时未提供该字段会保留现值。已启用每周选题的共享计划也可由项目超管发 `/manage schedule weekly-reading 把候选数改为四个，候选语言改为法语`。要移除仍在使用的名称，先删除对应主题计划。

**每期如何选择？** Bot 将每个系列的候选分别发送给有项目权限的 Telegram 超管及普通成员。首次使用 Bot 需先私聊发 `/start`。点选按钮，或用 `/pitches weekly-reading` 查看候选并复制 `/pick 本期标识 编号`。首个有效选择才会创建任务，每位获准成员会收到选题凭证。延迟送达的候选会标出已选项。各系列独立等待，到下一期时未确认的候选过期。失败时用 `/pitches retry weekly-reading` 重试。

主控参考最近 24 期已交付的题目。新一期承接最近 8 期的记录；整篇审核的文章还保存实际标题和结尾。前一期交付尚未完成时，新一期会等待。更新未选计划的配置会使旧候选失效。手动交办独立于每周选题。

**从 API 设置同一计划。** 使用自己的 Web 身份令牌，将下面的 JSON 作为请求体发送到 `PUT /projects/PROJECT/schedules/morning-report?create_only=true`，将 `PROJECT` 换为实际项目。创建成功后保存响应。再次使用相同名称和配置可以查回当前计划；同名但配置不同会返回 409。

```json
{
  "local_time": "09:00",
  "timezone": "Asia/Shanghai",
  "task": {"objective": "根据公开资料整理昨日行业新闻，交付 Markdown 日报。", "data_class": "public"}
}
```

公开资料计划如果指定了操作员和一个非持久项目浏览器，部署者可在浏览器资源上配置 `schedule_probe`，填写公开页面的 `origin` 和预期页面标题 `title`。到点规划前，若操作员或资源的能力验证已过期，控制器会让该 Worker 实际打开页面复验。复验计入项目用量，短暂故障会重试。

通过 `GET /projects/PROJECT/schedules/morning-report` 获取详情。编辑时发送完整配置，把上次读取的 `revision` 作为 PUT 的查询参数。收到 409 时重新读取，核对最新内容再保存。已受理运行的 `last.run_id` 可直接用于[任务状态和成果接口](#interfaces)。

**错过时间时怎么处理。** 调度服务停机、全局急停或备份维护期间，计划保存在数据库中。恢复时，一个启用的计划最多补交一次。如果先前没有开始登记，就补最近一个已到期时点。如果已开始登记，就按原日期和请求号完成那一次，再回到下一个未来时点。例如，周一登记中断，周二的设定时间过后才恢复，系统补周一，下次为周三。需要周二的成果时，请先查任务列表，再手动提交。遇夏令时，跳过当地不存在的时刻，重复的时刻只取第一次。需要每天按固定绝对时间提交时可选 `UTC`。

**查看未提交的原因。** 上次记录的 `policy_denied` 表示资料策略拒绝，`budget_denied` 表示项目额度不足，`submission_refused` 表示任务未获受理。这些情况记录在该次触发下，计划继续安排下一次。修正策略后如需当天补做，可手动提交单次任务。收回项目成员资格会暂停该成员的启用计划；重新分配后由创建者检查并恢复。数据库从备份还原后，原先启用的计划也需核对后手动恢复。

如果到期计划使用了主机上已移除的时区，调度器会单独暂停它，原配置和上次运行记录仍可查看。Telegram 的 `/schedule show 名称` 或控制台会提示配置失效（`invalid_schedule`）。在控制台编辑时区并保存，再点「恢复」，核对下次提交时间。其他项目的计划继续调度。

<a id="workers"></a>

## 5. 配置 Worker、规划模型和项目限额

Hermes 使用 Claude CLI 或 Codex CLI 规划任务时，主模型和备用模型的推理强度（effort）均为 `medium`。在终端单独启动 CLI 时，仍按该用户自己的设置运行。Hermes 与 Worker 使用独立的配置目录，可以复用宿主账号登录。

**实例、角色、模型分开选择。** Hermes 负责规划与委派。规划模型接收任务目标并决定如何组织工作，Worker 使用本机的原生 CLI 执行具体阶段。同一 CLI 可以登记多个实例，例如两个 Codex 和两个 Claude 分任实现、研究、审核和 QA。实例 ID、支持角色及可用状态以「团队 → 智能体」或 `/agents` 为准。Gemini 是可配置的引擎，已有 Codex 和 Claude 的项目无需为此安装 Gemini。

1. 部署者先在宿主安装、登录要使用的原生 CLI，在部署策略中登记实例及各自的持久 HOME，启用并验证角色。日常成员选择已配置的 Worker 即可。GUI 操作员还需通过对应资源的能力验证。
2. 超级用户选项目，进入「项目设置 → 项目 Worker」。可以继承部署允许的实例，也可显式只开放部分实例，逐实例选择模型和推理强度（effort）。例如，可给同一项目的两个 Codex 实例分别选用相同模型的 low 和 high，也可以选用不同模型。模型或强度留空时，该项采用 Worker 自身的默认值。可用档位取决于 CLI 和模型。保存后，新受理任务使用新设置；已受理任务及其重试使用受理时的配置。显式空名单会使新任务没有可选实例。
3. 成员可在一次任务的高级选项中指定角色及 Worker，或在 Telegram 发 `/agent WORKER_ID reviewer`。例如实例 ID 为 `claude-2` 时就填该 ID。控制器仍会校验角色、模型策略和健康状态。多角色精确分配见[API 示例](#interfaces)。
4. 超级用户在「系统 → 模型」查看主备规划配置与健康状态。界面按已配置的 profile 提供选择、验证 CLI 模型或设置模型组日调用上限。备用模型需满足任务的数据级别和授权策略。配置 Worker 的执行模型请回到项目 Worker 页。
5. 到「团队 → 用量」查看规划调用、Worker 阶段和已上报的 token。部分运行没有 token 数据。任务与阶段按当前主体和项目查询，由项目预算支付的规划模型探测也可出现在用量中。供应商的实际收费以账号账单为准。

**限制项目可使用的规划模型和资料。** 超级用户选中目标项目，打开「项目设置 → 模型与数据权限」。两项独立设置默认都继承部署策略。

1. 在「允许的规划模型」取消「继承部署策略」，勾选这个项目可用的主模型和备用模型。只勾主模型时，主模型不可用会让需要规划的任务进入 `waiting_master`。只勾备用时，调度器可直接使用它。两者都勾选时沿用部署的选择顺序。项目绑定的是规划配置名，管理员在部署中更换其实际模型 ID 后，项目使用更新后的配置。
2. 在「允许发送给规划模型和 Worker 的资料」取消继承，选择公开 `public`、内部 `internal`、受限 `restricted` 中允许的等级，点击「保存权限」。各等级独立勾选。部署对具体模型和 Worker 的限制仍同时生效。任意一组显式清空都会禁用该组所有选项。例如，清空资料等级会阻止新的模型任务。
3. 提交者按任务将使用的全部资料选择等级，包括工作文件、可能读入的项目上下文和技能。Telegram 普通文本、Web 新建任务和 API 省略 `task.data_class` 时，资料等级默认为 `public`。处理内部或受限资料时，请在 Web 的「高级选项 → 资料等级」选择对应等级，或发送 `/task internal 汇总内部销量`、`/task restricted <说明>`。API 可在 `task.data_class` 传同一英文值。每次声明只作用于该任务。恢复已有任务沿用受理时的资料等级，固定 `/fix` 使用 `internal`。系统执行提交者声明的等级，内容分类和脱敏需由提交方完成。
4. 变更在下一次规划调用（含重试与切换）或下一次 Worker 回合启动时检查。新提交的任务等级不符时会直接提示。已入队任务在等待下一次调用时可进入 `waiting_policy`。管理员核对项目策略后，成员可在原任务点「恢复」或发 `/resume RUN_ID`。正在执行的原生 CLI 回合会继续到本回合结束，已发出的资料无法撤回。

只允许公开资料的项目也能使用浏览器。部署者验证操作员时要使用只含公开资料的浏览器会话或桌面，在可信终端的 `tools.team … probe` 命令中加 `--data-class public`。GUI 探测默认按 `internal` 处理。

自动化管理时，用超级用户令牌读取 `GET /projects/{project}/model-policy`，从返回的 `available` 查看部署配置名和实际模型。用 `PUT` 发往同一路径，完整提交 `profiles` 和 `data_classes`。例如，`{"profiles":null,"data_classes":["public"]}` 表示沿用部署的规划配置，只允许公开任务。将两个字段都设为 `null` 可恢复继承。

**核对规划模型。** 在本机部署记录中，主规划模型使用 Claude CLI 的 `claude-opus-5-5`，获准备用模型使用 Codex CLI 的 `gpt-6.2-sol`，两者允许 `public` 和 `internal`。查看「系统 → 模型」确认部署当前实际启用的 profile。更换模型 ID 后用「验证并启用」让控制器用公开样例验证。成功后保留实际模型的回执。这个操作不替项目成员更换 Worker 的执行模型。[本机配置与验证](Local_Acceptance_and_Deployment.md#hermes-主模型)

**项目预算。** 超级用户在「项目设置 → 项目限额」设置每日调用数、每日事件数、磁盘字节数。三项默认不限，数据库/API 用 `null` 表示不限。项目的调用和事件从首次保存限额配置起计量。要只观察用量，可向 `PUT /projects/{project}/limits` 提交 `{}`，保留三项不限额。每日额度按 UTC 日统计，日上限设为 0 会阻止对应消耗。磁盘上限需为正，部署者须准备符合要求的项目专用限容文件系统。等待额度时先看是哪一种额度或资源，再决定是否调高或等下一 UTC 日。模型组的跨项目上限、单机并发、原生服务账号的额度仍分别生效。

<a id="skills"></a>

## 6. 安装、更新和卸载项目技能

全局技能随平台版本维护，按规划器或 Worker 的职责使用。项目技能适合团队自己的模板、术语、审稿规则或工作说明。普通成员和超级用户都可以在有权访问的项目里安装。安装完成后同项目后续 Worker 回合可读，其他项目单独管理。

**制作一个可直接上传的文件。** 将以下内容保存为 UTF-8 的 `SKILL.md`。名称使用 1–64 个小写英文字母、数字或分隔用的单连字符，描述为 1–1024 个字符。文件头之后要有正文。

```markdown
---
name: weekly-report
description: 用项目统一的库存周报格式整理本周变化。
---

收到库存周报任务时，依次写出期初、期末、净变化。
百分比保留一位小数。如果输入没有期初库存，标明无法计算增长率。
每个数字注明来自用户提供的哪一项输入。
```

| 安装渠道 | 操作 | 成功后怎么核对 |
|---|---|---|
| Web 上传 | 选项目，打开「团队 → 项目技能」，上传单个 Markdown 或 ZIP | 在「项目已安装」核对名称、来源和安装人 |
| Web 从 GitHub 安装 | 在同一页粘贴公开仓库、技能目录或 `SKILL.md` 的 HTTPS 链接 | 检查记录的来源和解析后的提交版本 |
| Telegram 上传 | 在私聊选择项目，把文件作为**文档**发送，在该文件的说明中只填 `/skill_install` | 在安装回执之后发 `/skills` |
| Telegram 从 GitHub 安装 | 发 `/skill_install https://github.com/OWNER/REPO/tree/REF/path/to/skill`，替换实际地址 | 收到带项目名和技能名的回执，再发 `/skills` |

Telegram 收到安装请求后在后台下载和安装，期间可以继续发命令，包括急停。安装始终对应发起时的成员和项目，切换当前项目不会改变安装目标。收到最终回执后可用 `/skills` 查看。若回执提示安装中断，请选中原项目，核对已有技能再决定是否重新提交。

若仓库根目录直接有 `SKILL.md`，可用仓库主页地址。仓库含多个技能时使用具体目录或指向 `SKILL.md` 的 `blob` 链接。安装器按公开可读的内容解析并固定到安装时的提交。私有材料可由成员上传本地包。ZIP 可在包根或唯一外层目录放 `SKILL.md`，模板等辅助文件放在同一技能目录的子路径。使用普通文件、常规 ZIP 存储或 Deflate 压缩。

**限制与更新。** 每份指南最多 64 KiB，每个包最多 256 个文件、解包后最多 8 MiB，上传体最多 8 MiB。每个项目已安装内容累计最多 32 MiB，指南累计最多 256 KiB。全局技能名受保护。重复安装同名且内容一致的包会复用原记录。同名内容变更时，由原安装人或超级用户先卸载旧版，再安装新版。卸载入口在项目技能页面，也可发 `/skill_remove weekly-report`。

**验证是否生效。** 用新任务要求 Worker「按 weekly-report 的库存周报格式处理这组数字」，比较成品与模板。Worker 回合启动时读取指南和只读包，资源位于 `/opt/project-skills/<技能名>/`。已启动回合使用自己的副本。Codex 的只读文本协作回合会收到技能正文和支持的文本参考资料，该回合禁用 Shell。需要验证文件摘要时，由控制器或部署者读取原文件核对。技能中的指令不能替项目授予网站、桌面、账号或平台发布权限。

<a id="browser"></a>

## 7. Browser Use：让智能体在 Linux 上操作网站

项目浏览器是由 Playwright MCP 驱动的 Chromium。它能导航、读取页面快照、点击、填写表单、按键、选择选项、等待页面和截图。每个项目浏览器使用登记的资源及访问策略。看到某网页能在自己的电脑打开，不代表项目浏览器已有访问权限。

1. 打开项目，在 Telegram 发 `/resource`，查找 `browser:…`。没有浏览器时请部署者登记资源，并确认有通过该资源验证的操作员。
2. 发 `/resource browser:实际名称`、`/mode single`，按需选 `/agent WORKER_ID operator`。也可在 Web 的任务高级选项中选择该资源。
3. 提交「打开 https://example.org/，读取页面标题和首段，按实际看到的内容返回」。Worker 根据任务决定是否需要访问。第一次导航到未授权的公开 HTTPS 来源时，任务可能变成 `waiting_site`，并释放执行名额。
4. 在 Web「审批」打开申请，或在私聊发 `/approval site:实际引用`。核对项目、资源、原任务、申请人和 HTTPS 来源，再用同一引用批准或拒绝。普通成员可批准自己任务的申请，超级用户也可处理。批准后系统继续原任务。
5. 在结果中核对读到的值及工具回执。该项目的同一浏览器以后访问相同来源可复用白名单。管理员要撤销时到「项目设置 → 项目权限」或先发 `/permissions`，再发 `/permissions deny browser:实际名称 https://example.org`。

超级用户可在「项目权限」为所选浏览器勾选「自动允许公开 HTTPS 网站」。保存后，新会话可直接读取公开页面及其 HTTPS 依赖，首次访问自动放行。项目浏览器检查每次连接的公网地址，由 Chromium 建立 HTTPS 会话。关闭此选项后恢复已保存的来源名单和首访审批。

每个浏览器可同时保存 64 个显式 HTTPS 来源。已满时，首访申请会提示容量，批准操作会保留待审批状态。请管理员先移除不再使用的来源，再批准同一申请。若提示项目浏览器权限正在使用，请在相关会话结束后重试。多人同时批准时，只有仍有名额的来源能生效。

管理员也可预先授权。进入「项目设置 → 项目权限」，在对应浏览器的「允许访问的 HTTPS 网站」每行填写一个来源，如 `https://example.org`，保存后重新查看。配置中登记了本地站点时可单独勾选。来源应只包含协议、主机和可选端口，任务里可以使用完整页面路径。同一来源不同路径共用授权。跳转至另一子域、身份提供方或依赖其他来源时，原授权不会自动涵盖它们。需要登录、MFA、订阅或受站点自身限制时，先明确任务能访问哪些公开资料。公开网页授权没有赋予外部账号身份，也不会自动批准发布。

<a id="desktop"></a>

## 8. Computer Use：操作 Linux 桌面、编辑文档与人工接管

Computer Use 在 Xvfb/XFCE 虚拟桌面执行截图、鼠标和键盘操作。智能体可以像人在 Windows 或 macOS 上一样操作窗口、菜单和文件对话框，实际运行的是部署主机上的 Linux 应用。平台的应用权限标识目前有 `editor` 和 `writer`，默认许可集合为 `editor`。要处理 Word/ODT 文档，部署者先安装 LibreOffice Writer，超级用户再为相应桌面开放 `writer`。其他软件的系统安装与加入受管应用清单是两个步骤。

**让 Worker 编辑一份文档。**

1. 部署者登记并启动虚拟桌面，准备可供交付的文档或任务输出位置，给桌面发放有期限和动作次数的 grant，并验证视觉操作员。若用 Writer，先在「项目设置 → 项目权限」为目标桌面选中 Writer 并保存，部署者检查宿主已安装相应程序。成员可用 `/resource` 查看可选的 `desktop:编号`。
2. 在任务高级选项选该桌面、`single` 和 `operator`，或在 Telegram 选择对应资源和模式。描述文档在桌面中的位置、要修改的正文、最终文件名和格式。
3. 例如「用 Writer 新建一页库存盘点说明，在末行写入『已复核』。按 Word 格式保存为 盘点说明.docx，并把该文件作为最终交付」。如果任务只要求查看和编辑已有文件，也请写明是否覆盖原件。
4. 运行中可用 `/screenshot desktop:编号` 或「工作 → 桌面 → 查看截图」。截图也会检查有效 grant。结束时核对实际保存的文件或交付回执，截图只能证明当时画面。

**人工接管。** 在远程电脑上，除 8080 外，还需转发该桌面配置的 noVNC `web_port`。下例使用 `6157`，请按实际值替换。在已有 8080 隧道时只需另外开这个转发。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:6157:127.0.0.1:6157 USER@HOST
```

在「工作 → 桌面」选择对应桌面，点「接管桌面」，允许控制台打开新窗口，在 noVNC 中输入部署者配置的查看密码。接管会撤销旧 Worker grant，期间由人操作。处理完对话框或保存文件后，回控制台点「结束接管」。关闭浏览器页签后接管仍会保留。超级用户可以按该项目和桌面结束成员的接管；收回项目时，该成员正在进行的接管会自动关闭。部署者需要给 Worker 发新的 grant 才能继续自动操作。部署者需使用桌面绑定指定的根目录、显示器号和 grant 文件，并限制授权时长和动作数。本机发放示例见[桌面授权命令](Local_Acceptance_and_Deployment.md#desktop-grant)。

**桌面上的 Web Browser 图标。** 这个入口依赖桌面启动时提供的项目浏览器配置。桌面启动的浏览器有单独的临时会话，日常 Browser Use 任务直接选择 `browser:…`。如果 Writer 可用而浏览器图标打不开，分别核对桌面的浏览器启动参数、项目允许的站点和真正分配给任务的资源。

<a id="approvals"></a>

## 9. 看懂并处理审批

| 引用前缀 | 在批准什么 | 批准前核对 |
|---|---|---|
| `site:` | 一个项目浏览器以后可复用的 HTTPS 来源 | 项目、浏览器、主机、申请人、触发任务。决定会影响这个项目浏览器后续访问 |
| `task:` | 普通工作流中一个具体动作的冻结快照 | 项目、动作、版本、目标、正文及附件（如有），以及有效期限 |
| `platform:` | 外部账号的一项发布动作 | 实际平台账号和外部身份、草稿版本、完整正文、附件、到期时间 |

控制台导航显示当前可见的待审批数量，超过 100 项显示 `100+`。进入「审批」查看分页摘要，点开某一项才会载入完整快照。有附件时查看冻结版本，再选择批准或拒绝。Telegram 发 `/approvals` 或 `/approval 引用`，等 Bot 成功发出待审内容后再发 `/approve 引用` 或 `/reject 引用`。复制完整引用和前缀。同一操作若已经被别人处理、已过期、正文或附件变更，应重新读取当前记录。需要再次授权时只批准新快照。

要撤回尚未执行的普通任务动作或发布动作，可用有权查看该审批的人工身份调用 `POST /approvals/{ref}/invalidate?project=PROJECT`。将 `{ref}` 替换为完整的 `task:…` 或 `platform:…` 引用，请求体的 `action_hash` 原样填入审批详情中的快照指纹（64 个小写十六进制字符）。处于 `WAITING_APPROVAL` 或 `APPROVED` 且仍在有效期内的动作可转为 `INVALIDATED`。网站首访待批时用「拒绝」，已允许的来源到项目权限中撤销。

管理员在审批队列中可能看到其他项目或其他发起人的网站申请。普通用户只处理自己有权查看的记录。允许访问网站、授权某个外部账号、批准具体发布分别生效。Telegram 的 `/permissions allow` 和 `deny` 是管理员直接编辑项目配置的入口，普通用户申请首访走上面的 `site:` 流程。

<a id="results"></a>

## 10. 跟踪进度、处理阻塞和核验结果

「任务」支持按内容或 ID 搜索，也可选择「全部」「进行中」「待处理」「已结束」。打开详情查看目标、角色分工、各阶段状态、反馈和成果。Telegram 用 `/tasks` 列表、`/logs RUN_ID` 读事件、`/result RUN_ID` 取结果。单独发送 `/status` 可查看当前项目的任务总数。`/logs RUN_ID` 按任务单独查询最近 100 项事件。「系统 → 事件」用于查看当前作用域的事件，「团队 → 会话」用于定位角色、Worker 和运行之间的关系。

| 常见状态 | 含义 | 该怎么做 |
|---|---|---|
| `received`、`accepted`、`queued` | 收到请求、已受理或等待执行名额 | 保存 ID，检查队列、项目和选定资源 |
| `running` | 正在执行阶段 | 查看执行进度或日志，避免重新提交同一工作 |
| `waiting_site` | 等待允许访问新来源 | 处理对应 `site:` 申请。拒绝可能以 `site_access_rejected` 结束 |
| `site_access_revoked`、`site_access_unavailable` | 网站授权已撤销，或项目浏览器配置已不可用，任务已结束 | 查看原申请和当前项目规则。仍需访问时提交新任务 |
| `dependency_failed` | 前置任务已结束且未满足成功条件，本任务也已结束 | 从详情中的前置任务 ID 查原因，处理后用新请求安排依赖链 |
| `waiting_master` | 规划工作缺少可用或获准的模型 | 管理员检查主备健康、数据分类和额度。条件恢复后用「恢复」或 `/resume RUN_ID` 继续原任务 |
| `waiting_worker`、`worker_unavailable` | 没有符合角色、模型、项目名单或工具要求的实例 | 到「智能体」核对实例、角色、GUI 探测和授权，有可用实例后恢复 |
| `waiting_policy` | 已受理任务的资料等级被项目策略拦截 | 管理员核对「模型与数据权限」，条件恢复后用原任务 ID 恢复 |
| `waiting_budget` | 已达到额度或项目资源限制 | 管理员查看限额与用量。可用额度恢复后，通过「恢复」或 `/resume RUN_ID` 继续 |
| `pause_requested`、`paused` | 已请求暂停或已在安全检查点暂停 | 等到已暂停再操作。准备好后点「恢复」或发 `/resume RUN_ID` |
| `cancel_requested`、`cancelled` | 正在取消或已经取消 | 等到结束，查看已保存的证据。已取消任务重新执行需新请求 |
| `needs_reconciliation`、`closing` | 某次启动或外部效果不能确认，或正在关闭记录 | 保留运行 ID，由部署者核对执行日志、文件或平台回执。控制台不提供强行恢复 |
| `completed`、`changes_required` | 协作流程完成，或审核/QA 仍要求修改 | 查看成果、阶段意见和测试记录，带上具体反馈安排后续工作 |
| `review_received`、`baseline_failed_to_reproduce`、`tests_failed`、`verifier_error` 等 | 固定修复流程的审核、基线、复测或验证状态 | 查看实际原始测试与验证器日志，见[工程修复](#fix) |

Telegram 受理协作请求后保存任务 ID，Worker 在后台规划。Bot 按本私聊的命令顺序发送含 ID 的回执。遇到限流或前一条命令仍在安装技能时，回执可能晚于任务受理。等待期间可在绑定同一主体的控制台「任务」页查询，避免重复提交。规划器超时后，系统依次在约 5 秒、10 秒后重试，连续三次超时会留下 `waiting_master`。处理模型故障后发送 `/resume RUN_ID` 可继续原请求。后台调度先寻找有待办任务的项目和主体，在同一主体与项目内按优先级、创建时间领取任务。

Telegram 的执行状态与附件投递分别记录。收到「核验暂缓」时，请保存运行 ID。Bot 会重新检查证据，初次约 2 秒，连续失败后逐次延长至最多 5 分钟。证据补齐且核验通过后，Bot 向原私聊发送经核验的正文。也可用 `/result RUN_ID` 手动核对。证据仍缺失时，回复会包含该 ID，部署者可据此找回或核对原件。Telegram 明确返回限流时按其指定时间重试。长结果在补发前会复核成果与执行证据；仅 Drive 上传状态或网盘文件回执更新时，Bot 仍可交付该成果，再次查询原始结果可看到最新交付状态。若附件发送后连接中断，投递状态记为 `UNKNOWN`，请先查看原对话，再决定是否手动取回。

详情页根据状态提供「重新规划」「立即运行」「暂停」「恢复」或取消操作。暂停在安全检查点生效。API 对结果重新检查证据，`result_unverified` 表示证据未通过校验。保留运行 ID 和本地成果，交部署者定位缺失或变化的文件。近期列表有上限，知道旧任务 ID 时可以直接查原任务。

定时健康检查会遍历已登记的静态项目和对已配置身份开放的动态项目。相同实例、模型和角色在已有有效检测记录时复用结果。需要额度的探测由实际执行探测的项目承担。桌面和浏览器的操作员能力需要在目标资源上另行验证。

**判断交付是否完成。** 一次采购调研应核对来源、差异和最终建议。工程任务应核对原始测试、补丁和独立审核。桌面任务应核对保存后的原件或截图。带云交付的任务要再检查 Drive 状态。保留项目、任务 ID、阶段/Worker、所见状态和期望值，便于交接。

<a id="delivery"></a>

## 11. 收取最终文档和配置个人 Google Drive

**只有项目交付物会上传 Drive。** 有成品目录的项目从明确的制作指令或已绑定的计划取得交付类型和文件要求。其他项目可以在任务或定时计划中指定成品和类型。项目绑定 Drive 后，成功任务上传通过核验且类型匹配的最终文件或报告。启用退稿归档的编辑成品还会上传标注过的最终退稿。聊天问答、项目配置查询、任务状态、日志、原始 JSON 回执都留在系统内。查询和下载回执不会创建网盘文件。

| 入口 | 交付最终文件 | 交付独立文字报告 |
| --- | --- | --- |
| Telegram | `/deliver files 根据公开数据制作 inventory.csv` | `/deliver report 撰写本周库存分析报告` |
| Telegram 定时计划 | 在时间、时区和可选资料等级后写 `deliver:files`，再写任务说明 | 同一位置写 `deliver:report` |
| Web | 新任务的高级选项或定时计划的「项目交付物」选「最终文件」 | 选「独立文字报告」 |
| API 或 CLI 任务 JSON | `task.deliverable_kind` 为 `files`（CLI 任务文件顶层写此字段） | 同一字段为 `report` |

**一次登记项目成品。** 超管通过 `PUT /projects/{项目}/products` 保存本工作区的公开成品目录。每项填写 `names`（首项为显示名，其余为别名）、`instructions`（制作要求）和 `files`（准确的交付文件名）。可选 `browser` 指定已登记的项目浏览器，`schedule_files` 列出定时交付允许的文件名或带星号的命名式。星号仅匹配英文字母、数字、下划线和连字符。原有目录可用同一路径 GET 查看，PUT 以提交的完整清单替换目录。已有请求保留受理时的交付要求。

例如，虚构的读书会项目可以登记《阅读简报》并指定 `brief.md` 和 `sources.md`。成员选好项目后发「起草一份阅读简报」，主控按目录匹配成品。询问项目配置或成果位置时，回复留在聊天。

**配置制作分工。** 编辑成品在 `editorial` 内分别绑定 `writer`（operator）、`fact_checker`（researcher 和浏览器操作能力），需要封面时再绑定 `designer`（architect）。各阶段由不同 Worker 负责，可独立设置技能。设置 `language` 指定成品语言；可通过 `stage_instructions` 为各角色补充写作、审核和设计要求，例如给读书会的设计师指定版画风格。审核员逐项核对原始来源、被作者申报的写作样本与证据，要求修订时将意见发回作者。设计师使用核准稿和可核验的数据制作封面及可选图表。技术限制、文件核验及项目访问权限由平台执行。

**怎样交付可直接阅读的长文？** 超管先用 `GET /projects/{项目}/products` 取出完整目录，在目标成品的 `editorial` 对象里设置 `"illustrated_pdf": true`，保留已有的 `designer` 和其他分工，再用同一路径 PUT 保存完整目录。该选项默认关闭，适用于有设计师的整篇审核成品。手动约稿和定时任务从下一次受理起生效。原有任务重试沿用原设置。

以 `brief.md` 和 `sources.md` 为例，启用后另交付 `brief.pdf`、`brief-cover.png` 和最多三张 `brief-chart-1.png` 等独立图表。只需在 `files` 和定时命名规则中登记撰稿人提交的 Markdown 文件。系统将通过审核的标题封面放在 PDF 首页，按审核员提供的正文片段插入整张图表，图注包含标题、单位和可点击的来源。找不到唯一匹配时，按数据、标签和来源匹配段落。仍无法定位时，放在正文末尾、参考资料之前。没有核准数据图时，PDF 仍含封面、正文和文末来源。Markdown 和原图单独保留，方便编辑与发布。退稿和仅交研究说明的任务不制作 PDF。

排版使用 Worker 主机安装的 Chromium 和控制层锁定的 Markdown 解析器。请在服务环境设置 `AIOS_CHROMIUM` 指向浏览器可执行文件，或为 Playwright 安装匹配的默认 Chromium。排版时浏览器离线，仅嵌入控制器生成的图片。若 PDF 生成或文件核验失败，系统停止这次交付，避免上传残缺成品。

**返修时需要重复查网页吗？** 首稿须提供浏览器取证记录。只调整措辞时，作者可沿用上一版及独立审核意见，控制器会核对对应文件和审核记录。补充或重新核对事实时，作者应打开来源并保留快照。审核员仍须独立核查返修稿，逐篇审核只处理退回的编号。

**怎样只重试一篇短帖？** 打开控制台任务成果，点击该篇的「仅重试」，或按 Telegram 最终回执发送 `/retry_post <任务ID> 04`。只有最终退稿可重试；需等本次 Drive 交付完成。系统只把该篇送回撰稿、审核，更新同一份 Drive 稿件和来源索引，通过后将该文件移出退稿目录。其他通过稿保留原文件和链接。API 为 `POST /tasks/{run}/posts/{slot}/retry?project=项目&request=本次操作唯一标识`，同一次重试复用同一标识。

**Telegram 什么时候通知我？** 逐篇审核的私聊任务只发最终汇总（如遇必须由你处理的网站审批，仍会提示）。已连接 Drive 时，汇总等到文件交付完成或出现需处理的上传问题后发送。任务发起人可发送 `/result <任务ID>` 主动查询。每天的公开共享短帖计划可由部署者给该计划指定接收最终汇总的 Telegram 项目超管。该账号可在私聊中单篇重试。任务所有者和其他成员的访问权限沿用原设置。

**审核与退稿。** 整篇审核的成品可用 `editorial.review_rounds` 设置总审核次数（1–6，含初审，受工作区部署上限约束），省略则沿用任务设置。最终稿仍需修改时显示 `changes_required`。有设计阶段的文章在资料不足时可先收窄论点，再交来源说明；审核员独立确认后仅归档最终说明和原因。启用 `editorial.archive_rejected` 后，失败正文进入交付位置的 `退稿/`，文件名前缀和正文均标明审核失败。来源说明链接失败稿。仅通过的成稿进入封面制作。

**逐项审核与 Drive 归档。** 设置 `editorial.review_each_post=true`，在 `files` 中列出固定的 Markdown 稿件和一份来源说明，`schedule_files` 留空。可选的 `editorial.post_character_limit` 限制每篇字符数；省略表示采用任务制作要求。可用 `editorial.source_index_name` 自定义归档的来源索引文件名，省略沿用成品的来源文件名。无论是否需要编辑或设计 Worker，各类成品均可在顶层设置 `delivery_subfolder`，例如 `Reading Briefs`。如果 Drive 开启按日期交付，则路径为 `项目/YYYY-MM-DD/Reading Briefs/`，否则直接位于项目目录下。字段省略时沿用绑定目录及其日期规则。受理后修改配置只影响新任务。旧任务重试沿用原文件 ID 和位置。

管理员可通过项目成品 API 设置 `editorial.stage_skills`，分别用 `operator`（撰稿）、`researcher`（审核）、`architect`（设计）列出项目技能名。普通成品在成品顶层用 `stage_skills` 按 Worker 角色配置。例如 `"stage_skills": {}` 表示各角色都不加载项目技能。省略整个字段时按原方式提供已安装的项目技能。配置了该字段后，缺省角色或空数组表示该角色不加载项目技能。角色名单在任务受理时固定。每次派工时，控制器只把名单里当前已安装的技能说明和文件交给该阶段。可以用 `/skills` 查看整个项目的安装清单。

定时计划可在 Web 的「项目成品」中选定类型，或在计划 API 中保存 `product` 和 `task.deliverable_kind="files"`。Telegram 建立计划可在可选资料等级后加 `product:短帖`，接着写任务说明。已有成品目录的项目会拒绝目录之外的正式交付。未绑定 Drive 的项目仍可在本地完成任务。

在没有登记项目成品目录的项目中，Telegram 的 `/deliver` 默认资料等级为 `public`。内部或受限资料可在类型后声明，例如 `/deliver files internal 根据获准的内部数据制作周报.xlsx`。这种项目省略交付类型时，结果留在 AIOS。任何项目手动选择 `none` 均表示仅回复。普通消息中提到 PDF、报告或上传，不会自动授予上传权限。原文件保留其格式，独立文字报告使用 Worker 单独提交并经核验的报告正文生成 Markdown。聊天回复及任务摘要不会自动转为报告。每次运行使用受理时的交付类型。

**在私聊阅读结果。** 默认直接显示正文，长成果可按回复中的 `/result RUN_ID 页码` 继续。需要完整执行记录时发送 `/json /result RUN_ID`；较长的原始 JSON 作为附件发送。超过单条消息长度的完整权限、审批等清单附纯文本文件，消息中显示开头摘要。 `/json /project` 可查看项目概况的原始字段。

**启用一个项目。** 部署者在宿主机上操作，Google 账号所有人只需在授权时使用浏览器。应用通过 Google Drive API 的 `drive.file` 权限写入其创建的固定总目录，默认名为「AIOS 交付」，每个项目有自己的子目录。系统保存目录 ID，后续上传无需用户逐次选目录，也无需 Picker API。

1. 部署者准备个人 Google Drive 的 OAuth Desktop app 客户端 JSON，在项目的私有目录保存并设为仅部署用户可读写。远程授权需将回环回调端口（默认 8765）通过 SSH 转发到部署机。
2. 在服务器仓库根目录执行下面的命令。首次连接会输出授权地址。账号所有人打开该地址，同意授权，直到服务器终端显示项目子目录链接。第一步的客户端文件和凭证库的密钥须由部署者保管。

   ```bash
   set -a
   . secrets/local/services.env
   set +a
   .venv/bin/python -m tools.google_drive --project PROJECT connect --client-file secrets/local/drive-desktop.json
   .venv/bin/python -m tools.google_drive --project PROJECT status
   ```

3. 在已绑定、没有预设成品目录的验收项目里发送 `/deliver report 写一份两三句话的天气观测方法报告`。成功完成后，Web 任务详情的「Google Drive 交付」或 Telegram 的 `/status RUN_ID` 显示 `uploaded` 和链接。打开并核对「AIOS 交付 / 项目名 / 运行ID.md」的内容。若交付的是 CSV、Word、PDF 等文件，核对原文件名及实际可打开的内容。
4. 同一个 Google 账号已有可用授权时，部署者可在上述服务环境中运行 `.venv/bin/python -m tools.google_drive --project NEW_PROJECT connect --from-project EXISTING_PROJECT --date-timezone UTC`。程序验证原固定总目录可写，再绑定新项目自己的子目录。已有 Google 授权过期或撤销时，账号所有人才需重新授权。
5. `--date-timezone` 可用于两种连接方式。开启后手动任务按受理时刻确定当地日期，定时任务按计划触发的当地日期归档；首次绑定时省略此参数则使用项目目录。成品的 `delivery_subfolder` 位于该日期或项目目录下。重试沿用本次任务的交付位置。
6. 每个需要交付的项目分别连接。同名项目可在子命令前加 `--workspace /绝对路径/workspace` 明确绑定。停用时执行 `.venv/bin/python -m tools.google_drive --project PROJECT disconnect`，Drive 中已有的文件和目录会保留。连接步骤、远程转发和复验示例见[部署手册](Local_Acceptance_and_Deployment.md#google-drive)。

| Drive 状态 | 解释和处理 |
|---|---|
| `pending` | 工作流已登记待交付，等待后台 Worker 处理 |
| `uploaded` | 已上传并取得文件记录，可通过回执链接核对 |
| `no_documents` | 该次成功执行声明没有最终文档。如业务需要文件，新任务中应明确指定 |
| `retry` | 网络中断、Google 限流或临时服务错误。后台复用已有文件 ID 重试，会话有效时从 Google 已确认的位置续传 |
| `needs_authorization` | Drive 拒绝访问令牌，或刷新令牌时要求重新授权。用原 Google 账号重新连接同一项目目录，等待授权的交付会重新排队 |
| `needs_permission` | Google 明确报告文件写权限不足。先恢复绑定账号对项目目录及相关文件的写权限，再重新连接同一目录。Worker 会继续原交付 |
| `needs_reconciliation` | 备份恢复后的历史交付，等待部署者核对远端 Drive 结果 |
| `not_delivered` | 恢复时原任务未成功完成，且记录中没有上传迹象。此次交付已结束 |
| `skipped_after_restore` | 部署者已确认结束这次历史交付 |
| `blocked` | 材料缺失、证据不符、成员权限已收回，或 Google 返回其他需人工核对的错误。旧版 Worker 将文件接口的 401 记为此状态，部署者可按[历史交付处理步骤](Local_Acceptance_and_Deployment.md#google-drive)恢复 |
| `disconnected` | 原绑定已断开或不适用于这次交付，查项目绑定与任务受理时间 |

Drive 适用于**绑定后受理且成功完成的协作任务**。`/fix` 使用独立的修复回执。已结束的历史任务不会在启用绑定后自动补传。纯文字报告的本地副本在该次运行的 `deliverables/final/`，文件原件在 `deliverables/<阶段>/`。上传前会核对交付声明与阶段哈希。

<a id="fix"></a>

## 12. 工程修复：复现问题、检查补丁和原始测试

一般工程任务可以用 `review_repair` 或 `study`。Telegram 还提供一条固定的 `/fix` 路径，专门处理在原始测试中可复现的问题。它要求私聊主体为 `telegram-<数字用户ID>`，项目登记了可提交给 Worker 的源码和原始测试，且固定流程所需的工程与审核 Worker 可用。空白项目应先由部署者配置相应文件和测试。

1. 发 `/use PROJECT`，核对项目后发送例如 `/fix 修复库存差值函数把减法写成加法的问题，保持已有测试不变`。保存受理回复的 ID。
2. 系统在独立工作副本检查基线。若原始测试已通过，会以 `baseline_failed_to_reproduce` 结束。这时请补充正确复现条件，确认原始测试确实覆盖问题。
3. 实现后，控制器检查补丁及原始测试结果，通过后交给独立审核。可能看到 `implementation_failed`、`tests_failed`、`verification_failed`、`verifier_error` 或 `review_failed`，各自代表实现、复测、校验或审核中的不同环节。
4. 收到 `review_received` 或结果附件后，核对补丁、修改范围、前后测试及审核意见。代码是否合入业务仓库由维护者决定。无最终回执时先查原任务，避免同一问题生成重复作业。

控制器逐块校验测试日志和原生输出的 SHA-256。需要解析的审核材料 `review-input.json` 和审核正文 `review.txt` 每份上限为 40 MiB；超过上限或摘要不符时会暂缓交付。Claude CLI 的整个最终 JSON 回执也有独立的 40 MiB 上限。超限时 Worker 记录 `invalid_output`。

<a id="accounts"></a>

## 13. 外部账号、草稿、审批和发布

仅阅读公开网站可直接使用 Browser Use。需要代表一个特定外部账号读取资料或发帖时，使用受管账号。可登记通用 API（`generic_api`）、通用网站（`generic_website`）及可选的 X（`x`）。是否能完成真实操作取决于具体适配器、平台权限和部署配置。

1. 超级用户在「发布 → 外部账号」登记账号、固定来源、期望外部身份、角色权限和 Persona。部署者通过可信入口录入凭证或配置 OAuth。不要把密码、验证码、Cookie 或刷新令牌填入任务或私聊。
2. 由超级用户从该项目的账号页发起授权。静态项目和控制台创建的受管项目均支持此入口。管理员登录显示器须与所有 Worker 显示器分开。至少一个已验证的 Worker 须能以账号授权的角色处理 `internal` 资料。网站账号在专用登录界面由账号所有人完成登录或 MFA，再完成身份核验。点击「完成登录」提交确认。若提示仍在核验，可稍后再次点击查询同一会话。同一 API 进程内，依次确认多个账号后仍可分别查询。重新发起该账号的登录或撤销时，旧回执失效。控制台全局急停和 API 重启会清除本次会话回执；恢复服务后请在账号页查看已登记的状态。进入 `ACTIVE` 后方可进行获准操作。要终止卡住的会话并撤销该账号访问权，点击「撤销账号」，核对状态为 `REVOKED`。
3. 指定读取账号时，在任务 JSON 中选择角色，例如 `"account_reads":{"researcher":["supplier-feed"]}`。账号 ID 和角色权限须已登记。账号持有的凭证由适配器使用。
4. 在「发布 → 草稿」检查目标账号、来源、正文和附件，可使用已核验的研究阶段作为草稿依据，并进行人工或有证据的审核。内容或附件修改后核对新版本，再申请发布审批。

   在可信主机使用 Hermes 时，可对已受理的同一请求运行 `.venv/bin/python -m tools.team … hermes --task-file <原任务.json> --request-publish <草稿引用>`，省略号处填原任务的 `--config`、`--policy`、`--project` 和 `--request`。草稿必须已审核。控制器返回该版审批的引用、状态和动作摘要。用相同参数重试可查回同一条记录。管理员仍须确认具体版本，才可进入发布环节。
5. 在「审批」逐页查看有效申请，列表按任务、发布、网站分组，任务与发布组内临近到期的排在前面。可打开单项链接直接查看。若审批状态正在变化，回到首页刷新。核对 `platform:` 快照后决定是否批准。获批的动作由发布入口执行。到「发布记录」核对外部账号、操作和平台回执。Telegram 的 `/drafts` 和 `/publications` 分别查看草稿及发布结果。
6. 如果平台提交后结果不明（`UNKNOWN`），由管理员先去平台查该账号的实际记录。有匹配记录时用其真实发布 ID 对账，确认平台未收到才登记缺失。未经核对不要再发一次。具体可信终端命令见[账号与发布](Local_Acceptance_and_Deployment.md#管理账号与发布)。

<a id="telegram"></a>

## 14. Telegram 私聊命令速查

Bot 先受理命令并保存回执，后台按同一私聊中的命令顺序发送。前一条回执遇到限流或技能仍在安装时，后续回执可能稍后出现。其他私聊的命令仍可受理。

尖括号中的部分替换为实际值，方括号表示可选。先发 `/help` 可以看到适合当前身份的提示。除特别注明外，命令在当前项目下生效。

| 命令 | 作用与注意事项 |
|---|---|
| `/start`、`/help` | 查看帮助，检查 Bot 是否识别当前身份 |
| `/projects`、`/use <项目>` | 列出可选项目并切换。切换会清除已选 Worker、角色、资源和权限快照，恢复你在目标项目的协作模式 |
| `/new <名称>` | 超级用户创建项目，返回项目 ID 和实际目录。用 `/use` 明确选择 |
| `/members <项目>`、`/assign <项目> <用户>`、`/unassign <项目> <用户>` | 超级用户查看、分配或收回。用户可填已登记主体或其白名单 Telegram 数字 ID |
| `/skills` | 列出全局技能。有当前项目时另列该项目的技能，清单为空时显示「项目技能：暂无」。没有已分配项目时，只显示全局技能和分配状态 |
| `/skill_install <GitHub 地址>`、`/skill_install`（文件说明） | 分别从公开 GitHub 或同一条消息的 Markdown/ZIP 文档安装 |
| `/skill_remove <名称>` | 安装人或超级用户卸载当前项目的技能 |
| `/schedules [上页末名称]`、`/schedule daily 名称 HH:MM 时区 [资料等级] 说明` | 查看或创建自己的项目每日计划 |
| `/schedule weekly 名称 2,5 HH:MM 时区 [资料等级] 说明` | 按指定星期创建个人项目计划 |
| `/pitches [计划名]`、`/pick 本期标识 编号`、`/pitches retry [计划名]` | 查看每个系列自己的本期候选，选定一项后执行；重试时指定对应的系列 |
| `/topics`、`/topic weekly-reading [主题描述]`、`/topic clear weekly-reading`、`/topic cancel` | 项目成员查看、设置和清空当前项目共享的主题计划 |
| `/schedule show 名称`、`/schedule pause 名称`、`/schedule resume 名称`、`/schedule delete 名称` | 查看上次与下次运行、暂停、恢复或删除计划。[操作示例](#daily-schedules) |
| `/agents`、`/agent <Worker ID> [角色]` | 查实例与能力，为后续任务指定实例和可选角色 |
| `/mode <模式>` | 设置当前用户在此项目的协作方式，`/mode auto` 恢复自动选择。可选值见[协作表](#tasks) |
| `/resource`、`/resource <资源>`、`/resource auto` | 列出项目资源、指定浏览器或桌面、恢复按任务选择资源 |
| `/project [页码]`、`/json /project` | 查看项目简介及实际配置，或明确请求原始数据 |
| `/deliver files <要求>`、`/deliver report <要求>` | 声明本次正式项目交付物，已绑定的 Drive 将接收经验证的成品 |
| `/task <public\|internal\|restricted> <说明>` | 声明本次任务的资料等级，随后发送的普通消息默认使用 `public` |
| 普通文本、`/fix <说明>` | 选中项目后，普通文本会创建协作任务，包括「你好」等问候。查看帮助请发 `/help`。`/fix` 提交已配置的固定修复任务 |
| `/status`、`/tasks`、`/status <任务ID>` | 查项目状态、任务列表及单个运行状态 |
| `/logs <任务ID>`、`/result <任务ID>` | 查事件记录和经验证的结果。长成果按页阅读；用 `/json /result RUN_ID` 获取原始记录。限流后 Bot 按原任务和摘要重新核验再投递。若提示材料已变更，可重发 `/result <任务ID>` 获取当前结果 |
| `/pause <任务ID>`、`/resume <任务ID>`、`/stop <任务ID>` | 暂停、恢复或取消一个任务 |
| `/sessions`、`/desktop`、`/screenshot [桌面资源]` | 查会话和桌面接管入口，取授权截图。多个桌面时显式指定 |
| `/approvals`、`/approval <引用>` | 查有效待办，每页最多 20 项。完整快照的 UTF-8 JSON 接近 8 MiB 时提前分页。更多记录按回复中的 `/approvals next <游标>` 继续。按引用可直接阅读单项快照 |
| `/approve <引用>`、`/reject <引用>` | 对已成功送达并核对的快照作决定 |
| `/permissions`、`/permissions allow <资源> <值>`、`/permissions deny <资源> <值>` | 超级用户先查看版本，再增减项目浏览器来源或桌面应用等权限 |
| `/accounts`、`/account_status <账号ID>` | 查当前账号记录及其授权状态 |
| `/drafts`、`/publications` | 查草稿、发布记录 |
| `/stopall` | 超级用户全局急停。全局恢复使用管理员控制台或可信主机运维命令 |

<a id="interfaces"></a>

## 15. 自动化调用、可信 CLI、项目记忆

**从 API 提交。** Web 与 Telegram 共用控制层的主体和项目授权。FastAPI 用 `Authorization: Bearer …`。下面的 Python 示例在能访问本机 8080 的终端运行，隐藏输入令牌，先列出有权访问的项目，再提交一个无需外部资源的任务。输入与你想使用的项目完全一致的 ID，保留返回的 JSON。示例每次运行都会生成一个新请求号。业务客户端重试同一次提交时应保留原来的 `request` 和正文。这个例子只使用提示中的公开数字，省略 `data_class` 以使用默认的 `public`。

```python
from getpass import getpass
import json
from urllib.request import Request, urlopen
from uuid import uuid4

base = "http://127.0.0.1:8080"
headers = {"Authorization": "Bearer " + getpass("控制台令牌: ")}
with urlopen(Request(base + "/projects", headers=headers), timeout=15) as response:
    projects = json.load(response)
print("可选项目", projects)
project = input("项目 ID: ").strip()
if project not in projects:
    raise SystemExit("请选择上面列出的项目")

body = {
    "project": project,
    "request": "inventory-" + uuid4().hex,
    "task": {
        "objective": "库存从 27 件增至 35 件。计算净增加数并说明计算方法。",
        "mode": "single",
        "single_role": "researcher",
    },
}
req = Request(base + "/tasks", data=json.dumps(body).encode(),
              headers={**headers, "Content-Type": "application/json"}, method="POST")
with urlopen(req, timeout=90) as response:
    print(json.load(response))
```

同一身份可用 `GET /tasks/{run}?project=PROJECT` 查状态，`GET /tasks/{run}/stages?project=PROJECT` 查阶段，`GET /tasks/{run}/result?project=PROJECT` 查已验证结果。任务列表为 `GET /tasks?project=PROJECT`。有较早结果未列出时，响应有 `X-Tasks-Truncated`。项目事件流为 `GET /events/stream?project=PROJECT`，使用 Server-Sent Events（SSE）。`POST /plans` 限规划服务身份。

**精确指定分工。** 可在上例的 `task` 对象中将 `mode` 改成 `review_repair`，移除 `single_role`，把目标改为已登记源码中的具体修复，并增加例如 `"assignments":{"engineer":"codex","reviewer":"claude","qa":"claude-2"}`。这些是示例 ID，各自必须属于该项目、支持该角色并满足独立审核要求。`models` 可按角色提供策略允许的模型，`resources` 使用项目实际登记的资源 ID。普通协作任务的数据级别默认为 `public`，另支持 `internal`、`restricted`。规划和执行策略均须允许该级别。字段约束见[任务定义](../core/team_policy.py)。

**主机 CLI。** 部署者从仓库根目录、固定虚拟环境和已加载的私有服务环境运行。CLI 从可信控制器配置读取主体、静态项目绑定和数据库连接。它适合运维、探测和复验。成员日常使用 Web、Telegram 或个人 Bearer API。

```bash
.venv/bin/python -B -m tools.team --help
.venv/bin/python -B -m tools.team --config secrets/local/controller.json --policy secrets/local/team.json --project local --request inventory-example agents
```

在相同全局参数后使用 `submit --task-file TASK.json`、`run`、`status`、`result` 可走完整 CLI 生命周期。`TASK.json` 只包含上例内部的 `task` 对象。四条命令保持同一项目、请求号和配置。对正在由常驻 Worker 消费的队列，通常提交后查询状态即可。具体可复验项目与命令见[本地团队示例](Personal_AI_OS_Implementation_v1.4.md#local-team)。

**项目记忆与交接。** 控制器按主体和项目保存版本化记忆、角色消息与执行证据。可信 CLI 的 `context` 可查看记忆，`context --version N` 查指定版本，`export-context` 导出，`remember 版本 章节 文本` 按版本更新。可用章节为 `project`、`requirements`、`architecture`、`decisions`、`progress`、`risks` 和 `acceptance`。导出命令返回实际目录，每个版本有独立快照。并发修改时先重读版本。角色收件箱用 `messages 角色` 查询。业务资料交给下一位处理时保留项目名、运行 ID、最终文件名、审核意见和未决事项，使对方能定位实际执行记录。

<a id="operations"></a>

## 16. 部署者操作：初始化、登记用户、运维和恢复

**新主机。** 准备 Linux、Python 3.10、Git、Node/npm、MongoDB 及其备份工具，以及所需的原生 CLI、Bubblewrap 和 GUI 软件。使用仓库固定的 `.venv` 和持久目录安装依赖。长文封面与数据图使用控制层锁文件中的 Pillow 及主机 DejaVu Sans 字体（常规、粗体）。桌面、Telegram、Drive 按实际使用的能力配置。初始化、离线复验、渲染单元和服务启动的完整顺序见[本机入口](Local_Acceptance_and_Deployment.md#本机入口)。已有常驻实例应直接检查服务。离线 `init` 和 `verify` 都要求项目专用数据库已停止。

| 本机位置 | 部署者在何时使用 |
|---|---|
| `secrets/local/access.json`、`admin.token` | 配置人工或服务主体、Web 令牌摘要和 Telegram 白名单。原始管理员令牌仅交给对应管理员 |
| `secrets/local/services.env` | 载入控制器运行环境，包含带数据库名和认证信息的 MongoDB URI，以及私有配置路径 |
| `secrets/local/controller.json`、`team.json` | 登记静态项目、路径、测试、GUI 资源、可用实例、角色、规划模型与策略 |
| `data/local/mongo/`、`data/local/socket/` | 本部署专用 MongoDB 数据和私有 Unix socket。使用应用数据库的专用账户 |
| `artifacts/deployment/units/` | 根据本机绝对路径渲染的 systemd 用户单元 |
| `~/work/agentWorks/`、凭证库密钥目录 | 分别保存受管项目实际文件、与数据库密文配套的主机密钥。备份和恢复时分别核对 |

**登记新成员。** 部署者先在私有访问表添加登录身份，再由超级用户在控制台分配项目。Web 令牌须至少 32 个字符，使用随机长令牌。`tokens` 的键存令牌原文的 SHA-256 十六进制摘要。Telegram 映射的键为数字 ID 的字符串，`bot_id` 为实际 Bot 的数字 ID。同一个人要跨入口使用时，两处使用相同的主体。下例展示需**合入现有配置**的字段形状。示例 ID 和摘要占位值必须替换，保留现有管理员及其他登录条目。

```json
{
  "tokens": {
    "<用户令牌的64位十六进制SHA-256>": {"principal": "telegram-123456789", "projects": []}
  },
  "bot_id": 987654321,
  "telegram": {
    "123456789": {"principal": "telegram-123456789", "projects": []}
  }
}
```

确认访问表和令牌文件属于部署用户、文件权限为 `0600`。Bot token 使用 `AIOS_BOT_TOKEN_FILE` 配置的私有文件。访问表在进程启动时读取。部署者修改后，在维护窗口重新启动 `aios-api`、`aios-orchestrator`、`aios-worker` 和已启用的 `aios-telegram`。新增用户可先在私聊执行 `/help`，由超级用户执行 `/assign PROJECT 123456789`，再通过两个入口核对项目。

要撤销一个项目的权限，在控制台选择「收回项目」或用 `/unassign`，变更即时生效。要停用某个登录入口，删除其访问表条目并重启上述服务。同一主体若还有其他有效登录和项目权限，其定时计划仍可提交。要停止该成员在这个项目的计划，应收回其项目权限。

**日常只读检查。** 以下命令在部署用户已经登录、有 systemd 用户总线的服务器终端运行。Web 的 `GET /health` 需要令牌。`ready` 表示 API 可连接数据库，且全局急停未启用。要确认定时计划和任务实际可执行，还应检查调度服务、Worker 和最近一次运行记录。

```bash
systemctl --user status aios-mongo aios-api aios-orchestrator aios-worker --no-pager
systemctl --user list-timers 'aios-*'
journalctl --user -u aios-worker -n 60 --no-pager
set -a
. secrets/local/services.env
set +a
.venv/bin/python -B -m tools.operations health
```

部署了 Telegram 时另查 `systemctl --user status aios-telegram --no-pager`。Web 前端由 API 提供构建后的静态文件。运行验收时按[隔离的全量回归](Local_Acceptance_and_Deployment.md#full-regression)构建候选界面。正式上线时先确认队列、桌面接管、审批和外部动作状态，在维护窗口按[控制台发布步骤](Local_Acceptance_and_Deployment.md#dashboard-release)切换。

**急停和恢复。** 超级用户用控制台全局急停、Telegram `/stopall` 或可信终端的 `.venv/bin/python -B -m tools.operations stop`。停止标记跨服务重启保留。检查运行中任务、已领取的外部动作及是否需要人工核对。具备恢复条件后由管理员在 Web 恢复调度，或由部署者执行 `.venv/bin/python -B -m tools.operations resume`，再检查健康和原运行 ID。全局恢复不会重新创建已取消的任务。

**历史用量升级和规划额度对账。** 部署者在已载入私有服务环境的仓库根目录运行 `.venv/bin/python -m tools.maintenance migrate`，建立查询索引并补齐历史记录。旧版探针尚未确定归属时，用量接口返回 `503 usage_upgrade_pending`，完成升级后可刷新。健康维护按批次推进，同一命令可在中断后继续。规划模型进程中断后，运行 `.venv/bin/python -m tools.maintenance quota` 检查未结算的调用。程序自动处理确定未发出的调用及已有终态回执的调用。调用已经结束但缺少 Token 数时，清单显示 `unknown_usage`；按调用 ID 补登供应方确认的消耗。确认未发送的预约会退回原 UTC 日的项目调用及事件额度。命令参数及旧版本配额的处理见[部署维护说明](Local_Acceptance_and_Deployment.md#历史索引和规划配额对账)。

**定时备份。** 部署者通过 `journalctl --user -u aios-backup.service` 检查最近成功快照的时间、归档体积、维护时长与可用空间。定时器收录配置清单和已登记的受管项目。旧项目有独立目录时，在备份清单中用 `additional_<名称>` 显式加入。备份保留指向同一归档源内部的相对链接；绝对链接、越界链接和特殊文件会被拒绝。服务暂停期间复制、转储，服务恢复后复读校验。同一源路径仅登记一次。定时备份会等待已启动的健康维护结束。备份或恢复已经占用维护锁时，新启动的健康维护会记录 `skipped=backup_or_restore` 并退出。默认保留最近 7 份带验证回执的定时快照，`AIOS_BACKUP_KEEP` 可调整份数（至少 1）。部署者负责手工备份、旧格式快照、失败目录、外部副本与凭证库密钥。

**灾难恢复的三项核验。**

1. 用独立 standalone 的异名空库和全新的文件暂存目录执行 `tools.operations restore`，确认数据库归档、完整文件树及复制落地后的摘要都通过。保持恢复环境急停。旧版备份的原实例已损毁时，使用 `tools.operations extract-files BACKUP_DIR NEW_FILES_DIR` 离线提取经校验的文档与项目文件。该命令不恢复任务调度。
   如果导入中断，或暂存已完成但暂存文件已丢失或损坏，保持恢复环境急停，保留原恢复票据、目标库和现有文件。按部署手册的[中断恢复步骤](Local_Acceptance_and_Deployment.md#restore-interrupted)用同一备份换新目标继续。

2. 在隔离环境中，把已暂存的工作区、成果、设置和其他文件组移动或 bind mount 回备份记录的绝对路径，运行 `tools.operations activate-restore`。格式 3 同时校验普通文件和目录的 POSIX 权限位，包括脚本可执行位。格式 2 和更早的备份需要部署者另行核对权限位。若登记路径仍指向原文件，激活会失败。旧快照若对同一源路径有多组登记，把其中任一已校验的暂存组放回该路径；激活仍会核对各组内容。核对恢复后的控制器实际读取的项目内容。
3. 运行 `tools.operations list-restored-deliveries` 与 Drive 逐项对账。成功完成的团队任务、或在受理时已启用归档且证据完整的最终编辑退稿，可用 `tools.operations reconcile-drive RUN_ID retry` 沿用原文件 ID 继续交付。其他有远端写入迹象的任务，核对远端后可选 `skip` 关闭。对处于 `needs_reconciliation` 的执行，若原进程已停止，同时确认没有活动执行或资源预约，可在可信终端关闭。固定修复使用 `tools.local_tasks` 的 `close-uncertain RUN_ID --confirmed-stopped`，团队任务使用 `tools.team` 的 `--request REQUEST_ID close-uncertain --confirmed-stopped`。保留 `needs_reconciliation` 的交付不会自动重试。恢复时尚在排队或执行的规划请求停止派发，尚待网站授权的任务也被关闭。原请求、审批快照、旧状态和回执仍可核对。即使任务此前已取消，待兑现的网站批准也不会重放。若仍需执行，确认项目权限后以新的任务 ID 重新提交；已经写入项目配置的来源按恢复后的权限清单核对。核对运行中的任务、外部发布和 Bot 回执后恢复调度。完整命令、旧版备份迁移条件及实例标识配置见[急停、备份与恢复](Local_Acceptance_and_Deployment.md#急停备份与恢复)。

<a id="troubleshooting"></a>

## 17. 故障排查与交接

| 看到了什么 | 建议依次核对 |
|---|---|
| Web 显示 `Failed to fetch` | 客户端 SSH 是否仍在线、8080 转发目标是否正确、服务器 `aios-api` 是否运行、浏览器是否打开控制台自身地址 |
| Web 返回 401 / 403 | 401 重新输入自己的已登记令牌。403 核对所选项目、成员分配和操作要求的人工/管理员身份 |
| `systemctl --user` 无法连接总线 | 使用部署用户的正常登录或 SSH 会话，核对该用户的运行目录和用户管理器。需要退出后继续运行时由主机管理员配置 linger |
| Bot 无回复 / 有帮助但没项目 | 依次核对专用 Bot、私聊数字 ID、服务、白名单。有帮助时再查项目分配、`/projects` 与 `/use` |
| 项目存在，但手机与 Web 看不到同一任务 | 查两个入口的 `principal`、当前项目和运行 ID。项目名称相同仍需核对实际项目目录和分配 |
| 项目没有浏览器或桌面选项 | 管理员检查资源绑定，验证操作员。只创建项目、安装技能或安装浏览器软件都不会添加项目绑定 |
| 编辑网站/桌面权限报 412 / 423 | 412 重新加载最新配置再编辑。423 有 GUI 会话使用中，先结束对应操作再保存 |
| 桌面窗口打不开、截图失败或输入不生效 | 依次检查弹窗、实际 noVNC 端口转发、查看密码、Xvfb/XFCE 服务、是否有人接管、Worker grant 是否有效及应用是否获准 |
| 一直等待 Worker 或规划模型 | 核对工作流所需全部角色、项目实例池、模型数据分类和健康检查、GUI 能力验证期限。处理后恢复原任务 |
| 技能失败 / HTTP 422 | 查看提示，核对 UTF-8、文件头、名称冲突、ZIP 层级、大小、公开 GitHub 目录或提交。匿名下载受限时可上传同一份包 |
| HTTP 409 / `result_unverified` | 普通 409 先重读最新状态。有此错误码时，部署者核对结果证据、产物路径与哈希 |
| HTTP 429 / 503 | 429 查看所触及的项目限额。503 先查专用 MongoDB 服务、socket、连接配置和凭据 |
| 任务结束，Drive 里没文件 | 核对是否为绑定后受理的协作任务、任务是否成功或符合最终退稿归档条件、是否明确交付文件，查看 `google_drive` 状态及所连接项目目录 |
| 发布显示 `UNKNOWN` 或任务需对账 | 记录项目、运行 ID、动作引用、目标和时间，检查平台回执或实际系统记录后交管理员处理 |

**交接模板。** 向部署者提供「入口（Web 或 Telegram）／项目 ID／任务 ID 或审批引用／发生时间与时区／状态原文／期望成果／已经核对的步骤」。如果问题涉及 GUI，补充 `browser:…` 或 `desktop:…` 和是否正在接管。如果问题涉及文档，补充文件名、Drive 状态及是否能打开本地原件。分享日志或截图前移除令牌、数据库 URI 和私人账号信息。

需要定位到实现时，查看[技术参考](Personal_AI_OS_Technical_Reference.md#ref-8)、[固定流程与协作复验](Personal_AI_OS_Implementation_v1.4.md#local-team)以及[本机部署与验收记录](Local_Acceptance_and_Deployment.md#remaining-work)。
