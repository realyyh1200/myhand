# MyHand

[![Latest Release](https://img.shields.io/github/v/release/realyyh1200/myhand)](https://github.com/realyyh1200/myhand/releases)

MyHand 是一个能在终端里自己执行 `bash` 命令来完成任务的 AI 助手，设计与行为对齐 [FreeHand](https://github.com/microsoft/FreeHand)。

它的出发点很克制：给模型的工具只有一个 `bash`，不替模型做计划、压缩或审批；所有对话与命令记录都放在一个 `transcript.json` 里，模型自己可以读写它。围绕这件事，面向使用者提供完整的配置、实时界面、日志、回退和安全控制。

---

## 目录

- [下载安装包（Windows）](#下载安装包windows)
- [客户端演示](#客户端演示)
- [快速开始](#快速开始)
- [基本用法](#基本用法)
- [交互终端](#交互终端)
- [Web 工作台与桌面窗口](#web-工作台与桌面窗口)
- [Windows 桌面安装包](#windows-桌面安装包)
- [常用命令、技能与 MCP](#常用命令技能与-mcp)
- [文件快照与回退](#文件快照与回退)
- [配置教程](#配置教程)
- [安全说明](#安全说明)
- [命令速查](#命令速查)
- [开发与测试](#开发与测试)
- [目录结构](#目录结构)

---

## 下载安装包（Windows）

不想自己装 Python、uv 或 Node.js 的话，可以直接从 GitHub Releases 下载打包好的 Windows 客户端。安装包内置 Python 3.13 与 `myhand.exe` 本地服务，装完就能用：

- 最新版安装包：[MyHand-Setup-0.1.2.exe](https://github.com/realyyh1200/myhand/releases/latest/download/MyHand-Setup-0.1.2.exe)
- 全部版本与更新说明：[Releases 页面](https://github.com/realyyh1200/myhand/releases)

下载后双击运行即可安装（用户级安装，无需管理员权限），支持 Windows 10 (1809+) / Windows 11 x64。安装包未做代码签名，SmartScreen 提示「未知发布者」时选择「更多信息 → 仍要运行」；首次启动会引导配置模型服务和 API 密钥，更多细节见「[Windows 桌面安装包](#windows-桌面安装包)」。

---

## 客户端演示

Windows 桌面客户端运行效果：左侧管理会话，右侧显示模型执行过程、工具输出与最终结果，底部可直接切换模型并输入任务。

![MyHand 客户端演示](assets/client-demo.png)

---

## 快速开始

需要 Python 3.13 和 [`uv`](https://docs.astral.sh/uv/)，并准备一个可用的模型服务（OpenAI 兼容接口或 Anthropic 接口均可，本地模型服务也可以）。

### 1. 安装（只需一次）

在准备放源码的目录执行：

```bash
git clone https://github.com/realyyh1200/myhand.git myhand
cd myhand
uv sync --extra dev
uv tool install .          # 装成全局命令，之后任意目录都能直接敲 myhand
```

新终端找不到 `myhand` 时执行 `uv tool update-shell` 并重开终端。

### 2. 配置模型和密钥（只需一次）

在任意目录执行；配置写进用户主目录，对所有项目生效：

```bash
export MYHAND_API_KEY="your-api-key"   # 只当前终端有效；写进 shell 配置或用 setx 可长期生效
cat > ~/.myhand/config.json <<'EOF'
{
  "provider": "chat",
  "base_url": "https://api.deepseek.com",
  "model": "deepseek-chat",
  "api_key_env": "MYHAND_API_KEY"
}
EOF
```

Windows PowerShell：

```powershell
$env:MYHAND_API_KEY="your-api-key"   # 跨终端生效用 setx MYHAND_API_KEY "your-api-key"
New-Item -ItemType Directory -Force "$env:USERPROFILE\.myhand" | Out-Null
[IO.File]::WriteAllText("$env:USERPROFILE\.myhand\config.json", '{"provider":"chat","base_url":"https://api.deepseek.com","model":"deepseek-chat","api_key_env":"MYHAND_API_KEY"}')
```

### 3. 在自己的项目目录使用（带 TUI）

```bash
cd /path/to/your-project
myhand                      # 在当前目录开启全屏 TUI 交互会话
myhand -c                   # 继续这里的上一次会话
myhand -p "修复失败的测试"     # 无界面运行：过程输出到 stderr，最终总结输出到 stdout
```

交互模式固定是全屏 TUI（与 FreeHand 一致），要求真实终端；进程的当前目录决定 `bash`、会话目录 `.myhand/sessions/` 与文件快照的位置。换目录后若报 `config error: 缺少 API key`，说明第 2 步的配置或密钥没生效，可用 `myhand status` 查看实际加载的配置路径；项目目录里的 `myhand.json` 只对该目录生效，配置优先级见「配置教程」。

也可以直接用命令行参数指定服务，不写配置文件：

```bash
myhand -p "hello" \
  --api-base https://api.deepseek.com \
  --model deepseek-chat \
  --api-key-env MYHAND_API_KEY
```

先检查环境是否正常（`doctor` 不会调用模型）：

```bash
myhand doctor
```

---

## 基本用法

```bash
# 执行一次任务，完成后打印结果（适合脚本调用）
myhand -p "修复 README 中的拼写错误"

# 同上，但按行输出 JSON 事件
myhand -p "查看 git status" --json

# 从标准输入读取任务
echo "解释 src/myhand/runtime/agent.py 的主循环" | myhand -p -

# 在当前目录进入全屏 TUI 交互模式
myhand

# 接着上次继续 / 从某个会话复制一份新分支
myhand -c
myhand --resume 20261230-145145-400b
myhand --resume --fork
```

一个任务会反复经历「模型给命令 → 执行命令 → 把输出还给模型」，直到模型给出最终答复，或达到轮数、费用、时间上限。命令输出过长时界面只显示前一部分，完整内容会保存在会话目录里。

---

## 交互终端

直接运行 `myhand` 会进入一个可翻页、可补全、带状态条的终端界面：能上下翻看历史输出、搜索、用 `/` 选命令、用 `@` 选文件路径、自动匹配深浅色主题，底部还会显示当前轮数和用量。

| 按键 | 作用 |
|---|---|
| `Enter` / `Alt+Enter` | 发送 / 换行 |
| `/`、`@`、`!` | 斜杠命令、文件路径补全、本地 shell 命令 |
| `↑↓`、`Ctrl+R` | 历史与菜单、搜索历史 |
| `Esc` / `Esc Esc` | 停止模型 / 回退或清空 |
| `Ctrl+O`、`Ctrl+V` | 展开命令输出、粘贴图片路径 |
| `PgUp/PgDn`、`Ctrl+F` | 滚动、搜索 |
| `Alt+↑↓`、`Alt+P` | 跳转用户消息、切换模型 |
| `Ctrl+G`、`Ctrl+L`、`Ctrl+D` | 在 `$EDITOR` 编辑、重绘、退出 |
| `?` | 快捷键帮助 |

`!ls -la` 会在本地执行命令，并把输出一起给模型看；`!!ls -la` 只显示结果，不给模型。

---

## Web 工作台与桌面窗口

```bash
# 启动本地网页界面（只在本机可访问，地址带随机访问码）
myhand web

# 不自动打开浏览器 / 打印一行 JSON 地址
myhand web --no-open
myhand web --json

# 后台常驻：与命令行会话互通，空闲时自动退出
myhand web --background --json
```

网页里可以做这些事：

- 左侧管理会话：新建、搜索（`Ctrl+K`）、置顶、按项目分组、查看历史。
- 右侧面板看文件改动、浏览文件与预览、操作 Git、打开本地网页或图片预览。
- `Ctrl+J` 打开独立终端标签页，可以自己敲命令，不会混进模型对话。
- 用 `Alt+↑↓` 在不同提问之间跳转，设置主题、下一问建议和单次会话费用上限。

`desktop/` 提供一个桌面应用窗口，里面显示的就是本地网页界面，不包含额外逻辑。开发运行：`cd desktop && npm install && npm start`。

---

## Windows 桌面安装包

面向普通 Windows 用户的图形客户端，最终产物是 `desktop/dist/MyHand-Setup-<version>.exe`（NSIS 用户级安装，无需管理员权限），支持 Windows 10 (1809+) / Windows 11 x64。

- 安装包内置 Python 3.13 与 `myhand.exe` 本地服务，用户无需安装 Python、uv 或 Node.js；`myhand.exe` 不加入 PATH。
- 模型服务、API 密钥及运行参数全部在首次启动向导和「设置 → 模型与服务」里配置，保存到 `%USERPROFILE%\.myhand\config.json`，不用手写 JSON 或环境变量；界面只显示密钥「已配置」，不回显明文。
- 菜单「打开文件夹…」选择工作目录，切换目录会重启本地服务；会话和配置与命令行版共用。
- 模型执行 `bash` 仍需 Git for Windows；首次启动会检测并给出安装命令 `winget install --id Git.Git -e`。
- 本地构建未签名，Windows SmartScreen 会提示「未知发布者」；正式分发需代码签名证书（构建时设置 `WIN_CSC_LINK` / `WIN_CSC_KEY_PASSWORD` 即可自动签名）。

在构建机上生成安装包（需 Python 3.13 + uv、Node.js 22+ 及网络以下载 Electron / electron-builder / PyInstaller）：

```powershell
cd desktop
npm install
npm run dist
```

产物为 `desktop/dist/MyHand-Setup-0.1.2.exe`；只开发界面可先 `npm run bundle:cli` 再 `npm start`。

---

## 常用命令、技能与 MCP

交互模式下输入 `/help` 查看完整列表。常用命令：

| 命令 | 说明 |
|---|---|
| `/image <路径> [说明]` | 附带图片（PNG/JPEG/GIF/WebP，默认 4 MB 内） |
| `/steer <文字>` | 任务运行中补充一句话，下一轮生效 |
| `/interrupt` | 立即停止当前任务 |
| `/rewind <轮次> [both]` | 回退到指定轮；加 `both` 同时还原文件 |
| `/undo` | 撤销上一轮的对话与文件改动 |
| `/model`、`/effort`、`/budget` | 切换模型、调整推理强度、设置费用上限（`off` 取消） |
| `/theme`、`/shortcuts` | 切换主题、查看快捷键 |
| `/context`、`/diff`、`/export`、`/trace` | 查看上下文、git diff、导出会话、查看调用记录 |
| `/mcp`、`/skills`、`/status`、`/usage` | MCP 管理、技能清单、状态、用量 |

**技能（Skills）**：把说明写在 `SKILL.md` 文件里，放在 `~/.myhand/skills/<技能名>/` 或项目的 `.agents/skills/`、`.myhand/skills/` 下，文件开头注明名称和用途。模型会先看到一份简短清单，遇到匹配的任务时自己用 `bash` 读取详情。项目里的技能只在信任该目录后生效。

**MCP**：MCP 服务由使用者通过命令管理，不会给模型增加新工具：

```bash
myhand mcp list
myhand mcp add local -- python my_mcp_server.py
myhand mcp add remote --url https://example.com/mcp --header "Authorization=Bearer ..."
myhand mcp tools local
myhand mcp call local my_tool --json '{"arg": 1}'
myhand mcp remove local
```

输入 `@` 时会自动列出本地文件路径供选择，只插入路径文字，不会擅自读取文件内容。

---

## 文件快照与回退

每轮开始前，MyHand 会把工作目录的文件存一份快照到用户目录下的独立仓库里，不改动项目自己的 `.git`，也不会污染分支。回退时可以只回退对话，也可以把那之后的文件改动一起撤销：

```bash
myhand -c
myhand> /rewind 3 both
```

网页里的「回退」勾选「同时恢复文件」效果相同；不勾选就只回退对话。

---

## 配置教程

### 配置放在哪里、谁优先

同一项设置可能出现在多个地方，按下面的顺序生效（后面的覆盖前面的）：

1. 内置默认值
2. 用户配置 `~/.myhand/config.json`（或 `$MYHAND_HOME/config.json`）
3. 当前目录的 `myhand.json`（本地项目配置，不要提交到仓库）
4. `MYHAND_*` 环境变量
5. 命令行参数，例如 `--model`、`--max-cost`

密钥建议只放在环境变量里：配置文件写 `"api_key_env": "MYHAND_API_KEY"`，不要把密钥本身写进 `api_key`。可以先复制 [`config.example.json`](config.example.json) 作为用户配置，再改成自己的服务。

### 常用配置项

| 字段 | 默认值 | 说明 |
|---|---|---|
| `provider` | `chat` | 接口类型：`chat`（OpenAI 兼容）或 `anthropic` |
| `base_url` | DeepSeek | 服务地址；本地 `localhost` / `127.0.0.1` 不要求密钥 |
| `model` | `deepseek-flash` | 模型名称 |
| `api_key_env` | `MYHAND_API_KEY` | 存放密钥的环境变量名 |
| `max_turns` | `1000` | 一次任务最多跑多少轮 |
| `max_cost_usd` | `null` | 单次任务的费用上限（美元，留空不限制）；要生效需填写 `pricing` |
| `pricing` | `{}` | 每百万 token 的价格：`input`、`cached`、`output`、`cache_write` |
| `bash_timeout_s` | `120` | 单条命令的超时秒数 |
| `output_max_chars` | `40000` | 界面最多显示多少字符，完整输出仍会保存 |
| `stall_timeout_s` | `300` | 模型多久没有返回内容就重新请求 |
| `request_max_retries` / `stream_max_retries` | `4` / `5` | 网络波动或限流时的重试次数 |
| `retry_base_s` / `retry_budget_s` | `0.2` / `null` | 重试间隔基数、累计重试等待上限（秒） |
| `unbounded_connection_retries` | `true` | 连接失败时是否持续重试直到连上 |
| `cache_keepalive_s` / `cache_keepalive_max` | `240` / `null` | 长命令执行期间保持缓存有效的间隔与次数上限 |
| `reasoning_effort` | `high` | 思考强度：`none/off/low/medium/high/xhigh/max` |
| `reasoning_summary`、`service_tier`、`max_output_tokens` | `null` | 模型服务的额外请求参数 |
| `parallel_tool_calls` / `keep_reasoning_items` / `send_reasoning` | `true` / `true` / `auto` | 工具并发与思考内容保留策略 |
| `request_extra` | `{}` | 需要随请求原样发送的其他字段 |
| `prompt_cache_key` / `progress_updates` | `true` / `false` | 缓存标识；开启后命令需要写简短说明作为进度提示 |
| `image_max_bytes` | `4000000` | 单张图片最大字节数 |
| `context_window` | `null` | 模型上下文窗口大小，填写后状态条会显示占用比例 |
| `compaction` | 见示例 | 上下文过长时自动做滚动摘要的阈值与保留长度 |
| `shell_environment_policy` | 见示例 | 控制哪些环境变量可以传给 `bash` |
| `workdir` | 当前目录 | 文件快照追踪的目录 |

### 环境变量

常用：`MYHAND_API_KEY`（默认密钥变量）、`MYHAND_HOME`（数据目录）、`MYHAND_CONFIG`（指定配置文件）、`MYHAND_MODEL`、`MYHAND_BASE_URL`、`MYHAND_PROVIDER`、`MYHAND_MAX_COST_USD`、`MYHAND_WEB_IDLE_S`（后台网页空闲退出秒数，默认 600）。完整列表见 `src/myhand/config.py`。

### Anthropic 接口示例

```json
{
  "provider": "anthropic",
  "base_url": "https://api.anthropic.com",
  "model": "claude-sonnet-4-5",
  "api_key_env": "ANTHROPIC_API_KEY",
  "max_cost_usd": 1.0,
  "pricing": { "input": 3.0, "cached": 0.3, "output": 15.0, "cache_write": 3.75 }
}
```

会话中可以用 `/model <名称> --provider anthropic` 切换服务，已有对话记录会自动转换，不用手动处理。

### 费用上限

可以在网页「设置 → 通用」填一个美元金额，留空表示不限制；终端里用 `/budget 0.5` 设置、`/budget off` 取消；`myhand status` 查看当前设置。达到上限时任务会停在 `max_cost` 并说明原因。如果没填 `pricing`，MyHand 无法估算已花费用，会明确提示而不是继续跑。

### 自定义检查（Hooks）

只从用户配置 `~/.myhand/config.json` 读取，项目仓库里的配置不会影响它：

```json
{
  "hooks": {
    "pre_bash": [{ "command": "python check.py", "timeout_s": 10 }],
    "post_bash": ["python log.py"]
  }
}
```

`pre_bash` 在命令执行前运行，返回非零就会拦下这条命令，并把输出告诉模型；`post_bash` 只做记录，不影响任务。

---

## 安全说明

- **没有沙箱，也不会逐条弹窗确认**：命令以你的用户权限直接执行，请只在信任的目录里运行，并留意模型给出的命令。
- **目录信任**：`AGENTS.md` / `CLAUDE.md` 这类项目说明，只在你明确信任该目录后才加载；首次打开项目时界面会询问。
- **路径与预览隔离**：网页查看文件只在工作目录、会话目录和临时目录范围内进行；网页预览不会执行模型写的脚本。
- **密钥与本地数据不上传**：`.gitignore` 已排除配置文件、密钥、本地数据库、会话数据以及 `docs/`。
- **对话记录不脱敏**：`transcript.json` 会如实保存任务、回复、命令和输出，请避免在任务里粘贴敏感信息。

---

## 命令速查

```bash
myhand sessions [list|export|rm] [ID] [--all] [--html] [-o FILE] [-y]
myhand skills
myhand status
myhand doctor
myhand check                       # 用当前配置实际请求一次模型服务
myhand stats [--days 7] [--by-model]  # 统计 MyHand 与本机 Codex / Claude Code 用量
myhand trace [ID] [--request N] [--compactions] [--verify]
myhand mcp [list|add|remove|tools|call]
myhand gc [--days 30] [--dry-run]
myhand web [--port 0] [--no-open] [--json] [--background]
myhand update
```

常用公共参数（可放在子命令前后）：`--provider`、`--config`、`--session`、`--workdir`、`--model`、`--base-url` / `--api-base`、`--api-key-env`、`--effort`、`--max-turns`、`--max-cost`、`--stall-timeout`、`--cache-keepalive`。

---

## 开发与测试

核心逻辑在 `src/myhand/runtime/`，只依赖 Python 标准库；无需安装额外的运行时第三方包。

```bash
uv sync --extra dev
uv run --no-sync pyflakes src tests .github/scripts
uv run pytest -q
uv run python .github/scripts/ci.py shards 1   # CI 分片（1..3）
uv build --wheel
```

测试使用本地假模型服务，全程离线，不读取真实聊天记录、密钥，也不调用外部 API；测试时会自动隔离用户数据目录。

推送前请先启用本地 CI 门禁（每个 clone 执行一次），之后每次 `git push` 都会先跑完与 GitHub Actions 相同的静态检查、wheel 构建与全量离线测试，全部通过才允许推送：

```bash
git config core.hooksPath .githooks
```

GitHub Actions 在每次 push / PR 上运行同样的检查；`main` 分支已开启必需状态检查，CI 未通过不能合并。

---

## 目录结构

```text
myhand/
├── README.md              # 使用与配置说明
├── config.example.json    # 配置模板
├── pyproject.toml
├── .gitignore             # 忽略本地文档、配置与密钥
├── src/myhand/
│   ├── cli.py / repl.py / tui.py / commands.py     # 命令行与交互入口
│   ├── config.py / settings.py / trust.py / hooks.py / skills.py / mcp.py
│   ├── server.py / daemon.py / workbench.py        # 本地网页服务
│   ├── web/                                        # 网页界面资源
│   └── runtime/                                    # Agent 主循环、模型协议、快照等
├── desktop/               # 桌面窗口
├── tests/                 # 离线测试
└── docs/                  # 本地工作记录（不上传）
```
