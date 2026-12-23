# 测试用的 MCP 服务（stdio）：一个正常工具、一个会报错的工具、一个带结构化返回的工具
from mcp.server.fastmcp import FastMCP

mcp = FastMCP('fake',instructions='假服务的使用说明')


@mcp.tool(description='原样返回一段文字')
def echo(text:str)->str:
    return f'remote:{text}'


@mcp.tool(description='一定会报错')
def fail()->str:
    raise ValueError('远端炸了')


@mcp.tool(description='返回一个对象')
def info(project:str|None=None)->dict:
    return {'project':project,'items':[1,2]}


if __name__ == '__main__':
    mcp.run()
