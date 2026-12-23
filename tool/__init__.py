import importlib

from pathlib import Path

from .tool_core import Tool,ToolCallResult,ToolRuntime,tool,tool_call_event


__all__ = ['Tool','ToolCallResult','ToolRuntime','tool','tool_call_event']

# 自动发现：只导入 tool/tools/ 下的一级 package，由 package 的 __init__.py 显式 import 具体实现。
# 运行时接进来的外部工具不走这里，由接入方直接调 tool.tool_register / tool.tool_unregister
tools_dir = Path(__file__).parent/'tools'
for d in sorted(tools_dir.iterdir()):
    if d.is_dir() and not d.name.startswith('_') and (d/'__init__.py').exists():
        importlib.import_module(f'tool.tools.{d.name}')
