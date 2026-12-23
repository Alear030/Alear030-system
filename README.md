# Alear030-system

放进网页系统里的 Agent 内核。一个服务进程同时跑很多场互不相干的对话；查什么、做什么、什么时候结束由模型决定，内核只提供循环、工具、上限和运行记录。

内核里不写任何具体业务。同一份代码现在跑着两个不同的产品：

| 项目 | 和内核的关系 |
|---|---|
| [Alear030](https://github.com/Alear030/Alear030) | 源头。单人单机的终端 Agent，内核沿用它的设计和叫法，代码为多人同时使用重写 |
| [LittleP（小P）](https://github.com/Alear030/LittleP) | 第一个接入：文档站上的问答助手，能查资料、替人操作页面。用 v0.2 |
| [kb-assistant](https://github.com/Alear030/kb-assistant) | 第二个接入：知识库助手，查原文、给出处、在页面上高亮。用 v0.1 |

```mermaid
flowchart LR
  B["浏览器<br/>对话界面 + 页面工具"] -- "提问、页面工具的结果" --> W[web<br/>HTTP + SSE]
  W -- "过程事件、页面工具调用" --> B
  W --> L[loop<br/>ReAct 循环]
  L <--> M[(模型接口)]
  L --> T[tool<br/>授权 · 钩子 · 超时 · 收口]
  T -- "mcp_tool" --> X[业务系统的 MCP 服务]
  T -- "browser_tool" --> B
  L --- S[(Session<br/>每场对话一份)]
```

## 跑起来

需要 Python 3.11 以上和一个 OpenAI 兼容、支持工具调用的模型接口。

```bash
git clone https://github.com/Alear030/Alear030-system.git
cd Alear030-system
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"     # Windows：.venv\Scripts\python
cp .env.example .env                            # 填 MODEL_BASE、MODEL_NAME、MODEL_KEY
.venv/bin/python main.py
```

打开 <http://127.0.0.1:8030> 是调试页：能连续对话，看到思考、正文和工具调用的过程，页面底部可以展开原始事件。

跑测试不需要模型，也不联网：

```bash
.venv/bin/python -m pytest
```

## 接一个业务系统

先看能跑的例子：[examples/leave](examples/leave)，给一个虚构的请假系统接上助手，含登录人权限和回归题。

1. **业务能力做成 MCP 服务**，写进 `mcp_client/mcp.json`（模板 `mcp.json.example`）。见 [docs/MCP.md](docs/MCP.md)。
2. **页面能做的操作由浏览器声明**，开对话时随 `client_tools` 带上。见 [docs/BROWSER_TOOLS.md](docs/BROWSER_TOOLS.md)。
3. **写助手说明、开工具类别**：`prompt/prompts/` 和 `agent/agents.yaml`。
4. **在前面接上登录**：内核只凭对话编号认对话，不认识用户，对外必须有转发层。见 [deploy/README.md](deploy/README.md)。

## 目录

```text
main.py          装配入口：build_system() 把各模块接起来
config.py        模型、上限、数据目录、监听地址
loop/            循环：调模型 → 执行工具 → 再调模型
tool/            工具：注册、参数说明、授权、执行、失败回执
agent/           身份：agents.yaml 定义用哪个模型、开哪些工具类别
prompt/          提示词：分块注册，按顺序拼成系统提示
session/         对话：消息、落盘、事件通道、页面工具、预算、压缩
hook/            钩子：在固定时机通知外面，可拦下工具调用
policy/          声明式权限策略（v0.2 起）
mcp_client/      连接外部 MCP 服务
eval/trace/      运行记录
web/             HTTP 接口、事件流、调试页
tests/           测试，用假的模型流
examples/leave/  完整接入示例
deploy/          对外部署时要注意的事、运行记录汇总脚本
```

运行数据写在 `data/`（不进 Git）：`session_detail/` 是对话原文，`trace_log/` 是每次模型调用和工具调用的记录。两处都含对话内容，按敏感数据保管。

## 文档

- [架构](docs/ARCHITECTURE.md)：数据怎么流，哪些进程共用、哪些每场对话一份，和 Alear030 的差别
- [接口和事件](docs/WEB_API.md)
- [外部工具（MCP）](docs/MCP.md)
- [页面工具](docs/BROWSER_TOOLS.md)
- [内存实测](docs/MEMORY.md)

## 版本

| 标签 | 内容 |
|---|---|
| `v0.1` | 循环、对话、工具、MCP、页面工具、访问范围、运行记录 |
| `v0.2` | 增加：图片输入和页面截图、提问卡、长对话压缩、权限策略、会话预算、三个新钩子 |
| `v0.2.1` | 内核代码与 v0.2 相同，增加接入示例 `examples/leave` |

内核按目录原地运行，不发布成安装包。接入方用 Git 子模块固定在某个标签上。

## 现在的边界

- MCP 服务中途断开后不会自动重连，要重启内核。
- 不带用户体系；按人授权由接入方在转发层和 MCP 服务里做。
- 并发实测到 10 场对话同时进行。

## 参与

这个仓库从日常开发的源头单向导出。欢迎提 issue；代码修改会先合回源头，再随下一次导出出现在这里。

[MIT](LICENSE) © Alear030
