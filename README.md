# Polyme Harness

独立终端 Agent Harness。包含模型适配层、Agent 循环、SQLite 事件日志、消息投影、上下文压缩、工具、技能、子代理和会话工作区。运行数据默认写入本项目的 `var/`。

本项目迁移源码和内置配置。原站点的网页、账号系统、数据库内容、凭证和 RL 训练数据未迁移。保留了冻结语料工具，默认关闭。项目附带 [原始许可](LICENSE)。

## 运行时约束与基准

- 会话状态由生命周期事件驱动：idle/error → running → awaiting_approval → running。回合正常完成、停止或中断后回到 idle；异常回到 error。执行器用启动或审批领取事件的序号校验写入权，审批暂停不等于结束。硬崩溃仍需确认进程退出再使用 abort-turn。
- 运行视图按事件序号增量同步，不加载 assistant/chunk。完整回放保留全部事件。压缩优先处理历史回合，必要时在当前回合内保留最近四个步骤和原始输入，只在已结清调用的边界压缩。配置的模型可能在实际聊天中被用于摘要；离线基准不会调用模型。
- 工作区只约束经文件接口访问的路径。Host 与 Restricted 执行器都不提供 OS 强隔离；审批、进程超时和输出上限也不提供该保证。子代理工具与父级可用工具取交集，不委派本机 Shell、桌面或 MCP。
- [离线上下文基准：方法、原始数据与复现](docs/context-benchmark.md)

## 启动

在 PowerShell 中进入项目目录，用 Python 3.10 或更新版本建立虚拟环境。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item -LiteralPath .env.example -Destination .env
```

在 `.env` 里配置模型凭证。使用 OpenAI 兼容的自定义服务时，可以设置 `AI_PROVIDER=custom`、`CUSTOM_API_URL`、`CUSTOM_API_KEY` 和 `CUSTOM_MODEL`。下面的命令会调用配置的模型。

```powershell
.\.venv\Scripts\python.exe backend\cli.py chat "调用 write，把通过审批写进 notes.txt。"
```

输出会提供会话 ID 及 `tool/approval` 的事件序号。将下例的 `SESSION_ID` 和 `12` 换成实际值，批准和拒绝任选其一。

```powershell
.\.venv\Scripts\python.exe backend\cli.py approve SESSION_ID 12
.\.venv\Scripts\python.exe backend\cli.py deny SESSION_ID 12
.\.venv\Scripts\python.exe backend\cli.py events SESSION_ID
.\.venv\Scripts\python.exe backend\cli.py chat --session SESSION_ID "继续刚才的工作"
```

`sessions` 可列出最近的会话和状态。本机和云端的 Shell 默认值不同，见下文。需要运行 DOCX/PPTX 的脚本时，可在当前环境安装 `requirements-docs.txt` 中的可选依赖（Windows 与 POSIX 均支持）。

### 模型推理与重复失败

DeepSeek 主模型和 DeepSeek 独立审查模型默认发送 `thinking.type=disabled`。在 .env 设置 `DEEPSEEK_THINKING=true` 并重启可开启。其他供应商不附加该参数。

同一回合内，若同一工具连续报错，重复已失败的参数会在执行前被拦截并结束回合。即使参数不同，连续失败三次也会停止。成功、切换工具、用户插话或开始新回合会重置连续计数。判断依据是工具返回的 is_error 标志。

## 本机和云端运行

```powershell
python backend/cli.py repl
python backend/cli.py repl -w "D:\Projects\my-app"
python backend/cli.py repl --managed
```

交互终端默认询问是否信任当前目录。选择 y 打开项目，直接回车则使用独立目录。`-w` 表示已选择信任的项目。`--managed` 使用独立文件目录，本机 Shell 仍有当前用户权限。`/workspace` 查看目录，`/workspace "D:\Projects\my-app"` 或 `/workspace --managed` 在新会话中切换。`/new` 沿用工作区类型，托管模式会分配新目录。`/resume` 恢复原目录并检查目录身份。删除项目会话只删除会话记录，项目分支共享真实文件，无法通过切换分支回滚磁盘。

只在启动进程的环境变量中设置 `HARNESS_RUNTIME`，工作区的 `.env` 不能指定运行环境。

| 值 | 行为 |
| --- | --- |
| `auto`（默认） | 新建 REPL 使用本机模式。单次 chat 未选择本机工作区或桌面时使用云端限制 |
| `local` | 新会话默认打开当前目录。只在可信目录使用 |
| `cloud` | 仅托管目录，拒绝项目工作区、本机会话恢复和桌面入口 |

Windows 使用系统 Windows PowerShell，POSIX 本机使用 /bin/bash。为了兼容旧预设，工具名仍为 `bash`。`HARNESS_SHELL_ENABLED=false` 可显式禁用。云端默认无 Shell，POSIX 部署显式开启后使用原有受限执行器，多租户部署还需操作系统级隔离。老会话保留原有托管目录，不自动升级本机 Shell。

只有完整匹配的少量只读命令可以直接运行，例如 Windows 的 `Get-Location`、`Get-Date` 和 `Get-ChildItem -Name`。本机其他命令即使在 auto 下也需逐次批准或被拒绝。审批卡展示目录和完整命令。桌面授权不授予 Shell 权限，桌面工具拒绝已知终端、宿主进程和系统提权/凭据确认窗口。进程名及窗口检查无法识别所有嵌入式终端或应用内脚本。批准本机命令前须检查它可能调用的程序与脚本，命令有能力访问工作区以外的文件和桌面。

本机命令是前台任务，默认最长 30 秒，`HARNESS_SHELL_TIMEOUT_SECONDS` 控制上限，输出按流截断。退出、超时或中断时，Windows 关闭 Job Object，POSIX 清理进程组，不支持脱离任务常驻的开发服务器。`session/start` 保存运行环境和目录身份，`tool/call` 记录 Shell 后端，正常结束或超时的 `tool/result` 保存退出码、超时与截断状态。

## 一次性审批

审批编号是会话中的事件序号。后端使用 SQLite 写事务检查当前暂停点，由第一个有效请求提交 `tool/approval_decision`。提交后才执行工具。重复批准、重复拒绝、迟到的审批以及对普通历史调用的批准都会被拒绝。有另一项待审批时，上一项的编号无法批准它。

如果进程在批准之后、工具结果落库之前退出，事件里会保留审批决定，但可能无法确定工具是否已经产生副作用。该会话会保持运行状态，系统不会自动重跑已领取的调用。可以核对实际状态后结束旧回合，再沿用原会话与工作区。

## REPL 图片输入

使用支持视觉输入的 OpenAI 兼容主模型，运行 `python backend/cli.py repl`。Windows 下复制截图或图片本身，按 `Ctrl+V`，若终端拦截该快捷键，可改按 `Alt+V`。确认出现 `[Image #1]` 后按 Enter。支持仅发图片、多图和运行中插话。在输入行首按 Backspace 删除最后一张，空闲时按 Esc 清空草稿。复制文件列表不会自动读取文件。

每条消息最多 4 张，每张最多 2000 万像素、转为 PNG 后最多 8 MiB。提交时按 SHA-256 去重，写入工作区内的 `.polyme/attachments/`。托管目录计入会话配额，项目目录请将 `.polyme/` 加入 Git 忽略规则。`user/message` 和 `user/steer` 只记录相对路径、摘要和格式等元数据。删除或修改文件后，旧引用不会发送替换后的内容。

工具 `read` 按文件头分流。UTF-8 文本按行读取，静态图片在具备 `view_image` 权限时整张发送。PDF、Office 和其他不支持的二进制文件会提示格式限制。图片不会额外复制到附件目录。

无状态请求会重复发送最近两轮内最多 4 张粘贴图片。`standard` 的 `view_image` 可按工作区相对路径查看静态 PNG、JPEG、GIF、WebP；桌面截图与其他 MCP 工具返回的图片统一经 SHA-256 去重落盘 `.polyme/attachments/`（日志零 base64），当前轮最多回送最近两张观察图。

## Auto 审查

默认沿用主模型。要启用独立文本审查，在 `.env` 填写 `HARNESS_REVIEWER_MODEL` 并重启。下面以已配置 OpenAI 的环境为例。

```dotenv
HARNESS_REVIEWER_PROVIDER=openai
HARNESS_REVIEWER_MODEL=gpt-4o-mini
HARNESS_REVIEWER_TIMEOUT_SECONDS=5
```

供应商留空时使用当前供应商。可选 `openai`、`deepseek`、`gemini`、`zhipu` 或 `custom`。默认使用目标供应商自己的密钥，可用 `HARNESS_REVIEWER_API_KEY` 单独指定。`custom` 使用 `CUSTOM_API_URL`。切换供应商会向该服务发送本轮用户文字和必要的操作信息，可能包含控件标签或文件名。独立审查不接收图片，需要截图的审查继续使用已有视觉授权下的主模型。`review_route` 标记 `local`、`main` 或 `dedicated`，`review_model` 记录调用的模型。

默认使用人工审批。可在新会话或继续已有会话时用 `chat --approval-mode auto` 开启，之后沿用此会话的设置。用 `--approval-mode manual` 切回人工。

```powershell
.\.venv\Scripts\python.exe backend\cli.py chat --approval-mode auto "在工作区创建 notes.txt，写一句完成说明。"
```

Auto 将现有策略判为 `ASK` 且通过执行前检查的调用送审。程序向已配置模型发起一次无工具请求，通常只提供当前回合的用户原话、本次动作和程序核实的必要事实。遇到「1」「选第二个」「继续」等简短回复时，会另附上轮助手的最终文本及关联的用户原始请求（含独立审查服务；各最多 1600 字，最多回溯 3 个相邻已完成回合）。助手文本仅用于理解指代，不是授权。上下文缺失、过长或跨越分支、系统回合时转人工确认。不会另行附带完整历史或工具结果。它返回 `allow`、`block` 或 `ask` 以及简短理由，无法通过该请求触发工具或其他模型调用。没有足够依据或审查失败时回到人工审批。

审查结论记录为 `tool/auto_review`，可用 `events SESSION_ID` 查看。自动放行仅用于本次调用。新建文件使用独占创建，覆盖和编辑在写入前复核文件版本，桌面动作复核窗口授权和快照。无法核实影响范围的 Shell 或子代理调用、破坏性工具、以及桌面中的高危快捷键/保存删除类控件/受保护密码字段，即使在 auto 模式下也不会免审放行。

审计区分模型的有效原始裁决（`model_verdict`）与程序实际采用的裁决（`verdict`）。`review_status` 记录请求完成、转人工、超时等原因的类别。`action_facts` 保存操作类型和核实的必要事实，审查原文、文件正文和控件显示文字无需在审计行再存一份。

## 结束卡住的回合

如果进程已退出，会话仍显示 `running`，先用 `events` 找到最近的运行标记。自动执行的回合用 `turn/start` 的序号，人工审批后继续执行的回合用最近的 `tool/approval_decision` 序号。`tool/auto_review` 是审计事件，请使用对应回合的运行标记。

~~~powershell
.\.venv\Scripts\python.exe backend\cli.py events SESSION_ID
.\.venv\Scripts\python.exe backend\cli.py abort-turn SESSION_ID RUNNING_SEQ
.\.venv\Scripts\python.exe backend\cli.py chat --session SESSION_ID "先核对上一个写入动作的实际结果。"
~~~

`abort-turn` 核对指定编号和本机旧进程，在一个数据库事务内提交标记为 `abandoned` 的 `turn/end`，将会话置为 `error`，随后可以正常开启新一轮。它只结束旧回合。若缺少 `tool/result`，动作可能已经产生副作用，重新下达指令前应先查看文件、桌面或外部服务。一个仍在运行的进程或已有待审批项都会被拒绝。若旧日志没有进程记录，只有你自行核实原进程已退出且检查过工具影响后，才使用 `--confirm-inactive`。对已有进程记录的回合，这个选项不能跳过检查。

## 运行中补充指令与停止

- **运行中输入文字并按 Enter** 会在当前用户回合插话。多条补充按到达顺序生效。模型重新规划时保留已完成的工具结果，跳过旧计划中未启动的调用。原步数预算和审批策略继续有效，插话本身不能扩大桌面权限。
- **Esc 或第一次 Ctrl+C** 请求停止。随后在收尾期间提交的新消息会等当前回合结束再作为新任务发送。再次 Ctrl+C 请求取消前台协程。已发出的桌面动作不能撤销，必须先等当前动作收尾。未确认的结果请人工核对。
- 运行中的斜杠命令保留在输入框，等待任务结束再提交。待审批时请先使用审批选择器。独立后台任务仍通过 `/jobs kill` 管理。
- 插话到达时持久化 `user/steer`，安全边界写入带 `steer_seq` 的 `user/message`。用户主动停止、步骤耗尽、结果不明或进程崩溃时，未生效的插话不会自动执行。停止后的新任务在正式开始前仅暂存在当前终端。
- 桌面仅观察模式可通过 `desktop_focus_window(app=..., interaction="observe")` 申请，只允许 `desktop_snapshot` 观察而不允许任何交互操作。

## Windows Computer Use

在交互式 Windows 桌面安装可选依赖，并配置模型凭证。识别画布、图标和按键目标需要支持图像输入的模型。Windows 检测到桌面依赖后会自动提供申请入口。若此前设置了 `HARNESS_DESKTOP_ENABLED=false`，需移除该设置或改为 `true`。

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv\Scripts\Activate.ps1
python backend/cli.py repl
~~~

### 日常使用

默认 `standard` 预设保留普通工具。启动后直接描述任务，例如「请打开 Photoshop，查看当前画布，选中标题图层并右移 20 像素，不要保存」。需要自动审批时，发送任务前按 **Shift+Tab** 切换到 `auto`，或输入 `/mode auto`。新会话默认 `manual`。模式变更从下一轮用户消息生效。

1. 通配预设使用 `mcp_discover(server="desktop")` 按需发现，`/mcp` 可查看目录。专用服务优先，浏览器可另配 MCP；禁止用其他渠道绕过授权拒绝。已注入的 provider 和显式工具预设仍支持预加载。desktop 为保留服务名。
2. `desktop_list_windows` 列出可操作窗口元数据。用 `desktop_focus_window(app="Photoshop.exe", interaction="assist")` 申请本轮应用权限；同一程序有多个窗口时同时传 hwnd。此工具在 Harness 中即使 auto 模式也需要手动批准。独立 MCP 客户端须自行实施审批。
3. `observe` 只读；默认 `assist` 允许语义操作但不主动激活窗口或注入键鼠；启动、激活或键鼠操作需明确申请 `takeover`，例如 `desktop_focus_window(app="Photoshop", launch=true, interaction="takeover")`。UIA 本身仍可能触发应用激活或弹窗。普通动作仍遵守工具审批策略，应用授权不等于批准所有写操作。
4. `desktop_snapshot` 默认 tree；auto 在缺少可操作控件时尝试截图，hybrid 在一路失败且另一路可用时返回 partial。低干扰模式不通过前台激活兜底。启动返回 initializing 表示尚未确认就绪，重新观察而非重复启动。
5. `desktop_click`、`desktop_type`、`desktop_key`、`desktop_scroll` 和 `desktop_run_steps` 传最新 snapshot_id，优先使用 ref。批次最多 10 步。单动作可传 expect_name 校验结果树中是否存在指定名称；verified 仅表示满足控件名称条件，并不证明已保存或提交。unknown 要先核实，勿重复执行。
6. 同时绑定一个应用进程（PID、启动时间、程序路径）。回合结束、Esc 中断或 REPL 输入 `/revoke` 时关闭桌面服务连接；已发出操作不能撤回。审批暂停不结束回合。进程重启后不能复用旧授权和快照，需重新申请和观察。建议桌面任务使用持续运行的 REPL。
7. 在 Windows 控制台或 Windows Terminal 的 REPL 中，人工批准 takeover 动作后，若前台仍为提交任务的同一终端（句柄和进程匹配），仅对此次调用尝试恢复目标窗口。其他前台窗口不会被强行切走。坐标操作还会比对截图局部像素，不能保证识别所有语义变化。若系统拒绝切换或目标变化，请重新观察。not_sent 表示尚未发送输入；unknown 表示可能已部分执行，需要核实。
8. 拒绝已知终端、宿主和系统权限窗口；窗口检查不是安全沙箱。请勿使用桌面功能执行敏感认证或操作系统权限确认。旧的 desktop_request / desktop_act 脚本不适用于当前 MCP 接口。

## 离线验证

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试使用临时 SQLite、模拟模型和计数工具，覆盖重复及并发批准、拒绝后重提、历史和过期审批，也用模拟桌面检验应用禁用、快照差量、像素换算和通道降级。
