import json
import os
import re

from pathlib import Path


# mcp.json 的写法和 Claude Code / Alear030 一致，配置可以互相拷：
#   {"mcpServers": {"site": {"command": "...", "args": [...], "env": {...}}, "biz": {"url": "...", "headers": {...}}}}
# 有 url 是 Streamable HTTP，否则是 stdio；也可以用 type 显式写。
# 凭证只以 ${VAR} 出现，真值放 .env；解析不到就跳过这个服务并记原因，不拿空值去连。

class McpConfigError(Exception):
    pass


_VAR = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')


def _expand(value):
    if isinstance(value,str):
        def sub(m):
            got = os.getenv(m.group(1))
            if got is None:
                raise McpConfigError(f'环境变量 {m.group(1)} 没有设置')
            return got
        return _VAR.sub(sub,value)
    if isinstance(value,list):
        return [_expand(v) for v in value]
    if isinstance(value,dict):
        return {k:_expand(v) for k,v in value.items()}
    return value


def load_servers(path:Path|None)->dict:
    """返回 {server_key: 原始条目}，只含 enabled 的。文件不存在就是没配 MCP，不算错。"""
    if not path or not Path(path).exists():
        return {}
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    servers = data.get('mcpServers') or {}
    return {k:v for k,v in servers.items() if isinstance(v,dict) and v.get('enabled',True)}


# 工具名会变成 mcp__{key}__{name}，模型接口要求函数名只含字母数字下划线横线
_KEY = re.compile(r'^[A-Za-z0-9_-]+$')


def resolve(key:str,entry:dict)->dict:
    """展开占位符、推断传输类型，返回连接要用的参数。"""
    if not _KEY.match(key):
        raise McpConfigError(f'服务名 {key} 只能用字母、数字、下划线、横线')
    entry = _expand(entry)
    kind = entry.get('type') or ('http' if entry.get('url') else 'stdio')
    if kind == 'stdio':
        if not entry.get('command'):
            raise McpConfigError('stdio 服务要写 command')
        return {'type':'stdio','command':entry['command'],'args':entry.get('args') or [],
                'env':entry.get('env') or None,'cwd':entry.get('cwd')}
    if kind in ('http','streamable-http','streamable_http'):
        if not entry.get('url'):
            raise McpConfigError('http 服务要写 url')
        return {'type':'http','url':entry['url'],'headers':entry.get('headers') or None,
                'timeout':float(entry.get('timeout') or 30)}
    raise McpConfigError(f'不认识的传输类型 {kind}')
