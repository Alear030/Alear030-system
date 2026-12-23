from datetime import date
from typing import Annotated

from tool import tool


# 示例工具：带参数，日期写错会抛异常——用来验证参数说明的生成和工具失败回执
@tool.tool_register(
    tool_name='date_diff',
    tool_desc='计算两个日期之间相差多少天（结束日期减开始日期，结束更早时为负数）。',
    tool_autho='demo_tool',
)
def date_diff(
    start_date:Annotated[str,'开始日期，格式 YYYY-MM-DD'],
    end_date:Annotated[str,'结束日期，格式 YYYY-MM-DD'],
)->str:
    days = (date.fromisoformat(end_date)-date.fromisoformat(start_date)).days
    return f'{start_date} 到 {end_date} 相差 {days} 天'
