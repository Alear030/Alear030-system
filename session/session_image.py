# 用户消息里附带的图片，和浏览器工具结果里带回的图片（页面截图）。
#
# 落盘方式：图片本体存成对话自己目录下的文件，消息里只放一个引用（session-image:文件名），
# 对话文件和 trace 都不夹 base64——一张截图几百 KB，夹进去对话文件会胀得读不动。
# 发给模型的那一刻才按引用读文件、换成 data URL（OpenAI 格式的 image_url 内容块）；
# 文件被 30 天清理删掉以后，这张图换成一句「已过期」，对话照样能接着聊。
import base64
import binascii
import secrets
from pathlib import Path

MAX_IMAGES = 3
# 前端会先压成长边 1600 的 JPEG，一般两三百 KB；这里的上限只防异常大的东西
MAX_IMAGE_BYTES = 1_500_000
REF_PREFIX = 'session-image:'
EXPIRED_TEXT = '[这张图已过期，看不到了]'

# 只认这三种，按文件头核对，不信请求里报的类型
KINDS = {
    'image/jpeg':'jpg',
    'image/png':'png',
    'image/webp':'webp',
}
_EXT_MIME = {ext:mime for mime,ext in KINDS.items()}


def _sniff(data:bytes)->str|None:
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


# 请求里的 images：[{type, data(base64)}]。返回 (图片列表, 出错说明)，出错时图片列表为空
def parse_images(raw)->tuple[list[tuple[bytes,str]],str|None]:
    if raw is None:
        return [],None
    if not isinstance(raw,list):
        return [],'images 应该是数组'
    if len(raw) > MAX_IMAGES:
        return [],f'一条消息最多带 {MAX_IMAGES} 张图'
    images = []
    for item in raw:
        data = item.get('data') if isinstance(item,dict) else None
        if not isinstance(data,str) or not data:
            return [],'图片内容为空'
        # 粗查长度再解码：base64 每 4 个字符 3 个字节
        if len(data)*3//4 > MAX_IMAGE_BYTES+3:
            return [],'图片太大了'
        try:
            body = base64.b64decode(data,validate=True)
        except (binascii.Error,ValueError):
            return [],'图片内容不是 base64'
        if len(body) > MAX_IMAGE_BYTES:
            return [],'图片太大了'
        mime = _sniff(body)
        if not mime:
            return [],'只支持 JPEG、PNG、WEBP 图片'
        images.append((body,mime))
    return images,None


# 存成文件，返回引用。文件名带轮次和随机串：同一轮重发不会覆盖，也猜不出别的文件
def save_images(image_dir:Path,loop_round:int,images:list[tuple[bytes,str]])->list[str]:
    if not images:
        return []
    image_dir.mkdir(parents=True,exist_ok=True)
    refs = []
    for index,(body,mime) in enumerate(images,start=1):
        name = f'{loop_round}-{index}-{secrets.token_hex(4)}.{KINDS[mime]}'
        (image_dir/name).write_bytes(body)
        refs.append(REF_PREFIX+name)
    return refs


# 带图的用户消息：文字在前，图按顺序跟在后面
def user_content(text:str,refs:list[str]):
    if not refs:
        return text
    return [{'type':'text','text':text}]+[{'type':'image_url','image_url':{'url':ref}} for ref in refs]


# 工具结果带的图放进这句话后面，单独成一条消息
TOOL_IMAGE_TEXT = '（以下是工具返回的图片，不是使用者发的）'


# 工具消息的 images 字段是我们自己记的引用，模型接口不认。发送前摘下来，
# 放进紧跟这一批工具结果的一条消息里：不少渠道的 tool 消息只收文字，user 消息带图则都认。
# 必须等一批工具结果全部排完再放，插在中间会拆散「调用—结果」的配对
def _lift_tool_images(messages:list[dict])->list[dict]:
    if not any(m.get('role') == 'tool' and 'images' in m for m in messages):
        return messages
    out = []
    waiting = []
    for message in messages:
        if message.get('role') != 'tool' and waiting:
            out.append({'role':'user','content':user_content(TOOL_IMAGE_TEXT,waiting)})
            waiting = []
        if message.get('role') == 'tool' and 'images' in message:
            waiting.extend(message['images'] or [])
            message = {k:v for k,v in message.items() if k != 'images'}
        out.append(message)
    if waiting:
        out.append({'role':'user','content':user_content(TOOL_IMAGE_TEXT,waiting)})
    return out


# 引用 → data URL。只换图片块，其余原样；不改原列表（它就是对话本身）
def resolve_images(messages:list[dict],image_dir:Path)->list[dict]:
    messages = _lift_tool_images(messages)
    if not any(isinstance(m.get('content'),list) for m in messages):
        return messages
    out = []
    for message in messages:
        content = message.get('content')
        if not isinstance(content,list):
            out.append(message)
            continue
        parts = []
        for part in content:
            url = (part.get('image_url') or {}).get('url','') if part.get('type') == 'image_url' else ''
            if not url.startswith(REF_PREFIX):
                parts.append(part)
                continue
            name = url[len(REF_PREFIX):]
            path = image_dir/name
            mime = _EXT_MIME.get(path.suffix.lstrip('.'))
            # 文件名只能是本目录下的一个文件：引用来自对话文件，仍按不可信处理
            if not mime or Path(name).name != name or not path.is_file():
                parts.append({'type':'text','text':EXPIRED_TEXT})
                continue
            data = base64.b64encode(path.read_bytes()).decode('ascii')
            parts.append({'type':'image_url','image_url':{'url':f'data:{mime};base64,{data}'}})
        out.append({**message,'content':parts})
    return out


# 给日志、报表看的纯文字：图片记成「[图 N 张]」
def content_text(content)->str:
    if isinstance(content,str):
        return content
    if not isinstance(content,list):
        return ''
    text = ''.join(part.get('text','') for part in content if part.get('type') == 'text')
    count = sum(1 for part in content if part.get('type') == 'image_url')
    return text+(f' [图 {count} 张]' if count else '')
