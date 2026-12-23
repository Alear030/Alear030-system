# 示例：给请假系统接上助手

一个能跑的最小接入，数据全部虚构。演示四件事：业务能力做成 MCP 服务，页面操作由网页执行，登录人决定能看到什么，改完用回归确认。

![主管让助手把退回原因填好，按钮留给自己点](docs/page.png)

```bash
# 先按仓库首页装好内核、填好 .env
.venv/bin/python examples/leave/run.py            # Windows：.venv\Scripts\python
# 打开 http://127.0.0.1:8791，右上角可以换人登录

.venv/bin/python examples/leave/regress.py        # 另开一个终端：4 道回归题，会调用模型
.venv/bin/python -m pytest examples/leave         # 权限边界的测试，不需要模型
```

| 文件 | 内容 |
|---|---|
| `store.py` | 数据和权限规则。网页接口和模型用的工具都调它 |
| `app.py` | 3 个业务工具、给模型的说明、登录、转发层、MCP 的口令 |
| `index.html` | 请假列表、对话框、2 个页面工具 |
| `run.py` | 先起请假系统，再起内核 |
| `regress.py` | 在 HTTP 上真问几句，按结果判分 |
| `test_leave.py` | 看不到别人的单子、身份不能伪造、没口令进不了 MCP |

## 登录人怎么传到工具里

```text
浏览器 cookie → 转发层查出是谁 → X-Share-Scope: zhou → 内核记在对话上
  → 每次调工具放进 MCP 的 _meta.scope → store.py 按人过滤
```

登录人不在工具参数里，模型看不见，也改不了。对话也跟着这个值走：别人拿到对话编号，请求会得到 404。

通过和退回没有做成工具。助手把原因填进输入框，由使用者自己点按钮。
