import importlib

from pathlib import Path

from .prompt_core import Prompt,prompt


__all__ = ['Prompt','prompt']

# 自动发现：只扫 prompt/prompts/ 的一级目录，加载固定的 prompt.py
prompts_dir = Path(__file__).parent/'prompts'
for d in sorted(prompts_dir.iterdir()):
    if d.is_dir() and not d.name.startswith('_') and (d/'prompt.py').exists():
        importlib.import_module(f'prompt.prompts.{d.name}.prompt')

# 当前顺序：agent_prompt:10（身份） boundary_prompt:20（工作边界） mcp_prompt:30（外部服务说明，在 main.build_system 里登记）
