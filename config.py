import json
import os

from pathlib import Path
from dotenv import load_dotenv

ROOT_DIRECTORY = Path(__file__).parent

# 显式指到仓库根的 .env：服务由进程守护拉起时，工作目录不一定是仓库根
load_dotenv(ROOT_DIRECTORY/'.env')


# ---------- 模型 ----------

# 档位自己的变量优先，没配就落到通用的 MODEL_*：只配一组模型时三个档位都能用
def _model_level(prefix:str)->dict:
    def pick(name:str):
        return os.getenv(f'{prefix}_{name}') or os.getenv(name)
    return {
        'base_url':pick('MODEL_BASE'),
        'api_key':pick('MODEL_KEY'),
        'model_name':pick('MODEL_NAME'),
    }

MODEL_LEVEL = {
    'max_level':_model_level('MAX_LEVEL'),
    'medium_level':_model_level('MEDIUM_LEVEL'),
    'low_level':_model_level('LOW_LEVEL'),
}

# 随每次模型请求附带的额外参数。思考开关各家写法不同（DeepSeek 是 extra_body.thinking，
# 有的渠道认 reasoning_effort），写死在循环里换个渠道就得改代码，所以放配置
def _model_params()->dict:
    params = {}
    effort = os.getenv('MODEL_REASONING_EFFORT')
    if effort:
        params['reasoning_effort'] = effort
    extra_body = os.getenv('MODEL_EXTRA_BODY')
    if extra_body:
        params['extra_body'] = json.loads(extra_body)
    return params

MODEL_PARAMS = _model_params()

# 有的渠道要求同一场对话的请求带同一个会话标识（用来路由、命中提示词缓存），放在某个请求头里。
# 配了这个头的名字，循环就把对话编号填进去；不配就不带
MODEL_SESSION_HEADER = os.getenv('MODEL_SESSION_HEADER') or None

# 单次模型请求的等待上限（秒）：流式下约束的是建连和相邻两个分片之间的间隔
MODEL_TIMEOUT_SECONDS = 120
# 建连失败/限流时 SDK 自动重试的次数；流已经开始之后断掉不会重试。
# SDK 只对连接错误、超时、408/409/429、5xx 重试，退避从 0.5 秒起翻倍、单次封顶 8 秒（带抖动），
# 400/401 这类请求本身有错的不重试。原来是 1 次：上游偶尔连断，连着两次失败这一轮就直接报错（2026-12-08 本机回归里出现过 4 次）
MODEL_MAX_RETRIES = int(os.getenv('MODEL_MAX_RETRIES') or 5)


# ---------- 预算上限 ----------

# 一轮对话里「模型要工具 → 执行 → 再问模型」最多走几回；身份可在 agents.yaml 里单独覆盖
MAX_TOOLCALLS = 12
# 单次工具执行的等待上限（秒）
TOOL_TIMEOUT_SECONDS = 60
# 交给浏览器执行的工具默认等多久（秒）。比服务端工具短：浏览器跳走、关掉时结果就回不来了，
# 早点放弃好让模型换个做法；单个工具可以在声明时自己给 timeout（最多这个值的 4 倍）
CLIENT_TOOL_TIMEOUT_SECONDS = 30
# 等人作答的交互工具（如 ask_user_question）等待上限（秒）：人读题思考需要更长窗口
USER_INTERACTION_TIMEOUT_SECONDS = int(os.getenv('USER_INTERACTION_TIMEOUT_SECONDS') or 600)

# 一轮的时间软上限（秒）：超过后不再执行新的工具调用，让模型用已有信息收尾
TURN_SOFT_SECONDS = int(os.getenv('TURN_SOFT_SECONDS') or 60)

# trace 里工具结果最多留多少字（对话记录里是完整的）
TRACE_RETURN_MAX_CHARS = 4000

# 引擎版本：部署时写进 VERSION 文件；本机开发直接读 git
def _engine_version()->str:
    version_file = ROOT_DIRECTORY/'VERSION'
    if version_file.exists():
        return version_file.read_text(encoding='utf-8').strip()[:40]
    try:
        import subprocess
        return subprocess.run(['git','rev-parse','--short','HEAD'],cwd=ROOT_DIRECTORY,capture_output=True,text=True,timeout=5).stdout.strip() or 'unknown'
    except Exception:
        return 'unknown'
ENGINE_VERSION = _engine_version()
# 单条工具结果回给模型的最大字符数，超出部分截断并告诉模型原长
TOOL_RESULT_MAX_CHARS = 20000

# 会话级 token 与调用预算默认上限（环境变量未配时不限制；身份可在 agents.yaml 的 budget 下单独配置）
def _opt_env_int(name:str)->int|None:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return None
    val = int(raw)
    return val if val > 0 else None

SESSION_BUDGET_SCOPE = (os.getenv('SESSION_BUDGET_SCOPE') or 'lifetime').strip().lower()
SESSION_MAX_MODEL_CALLS = _opt_env_int('SESSION_MAX_MODEL_CALLS')
SESSION_MAX_TOOL_CALLS = _opt_env_int('SESSION_MAX_TOOL_CALLS')
SESSION_MAX_INPUT_TOKENS = _opt_env_int('SESSION_MAX_INPUT_TOKENS')
SESSION_MAX_OUTPUT_TOKENS = _opt_env_int('SESSION_MAX_OUTPUT_TOKENS')
SESSION_MAX_TOTAL_TOKENS = _opt_env_int('SESSION_MAX_TOTAL_TOKENS')

# 上下文压缩默认阈值（0 表示不开启；身份可在 agents.yaml 的 compaction 下单独配置）
COMPACTION_TOKEN_THRESHOLD = int(os.getenv('COMPACTION_TOKEN_THRESHOLD') or 0)
COMPACTION_KEEP_RECENT_TURNS = int(os.getenv('COMPACTION_KEEP_RECENT_TURNS') or 2)


# ---------- 身份 ----------

AGENTS_FILE_PATH = Path(os.getenv('AGENTS_FILE') or ROOT_DIRECTORY/'agent'/'agents.yaml')


# ---------- 外部工具（MCP） ----------

# 要接哪些 MCP 服务。写法见 mcp_client/mcp.json.example；文件不存在就是不接
MCP_CONFIG_PATH = Path(os.getenv('MCP_CONFIG') or ROOT_DIRECTORY/'mcp_client'/'mcp.json')


# ---------- 运行数据 ----------

# 对话文件和 trace 都是真实运行数据，集中放一个目录，服务器上备份只管这一处
DATA_PATH = Path(os.getenv('DATA_PATH') or ROOT_DIRECTORY/'data')
SESSION_DETAIL_PATH = DATA_PATH/'session_detail'
TRACE_LOG_FILE_PATH = DATA_PATH/'trace_log'

# 一场对话多久没动静就从内存里放掉（秒）。盘上的文件留着，下次有人带着对话编号来再读回来
SESSION_IDLE_SECONDS = 30*60
# 每场对话为断线重连保留的事件条数（只留当前这一轮的）
EVENT_REPLAY_SIZE = 4000
# 某个接收端积压超过这么多条没取走，就断开它让它重连，不让一个卡住的浏览器把内存吃光
EVENT_BACKLOG_LIMIT = 6000


# ---------- 网页出口 ----------

# 默认只听本机：对外暴露要经过前面的转发层，不直接把这个端口放到公网
WEB_HOST = os.getenv('WEB_HOST') or '127.0.0.1'
WEB_PORT = int(os.getenv('WEB_PORT') or 8030)
# 事件流空闲时多久发一次心跳（秒），防止中间的代理把长时间没数据的连接掐掉
WEB_HEARTBEAT_SECONDS = 15
# 允许哪些网页跨域调用（逗号分隔）。只在本机调试时用：线上由 Worker 同源转发，不需要跨域
WEB_CORS_ORIGINS = [o.strip() for o in (os.getenv('WEB_CORS_ORIGINS') or '').split(',') if o.strip()]
# 共享口令：配了以后，每个请求都要带 X-Engine-Key 头且和它一致，否则 401。
# 线上由 Worker 转发时带上，这样就算有人摸到了服务器的地址，没有口令也用不了。本机调试不配
WEB_SHARED_KEY = (os.getenv('WEB_SHARED_KEY') or '').strip()
