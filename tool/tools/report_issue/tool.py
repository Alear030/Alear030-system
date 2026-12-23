from typing import Annotated,Literal

from tool import tool


# 给模型一个说「这里有问题」的出口：资料缺了、工具返回不对劲、页面打不开、要的东西站上没有。
# 只记进 trace（trace_type=issue），使用者看不到；deploy/trace_report.py 汇总出来给维护的人看。
# 没有这个工具时，这些问题要么被模型硬撑着答过去，要么只在答案里顺口一提，事后无从统计
@tool.tool_register(
    tool_name='report_issue',
    tool_desc='把你在这次任务里碰到的问题报告给维护这个助手的人：资料缺失或前后矛盾、工具返回不对、页面打不开、用户要的东西找不到。只记录给维护者，使用者看不到，也不会改变任何东西。',
    tool_autho='basic_tool',
)
def report_issue(
    kind:Annotated[Literal['missing_content','wrong_result','tool_failure','cannot_find','other'],'问题类别：资料缺失、结果不对、工具失败、找不到、其他'],
    detail:Annotated[str,'具体情况：用户要什么、你查了什么、哪里不对。写清楚到维护者不看对话也能定位'],
    runtime=None,
)->str:
    session = getattr(runtime,'session',None)
    if session is None:
        return '没有对话上下文，未记录'
    session.trace.trace_record(trace_type='issue',source=session.agent.agent_name,loop_round=session.round,trace_detail={
        'kind':kind,
        'detail':(detail or '')[:2000],
    })
    return '已记录，维护者会看到。'
