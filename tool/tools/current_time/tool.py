from datetime import datetime

from tool import tool


WEEKDAYS = ['星期一','星期二','星期三','星期四','星期五','星期六','星期日']


# 示例工具：没有参数、没有副作用，用来验证循环能走通「模型要工具 → 执行 → 再问模型」
@tool.tool_register(
    tool_name='current_time',
    tool_desc='查看服务器当前的日期、时间和星期。',
    tool_autho='demo_tool',
)
def current_time()->str:
    now = datetime.now().astimezone()
    return f'{now.strftime("%Y-%m-%d %H:%M:%S")} {WEEKDAYS[now.weekday()]}（时区 UTC{now.strftime("%z")[:3]}:{now.strftime("%z")[3:]}）'
