# tt-v3

> **Production Context:** Built to deterministically test long-running stateful agent fleets using a C `DYLD_INSERT_LIBRARIES` virtual clock and 5-dimension seeded perturbation harness.
>
> Explore the full system architecture and live lab metrics: [Autonomous Bot Swarm & Agent-Ops Lab](https://personal-portfolio-b69.pages.dev/projects/autonomous-bot-swarm-lab) | [Technical Systems Dossier](https://personal-portfolio-b69.pages.dev/resume)

一个基于 [TinTin++](https://tintin.mudhalla.net/)（tt++）的 MUD bot 引擎，附带一个原创的"玩具镇"演示世界和一套端到端测试工具（`e2e/tte`）。

## English summary

- tt-v3 is a MUD bot engine written in TinTin++ script: an event bus, a hook registry, a command engine
  with throttle handling, a task framework (states, drivers, scheduler, preempt / resume, teardown), fault
  handling (watchdog, halt, reconnect) and logging.
- The game itself is not part of this repository. A game is plugged in through one adapter file (the
  "overlay", `Config[OVERLAY]`) that turns server text into events and defines a few game ports.
  `demo/overlay.tin` is a complete toy adapter for a fictional server.
- `e2e/tte` runs the unit tests and fake-MUD scenarios in a sandbox (localhost only, fake credentials,
  private tmux server, network tools blocked). Start with `e2e/tte doctor`, then `e2e/tte verify`.
- License: MIT (`LICENSE`). The vendored TinTin++ under `third_party/tintin/` is GPL-3.0-or-later.

## 内容

| 路径 | 内容 |
|---|---|
| `main.tin` | 入口：读取 `demo/main.tin` |
| `demo/` | 演示世界：`main.tin`（启动 config、core、connect，定义 `conn`）与 `overlay.tin`（玩具镇适配层） |
| `config.tin` | 默认配置；`Config[OVERLAY]` 缺省指向 `./demo/overlay.tin` |
| `core/`、`models/`、`pkg/` | 引擎：事件总线、hook、命令引擎、会话、任务框架、故障处理、日志、数据库封装 |
| `tasks/` | 任务模块：`abstract/task_base.tin`（默认契约）与 `task_demo.tin`（演示任务） |
| `tests/` | 单元测试（`*.test.tin`）与测试工具 `tests/lib/kit.tin` |
| `e2e/` | 测试工具 `tte`：沙箱、假 MUD、逻辑时钟、覆盖率、副作用对比；演示场景在 `e2e/scenarios/demo_*` |
| `third_party/tintin/` | TinTin++ 2.02.61 上游源码包与两个内存补丁（GPL-3.0-or-later） |
| `.codex/skills/tintin-expert/` | tt++ 写法参考与静态检查（`lint.sh`） |
| `docs/`、`.trellis/spec/` | 任务框架、测试工具、架构约定等文档 |

## 快速开始

- 依赖：python ≥ 3.11、tmux、sqlite3、git、bash、clang、make，以及编译 tt++ 所需的 pcre2 / gnutls / zlib 头文件
  （见 `third_party/tintin/README.md`）。
- 逻辑时钟（`run` / `diff` / `verify` 的默认）通过 `DYLD_INSERT_LIBRARIES` 注入，只在 macOS 上可用；其他系统加
  `--clock real`（见 [docs/e2e-testing.md](docs/e2e-testing.md) 的 "Clock modes"）。
- 检查环境：`e2e/tte doctor`
- 单元测试：`e2e/tte unit`（第一次运行时会把 tt++ 编译到 `.git/tte-ttpp`）
- 演示场景：`e2e/tte run demo_login demo_task_pump demo_ce_throttle`
- 一次完成全部验证（单元测试、全部场景、对比 `HEAD`、覆盖率门槛）：`e2e/tte verify`
- 详细说明：[docs/e2e-testing.md](docs/e2e-testing.md)

## 演示世界

| 场景 | 验证内容 |
|---|---|
| `demo_login` | `Login:` 提示 → 发送用户名和密码 → 欢迎语 → `LOGIN_COMPLETE`、`Session[READY]` |
| `demo_task_pump` | 演示任务经 `_task_pump` 加载、发出一条命令、收到应答后完成并卸载 |
| `demo_ce_throttle` | 服务器拒绝过快的命令 → 命令引擎关闸 → 忙碌探测得到应答 → 重新开闸，排队的命令发出 |

- 服务器文本是虚构的，场景都标记为 `synthetic = true`。
- 演示服务器使用 UTF-8；`demo/overlay.tin` 设置 `#CONFIG CHARSET UTF-8`。

## 接入自己的游戏

- 写一个适配层文件，把 `Config[OVERLAY]` 指向它（在 `config_local.tin` 里设置，或在读取 `config.tin` 之前设置）。
  `core/core.tin` 在所有引擎模块之后读取它一次。
- 适配层需要提供的内容（完整示例：`demo/overlay.tin`）：

| 内容 | 说明 |
|---|---|
| 字符集 | 服务器的编码，`#CONFIG CHARSET …` |
| 服务器文本 → 事件 | `#ACTION` 只写 `Events[...]`，例如登录提示 `Events[SESSION][LOGIN]`、登录完成 `Events[SESSION][LOGIN_COMPLETE]`、提示符 `Events[SYSTEM][PROMPT]`、节流 `Events[SYSTEM][THROTTLE]` |
| `GamePort` | 例如 `GamePort[BUSY_PROBE]`：节流后用来探测服务器是否恢复的命令 |
| 游戏端口 | 引擎调用的别名和函数（移动、位置探测等）；不需要时定义为空操作 |
| `OverlayLoaded` | 文件最后一行设为 `1` |

- 连接信息：`Servers` 表（`{HOST}{…}{PORT}{…}`）放在 `config_local.tin`（不纳入版本控制；`core/core.tin` 存在时读取）。
  账号写在 `Config[PROFILE_BASE]` 目录下的 profile 文件里，同样不要提交。
- 登录后的初始化：如果你的游戏在登录后还有初始化步骤，把它写成一个模块，用 `GamePort[LOGIN_MODULE]` 指定
  （`pkg/pkg_session.tin` 每次登录时加载它），完成时把 `Events[INITIATION][COMPLETE]` 设为 `1`；
  故障恢复（`pkg/pkg_fault.tin`）在这个事件上恢复中断前的任务。演示世界没有这一步。
- 端口与契约：[docs/task-workflow.md](docs/task-workflow.md) 的 "Busy probe port" 与 "Game ports"，
  以及 [.trellis/spec/backend/architecture-contracts.md](.trellis/spec/backend/architecture-contracts.md)。

## 安全

- 测试只通过 `e2e/tte` 运行：沙箱副本、假账号、私有 tmux 服务器、屏蔽网络工具、只连 localhost。
- 让 bot 连接真实服务器前，请确认该服务器允许使用 bot，并遵守它的规则。

## 参与开发

- 规则与验证步骤：[AGENTS.md](AGENTS.md)
- 架构与约定：[.trellis/spec/backend/index.md](.trellis/spec/backend/index.md)
- tt++ 写法与静态检查：[.codex/skills/tintin-expert/SKILL.md](.codex/skills/tintin-expert/SKILL.md)

## 许可证

- 本仓库：MIT，见 [LICENSE](LICENSE)。
- `third_party/tintin/`：TinTin++ 及其补丁，GPL-3.0-or-later，是独立组件，见
  [third_party/tintin/README.md](third_party/tintin/README.md)。bot 脚本只运行 tt++ 客户端，不与它链接。
