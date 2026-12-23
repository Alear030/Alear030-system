# 架构

← [返回 README](../README.md)

一句话：**注册表整个进程共用，运行状态每场对话一份。** 一个进程里有一台 `Loop`、一张工具表、一组身份档案，和很多个互不相干的 `Session`。

---

## 数据怎么流

### 启动

`main.py` 的 `build_system()` 是组合根，模块之间不互相 import 实例，都在这里碰头：

```text
import tool / prompt / hook      # import 即注册：扫目录，装饰器把工具、提示词分块、钩子登记进各自的注册表
  → Agents.from_file(agents.yaml)  # 读身份档案；每个身份按模型档位建一个模型客户端
  → prompt.build_prompt(agent)     # 每个身份拼一份系统提示，存在 agent.system_prompt
  → Sessions(...)                  # 对话容器，此时里面是空的
  → Loop(tool, hooks)              # 整个进程就这一台
  → create_app(system) → uvicorn   # 网页出口
```

### 一条用户消息

```text
浏览器                         网页出口 (web)                 循环 (loop)                       模型 / 工具
  │  GET  …/events（长连接）       │                              │                                │
  │ ─────────────────────────────▶│ session.channel.subscribe()   │                                │
  │ ◀── StreamReady ───────────── │                              │                                │
  │  POST …/messages              │                              │                                │
  │ ─────────────────────────────▶│ 占住这场对话（busy）           │                                │
  │ ◀── 202 ───────────────────── │ 后台任务：loop.run_loop(session, 消息)                          │
  │                               │                              │ before_loop 钩子                │
  │                               │                              │ _chat ───────────────────────▶ 流式调模型
  │ ◀── AssistantThinking / AssistantContent（增量）◀── session.emit ◀──────────────────────────── 分片
  │                               │                              │ 模型要工具？                     │
  │ ◀── AssistantToolCallUpdate ◀─────────────────── session.emit │ tool.match_tool ─────────────▶ 执行工具
  │                               │                              │ 结果写回消息列表，再 _chat       │
  │                               │                              │ …直到模型不再要工具，或到次数上限 │
  │                               │                              │ after_loop 钩子，轮次 +1         │
  │ ◀── LoopEnd ──────────────────────────────────── session.emit │                                │
```

循环只管往 `session.emit` 里发事件，有没有浏览器在收、几个在收它不关心；网页出口只管把事件通道里的东西接成 SSE 发出去，不做任何判断。

循环本体在 `loop/loop_core.py`，三条出口：

1. **模型不调工具**：本轮结束，它最后那段文字就是回答。
2. **模型调了工具**：逐个执行，结果作为 `tool` 消息写回，带着结果再调模型。
3. **到工具次数上限**（身份的 `max_toolcalls`，按「回」数）：模型最后要的那批工具不执行，每个调用回一条「到上限了、没有执行」的回执，然后**不带 `tools` 参数**再调一次——这次请求里没有工具可调，模型只能用文字收尾。

两条错误边界：

- **工具出错**（抛异常、参数不是合法 JSON、工具不存在或没授权、超时、被钩子拦下）：`match_tool` 永不抛异常，统一收成一条结构化回执 `{"error":"…","message":"…"}` 回给模型，模型可以据此改了重试。循环照常往下走。
- **模型接口出错**（建连失败、限流、流到一半断掉）：`_chat` 翻译成 `LoopAPIError`，`run_loop` 接住，发一条 `SystemError` 事件，本轮结束。这场对话下一轮照常；进程里其他对话不受影响。

---

## 进程共用的 / 每场对话一份的

| 进程共用（启动时建好，之后基本不变） | 在哪 |
|---|---|
| 工具注册表：有哪些工具、各自的参数说明和授权类别 | `tool.tool`（`Tool` 实例） |
| 提示词分块注册表 | `prompt.prompt` |
| 钩子注册表 | `hook.hooks` |
| 身份档案：是谁、模型档位和客户端、开放的工具类别、工具次数上限、拼好的系统提示 | `Agents` → `Agent` |
| 循环 | `Loop`（自己不存任何对话状态） |
| 对话容器 | `Sessions` |

| 每场对话一份（都在 `Session` 对象上） | 说明 |
|---|---|
| `session_id` | `日期_时间_12位随机串`。浏览器只凭它认对话，所以带随机串 |
| `agent` | 这场对话用的身份（引用进程共用的那个 `Agent`） |
| `message_list` | 模型看到的消息列表，第一条是系统提示。全是普通 dict，能原样落盘、原样再发给模型 |
| `records` | 同一批消息带上轮次、来源、时间，给显示端取历史用 |
| `session_path` | `data/session_detail/<session_id>.jsonl`，只追加不改写；从头读一遍就能还原 `message_list` |
| `trace` | 一个 `Trace` 实例，写 `data/trace_log/<session_id>.jsonl` |
| `channel` | 事件通道：序号、供断线补收的缓冲（只留当前一轮）、当前挂着的接收端 |
| `round` / `stream_id` | 第几轮、本轮第几条流，组成 `stream_key`（`web_2_1`） |
| `busy` / `turn_task` | 是否正有一轮在跑。一场对话同一时刻只跑一轮，上一条没处理完再发会被拒绝（409） |

两场对话之间没有任何共享的可变状态，这是「不串台」的来源。`tests/test_session.py::test_two_sessions_do_not_cross` 让两场对话在同一台 `Loop` 里交错进行来验证这一点。

对话闲置 30 分钟（没在跑、没人在收事件）会从内存里放掉，盘上的文件留着；之后有人带着编号来，再从文件读回。服务重启同理。清理是在有新对话建立时顺带做的，没有单独的定时任务。

---

## 各模块

**工具（`tool/`）**。`@tool.tool_register(tool_name, tool_desc, tool_autho)` 注册。参数说明从函数签名生成：类型标注决定类型，`Annotated[str, '说明']` 里的字符串当参数说明，没有默认值的是必填。工具函数可以是同步的也可以是 `async` 的；同步的丢进线程跑，一个慢工具不会卡住别的对话。需要知道「是哪场对话在调我」的工具，在签名里加一个 `runtime` 参数（`ToolRuntime`：`session`、`agent`、`tcr`、`emit`），模型看不到它。

外部来源的工具（MCP，见 [MCP.md](MCP.md)）自带 JSON Schema，注册时用 `tool_parameters=` 直接给，不走签名推导；这种工具被调用时参数整包传入 `func(arguments=dict, runtime=…)`。断开时 `tool.tool_unregister(name)` 摘掉。工具表每次调模型前按授权现取，注册和摘除下一次调用就生效。

每个工具属于一个授权类别，身份在 `agents.yaml` 里声明开哪些类别。授权查两次：给模型的 `tools` 里只有被授权的；执行前再查一次，模型编出一个没授权的工具名也调不动。

**提示词（`prompt/`）**。`@prompt.register_prompt(prompt_name, order)` 注册一个「收 agent、返回字符串」的函数，`build_prompt(agent)` 按 `order` 拼接。现在三块：`agent_prompt`（身份，读 `agents/{agent_name}_agent.md`）、`boundary_prompt`（工作边界，写明每轮工具回数上限和时间上限的具体数字）和 `mcp_prompt`（MCP 服务自报的使用说明，连不上的服务也在这里说一声）。内容只说明这个环境怎么运转，不写「用户说 X 就做 Y」。

**资源信号**。每回工具执行完、再调模型时，最后一条工具结果末尾附一行「本轮已用工具 X/N 回，已用时 Y/T 秒」，浏览器超时后才送到的结果也附在这里（`[迟到的结果]`）。这行只拼进那次请求，不写进对话历史和落盘，所以模型每次只看到最新的用量。上限本身：工具回数 `max_toolcalls`（到了就回执 `tool_budget_exhausted` 后不带工具收尾），时间 `TURN_SOFT_SECONDS`（每回执行前检查，超了回执 `turn_time_exhausted` 后同样收尾）。等待交互工具（`interaction_tool`，如 `ask_user_question`）由人作答的时间不计入 `TURN_SOFT_SECONDS`，另记进 `turn_summary.user_wait_ms`。

**钩子（`hook/`）**。八个点：`before_session`、`before_loop`、`pre_toolUse`、`post_tool_call`、`on_tool_error`、`on_compaction`、`after_loop`、`after_session`。`pre_toolUse` 可拦下调用或改写入参；`post_tool_call`（审计/脱敏）和 `on_tool_error`（将底层报错或超时翻译成模型可自修正的提示）可通过 `modify_output` 替换回给模型的文本，同时保留 trace 里的原始错误状态。

**声明式权限策略（`policy/`）**。按 9 级优先级（`具体工具 > 前缀通配 > 全局` × `deny > ask_user > allow`）挂在 `pre_toolUse` 钩子上执行，不进 `Loop`。支持 `when(args)` 参数谓词（异常时 fail-closed 视为命中）；`ask_user` 默认复用浏览器的 `ask_user_question` 等待通道弹审批卡（等待时间记入 `user_wait_ms`、不消耗 `TURN_SOFT_SECONDS`），无执行端/超时/取消一律拦截。

**会话级预算与显式 `StopReason`（`session/budget.py`）**。支持 `max_model_calls`、`max_tool_calls`、`max_input_tokens`（净未命中缓存输入 `prompt_tokens - cached_tokens`）、`max_output_tokens`（含思考 token）、`max_total_tokens`；`BudgetScope` 支持 `lifetime` 与恢复时重置基线的 `forward_looking`。超限停止原因写入 `LoopEnd.stop_reason`、`turn_summary.stop_reason` 与 `GET /api/sessions/{id}`。

**无记忆依赖的上下文压缩（`session/compaction.py`）**。与个人记忆解耦：活跃上下文超过 `token_threshold` 时，只在完整的 `user` 消息边界切分（不拆散工具调用对），把较早轮次折叠成累计摘要合并进首条 `system` 消息，保留最近 `keep_recent_turns` 轮原文；全量历史仍留在 `records` 与 jsonl 中，落盘追加 `compaction` 记录供恢复，并触发 `on_compaction` 钩子和 `ContextCompacted` 事件。摘要接口失败时降级放行，不打断用户回复。

**trace（`eval/trace/`）**。记录类型：`session_start`、`session_restore`、`turn_context`、`input`、`assistant_output`、`tool_call`、`turn_summary`（每轮的耗时、调用次数、结束原因）、`issue`（模型用 `report_issue` 报给维护者的问题）、`client_tool_late`、`feedback`、`model_error`、`loop_error`、`trace_end`。`deploy/trace_report.py` 把它们汇总成耗时、token、工具失败率和问题清单。`assistant_output` 一次模型调用一条，带思考、正文、工具调用原文、token 用量、首个增量耗时、总耗时；`tool_call` 带参数原文、状态、错误、结果、耗时。工具调用靠 `tool_call_id` 对回 `assistant_output`。

**模型接口**。OpenAI 兼容格式，流式。思考内容读 `reasoning_content`（有的转发渠道叫 `reasoning`，也认），存在 assistant 消息里随历史一起回传。渠道相关的东西都在 `.env`：`MODEL_REASONING_EFFORT`、`MODEL_EXTRA_BODY`（思考开关各家写法不同）、`MODEL_SESSION_HEADER`（有的渠道要求每场对话带一个会话标识的请求头）。

---

## 和 Alear030 的对应关系与差别

沿用的词汇和结构，打开就能对上：`Loop`（`_chat` / `_sent_message_api` / `_tool_calls_api` / `_force_final_reply` / `run_turn` / `run_loop`）、`Tool.tool_register` / `match_tool` / `ToolCallResult`、`Agent` / `Agents` / `agents.yaml` / `agent_tool_autho`、`Prompt.register_prompt` / `build_prompt`、`Hooks.register` / `trigger` / `HookResult`、`Session.round` / `stream_key`、`Trace.trace_record`、事件名（`LoopStart`、`AssistantThinking`、`AssistantContent`、`AssistantToolCallUpdate`、`StreamEnd`、`SystemError`、`LoopEnd`）、三套自动发现规则、`config.py` 集中配置。

差别（Alear030 一列是读它的代码得出的，没有在那边跑过）：

| | Alear030 | 这里 | 为什么 |
|---|---|---|---|
| 对话状态放哪 | `agent.message_list`、`Loop.stream_id`、`Loop.emit`、`Trace._current`（类级单例）——整个进程一份 | 全部在 `Session` 上，每场对话一份 | 一个进程要同时跑很多场对话 |
| `Loop` | 构造时绑定 session / emit，一台 Loop 一场对话 | 不存对话状态，`session` 当参数传；整个进程一台 | 同上 |
| `Agent` | 持有 `message_list`、`tool_list` 快照、`match_tool` | 只是身份档案，可被多场对话同时引用 | 同上。工具表改成每次调模型前现取，也就不需要 `refresh_tool_list` |
| 并发方式 | 同步代码 + 线程 | `asyncio` | 网页出口、事件流、将来等浏览器回传工具结果、MCP 客户端都是天然异步的；小服务器上也比一场对话一个线程省 |
| 消息的形状 | dict 和 `ChatCompletionMessage` 对象混用 | 全是 dict | 直接落盘、直接恢复 |
| 对话文件 | 一个 JSON，每次读出来改了整个写回；含切片、摘要 | jsonl 只追加，一行一条消息 | 写得快、进程被杀最多坏最后一行；切片和摘要属于记忆，这里没做 |
| 对话编号 | 精确到秒的时间 | 时间 + 12 位随机串 | 同一秒会开多场对话；编号不能被猜到 |
| 到工具次数上限 | 弹掉最后那条带 `tool_calls` 的 assistant 消息，插一条 `role=user` 的系统提示，再不带工具调一次 | 给没执行的每个调用回一条回执（`tool_budget_exhausted`），再不带工具调一次 | 不改写已经发生的历史；程序的话不冒充用户的话（那边 `docs/design/loop.md` 里记着这条「收口未完」）。「物理断供」这一点没变 |
| 上限怎么数 | 用满上限后，哪怕模型下一次回复已经不要工具了，也强制收尾一次 | 只有模型还想要工具时才强制收尾 | 少一次多余的模型调用 |
| 模型接口失败时的用户消息 | 先放进 `message_list`，失败了再弹掉 | 先只拼进这次请求，模型成功回复后才和回复一起写进对话 | 文件只追加，不想有「写了再删」 |
| 工具执行前的授权 | 只在给模型的 `tools` 里过滤 | 执行前再查一次 | 面向外部用户，不能只靠模型不编名字 |
| 运行时对象怎么给工具 | `pre_toolUse` 钩子把 `session` / `agents` / `hooks` / `Loop` / `memory` 逐个注入成同名参数，工具用 `**kwargs` 吞掉不用的 | 只占 `runtime` 一个参数名；外部工具的参数整包传 | 外部工具的参数名不归我们管，占的名字越少越不会撞 |
| `pre_toolUse` 钩子的 `block` | 有这个字段，但执行路径上没生效 | 生效，原因写进回执 | 以后业务系统的权限检查要靠它 |
| 钩子的时机 | 五个：`before_session`、`before_loop`、`pre_toolUse`、`after_loop`、`after_session` | 八个，多了 `post_tool_call`、`on_tool_error`、`on_compaction` | 工具执行之后也要能审计、脱敏，把报错翻译成模型能改的话 |
| 长对话压缩 | 按话题切片做摘要，依赖记忆那条链的切片 | 按完整轮次把较早的对话折叠成累计摘要，保留最近几轮原文，不依赖记忆 | 这里没有切片；折叠只在完整轮次的边界切，不会拆散工具调用和它的结果 |
| 提问卡 | 终端里的提问控件 | 同样的提问约定，经 `ClientTools.forward()` 发给浏览器，等人作答 | 出口是网页；等人的时间不算进一轮的时间上限 |
| 工具参数说明 | 每个参数的说明固定是「参数xxx」 | 读 `Annotated` 里的说明、默认值、`Literal` 枚举 | 模型要靠它知道怎么填 |
| 思考开关 | `_chat` 里写死 `extra_body.thinking`，和带不带工具绑在一起 | 放 `.env`，和工具无关 | 换渠道不用改代码 |
| trace | 类方法 + 类级 pending 缓冲 | 每场对话一个实例；多记了耗时和 `model_error` | |
| 诊断日志 | 自己的 `Log` 类 | 标准库 `logging` | 服务进程的日志交给进程守护去收 |
| 出口 | Textual TUI | HTTP + SSE | |

这里新加的（Alear030 没有）：

- **交给浏览器执行的工具**：页面声明、引擎转发，见 [BROWSER_TOOLS.md](BROWSER_TOOLS.md)。
- **访问范围**：受限对话只看得到范围内的工具和资料，见 [MCP.md](MCP.md)。
- **声明式权限策略**（`policy/`）和**会话级预算**（`session/budget.py`）：两样都要在 `agents.yaml` 里配置才生效，默认不开。

没带过来的（Alear030 有、这里现在没有）：

- **记忆整条链**：切片、摘要、嵌入召回、用户画像、时间线（现在的使用场景用不上，先不做）。所以也没有嵌入模型和 PyTorch。
- **attachment / notification 类提示词**：`register_prompt` 的 `type` 字段留着，现在只认 `static`。
- **技能**（模型自己加载）：小P 的「站点怎么组织」写在站点 MCP 服务的使用说明里，连上就进系统提示，引擎这边暂时不需要技能机制。
- **子代理、命令行、文件读写工具**：面向网页用户的身份不开这些，引擎里现在也没有。
