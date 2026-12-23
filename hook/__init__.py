import importlib

from pathlib import Path

from .hook_core import Hooks,HookResult,hooks


__all__ = ['Hooks','HookResult','hooks']

# 自动发现：递归找 hook/hook_point/**/hook.py，路径里任一段以下划线开头的跳过。
# 现在一个钩子都还没有（目录也不存在），先把发现规则放好，以后加钩子只需要建目录写 hook.py
hook_point_dir = Path(__file__).parent/'hook_point'
if hook_point_dir.exists():
    for hook_file in sorted(hook_point_dir.rglob('hook.py')):
        parts = hook_file.relative_to(Path(__file__).parent).with_suffix('').parts
        if any(part.startswith('_') for part in parts):
            continue
        importlib.import_module('hook.'+'.'.join(parts))
