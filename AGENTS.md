# 项目验收

运行和验收所需的软件安装到宿主机、用户持久目录或仓库固定的 `.venv`，各步骤复用同一套安装。临时目录用于测试数据库、一次性浏览器 Profile 和工作副本等运行数据。

Hermes 的规划模型和推理强度在 AIOS 规划入口配置。Worker 的模型和推理强度按项目、按实例配置。调整 AIOS 时保留用户独立启动 CLI 所用的个人配置。

每次交付或提交改动前，必须在仓库根目录运行 `ruff check .`。若有告警，修复后重新运行，直到检查通过。使用 uv 时可运行等价命令 `uvx ruff check .`。

涉及 Python 代码或类型声明的改动，还须在仓库根目录运行 `basedpyright --warnings --pythonpath .venv/bin/python`，确认全仓零错误、零告警。复现编辑器诊断时，使用与 Zed 相同版本的 BasedPyright 和 Ruff。

每次提交前必须检查 `.gitignore`。暂存前用 `git status --short --untracked-files=all` 核对新增文件，对新增的本地产物用 `git check-ignore -v -- <路径>` 验证忽略规则，按需更新。暂存后用 `git diff --cached --name-status` 核对提交清单，确认源码、配置和依赖锁文件齐全，并排除缓存、凭证和运行数据。

每完成一项工作，交付时按原排期编号列出全部剩余事项，标明下一项和需要用户介入的环节。当前清单见[本地验收与真实接入](doc/Local_Acceptance_and_Deployment.md#remaining-work)。
