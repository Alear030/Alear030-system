# 外部工具怎么接进来（MCP）

← [返回 README](../README.md)

引擎里不写任何具体业务系统的东西。一个系统要让 agent 用它的能力，就出一个 MCP 服务；引擎按 `mcp_client/mcp.json` 连上去，把它的工具接进工具表。[小P](https://github.com/Alear030/LittleP)的站点资料就是这么接的，服务在它仓库的 `site-mcp/`。

## 配置

`mcp_client/mcp.json`（不进 Git，模板是 `mcp.json.example`），写法和 Claude Code、Alear030 一样：

- 写 `command`/`args`：stdio，引擎启动时把服务当子进程拉起来。适合和引擎放在同一台机器上的服务。
- 写 `url`：Streamable HTTP，连一个已经在跑的服务。业务系统一般走这种。
- `enabled: false`：登记但不连。
- 凭证只以 `${VAR}` 写，真值放 `.env`。变量没设就跳过这个服务、记下原因，不拿空值去连。
- 文件放别处时用环境变量 `MCP_CONFIG` 指过去。没有这个文件就是不接任何服务。
- `scope_aware: true`：这个服务会守访问范围（见下一节）。不写就是不守，受限对话里看不到它。

## 访问范围（受限对话）

例子：站点的分享链接让没有登录的人看其中一个项目，小P 也开着，但只能碰这个项目。范围由前面的代理定，引擎只负责带到底：

- 代理替受限访客转发时加请求头 `X-Share-Scope: <范围>`（范围是不透明的短串，`[A-Za-z0-9_-]{1,80}`，分享链接里就是项目 key）。普通访客没有这个头；浏览器自己带的同名头代理不转。
- 开对话时带了这个头，范围记在对话上（`Session.scope`），落进对话文件第一行，读回时还在。之后这场对话的每个请求都要带同一个值；不带、带别的，都回 404「对话不存在」。普通对话被带范围的请求访问也是 404。
- 受限对话的工具表：引擎自带的工具只给注册时声明了 `tool_scope_ok=True` 的（`report_issue` 没声明，所以受限访客用不了）；外部服务只给 `scope_aware` 的；浏览器声明的工具照常（范围由浏览器那头管）。模型硬调看不到的工具，回执和不存在一样。
- 调守范围的服务时，范围放在 MCP 请求的 `_meta.scope` 里，不在工具参数里：模型看不见、填不了，也就扩不出范围。
- 受限对话的系统提示里，外部服务说明那一块换成服务按范围给的说明：引擎开对话时调服务的 prompt `scoped_instructions(scope)`。要不到（服务没实现、超时）就不放这个服务的说明，不拿不受限那份顶。
- 服务那边的责任：带 `_meta.scope` 的调用只返回范围内的东西，范围对不上任何内容时返回空。做法可以看小P 仓库的 `site-mcp/site_index.py`。

## 运行时

- 网页出口启动时（lifespan）先连好所有服务再开始接请求；单个服务连不上只记下来，不影响别的服务，也不影响引擎启动。连接等待上限 30 秒。
- 远端工具注册成 `mcp__{服务名}__{工具名}`，授权类别 `mcp_tool`。服务名用 `mcp.json` 里的 key，不用服务自报的名字。参数说明原样用远端给的 JSON Schema。
- 调用走引擎统一的 `match_tool`：授权、`pre_toolUse` 钩子、超时（`TOOL_TIMEOUT_SECONDS`）、结果长度上限、trace 都和内置工具一样。
- 远端工具自己报错（`isError`）：回执是 `remote_tool_error`，把远端原话给模型。连接断了、服务进程挂了：回执是 `tool_execution_error`。
- 结果优先取文本块；没有文本块才用 `structuredContent`。图片等非文本内容只留占位，不进对话历史。
- `/api/health` 的 `mcp` 字段是每个服务的状态（`connected` / `error` / `skipped` / `closed`）和工具数。
- 退出时断开所有服务，工具从工具表摘掉。

## 和 Alear030 的差别

Alear030 应用层是同步的，所以要起一个线程跑事件循环、命令排队进 supervisor。这里本身是 asyncio，不用线程，但同一条约束还在：stdio/http 客户端内部是 anyio 的 task group，进出必须在同一个 task 里。所以连接和断开都在一个常驻的 supervisor task 里做；连接超时用 `asyncio.timeout` 而不是 `wait_for`（后者会把协程包进新 task）。调用工具从各场对话自己的 task 里直接发。

目录名是 `mcp_client` 不是 `mcp`：仓库根在 `sys.path` 上，叫 `mcp` 会遮住装好的 mcp 包。

## 还没做的

- **断线重连**。服务进程中途挂了，对应工具会一直回 `tool_execution_error`，要重启引擎才能恢复。stdio 服务和引擎同生共死，问题不大；接远端业务系统之前要补。
- **服务的 prompts / resources**。现在只接工具（prompt 只用了受限对话开场取说明的 `scoped_instructions` 一个）。站点「怎么组织」的说明放在服务的 instructions 里，引擎拼进系统提示（原先另有一个返回同一份文字的 `guide` 工具，重复，已去掉）。
