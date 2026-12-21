"""Fixed, reviewed permission sets for independently paired applications."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from .bilibili import official_account, video_query, wants_navigation
from .desktop import close_request
from .local_code import requested_language


# This flag never appears in the registry or in a model's callable tools.
DEFAULTS = 'allow_common_defaults'
APPS = ('search_apps', 'launch_app')
WEB = ('web_search', 'web_extract', 'open_url')
COMMON = APPS + WEB
PROFILES = (
    dict(id='common', title='常用工具', tools=COMMON),
    dict(id='apps', title='查找与启动应用', tools=APPS),
    dict(id='web', title='网页工具', tools=WEB),
)
LABELS = {
    'search_apps': '查找应用', 'launch_app': '启动应用', 'open_url': '打开网址',
    'web_search': '网页搜索', 'web_extract': '读取网页',
    'close_app': '退出应用', 'run_host_code': '本机执行',
}
_OPEN = re.compile(
    r'^(?:请你?|麻烦|帮我|帮忙|给我|替我|现在|直接|再|遐蝶[，, ]*)*'
    r'(?:启动|打开|运行|调起|开启)(?:一下)?\s*(?:(?:我的?|在)?桌面(?:上)?的?)?\s*'
    r'(?P<name>[\w +#·（）().-]{1,64})(?:[。！!])?$')
_EXCLUDE = re.compile(
    r'不要|禁止|能否|怎么|如果|示例|然后|并且|并打|并运|并搜|或者|以及|同时|之后|帮我|'
    r'搜索|浏览器里|网页|网站|网址|官网|视频|最新|播放|B站|哔哩哔哩|文件|目录|资料|文档|'
    r'选区|上面|下面|刚才|当前|代码|脚本|命令|设置页面|下载|桌面$|^(?:它|这个|那个|应用|软件)$', re.I)


@dataclass(frozen=True)
class Intent:
    needs: tuple[str, ...]
    app: str = ''


def intent(prompt: str) -> Intent | None:
    """Only standalone user imperatives. No history, model input or document content."""
    if not prompt or len(prompt) > 1400 or not prompt.strip().isprintable():
        return None
    q = unicodedata.normalize('NFKC', prompt.strip())
    if re.search(r'不(?:要|许|用|允许)|禁止|别帮|不想|无需|假设|假如|举例|怎么|如何|为什么|能不能|能否|请问|[?？]$', q):
        return None
    if official_account(q) or video_query(q):
        return Intent(('web_search', 'open_url') if wants_navigation(q) else ('web_search',))
    if re.fullmatch(r'(?:请|麻烦|帮我|给我|直接|用默认浏览器)*(?:打开|访问)\s*https?://\S+', q, re.I):
        return Intent(('open_url',))
    if re.match(r'^(?:请|麻烦|帮我|给我)*(?:读取|总结|提取|概括|阅读).*https?://', q, re.I):
        return Intent(('web_extract',))
    if re.match(r'^(?:请|麻烦|帮我|给我)*(?:搜索|搜一下|查找)(?:我的?|本机|桌面|电脑上)?(?:应用|软件|程序).+',q):
        return Intent(('search_apps',))
    if re.search(r'本地|当前文档|文件夹|桌面|选区|本文|历史记录', q) and re.search(r'搜索|搜一下|查找|查一下', q):
        return None
    if re.match(r'^(?:请|麻烦|帮我|给我)*(?:联网搜索|上网查|网上搜|搜索|搜一下|查一下).+', q):
        return Intent(('web_search',))
    if close_request(q):
        return Intent(('close_app',))
    if requested_language(q):
        return Intent(('run_host_code',))
    q = re.sub(r'(?<=的)[“「"]([^"“”「」]+)[”」"]$', r'\1', q)
    found = _OPEN.fullmatch(q)
    if not found or _EXCLUDE.search(found['name']):
        return None
    name = found['name'].strip()
    if re.search(r'以及|并(?:发|打|启|运|调)|(?<=\w)和(?=\w)|还有|可以吗|好吗|能吗|[?？]|是否|(?:^| )and ', name, re.I):
        return None
    if not name or not any(c.isalnum() for c in name) or '..' in name or re.search(r'\.(?!exe$|lnk$)\w{2,}$', name, re.I):
        return None
    return Intent(('launch_app',), name)


@dataclass(frozen=True)
class Notice:
    reason: str
    tools: tuple[str, ...]
    message: str

    def public(self):
        return dict(reason=self.reason, tools=list(self.tools), page='#settings/clients')


def check(intent, grants, available, selected, lang):
    if not intent:
        return None
    for reason, names in (('permission_required', grants), ('unavailable', available), ('not_selected', selected)):
        missing = tuple(t for t in intent.needs if t not in names)
        if not missing:
            continue
        labels = '、'.join(LABELS[t] for t in missing)
        explain = {
            'permission_required': (f'当前应用尚未获得「{labels}」权限。请在 Hub 的「应用接入」确认授权，再重新发送这条请求。',
                                    'Grant the requested tool in Hub → Application access, then send the request again.'),
            'unavailable': (f'已授权「{labels}」，当前模式或运行环境暂不可用。请检查离线模式和工具状态。',
                            'The granted tool is unavailable in the current mode. Check offline mode and tool availability.'),
            'not_selected': (f'「{labels}」已授权，但本轮没有选用。请在本轮工具中选择它，或启用「本轮由中枢从已授权工具中选择」。',
                             'The tool is granted but was not selected for this turn. Select it or enable automatic tools.'),
        }
        msg = explain[reason][0 if lang == 'zh-CN' else 1]
        return Notice(reason, missing, msg if lang == 'zh-CN' else ', '.join(missing) + ' · ' + msg)
    return None
