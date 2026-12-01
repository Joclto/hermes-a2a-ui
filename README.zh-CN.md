# hermes-a2a-ui（A2A 控制台）

一个 Hermes 插件，为内置 [A2A 平台](https://a2a-protocol.org)（agent-to-agent）提供一个
面向人的控制台：查看已配置的对端及其名片，从面板向对端发起对话（脱敏、审计、落盘语义与
智能体自己的 `a2a_call` 完全一致），列出对端自己的任务，浏览已持久化的对话与审计日志。

本仓库交付：**后端 API**（挂在网关进程内的 `/api/plugins/hermes-a2a-ui/`）、**桌面页**
（`desktop/plugin.js`，Hermes 桌面应用的 `/a2a` 原生页面）、两套测试，以及架构文档。

## 截图

桌面页的「对话」标签，占位数据，浅色主题：

![A2A 控制台：「对话」标签](docs/screenshot-conversations.png)

## 功能

- **对端** — 列出配置的对端（`a2a_agents`），按有界预算串行探测名片，并用轻量的 A2A v1.0
  规范检查读取任意名片。
- **发现** — 向任何通过安全策略的 URL 取名片：**不带任何凭据**，也不写任何配置。
- **呼叫** — 从面板向配置的对端（或手输 URL）发起对话。流式对端走 SSE 进度，其余走
  阻塞 `message/send`。回复按智能体发起的呼叫一样做脱敏、审计、落盘；面板发起的记录带
  标记，智能体的 `a2a_history` 仍能读到完整上下文。
- **原始 RPC 控制台** — 向配置的对端（注入凭据）或允许的 URL（不带凭据）发送白名单内的
  A2A JSON-RPC 方法，请求记录先遮蔽再留存。
- **对端任务** — 经对端名片的 JSONRPC 接口列出对端自己的任务。*本机入站*任务库刻意
  不再暴露：公开插件面没有到运行中适配器的访问途径，相关接口按结构化
  `{"available": false}` 如实降级并说明原因，不做猜测。
- **入站可见性** — 本机名片、来自网关公开运行状态记录的平台状态（只出布尔值）、
  持久化对话、审计日志尾部。
- **事件** — `task.update` / `traffic.new` 通过 `broadcast_plugin_event` 推送，另有可选的
  `/events` WebSocket；REST 轮询始终可用作兜底。
- **桌面页** — 覆盖以上全部的原生桌面页（侧栏行、命令面板项、中英界面），见下一节。

## 安装与启用

先安装插件包，再启用：

1. 安装 —— 插件进入 Hermes 官方插件目录后，按目录名安装：
   ```
   hermes plugins install hermes-a2a-ui
   ```
   目前也可以直接从 GitHub 安装（支持 `owner/repo` 或 Git 地址；也可克隆/复制本仓库到
   你的插件根目录，目录名为 `hermes-a2a-ui/`）：
   ```
   hermes plugins install Joclto/hermes-a2a-ui
   ```
2. 启用（会让运行中的网关重载插件，并提示是否需要重启）：
   ```
   hermes plugins enable hermes-a2a-ui
   ```
   只有当插件出现在 `config.yaml` 的 `plugins.enabled`（且不在 `plugins.disabled`）里时，
   Python 后端才会被导入。

对端相关功能依赖 Hermes 自带的 A2A 平台插件；缺失时相关接口降级为
`{"available": false}`，不会报 500。**无需安装任何 Python 依赖** —— 后端只用 Hermes
提供的 FastAPI 和标准库。插件触及 Hermes 核心的接口都在官方公开插件 API 清单上
（目录规则 9，由 `hermes plugins validate` 校验）；对自带的 A2A 平台插件只调用其中不带下划线的名字。

桌面半边（`desktop/plugin.js`）属于同一个包：包放在插件根目录后，桌面应用按统一的
包管道加载它——在应用中文界面的「技能与工具」→「插件」里列出并在那里启用。

## 桌面页

在侧栏点 **A2A**（或命令面板运行「打开 Hermes A2A UI」）进入 `/a2a`：顶部是一条紧凑的
本机状态条（入站平台、端口、绑定范围、令牌、指标），后端未挂载时换成两步指引
横幅；下面是六个标签页：

1. **概览** — 每个配置的对端一张卡片（连通状态、延迟、协议版本、名片名称、令牌状态、
   能力标签），可一键重新探测；点卡片选中对端，联动其余标签页。含本机入站详情
   （适配器状态来源、指标）。
2. **对话** — 左侧持久化对话列表，每行以第一条消息的开头作标题（也可以自己改名），右侧消息
   线程与输入框（Enter 发送，Shift+Enter 换行），
   线程带**角色标注**；有交换进行中时，对话行、「对话」标签与侧栏行都会挂**进行中弧线**，
   进行中状态实时显示、可取消，对端要求补充输入时明确提示；继续入站发起的对话前给出
   警示。切走再切回会自动接管进行中的交换——进度面板回到该交换自己的对话上。线程上方的
   标题栏显示完整上下文 ID（可复制）并可重命名；自定义名称随时可以恢复为自动标题。
3. **任务** — 对端名片声明了 JSONRPC 接口时，显示所选对端自己的任务列表。本机入站区
   说明不可用的原因（公开插件面没有到运行中适配器任务库的途径）；没有本机任务的
   取消按钮。
4. **名片** — 选中对端名片的人类可读摘要、v1.0 规范校验结论、可复制的原始 JSON，
   以及「按 URL 发现」弹窗（只取不存）。
5. **调试** — 限于后端方法白名单的原始 JSON-RPC 表单（目标可为配置里的对端或手输地址），
   以及它产生的请求记录：表单发出的每一条请求及其请求/响应 JSON，可清空；「对话」标签里
   的往来不记在这里。
6. **审计** — 审计日志尾部，可按方向与对端过滤，可刷新。

**令牌范围提示。** 当对端名片里的 JSON-RPC 接口地址与该对端配置的地址不同源时，调用
不带该对端的令牌发出，面板会显示提示（`token_withheld`），说明原因、可能遇到的 401，
以及两条继续的办法：把该地址单独配成一个对端；或在「调试」标签页的原始 JSON-RPC 控制
台里手输该地址（手输地址一律不带凭据）。

## 安全说明

- **令牌边界。** 对端令牌只存在于后端内部。状态与对端接口只出布尔值/计数
  （`token_configured`、`auth_configured`…），不出值。已知凭据值会以 `[redacted]` 从
  RPC/流量记录、对外提供的审计行与对话、交换的回复、工件、进度与错误文本中清掉；
  面板输入的文字在发送、审计、落盘之前同样先遮蔽 —— API、事件与写到你 Hermes 主目录下
  每个文件里的口径一致。测试套件对每个接口的序列化响应、以及对验收探针（回显收到的
  Authorization 头的假对端）运行期间写入的全部文件做令牌字面量零命中断言。
- **重定向与凭据边界。** 手输的 URL（`/discover`、`/rpc`、`/call` 的 URL 形式）必须是
  http(s)；回环地址总是允许；其余必须通过 Hermes 共享的 SSRF 守卫
  （`tools.url_safety.is_safe_url`，遵循 `security.allow_private_urls`）。**本后端发出的
  任何请求都不跟随重定向——无论配置的对端还是手输地址**：3xx 按结构化结果返回（状态码 +
  Location 主机名），不会对新地址发第二个请求——通过检查的地址无法把流量弹进内网
  （这是相对内置工具的有意偏离：内置默认打开器会把 `Authorization` 头带给重定向目标）。
  凭据只发往配置的源：只有当名片里的 JSON-RPC 接口与该对端配置的地址同源时才带令牌；
  名片指向别处时，调用不带令牌发出，面板会提示原因，对端多半会答 401。
- **桌面页。** 页面只通过 SDK 的 `ctx.rest` 访问插件自己的后端命名空间 —— 不直接访问任何
  对端、不出现挂载前缀；对端内容一律按文本原样渲染（不做 HTML 拼接、不自动打开链接）。
- **面板鉴权。** 插件 API 路由在面板正常鉴权闸门之后；不要把面板暴露在公网接口上。
- **自定义名称只在本机。** 你给对话起的名称保存在 Hermes 主目录下的一个文件里
  （`a2a_ui_conversation_names.json`，最多 2000 条），别处都没有：不发给对端，不写进平台的
  对话记录和审计日志，不写日志。名称在存入前会做凭据脱敏，标题在返回前也会。这个文件读不了
  或格式不对时，列表照常显示自动标题，改名接口返回 503，坏文件原样保留。
- **内存有界。** 流量环形区（200 条）与终态交换登记表（200 条）都有上限；探测串行执行，
  总预算 15 秒。
- **不可信内容。** 名片、回复、错误串原样放进 JSON 字段，不做渲染。

完整接口表、内置插件的复用清单与设计决策（含面板发起记录的标记方式）见
`docs/architecture.md`。

## 接口

完整接口表：[docs/architecture.md](docs/architecture.md)。摘要：

| 方法与路径 | 用途 |
|---|---|
| `GET /status` | 入站平台状态（布尔值/计数、指标；连接真值来自网关的运行状态记录） |
| `GET /peers?probe=0\|1` | 配置的对端；可选的有界名片探测 |
| `GET /peers/{name}/card` | 对端名片 + 摘要 + v1.0 结论 |
| `POST /discover` | `{url}` → 名片 + 摘要 + 结论（无凭据、不写配置） |
| `GET /card` | 经回环取本机入站名片 |
| `POST /call` | `{peer, message, context_id?}` → `{exchange_id, context_id, task_id}` |
| `GET /exchanges/{id}` | 交换进度/状态 |
| `POST /exchanges/{id}/cancel` | 取消（已知远端任务号时尝试对端 CancelTask；本地终态优先） |
| `POST /rpc` | `{peer\|url, method, params}` 原始 JSON-RPC 控制台（白名单方法） |
| `GET /traffic?limit=` / `DELETE /traffic` | 遮蔽后的流量环形区 / 清空 |
| `GET /conversations`、`GET /conversations/{context_id}?limit=` | 持久化对话；列表每行带 `title`（自定义名称，否则取第一条消息的开头）与 `title_source` |
| `PUT /conversations/{context_id}/name`、`DELETE /conversations/{context_id}/name` | 设置或清除对话的自定义名称（只保存在本机） |
| `GET /tasks?peer=` | 经对端名片的 JSONRPC 接口列对端任务；不带 `peer` 时返回结构化 `{"available": false, "reason": ...}`（本机入站任务库不再暴露） |
| `GET /tasks/{task_id}`、`POST /tasks/{task_id}/cancel` | 已下线的本机入站接口，同样按结构化降级回答 |
| `GET /audit?limit=&direction=&peer=` | 审计日志尾部（带过滤） |
| `WS /events` | 可选推送通道（`task.update`、`traffic.new`） |

## 开发与测试

对着真实的 Hermes 检出跑测试（官方贡献工作流 —— 测试直接导入核心代码）。两个环境变量
指向你机器上的路径；仓库里不提交任何机器特定路径：

```powershell
$env:HERMES_AGENT_REPO  = "<你的 hermes-agent 检出路径>"
$env:HERMES_VENV_PYTHON = "<Hermes venv 的 python.exe 路径>"
powershell -ExecutionPolicy Bypass -File scripts\test.ps1
```

脚本把 pytest 装进 `.test-deps/`（仓库本地、已忽略），先跑 Python 套件（含桌面插件
测试），再直接重跑桌面的注册/渲染冒烟：

```
PYTHONPATH=<HERMES_AGENT_REPO>;<仓库>/.test-deps  <venv python> -m pytest -q
node --experimental-vm-modules tests\desktop_plugin_smoke.mjs desktop\plugin.js
```

桌面半边的测试需要 PATH 里有 Node。

- `HERMES_HOME` 在导入任何 Hermes 模块之前就指向每个测试独立的临时目录；测试绝不读写
  真实的 `~/.hermes`（config、对话、审计）。
- 唯一的网络流量是测试内 127.0.0.1 上的假 A2A 对端。
- 清单校验：`hermes plugins validate <本仓库路径> --json`

## Disclosure（目录规则 13）

安装前你应该知道的事：

- **网络调用。** 后端通过 HTTP(S) 访问 A2A 对端：`a2a_agents` 里配置的对端（带配置的
  凭据，且只发往与该对端配置地址同源的地址）、你在控制台显式输入的 URL（`/discover`、
  `/rpc`、`/call` 的 URL 形式 —— 一律不带凭据），以及为本机 `GET /card` 访问你自己的
  回环监听。本后端发出的任何请求都不跟随重定向。不调用任何其它第三方服务，不发送遥测。
- **读取自身目录之外的内容。** 读取你的 Hermes `a2a_agents` 配置 —— 含对端令牌，
  令牌只用于向它所属的对端发请求：不落盘、不回显进任何响应；读取入站 A2A 令牌配置
  （离开后端的只有布尔值/计数）、Hermes 主目录下的 `a2a_conversations/` 与
  `a2a_audit.jsonl`，以及网关的 `gateway_state.json` 运行状态记录（`GET /status` 的
  连接真值）。写入的是内置函数会写的内容（对话条目、审计行 —— 面板调用刻意不写平台的
  收发指标计数器，只读取），加上
  `docs/architecture.md` 里记载的面板标记，以及插件自己的少量状态：自定义对话名称文件
  （`a2a_ui_conversation_names.json`）和只在内存里的交换、请求记录。
- **后台行为。** 每次面板发起的呼叫在本插件的进程内一条短命工作线程上运行到对端应答
  或配置的超时为止；没有常驻后台进程、没有 shell 命令、没有任何自动批准。桌面页在
  打开期间每 30 秒刷新概览/状态条，对未完成的交换每秒轮询一次作为推送事件的兜底；
  其余时间不在后台做任何事。
- **不注册工具、钩子、中间件。** 插件不注册任何智能体工具、事件钩子或中间件；只贡献
  面板 API 路由与桌面页。
- **依赖内置 A2A 平台插件。** 需要 Hermes 0.23.2 或更新版本（`requires_hermes: ">=0.23.2"`）。
  对端功能复用 Hermes 自带的 A2A 平台插件；缺失时控制台
  显式降级为 `{"available": false}`，不做任何猜测。
- **只用公开接口。** 插件触及的每个 Hermes 核心接口都在官方公开插件 API 清单上
  （目录规则 9），由 `hermes plugins validate` 校验（`warnings` 必须为空数组）。
  对内置 A2A 平台插件只调用不带下划线的名字；它的私有对端管道在本插件内自行实现
  （`dashboard/hermes_a2a_ui/peerwire.py`，与内置原函数做行为对拍测试）。

## 许可

[MIT](LICENSE) © 2026 Joclto
