# 交给浏览器执行的工具（客户端工具）

← [返回 README](../README.md)

观察页面、点击、填写、跳转这类工具只有浏览器能执行。引擎的做法：**由浏览器在开对话时自己声明它能执行哪些工具**，引擎原样给模型看；模型调用时引擎把调用发给这场对话的浏览器，等结果回来，再原样回给模型。引擎里因此不写任何具体系统的页面操作：小P 的面板声明小P 的页面工具，业务系统的前端声明它自己的。

对模型来说，这类工具和别的工具没有区别。

## 接口

**声明**：`POST /api/sessions` 时带上 `client_tools`；页面换了、能力变了，用 `PUT /api/sessions/{id}/client_tools` 整批换掉（一轮进行中会被拒绝，409）。

```json
{"client_tools": [
  {"name": "page_click", "description": "点击原型里观察到的控件", "timeout": 15,
   "parameters": {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}}
]}
```

- 名字：字母开头，只用字母数字下划线横线；不能和服务端工具重名，不能以 `mcp__` 开头。最多 32 个。
- `parameters` 是 `type: object` 的 JSON Schema，原样给模型。
- `timeout` 可选，默认 `CLIENT_TOOL_TIMEOUT_SECONDS`（30 秒），最多它的 4 倍。
- 身份要开了 `browser_tool` 授权类别才能声明，否则 403。
- 声明会落进对话文件（一行 `client_tools` 记录），对话从盘上读回时用最后一次声明的那套。

**执行端**：浏览器连事件流时带 `?executor=1`，`StreamReady` 里会给它一个 `executor` 编号。一场对话同一时刻只认最后连上的那个执行端；别的标签页也能收到调用事件，但不该动手。

**调用**：引擎发 `ClientToolCall` 事件：

```json
{"tool_call_id": "call_x", "tool_call_name": "page_click", "arguments": {"target": "3.12"}, "executor": "4f0c…"}
```

只有 `executor` 和自己编号一致的页面执行。执行完送回：

```text
POST /api/sessions/{id}/tool_results   {"executor": "4f0c…", "tool_call_id": "call_x", "content": <任意 JSON 或文字>, "is_error": false}
```

结果可以带图（页面截图这类）：加 `images: [{type, data}]`，格式和上限与发消息时的 `images` 相同（最多 3 张，每张 1.5 MB，JPEG / PNG / WEBP）。图存成文件，对话记录里工具消息只多一个 `images` 引用；发给模型时，放进紧跟这一批工具结果的一条消息里，并注明是工具返回的、不是使用者发的。图不合规时模型收到 `client_tool_error`。

不是当前执行端送来的回 409；不是在等的调用（超时了、编号不对）回 404，结果丢弃。

## 几种情况

| 情况 | 模型拿到的回执 |
|---|---|
| 正常 | 浏览器送回的 `content` 原样（对象会转成 JSON 文字） |
| 浏览器说失败（`is_error: true`） | `client_tool_error`，带浏览器给的原话 |
| 没有执行端连着 | 先等 5 秒（事件流断线重连一般几秒就回来），还没有就回 `no_executor` |
| 浏览器不回 | 到 `timeout` 回 `tool_timeout`，之后再送来的结果丢弃 |
| 执行中途换了执行端（刷新、换标签页） | 新执行端的 `StreamReady` 里有 `pending_client_calls`，它按 `tool_call_id` 去重后接着执行 |

## 实现

`session/client_tools.py`。每场对话一个 `ClientTools`：声明的工具、当前执行端、在等的调用（`tool_call_id → Future`）。声明的工具被做成和进程级工具表同样形状的条目，循环调模型时和服务端工具一起给出去，执行时也走同一个 `match_tool`——授权、`pre_toolUse` 钩子、超时、结果长度上限、trace 都和别的工具一样。转发函数 `forward()` 做的事就是：登记一个 Future → 发 `ClientToolCall` → `await` → 摘掉。

## 引擎内置的用户交互工具（`interaction_tool`）

像 `ask_user_question` 这类不依赖具体业务系统页面结构、只向用户发起结构化问答的工具，注册在引擎内置工具里（授权类别 `interaction_tool`，超时用 `USER_INTERACTION_TIMEOUT_SECONDS` 默认 600 秒），执行时直接复用上面这条 `ClientTools.forward()` 通道发给当前浏览器执行端（断线重连照样在 `StreamReady.pending_client_calls` 里续接）。等待用户作答的时长会单独累加进 `turn_summary.user_wait_ms`，并从 `TURN_SOFT_SECONDS` 软上限计时里扣除。

## 本机调试跨域

线上由 Worker 同源转发，不需要跨域。本机调试时页面（如 `http://127.0.0.1:8788`）和引擎（`http://127.0.0.1:8030`）不同源，在 `.env` 里配 `WEB_CORS_ORIGINS=http://127.0.0.1:8788,http://localhost:8788`。
