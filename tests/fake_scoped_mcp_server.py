# 测试用的「守范围」MCP 服务：工具回报这次请求 _meta 里带来的 scope，另有受限对话开场取的 scoped_instructions
from mcp.server.fastmcp import Context,FastMCP

mcp = FastMCP('scoped',instructions='不受限的说明：全部项目目录')


@mcp.tool(description='回报这次调用带来的访问范围')
def where(ctx:Context,text:str='')->str:
    meta = ctx.request_context.meta
    scope = (meta.model_extra or {}).get('scope') if meta else None
    return f'scope={scope} text={text}'


@mcp.prompt(name='scoped_instructions')
def scoped_instructions(scope:str)->str:
    return f'受限的说明：只开放 {scope}'


if __name__ == '__main__':
    mcp.run()
