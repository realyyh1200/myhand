# MyHand

一个基于 Python 3.13 的 coding agent 实现，核心能力与行为边界对齐 [FreeHand](https://github.com/microsoft/FreeHand)：**对模型极简，对人完整**。

- 对模型：只有一个 `bash` 工具，系统提示词描述职责而不替模型做计划、压缩或审批；`transcript.json` 就是模型的全部上下文，模型可以用 `bash` 直接编辑它。
- 对人：配置与密钥隔离、终端 TUI / REPL、本地 Web 工作台、完整日志与请求追踪、离线假模型测试、失败重试与上下文修复、私有 git 文件快照与真回退。

---

## 目录

- [快速开始](#快速开始)
- [基本用法](#基本用法)
- [交互终端（TUI / REPL）](#交互终端tui--repl)
- [Web 工作台与桌面壳](#web-工作台与桌面壳)
- [斜杠命令、skills、MCP 与文件补全](#斜杠命令skillsmcp-与文件补全)
- [文件快照与回退](#文件快照与回退)
- [配置教程](#配置教程)
- [安全与信任边界](#安全与信任边界)
- [CLI 命令速查](#cli-命令速查)
- [开发与测试](#开发与测试)
- [目录结构](#目录结构)
- [兼容性说明](#兼容性说明)

---

## 快速开始

环境要求：Python 3.13、[`uv`](https://docs.astral.sh/uv/)、可用的 OpenAI 兼容或 Anthropic Messages API（本地模型服务也可以）。

```bash
git clone https://github.com/realyyh1200/myhand.git myhand
cd myhand
uv sync --extra dev

# 设置密钥（推荐使用环境变量，不要写进项目文件）
export MYHAND_API_KEY="your-api-key"

# 首次运行：把 ~/.myhand/config.json 指向你的模型服务
cat > ~/.myhand/config.json <<'EOF'
{
  "provider": "chat",
  "base_url": "https://api.deepseek.com",
  "model": "deepseek-chat",
  "api_key_env": "MYHAND_API_KEY"
}
EOF

# 无头执行一个任务
uv run myhand -p "列出当前目录的文件，并说明这个项目是做什么的"
```

也可以直接用命令行参数覆盖，不写配置文件：

```bash
uv run myhand -p "hello" \
  --api-base https://api.deepseek.com \
  --model deepseek-chat \
  --api-key-env MYHAND_API_KEY
```

离线自检（不调用真实模型）：

```bash
uv run myhand doctor
uv run pytest -q
```

---

## 基本用法

```bash
# 无头模式：完成后打印最终回复
myhand -p "修复 README 中的拼写错误"

# 无头模式 + 逐行 JSON 事件（适合脚本消费）
myhand -p "查看 git status" --json

# 从标准输入读取任务
echo "解释 src/myhand/runtime/agent.py 的主循环" | myhand -p -

# 交互模式（TTY 下自动进入 TUI；禁用 TUI 则使用 REPL）
myhand
MYHAND_TUI=0 myhand

# 续跑 / 分支
myhand -c
myhand --resume 20261230-145145-400b
myhand --resume --fork
```

一次任务是一次 `Agent.run()` 循环；一轮 = 一次模型调用 + 该回复携带的全部 `bash` 调用。退出状态包括 `done`、`max_turns`、`max_cost`、`interrupted`、`error`。

每条 `bash` 命令通过 `bash -lc` 执行，stdout/stderr 合并；超时会杀掉整个进程树；超长输出截断显示但完整落盘到会话目录的 `log/outputs/<n>.txt`。

---

## 交互终端（TUI / REPL）

在 TTY 下直接运行 `myhand` 进入 stdlib-only 的终端 UI：ANSI raw mode、可滚动日志、上下文 meter 与 slam 动画、明暗主题自动探测（OSC 11 / `COLORFGBG`）、`/` 与 `@` 补全菜单、问题面板。用 `MYHAND_TUI=0` 退回轻量 REPL。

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

`!ls -la` 把本地命令输出同时写入对话上下文，`!!ls -la` 只显示不共享。

---

## Web 工作台与桌面壳

```bash
# 启动本地 Web（仅监听 127.0.0.1，URL 带随机 token）
myhand web

# 不自动打开浏览器 / 打印一行 JSON 供脚本使用
myhand web --no-open
myhand web --json

# 后台服务：同一构建复用，空闲自动退出，与 CLI 会话互通
myhand web --background --json
```

Web 界面提供：

- 会话侧栏：新建、全局搜索（`Ctrl+K`）、动态、置顶、项目与历史会话分组。
- 侧边面板：Changes（改动对比）、Files（文件树与只读预览）、Git（状态/暂存/提交/拉取）、Preview（本地 HTML/图片/PDF 沙箱预览）。
- 交互式终端标签页（`Ctrl+J`）：由 PTY / Windows ConPTY 驱动，**不进入模型上下文**。
- 时间线跳转（`Alt+↑↓`）、回到最新、补全菜单、文件图标、主题切换、设置窗口。
- 设置 → 通用：主题、bash 进度描述、下一问建议、**单次会话成本上限（USD，留空不设置）**。

`desktop/` 是一个 Electron 薄壳，只负责把 `myhand web --background --json` 的页面装进窗口；没有 agent 逻辑，也不接触凭据。开发运行：`cd desktop && npm install && npm start`。

---

## 斜杠命令、skills、MCP 与文件补全

交互模式下输入 `/help` 查看完整命令。常用：

| 命令 | 说明 |
|---|---|
| `/image <路径> [说明]` | 加载图片（PNG/JPEG/GIF/WebP，默认 4 MB 内） |
| `/steer <文字>` | 运行中插话，在下一轮模型调用前注入 |
| `/interrupt` | 立即停止模型流并杀掉当前 bash 进程树 |
| `/rewind <轮次> [both]` | 回退到指定轮；`both` 同时恢复文件 |
| `/undo` | 撤销上一轮对话与文件 |
| `/model`、`/effort`、`/budget` | 会话内切换模型/协议、推理强度、成本上限（USD，`off` 取消） |
| `/theme`、`/shortcuts` | 主题、快捷键帮助 |
| `/context`、`/diff`、`/export`、`/trace` | 上下文、git diff、导出、请求追踪 |
| `/mcp`、`/skills`、`/status`、`/usage` | MCP 管理、skills 清单、状态、用量 |

**Skills**：按 `<skill-dir>/<name>/SKILL.md` 发现，文件头需含 `name` 与 `description`。模型首条消息只收到简短的 skills 清单（名称、描述、路径），匹配任务时自己用 `bash` 读取 `SKILL.md`。查找顺序：`~/.agents/skills`、`~/.myhand/skills`、项目 `.agents/skills` / `.myhand/skills`（项目 skills 仅在信任目录加载）。

**MCP**：MCP 不增加模型可见工具，模型工具始终只有 `bash`；由人通过 CLI 使用：

```bash
myhand mcp list
myhand mcp add local -- python my_mcp_server.py          # stdio
myhand mcp add remote --url https://example.com/mcp --header "Authorization=Bearer ..."
myhand mcp tools local
myhand mcp call local my_tool --json '{"arg": 1}'
myhand mcp remove local
```

`@路径` 补全由本地文件索引驱动，只插入路径文本，不自动读取或注入文件内容。

---

## 文件快照与回退

每一轮开始时在 `$MYHAND_HOME/snapshots/<目录名>-<hash>` 的**私有 git 仓库**里做内容哈希去重快照（`--git-dir` / `--work-tree` 显式指定），绝不写项目自己的 `.git`、index 或分支；若项目本身是 git 仓库，通过 `objects/info/alternates` 只读借用对象库。

回退时按轮 diff 逆序撤销并检测冲突：

```bash
myhand -c                      # 进入交互模式
myhand> /rewind 3 both         # 回退对话到第 3 轮并恢复该轮之后的文件改动
```

Web 的「回退」勾选「同时恢复文件」等价于 `what="both"`；不勾选只裁 transcript。

---

## 配置教程

### 配置来源与优先级

从低到高依次合并：

1. 内置默认值
2. 用户级 `~/.myhand/config.json`（或 `$MYHAND_HOME/config.json`）
3. 项目级 `myhand.json`（当前工作目录，建议只看不提交）
4. `MYHAND_*` 环境变量
5. CLI 参数（`--model`、`--api-base`、`--effort`、`--max-cost` 等）

API key 推荐只放在环境变量中：配置文件里写 `"api_key_env": "MYHAND_API_KEY"`，不要把密钥写进 `api_key` 字段。`api_key_env` 只接受环境变量名，填错会拒绝且不会回显内容。

可直接复制 [`config.example.json`](config.example.json) 为 `~/.myhand/config.json` 再按服务修改。

### 常用配置项

| 字段 | 默认值 | 说明 |
|---|---|---|
| `provider` | `chat` | `chat`（OpenAI 兼容 Chat Completions）或 `anthropic`（Anthropic Messages） |
| `base_url` | DeepSeek | 服务地址；本地 `localhost` / `127.0.0.1` 不要求 API key |
| `model` | `deepseek-flash` | 模型 ID |
| `api_key_env` | `MYHAND_API_KEY` | 存放密钥的环境变量名 |
| `max_turns` | `1000` | 单次任务的轮数上限 |
| `max_cost_usd` | `null` | 成本上限（USD，正数或 `null`=不设置）；需配置 `pricing`，否则会明确提示无法核算成本 |
| `pricing` | `{}` | 每百万 token 价格：`input`、`cached`、`output`、`cache_write` |
| `bash_timeout_s` | `120` | 单条 bash 命令超时（秒） |
| `output_max_chars` | `40000` | 终端显示的最大输出字符数，完整输出仍落盘 |
| `stall_timeout_s` | `300` | 流式请求无数据多久判定 stall 并重试 |
| `request_max_retries` / `stream_max_retries` | `4` / `5` | 请求层与流式层重试上限；429/408/5xx/529/网络抖动可重试，401/403/400/422 不重试 |
| `retry_base_s` / `retry_budget_s` | `0.2` / `null` | 退避基数、累计重试等待预算（秒） |
| `unbounded_connection_retries` | `true` | 连接建立前不限次数重试 |
| `cache_keepalive_s` / `cache_keepalive_max` | `240` / `null` | bash 执行期间刷新 Anthropic prompt cache 的间隔与次数上限 |
| `reasoning_effort` | `high` | `none/off/low/medium/high/xhigh/max` |
| `reasoning_summary`、`service_tier`、`max_output_tokens` | `null` | 请求级控制字段 |
| `parallel_tool_calls` / `keep_reasoning_items` / `send_reasoning` | `true` / `true` / `auto` | 工具并行与推理内容往返策略 |
| `request_extra` | `{}` | 原样附加到请求体的字段 |
| `prompt_cache_key` / `progress_updates` | `true` / `false` | 缓存键；开启后 bash 需要简短 `description` 作为进度描述 |
| `image_max_bytes` | `4000000` | 单张图片发送上限（字节） |
| `context_window` | `null` | 模型上下文窗口，meter 会显示占用 |
| `compaction` | 见示例 | 滚动摘要：`enabled`、`threshold_tokens`、`reserve_tokens`、`keep_recent_tokens` |
| `shell_environment_policy` | 见示例 | 传给 bash 的环境变量过滤策略（`inherit` / `ignore_default_excludes` / `exclude`） |
| `workdir` | 当前目录 | 文件快照追踪的工作目录 |

### 环境变量速查

`MYHAND_CONFIG`（指定配置文件）、`MYHAND_HOME`（用户数据目录）、`MYHAND_API_KEY`（默认密钥变量）、`MYHAND_PROVIDER`、`MYHAND_BASE_URL`、`MYHAND_MODEL`、`MYHAND_API_KEY_ENV`、`MYHAND_MAX_COST_USD`、`MYHAND_MAX_TURNS`、`MYHAND_REASONING_EFFORT`（见 `config.py` 的 `env_fields` 全表）、`MYHAND_TUI=0`（关闭 TUI）、`MYHAND_WEB_IDLE_S`（后台 Web 空闲退出秒数，默认 600）。

### Anthropic Messages 示例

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

会话中可用 `/model <名称> --provider anthropic` 切换协议；transcript 存中立 internal items，切换时按 provider 转换 wire 格式并清理不兼容的推理字段。

### 成本上限与界面设置

Web「设置 → 通用」中的成本上限会写入 `~/.myhand/config.json`，立即作用于已打开和新会话；终端 `/budget 0.5` 设置、`/budget off` 取消；`myhand status` 显示当前上限与 pricing 状态。未配置 `pricing` 时不会静默放行，而是以 `max_cost` 停止并说明过去花费未知、需新建会话。

### Hooks（仅用户级配置）

只能在 `~/.myhand/config.json` 配置，绝不受项目仓库影响：

```json
{
  "hooks": {
    "pre_bash": [{ "command": "python check.py", "timeout_s": 10 }],
    "post_bash": ["python log.py"]
  }
}
```

每个 hook 从 stdin 收到 JSON 事件；`pre_bash` 非零退出会拒绝该命令并把输出作为拒绝原因返回给模型；`post_bash` 只观察，不影响任务。

---

## 安全与信任边界

- **无沙箱、无逐命令审批**：`bash` 始终以你的用户权限运行。请只在你信任的目录中运行，并自行审查命令。
- **目录信任**：按 git 仓库根记录在 `~/.myhand/config.json` 的 `projects` 中；`AGENTS.md` / `CLAUDE.md` 只在明确信任后注入，检查目录不会执行仓库代码或 git hooks。
- **路径边界**：`runtime/safepath.py` 逐级 `lstat` 拒绝路径穿越与符号链接；Web 文件预览限制在工作目录、会话目录与临时目录内，HTML/SVG 只在 CSP `sandbox` 下打开。
- **环境变量隔离**：`shell_environment_policy` 可排除 `*KEY*` / `*SECRET*` / `*TOKEN*` 等变量。
- **密钥与本地数据不上传**：见 [`.gitignore`](.gitignore)——`config.json`、`myhand.json`、`.env*`、`*.key`/`*.pem`、`auth.json`、`web.json`、`*.sqlite3`、`.myhand/`、`/docs/` 均被忽略。
- **transcript 如实记录**：不脱敏；包含用户任务、模型回复、命令与输出、harness meter，请避免在任务里粘贴敏感信息。

---

## CLI 命令速查

```bash
myhand sessions [list|export|rm] [ID] [--all] [--html] [-o FILE] [-y]
myhand skills
myhand status
myhand doctor
myhand check                       # 真实调用当前 provider 做连通性检查
myhand stats [--days 7] [--by-model]  # MyHand 与本地 Codex / Claude Code 日志统计
myhand trace [ID] [--request N] [--compactions] [--verify]
myhand mcp [list|add|remove|tools|call]
myhand gc [--days 30] [--dry-run]
myhand web [--port 0] [--no-open] [--json] [--background]
myhand update
```

公共参数（可放在子命令前后）：`--provider`、`--config`、`--session`、`--workdir`、`--model`、`--base-url` / `--api-base`、`--api-key-env`、`--effort`、`--max-turns`、`--max-cost`、`--stall-timeout`、`--cache-keepalive`。

---

## 开发与测试

runtime 层（`src/myhand/runtime/`）保持 stdlib-only、Python 3.13；外部依赖仅在人类界面层（当前实际零第三方运行时依赖）。

```bash
uv sync --extra dev
uv run --no-sync pyflakes src tests .github/scripts
uv run --no-sync python -I -c "import sys; sys.path.insert(0, 'src/myhand/runtime'); import agent, providers"
uv run pytest -q
uv run python .github/scripts/ci.py shards 1   # CI 分片（1..3）
uv build --wheel
```

测试使用 `tests/fakes.py` 提供的本地 HTTP/SSE 假模型服务，全程离线，不读真实聊天记录、凭据或外部 API。`tests/conftest.py` 自动隔离 `MYHAND_HOME`，快照仓库不会写进用户真实主目录。

---

## 目录结构

```text
myhand/
├── README.md              # 本文件（公开使用与配置教程）
├── config.example.json    # 配置模板
├── pyproject.toml
├── .gitignore             # 忽略本地文档、配置与密钥
├── src/myhand/
│   ├── cli.py / repl.py / tui.py / commands.py
│   ├── config.py / settings.py / trust.py / hooks.py / skills.py / mcp.py
│   ├── server.py / daemon.py / workbench.py / workbench_state.py
│   ├── web/               # 原生 JS/CSS 工作台与终端模拟器
│   └── runtime/           # stdlib-only：agent、providers、snapshots、compaction 等
├── desktop/               # Electron 薄壳
├── tests/                 # 离线假模型测试
└── docs/                  # 本地工作记录（不上传）
```

---

## 兼容性说明

MyHand 对齐 FreeHand 的工具契约、上下文语义与运行边界：模型侧仅暴露 `bash` 一个工具，支持 OpenAI 兼容 Chat Completions 与 Anthropic Messages 两种协议及会话内切换；MCP、skills 与项目命令通过 CLI、文本清单和 `bash` 集成。内置流式取消与 stall 看门狗、分层重试与 400 后上下文修复、滚动摘要与缓存保活、私有 git 快照与真回退、信任边界与 hooks、CLI/Web/TUI 界面、请求追踪与用量统计。
