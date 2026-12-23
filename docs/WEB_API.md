# 网页出口的接口和事件

← [返回 README](../README.md)

实现在 `web/web_core.py`。请求体和响应体都是 JSON。出错时返回 `{"error":"代码","message":"说明"}`。

服务默认只听 `127.0.0.1`。不认用户身份，谁能进来由前面的转发层把关。

配了 `WEB_SHARED_KEY` 时，每个请求（含调试页、`/api/health`）都要带请求头 `X-Engine-Key: <口令>`，不对返回 `401 unauthorized`。由转发层带上，这样内核的地址就算被人知道也用不了。本机调试不配。部署见 [deploy/README.md](../deploy/README.md)。

## 接口

| 方法 | 路径 | 作用 | 返回 |
|---|---|---|---|
| `POST` | `/api/sessions` | 新建对话。请求体可带 `agent_name`，不带就用第一个标了 `agent_web: true` 的身份；可带 `client_tools`（浏览器能执行的工具，见 [BROWSER_TOOLS.md](BROWSER_TOOLS.md)） | `201 {session_id, agent_name, client_tools}` |
| `GET` | `/api/sessions/{id}` | 对话记录和当前状态，显示端刷新后恢复历史用 | `200 {session_id, agent_name, busy, round, last_seq, messages}` |
| `POST` | `/api/sessions/{id}/messages` | 发一条用户消息，请求体 `{content}`。立刻返回，回复走事件流 | `202 {session_id, round}` |
| `GET` | `/api/sessions/{id}/events` | 这场对话的事件流（SSE）。`?executor=1`：这条连接负责执行浏览器工具 | `text/event-stream` |
| `PUT` | `/api/sessions/{id}/client_tools` | 整批换掉浏览器工具的声明，请求体 `{client_tools}` | `200 {session_id, client_tools}` |
| `POST` | `/api/sessions/{id}/tool_results` | 执行端送回一次浏览器工具调用的结果，请求体 `{executor, tool_call_id, content, is_error, images?}` | `200 {ok}` |
| `GET` | `/api/health` | 存活检查：内存里的对话数、正在跑的对话数、进程内存 | `200` |
| `GET` | `/` | 本机调试页 | HTML |

错误码：`401 unauthorized`（配了口令而没带对）、`404 session_not_found`（编号不存在或不合规矩）、`400 empty_message`、`400 agent_not_available`、`409 session_busy`（这场对话上一条消息还在处理，不排队，直接拒绝）、`400 invalid_client_tools`、`403 browser_tool_not_allowed`、`409 not_executor`、`404 tool_call_not_pending`。

`messages` 里每条是 `{round, source, time, message}`，`message` 是 OpenAI 格式的消息原样（`role` 为 `user` / `assistant` / `tool`）。系统提示不返回。

## 事件流

建议的用法：先连事件流，收到 `StreamReady` 再发消息，这一轮的事件一条都不会漏。

每条事件的 SSE 形状：

```text
id: 17
event: AssistantContent
data: {"seq":17,"time":"20261207_153712_246986","event":"AssistantContent","session_id":"…","agent_name":"web","round":2,"stream_id":"web_2_1","content":{"message_delta":"你好"}}
```

- `seq`：这场对话内单调递增的序号，也是 SSE 的 `id`。
- `round`：第几轮（一条用户消息到 `LoopEnd` 算一轮）。
- `stream_id`：一次模型调用一个，同一次调用的思考、正文增量共用它。一轮里模型被调几次就有几个。

**断线重连**：浏览器的 `EventSource` 重连时会自动带 `Last-Event-ID`，服务端从那条之后补发；也可以用 `?after=<seq>` 显式指定。补发只覆盖当前这一轮（新一轮开始时清缓冲，最多留 4000 条），更早的内容从 `GET /api/sessions/{id}` 取。空闲时每 15 秒发一行 `: ping` 保活。

| 事件 | `content` | 什么时候发 |
|---|---|---|
| `StreamReady` | `{session_id, busy, round, last_seq, executor, client_tools, pending_client_calls}` | 事件流接上后的第一条。只发给这一条连接，没有 `id`，不占序号。`executor` 是这条连接的执行端编号（没带 `executor=1` 时为 null） |
| `ClientToolCall` | `{tool_call_id, tool_call_name, arguments, executor}` | 请执行端执行一次浏览器工具，见 [BROWSER_TOOLS.md](BROWSER_TOOLS.md) |
| `LoopStart` | `{}` | 一轮开始 |
| `UserInput` | `{message}` | 紧跟 `LoopStart`，这一轮的用户原话 |
| `AssistantThinking` | `{reasoning_delta}` | 思考增量 |
| `AssistantThinkingStreamEnd` | `{}` | 这次调用的思考结束（正文或工具调用开始了） |
| `AssistantContent` | `{message_delta}` | 正文增量 |
| `StreamEnd` | `{finish_reason, usage}`；出错时 `{error:true}` | 一次模型调用结束 |
| `AssistantToolCallUpdate` | `{tool_call_id, tool_call_name, tool_call_state, …}` | 工具调用状态变化，见下 |
| `SystemError` | `{code, message}` | `model_api_error`（模型接口失败，本轮未完成）、`tool_limit_reached`（到工具次数上限，之后模型会用文字收尾）、`internal_error`（引擎自身故障） |
| `LoopEnd` | `{}` | 一轮结束，成败都发。收到它之后可以发下一条消息 |

工具调用状态（同一个 `tool_call_id` 依次经过）：

| `tool_call_state` | 额外字段 | 含义 |
|---|---|---|
| `waiting` | `tool_call_args`（模型给的参数原文） | 模型这次要调的工具，一批全部先报出来 |
| `processing` | | 轮到它，开始执行 |
| `success` | `tool_call_return`（结果开头 2000 字）、`tool_func_ms` | 执行完成 |
| `error` | `tool_call_error {error, message}`、`tool_call_return`、`tool_func_ms` | 失败。`error` 取值：`tool_not_found`、`invalid_tool_arguments`、`tool_execution_error`、`tool_timeout`、`tool_blocked`、`tool_budget_exhausted`、`tool_interrupted`；MCP 工具另有 `remote_tool_error`，浏览器工具另有 `client_tool_error`、`no_executor` |

失败的工具调用不会让这一轮结束：回执已经回给模型，它会接着往下走。

## 一轮的典型事件顺序

```text
LoopStart → UserInput
  → AssistantThinking… → AssistantThinkingStreamEnd → StreamEnd            （第 1 次模型调用：要工具）
  → AssistantToolCallUpdate(waiting) → (processing) → (success)
  → AssistantContent… → StreamEnd                                          （第 2 次模型调用：给出回答）
→ LoopEnd
```
