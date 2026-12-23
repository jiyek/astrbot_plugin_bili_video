"""Bilibili public API client used by the video search plugin.

The module intentionally keeps all Bilibili-specific protocol details in one
place: WBI signing, search response normalization, play URL selection and
candidate ordering.  The plugin entry point only has to deal with user input
and with sending the resulting MP4.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
import urllib.parse
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
_LEGACY_SEARCH_URL = "https://api.bilibili.com/x/web-interface/search/type"
_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
_PLAYURL_URL = "https://api.bilibili.com/x/player/playurl"
_SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

_WBI_MIXIN_TABLE = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)

_BV_RE = re.compile(r"(?<![a-z0-9])BV[a-z0-9]{10}(?![a-z0-9])", re.I)
_URL_RE = re.compile(
    r"(?<![a-z0-9_./@:%-])(?:https?://)?(?:b23\.tv|(?:[a-z0-9-]+\.)*bilibili\.com)/"
    r"[a-z0-9._~:/?#\[\]@!$&()*+,;=%-]+",
    re.I | re.ASCII,
)
_LINK_TRAILING = ".,;!?)）】》”，。！？；："
_SHORT_LINK_REDIRECTS = 3
_TAG_RE = re.compile(r"<[^>]+>")
_WBI_CLEAN_RE = re.compile(r"[!'()*]")
_PLATFORM_NAME = (
    r"(?:(?<![a-z0-9_])(?:b\s*站|bilibili(?![a-z0-9_]))|哔哩哔哩)(?:[上里]的?|的)?"
)
_PLATFORM_RE = re.compile(_PLATFORM_NAME, re.I)
_BROWSE_RE = re.compile(r"刷|逛")
_CHAT_OR_ANALYSIS_RE = re.compile(
    r"自己看|日记|推荐|有什么好玩|聊|讨论|分析|最近看|(?:讲|说)了(?:什么|啥)"
)
_BROWSE_DELIVERY_RE = re.compile(
    r"(?:刷|逛)[^。！？!?\n]{0,40}(?:视频|短片|片段)[^。！？!?\n]{0,24}"
    r"(?:发我|发给我|发过来|传我|下载)",
    re.I,
)
_SEND_ACTION = r"(?:(?:发(?:送)?|传)(?:过来|给我|我|来|出来)|搬过来)(?!的)"
_FILE_FORMAT = r"(?:(?<![a-z0-9_])MP4(?![a-z0-9_])(?:文件)?|视频文件|原片)"
_VIDEO_TARGET_RE = re.compile(
    rf"{_FILE_FORMAT}|视频|鬼畜|短片|片段|投稿|纪录片|(?<![a-z0-9])MV(?![a-z0-9])", re.I
)
_DOWNLOAD_VERB = (
    r"下载(?!\s*(?:过(?!来)|了|的|吗|么|按钮|教程|指南|方法|功能|不了|失败|速度|"
    r"(?:链接|地址|网址)(?![里中])))(?:下来|过来)?"
)
_DOWNLOAD_ACTION = (
    rf"(?:(?:下下来|{_DOWNLOAD_VERB}|保存(?!了|过|的))(?:\s*[成为]\s*{_FILE_FORMAT})?"
    rf"|转成\s*(?:{_FILE_FORMAT}|视频))"
)
_SEND_VIDEO = (
    rf"(?:发(?:送)?|传)(?:(?:给)?我)?\s*"
    rf"(?:(?:一?[个条段份]|[这那][个条段份])[^。！？!?\n，,]{{0,64}}?)?"
    rf"(?:{_FILE_FORMAT}|视频)"
)
_FILE_DELIVERY = (
    rf"{_FILE_FORMAT}(?:\s*形式)?\s*(?:给我(?!\s*(?:解释|讲解|看看))|发一下)"
)
_DELIVERY_ACTION = (
    rf"(?:{_DOWNLOAD_ACTION}|{_SEND_ACTION}|{_SEND_VIDEO}|{_FILE_DELIVERY})"
)
_NATURAL_VIDEO_RE = re.compile(_DELIVERY_ACTION, re.I)
_NO_DELIVERY_RE = re.compile(
    r"(?:(?:(?:不是|没(?:有)?)(?:让|叫|要求|请)(?:过)?(?:你)?|"
    r"没(?:有)?(?:说要|打算|计划|想要)|还没(?:有)?|"
    r"别让我|先别|先不|暂不|不要|不用|不必|无需|请勿|勿|不许|禁止|不需要|不想|不准|"
    r"不(?:希望|打算|允许|愿意)|(?<!能)不能|"
    r"(?<!可)不可以|如何|怎么|为什么|为啥|为何|哪里|在哪(?:里|儿)?)[^。！？!?\n；;]{0,24}?"
    r"|(?:(?<!特)别|不)\s*(?:(?:再|先|直接|立刻|马上|现在|给我|帮我|替我|"
    r"急着|着急|忙着|这么|那么|随便|偷偷|私自|乱)\s*){0,4})"
    r"(?:[把将][^。！？!?\n；;]{0,80}?)?"
    rf"(?:{_DELIVERY_ACTION}|下(?=$|[\s，,。！？!?；;]))",
    re.I,
)
_SELF_DOWNLOAD_RE = re.compile(
    r"(?:^|[，,。！？!?\s])(?:(?:我|自己|本人)\s*)?"
    r"(?:正|正在|正准备|正打算|马上要|将要|想自己|想要自己|要自己)"
    r"\s*(?:自己|亲自)?\s*(?:去)?\s*(?:下载|保存)|"
    r"(?:^|[，,。！？!?\s])(?:我|自己|本人)\s*(?:准备|打算|计划|在|这就|先)\s*"
    r"(?:自己|亲自)?\s*(?:去)?\s*(?:下载|保存)",
    re.I,
)
_DOWNLOAD_STATE_RE = re.compile(
    r"下载(?:完了|好了|中|完成|到一半|到\d+%|进行中)",
    re.I,
)
_NON_DELIVERY_NEGATION_CLAUSE_RE = re.compile(
    r"(?:(?:不用|不需要|不必|无需|不要|别)(?:再)?\s*"
    r"(?:(?:解释|介绍|说明|找|搜|问|回答|废话|打字|"
    r"这个|那个|这条|那条|视频|图片|表情)[^，,。！？!?\n；;]{0,16}"
    r"|(?:说|讲)(?![^，,。！？!?\n；;]{0,16}(?:下载|保存|不能|不要|别|不许|禁止))"
    r"[^，,。！？!?\n；;]{0,16})"
    r"|(?:这个|那个|这条|那条)\s*(?:不要|不用|别)"
    r"|(?:你|您)?(?:从)?哪里[^，,。！？!?\n；;]{0,12}"
    r"|(?:怎么|为什么|为啥)(?![^，,。！？!?\n；;]{0,12}(?:下载|保存|不能|不要|别|不许|禁止))"
    r"[^，,。！？!?\n；;]{0,12})"
    r"[，,]\s*(?=(?:直接|就|然后|再|帮我|请|麻烦|给我|把|将|发|下载|传))",
    re.I,
)
_CHANGED_MIND_RE = re.compile(
    r"(?:刚才|刚刚|之前|原先|本来|上次|前面)"
    r"[^，,。！？!?\n；;]{0,20}?"
    r"(?:不用|不要|别|不下|算了|拒绝)"
    r"[^，,。！？!?\n；;]{0,16}?"
    r"[，,]\s*"
    r"(?=(?:现在|那现在|不过|但|但是|可是?|还是|改(?:主意|成)|重新|又|"
    r"帮我|请|麻烦|直接|那就|把|将))",
    re.I,
)
_DOWNLOAD_SUPPORT_RE = re.compile(
    r"(?:无法\s*(?:下载|保存)|(?:下载|保存)[^。！？!?\n，,；;]{0,48}?(?:"
    r"不(?:了|下(?:来|去)|动|成功)|失败|报错|出错|卡住|没有权限|"
    r"(?:太|很|有点)(?:慢|卡)(?=\s*(?:$|[了嘛吗么呢吧？?，,。]|怎么))|"
    r"到(?:哪(?:里|儿)?|什么位置)|进度|怎么样|如何了|顺利(?:吗|么)?|"
    r"(?:完成|成功|完|好)(?:了)?(?:吗|么|没(?:有)?|[？?])|"
    r"干嘛|有(?:什么|啥)用|(?:会被封号|合法|安全)(?:吗|么)|"
    r"(?:是否|会不会|要不要|需不需要|要|需要|必须|要求|提示(?:先)?)"
    r"\s*(?:登录|登陆|大?会员|付费|花钱|钱(?:吗|么))|"
    r"(?:收费|限速|限次|花钱)(?:吗|么|不)))"
)
_SELF_SHARING_RE = re.compile(
    r"(?<![给帮请让叫替为])我\s*"
    r"(?:(?:先|再|就|也|刚(?:才|刚)?|已经|想要?|会|来|给你|帮你|替你|稍后|待会儿?)\s*){0,4}"
    r"(?:[把将][^。！？!?\n，,；;]{0,80}?)?"
    r"(?:发送|发(?!送)|传)(?!\s*(?:给我|我))",
    re.I,
)
_OTHER_FILE_FORMAT = r"(?<![a-z0-9_])(?:mp3|wav|flac|aac|ogg|srt|ass|vtt|lrc|png|jpe?g|webp|xml|txt)(?![a-z0-9_])"
_OTHER_FORMAT_ACTION = (
    rf"(?:转(?:换)?[成为]|导出[成为]?|另存为|保存[成为])\s*"
    rf"(?:{_OTHER_FILE_FORMAT}|(?:纯)?文本(?=\s*(?:$|[。！？!?，,；;\n]|再|发|传|给我)))"
)
_TEXT_TARGET = (
    r"(?:链接|网址|地址|URL|标题|简介|摘要|字幕(?:文件|文本)?|弹幕(?:\s*XML)?(?:文件)?|评论|"
    r"封面(?:原图|高清图|大图|图(?:片)?)?|图片|截图|音频(?:轨道?|文件)?|歌词|"
    rf"文字(?:说明|稿|版)?|纯?文本|文案|文档|笔记|代码|客户端|安装包|{_OTHER_FILE_FORMAT})"
)
_TEXT_HANDLING = (
    r"(?:提取|复制|导出|整理好?)(?:出来|一下)?"
    rf"(?=\s*(?:$|[。！？!?，,；;\n吧呢啊啦成为后再]|然后|给我|发|传|{_OTHER_FILE_FORMAT}))"
)
_TEXT_DELIVERY_RE = re.compile(
    rf"{_OTHER_FORMAT_ACTION}|"
    rf"(?:{_DOWNLOAD_ACTION}|{_SEND_ACTION}|发(?:送|一下)?|分享|转发|贴|给我)"
    rf"[^。！？!?\n，,；;]{{0,80}}?{_TEXT_TARGET}"
    r"(?=\s*(?:$|[。！？!?，,；;\n吧呢啊啦]|到|给我|发|传|下来|了|"
    rf"就(?:行|好|够|可以)|即可|可以(?:吗|么|不)|{_OTHER_FILE_FORMAT}))"
    rf"|{_TEXT_TARGET}[\s，,]*"
    r"(?:(?:单独|额外|另(?:外|行)?|也|就|只(?:要|用)?|请|帮我|直接|可以|先|再|都|各|一起|分别)\s*){0,4}"
    rf"(?:{_DOWNLOAD_ACTION}|{_SEND_ACTION}|{_TEXT_HANDLING}|给我|发一下)",
    re.I,
)
_TEXT_TARGET_RE = re.compile(_TEXT_TARGET, re.I)
_TEXT_DELIVERY_ACTION_RE = re.compile(_DELIVERY_ACTION, re.I)
_TEXT_HANDLING_ACTION_RE = re.compile(
    rf"(?:{_TEXT_HANDLING}|翻译|裁(?:成|剪|切)?|裁剪|总结|整理|分开|"
    r"转(?:换|成|为)|另存为|压缩|识别|转录|润色|改写|概括|解读|打包|提取|导出|复制|分析)",
    re.I,
)
_REQUEST_PREFIX = (
    r"(?:(?:请|麻烦|帮我|帮忙|给我|我想|我要|能不能|可以)\s*)*"
    rf"(?:搜索|搜一下|搜|查找|找一下|找|{_SEND_ACTION}|发送|发一下|发一?[个条段份]|"
    r"来一个|来个|来点|我想看|我要看|想看|要看|给我看|看这个|看一下|看看)\s*"
)
_REQUEST_PREFIX_RE = re.compile(rf"^{_REQUEST_PREFIX}", re.I)
_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:请|麻烦|帮我|帮忙|给我|我想|我要|能不能|可以)\s*)+"
)
_LEADING_FILLER_RE = re.compile(r"^(?:关于|有关|一些|点|个)\s*")
_LEADING_DOWNLOAD_RE = re.compile(rf"^{_DOWNLOAD_ACTION}(?:一下)?\s*", re.I)
_TRAILING_VIDEO_RE = re.compile(r"\s*的?视频\s*$")
_TRAILING_REQUEST_RE = re.compile(
    rf"(?:(?:然后|并且?|再)\s*)?(?:{_SEND_ACTION}|发一下|给我看|看看)(?:一下|吧)?\s*$",
    re.I,
)
_TRAILING_DOWNLOAD_RE = re.compile(
    rf"(?:(?:然后|并且?|再)\s*)?(?:{_DOWNLOAD_ACTION}|(?:作为|当作|以)?\s*{_FILE_FORMAT})(?:一下|吧)?\s*$",
    re.I,
)
_QUERY_PRONOUN_RE = re.compile(
    r"^(?:(?:这个|那个|这条|那条|这段|那段|这|那|它|视频|短片|片段|"
    r"刚才|把|将|发我|给我|传我|一下|的|吧|呢|啊|呀)+)$",
    re.I,
)

_QUALITY_LABELS = {
    16: "360P",
    32: "480P",
    64: "720P",
    80: "1080P",
    112: "1080P+",
    116: "1080P60",
    120: "4K",
    125: "HDR",
    126: "杜比视界",
    127: "8K",
}
_QUALITY_HEIGHTS = {
    16: 360,
    32: 480,
    64: 720,
    80: 1080,
    112: 1080,
    116: 1080,
    120: 2160,
    125: 2160,
    126: 2160,
    127: 4320,
}
_CODEC_NAMES = {7: "H.264", 12: "H.265", 13: "AV1"}


_ERROR_MESSAGES = {
    "access": "B 站限制了这个视频的访问，请检查登录、地区或视频权限。",
    "cdn": "暂时无法从视频服务器下载，请稍后重试。",
    "ffmpeg": "这个视频需要 ffmpeg 封装，请安装 ffmpeg 或配置 ffmpeg_path。",
    "format": "这个视频暂时没有可播放的 MP4 视频流。",
    "identity": "暂时无法初始化 B 站访客身份，请检查网络或配置 buvid3。",
    "link": "无法解析该 B 站链接，请直接提供 BV 号或 B 站视频链接。",
    "mux": "视频封装失败，请稍后重试或换个视频。",
    "network": "暂时无法连接 B 站，请检查网络或代理设置后重试。",
    "quality": "可用画质都超过当前高度上限，可以调高 max_height。",
    "rate_limit": "B 站暂时限制了请求频率，请稍后重试。",
    "request": "B 站暂时无法处理这个请求，请稍后重试。",
    "send": "视频已准备好，当前平台发送失败。可以打开 B 站链接观看。",
    "size": "视频超过文件大小上限，请换个短视频或降低画质。",
    "storage": "保存视频失败，请检查插件数据目录权限及磁盘剩余空间。",
    "timeout": "视频请求超时，请稍后重试或换个短视频。",
}


class BiliError(RuntimeError):
    """Carry a fixed error category and an optional numeric status for diagnostics."""

    def __init__(self, kind: str, *, status: int | None = None):
        self.kind = kind if kind in _ERROR_MESSAGES else "request"
        self.status = (
            status if type(status) is int and -10000 <= status <= 599 else None
        )
        super().__init__(_ERROR_MESSAGES[self.kind])


def describe_error(error: Exception) -> tuple[str, str]:
    """Classify an error using only fixed text safe for users and logs.

    Args:
        error: Exception raised while preparing or delivering a video.

    Returns:
        A short diagnostic label and a friendly user-facing message.
    """
    status = None
    if isinstance(error, BiliError):
        kind, status = error.kind, error.status
    elif isinstance(error, (TimeoutError, httpx.TimeoutException)):
        kind = "timeout"
    elif isinstance(error, (httpx.HTTPError, httpx.InvalidURL)):
        kind = "network"
    elif isinstance(error, OSError):
        kind = "storage"
    else:
        kind = "request"
    return (kind if status is None else f"{kind} ({status})", _ERROR_MESSAGES[kind])


@dataclass(slots=True)
class SearchItem:
    """One normalized video search result."""

    bvid: str
    title: str
    author: str
    duration: int
    play: int
    pubdate: int
    description: str
    tag: str
    pic: str
    search_rank: int
    confidence: float = 0.0

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"


@dataclass(slots=True)
class VideoDetail:
    """The subset of /x/web-interface/view used by this plugin."""

    bvid: str
    aid: int
    cid: int
    title: str
    author: str
    duration: int
    description: str
    cover: str
    pubdate: int
    page_count: int

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"


@dataclass(slots=True)
class MediaCandidate:
    """A downloadable video source.

    ``needs_merge`` is true when Bilibili returned separate DASH video and
    audio streams.  Progressive MP4 sources already contain both tracks.
    """

    video_url: str
    video_backups: list[str]
    audio_url: str | None
    audio_backups: list[str]
    height: int
    quality: str
    codec: str
    estimated_bytes: int
    needs_merge: bool
    duration: int

    @property
    def source_label(self) -> str:
        if self.needs_merge:
            return "DASH 音视频合并"
        return "B站渐进式 MP4"


def clean_text(value: Any) -> str:
    """Strip Bilibili's search highlight tags and HTML entities."""

    return html.unescape(_TAG_RE.sub("", str(value or ""))).strip()


def parse_duration(value: Any) -> int:
    """Convert ``MM:SS``/``HH:MM:SS``/numeric durations to seconds."""

    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + int(float(part))
        return max(0, seconds)
    except (TypeError, ValueError):
        return 0


def human_duration(seconds: int) -> str:
    """Format seconds as ``MM:SS`` or ``HH:MM:SS``."""

    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def human_size(num_bytes: int) -> str:
    """Format a byte count for display."""

    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def extract_bvid(text: str) -> str | None:
    """Return a BV id embedded in text, if present."""

    match = _BV_RE.search(text or "")
    return f"BV{match[0][2:]}" if match else None


def _requests_nonvideo_delivery(text: str) -> bool:
    """Check whether the requested final object is text or a cover image.

    A message can mention ``视频`` while asking for its subtitles, cover,
    description, comments or link.  Those requests must reach the main model
    instead of starting an MP4 download.  A video noun that follows a handling
    verb (``字幕提取教程视频``) or precedes the delivery verb (``带字幕的视频发我``)
    keeps the video itself as the final object.

    Args:
        text: Message text with URLs removed.

    Returns:
        Whether a non-video target is the object the user wants delivered.
    """
    for target in _TEXT_TARGET_RE.finditer(text):
        # Only the clause that owns the target can turn it into the requested
        # object; a later "帮我下载这个B站视频" is an independent request.
        tail = re.split(r"[，,。！？!?\n；;]", text[target.end() :], maxsplit=1)[0]
        if not tail:
            continue
        deliveries = list(_TEXT_DELIVERY_ACTION_RE.finditer(tail))
        handlings = list(_TEXT_HANDLING_ACTION_RE.finditer(tail))
        video = _VIDEO_TARGET_RE.search(tail)
        if video is not None:
            if deliveries and video.start() < deliveries[-1].start():
                continue
            if (
                not deliveries
                and handlings
                and video.start() > handlings[-1].start()
            ):
                continue
        if deliveries or handlings:
            return True
    return False


def _download_state_statement(text: str) -> bool:
    """Check for a finished or ongoing download statement rather than a request.

    ``B站视频下载完了`` reports state; ``下载完成后把 MP4 发给我`` still asks
    for delivery.  A state marker only suppresses the intent when no delivery
    action follows it.

    Args:
        text: Message text with URLs removed.

    Returns:
        Whether the message is a download state report without a delivery ask.
    """
    for match in _DOWNLOAD_STATE_RE.finditer(text):
        if not _NATURAL_VIDEO_RE.search(text[match.end() :]):
            return True
    return False


def has_video_delivery_intent(text: str) -> bool:
    """Check for user authorization to send a video file, including contextual requests.

    Args:
        text: The user's message, independent of any model-supplied search target.

    Returns:
        Whether the user requested file delivery. The platform or video can come
        from context when this check is used by the tool.
    """
    words = _CHANGED_MIND_RE.sub(" ", _URL_RE.sub(" ", text))
    words = _NON_DELIVERY_NEGATION_CLAUSE_RE.sub(" ", words)
    browse = _BROWSE_RE.search(words)
    if (
        _NO_DELIVERY_RE.search(words)
        or _SELF_DOWNLOAD_RE.search(words)
        or _download_state_statement(words)
        or _DOWNLOAD_SUPPORT_RE.search(words)
        or _requests_nonvideo_delivery(words)
        or _CHAT_OR_ANALYSIS_RE.search(words)
        or (browse and not _BROWSE_DELIVERY_RE.search(words))
        or _TEXT_DELIVERY_RE.search(words)
    ):
        return False
    return bool(
        # A sharing clause can set the target for a separate, explicit request.
        _NATURAL_VIDEO_RE.search(_SELF_SHARING_RE.sub(" ", words))
        and (
            _VIDEO_TARGET_RE.search(words)
            or _BV_RE.search(text)
            or _URL_RE.search(text)
        )
    )


def is_video_request(text: str, *, auto_download_bare_link: bool = False) -> bool:
    """Match a standalone Bilibili download request during wake checking.

    Args:
        text: The incoming message.
        auto_download_bare_link: Opt in to downloading a lone Bilibili link or BV id.

    Returns:
        Whether the front-end handler should intercept this message.
    """
    text = text.strip().rstrip(_LINK_TRAILING)
    if _BV_RE.fullmatch(text) or _URL_RE.fullmatch(text):
        return auto_download_bare_link
    has_reference = bool(_URL_RE.search(text) or _BV_RE.search(text))
    words = _URL_RE.sub(" ", text)
    return bool(
        (has_reference or _PLATFORM_RE.search(words)) and has_video_delivery_intent(text)
    )


def clean_query(text: str) -> str:
    """Remove common conversational fillers from a search request."""

    query = (text or "").strip().strip("\"'“”‘’")
    prefix = re.compile(
        r"^(?:帮我|请|麻烦|给我|我想|我要|想看|想听|想找|找个|找一下|"
        r"搜一下|搜索|搜个|搜|查一下|查查|看看|来一个|来个|"
        r"b站上|b站|bilibili上|bilibili)[\s:：,，]*",
        re.IGNORECASE,
    )
    suffix = re.compile(r"\s*(?:的视频|视频)$", re.IGNORECASE)
    for _ in range(3):
        previous = query
        query = prefix.sub("", query).strip(" :：,，。;；-")
        query = suffix.sub("", query).strip(" :：,，。;；-")
        if query == previous:
            break
    return query or (text or "").strip()


def extract_search_query(text: str) -> str:
    """Turn a natural-language request into a clean Bilibili search query.

    Examples:
        "搜索b站上关于猫咪的搞笑视频发过来" -> "猫咪的搞笑"
        "帮我找一下B站上猫咪的视频" -> "猫咪"
    """

    query = str(text or "").strip()
    if not query:
        return ""
    query = _URL_RE.sub(" ", query)
    query = _BV_RE.sub(" ", query)
    query, platforms = _PLATFORM_RE.subn(" ", query)
    query = _REQUEST_PREFIX_RE.sub("", query.strip())
    query = _POLITE_PREFIX_RE.sub("", query)
    if platforms:
        query = query.removeprefix("把").lstrip()
        query = _LEADING_DOWNLOAD_RE.sub("", query)
    query = _LEADING_FILLER_RE.sub("", query)
    query = query.strip(" 的,，。;；:：!?！？")
    for _ in range(3):
        previous = query
        query = _TRAILING_REQUEST_RE.sub("", query)
        if platforms:
            query = _TRAILING_DOWNLOAD_RE.sub("", query)
        query = _TRAILING_VIDEO_RE.sub("", query).strip(" 的,，。;；:：!?！？")
        if query == previous:
            break
    if _QUERY_PRONOUN_RE.fullmatch(query):
        # "这个/那个/把" identifies a video from context, not a search keyword.
        return ""
    return query


def _normalize_for_match(text: str) -> str:
    """Lowercase and remove punctuation/whitespace for fuzzy matching."""

    text = clean_text(text).casefold()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _query_terms(query: str) -> list[str]:
    """Split a Chinese query into meaningful terms without a tokenizer.

    Bilibili searches such as "蓝猫的鬼畜" should reward a title containing
    both "蓝猫" and "鬼畜" even when the title orders them differently.
    """

    parts = re.split(r"[的得地了着过吗呢吧啊呀哦和与及、,，。；;/\s]+", query)
    terms = [_normalize_for_match(part) for part in parts]
    terms = [term for term in terms if len(term) >= 2]
    if not terms:
        normalized = _normalize_for_match(query)
        return [normalized] if normalized else []
    return list(dict.fromkeys(terms))


def _text_match_core(query: str, target: str) -> float:
    """Score two already-normalized strings."""

    if not query or not target:
        return 0.0
    if query == target or query in target:
        return 1.0
    query_grams = _bigrams(query)
    target_grams = _bigrams(target)
    coverage = len(query_grams & target_grams) / max(1, len(query_grams))
    # SequenceMatcher is useful for short titles, while bigram coverage handles
    # Chinese titles where a long title contains the requested phrase.
    similarity = SequenceMatcher(None, query, target).ratio()
    return min(1.0, 0.7 * coverage + 0.3 * similarity)


def _search_variants(keyword: str) -> list[str]:
    """Generate extra Bilibili queries for the common "鬼畜" title pattern.

    Bilibili's search endpoint sometimes ignores "鬼畜" for queries like
    "蓝猫的鬼畜", while the exact title "最终鬼畜蓝猫" is indexed.  A second
    query finds that canonical title and lets the local ranker compare it with
    the original results.
    """

    keyword = (keyword or "").strip()
    if not keyword:
        return []
    variants = [keyword]
    terms = _query_terms(keyword)
    subject = ""
    if "鬼畜" in terms:
        subject = "".join(term for term in terms if term != "鬼畜")
    elif keyword.endswith("鬼畜") and len(keyword) > 2:
        subject = keyword[:-2]
    elif keyword.startswith("鬼畜") and len(keyword) > 2:
        subject = keyword[2:]
    if subject:
        variants.append(f"最终鬼畜{subject}")
        variants.append(f"{subject}鬼畜")
    return list(dict.fromkeys(variants))


def _text_match(query: str, target: str) -> float:
    """Return a 0..1 relevance score for one text field."""

    query_norm = _normalize_for_match(query)
    target_norm = _normalize_for_match(target)
    if not query_norm or not target_norm:
        return 0.0

    score = _text_match_core(query_norm, target_norm)
    terms = _query_terms(query)
    if len(terms) > 1:
        token_score = sum(_text_match_core(term, target_norm) for term in terms) / len(
            terms
        )
        score = max(score, 0.95 * token_score)
    return score


def rank_results(query: str, results: list[SearchItem]) -> list[SearchItem]:
    """Score search results and return the most relevant first.

    Bilibili already returns a useful relevance order, so the first result gets
    a small prior.  The remaining score is lexical: title is the strongest
    signal, then description/tags, uploader and popularity.  An exact title or
    exact phrase match receives a clear bonus.
    """

    if not results:
        return []

    normalized_query = _normalize_for_match(query)
    count = len(results)
    for item in results:
        title_score = _text_match(query, item.title)
        extra_score = _text_match(query, f"{item.description} {item.tag}")
        author_score = _text_match(query, item.author)
        prior = 1.0 - 0.5 * (item.search_rank / max(1, count - 1))
        popularity = min(1.0, max(0.0, (item.play + 1) ** 0.5 / 10000))
        exact = bool(
            normalized_query and normalized_query in _normalize_for_match(item.title)
        )
        score = (
            0.55 * title_score
            + 0.12 * extra_score
            + 0.08 * author_score
            + 0.10 * prior
            + 0.10 * popularity
            + (0.15 if exact else 0.0)
        )
        item.confidence = max(0.0, min(0.99, score))

    return sorted(results, key=lambda item: item.confidence, reverse=True)


def _first_url(data: dict[str, Any]) -> str:
    return str(data.get("baseUrl") or data.get("base_url") or "")


def _backup_urls(data: dict[str, Any]) -> list[str]:
    values = data.get("backupUrl") or data.get("backup_url") or []
    if isinstance(values, str):
        values = [values]
    return [str(value) for value in values if value]


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class BiliClient:
    """Small async client for the anonymous Bilibili web API."""

    def __init__(
        self,
        *,
        sessdata: str = "",
        buvid3: str = "",
        proxy: str = "",
        timeout: float = 25.0,
    ) -> None:
        self._sessdata = self._clean_cookie_value(sessdata, "SESSDATA")
        self._buvid3 = self._clean_cookie_value(buvid3, "buvid3")
        self._identity_ready = False
        self._identity_lock = asyncio.Lock()
        self._wbi_mixin = ""
        self._wbi_expires = 0.0
        self._timeout = httpx.Timeout(timeout, connect=min(15.0, timeout))
        self._proxy = proxy or None
        self._shortlink_client: httpx.AsyncClient | None = None
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                "Referer": "https://www.bilibili.com/",
            },
            timeout=self._timeout,
            follow_redirects=True,
            proxy=self._proxy,
        )
        if self._sessdata:
            self._set_cookie("SESSDATA", self._sessdata)
        if self._buvid3:
            self._set_cookie("buvid3", self._buvid3)

    @property
    def http(self) -> httpx.AsyncClient:
        """Expose the underlying client for stream downloads."""

        return self._client

    async def __aenter__(self) -> BiliClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        finally:
            if self._shortlink_client is not None:
                await self._shortlink_client.aclose()

    @staticmethod
    def _clean_cookie_value(value: str, name: str) -> str:
        value = str(value or "").strip()
        if value.lower().startswith(f"{name.lower()}="):
            value = value.split("=", 1)[1].strip()
        return value.split(";", 1)[0].strip()

    def _set_cookie(self, name: str, value: str) -> None:
        if value:
            self._client.cookies.set(name, value, domain=".bilibili.com")

    async def _request_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        referer: str = "https://www.bilibili.com/",
        allowed_codes: tuple[int, ...] = (0,),
    ) -> dict[str, Any]:
        try:
            response = await self._client.get(
                url,
                params=params,
                headers={"Referer": referer},
            )
        except httpx.TimeoutException:
            raise BiliError("timeout") from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise BiliError("network") from None

        if response.status_code != 200:
            status = response.status_code
            kind = (
                "rate_limit"
                if status in {412, 429}
                else "access"
                if status in {401, 403, 404}
                else "request"
            )
            raise BiliError(kind, status=status)
        try:
            payload = response.json()
        except ValueError:
            raise BiliError("request") from None
        if not isinstance(payload, dict):
            raise BiliError("request")

        code = _as_int(payload.get("code"))
        if code not in allowed_codes:
            kind = (
                "rate_limit"
                if code in {-412, -352, -509}
                else "access"
                if code in {-101, -403, -404}
                else "request"
            )
            raise BiliError(kind, status=code)
        return payload

    async def _ensure_identity(self) -> None:
        if self._identity_ready:
            return
        try:
            payload = await self._request_json(
                _SPI_URL,
                referer="https://www.bilibili.com/",
            )
        except BiliError:
            if self._buvid3:
                self._set_cookie("buvid3", self._buvid3)
                self._identity_ready = True
                return
            raise BiliError("identity") from None

        data = payload.get("data") or {}
        buvid3 = str(data.get("b_3") or "").strip()
        buvid4 = str(data.get("b_4") or "").strip()
        if buvid3:
            self._buvid3 = buvid3
            self._set_cookie("buvid3", buvid3)
        if buvid4:
            self._set_cookie("buvid4", buvid4)
        if not buvid3 and not self._buvid3:
            raise BiliError("identity")
        self._identity_ready = True

    async def _refresh_identity(self) -> None:
        async with self._identity_lock:
            for name in ("buvid3", "buvid4"):
                try:
                    self._client.cookies.delete(name, domain=".bilibili.com")
                except KeyError:
                    pass
            self._identity_ready = False
            self._wbi_mixin = ""
            self._wbi_expires = 0.0
            await self._ensure_identity()

    async def _get_wbi_mixin(self) -> str:
        async with self._identity_lock:
            now = time.monotonic()
            if self._wbi_mixin and now < self._wbi_expires:
                return self._wbi_mixin

            await self._ensure_identity()
            payload = await self._request_json(
                _NAV_URL,
                referer="https://www.bilibili.com/",
                allowed_codes=(0, -101),
            )
            data = payload.get("data") or {}
            wbi_img = data.get("wbi_img") or {}
            img_url = str(wbi_img.get("img_url") or "")
            sub_url = str(wbi_img.get("sub_url") or "")
            img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
            raw = img_key + sub_key
            if not img_key or not sub_key or len(raw) < 64:
                raise BiliError("request")
            self._wbi_mixin = "".join(raw[index] for index in _WBI_MIXIN_TABLE)[:32]
            self._wbi_expires = now + 6 * 3600
            return self._wbi_mixin

    @staticmethod
    def _sign_wbi(params: dict[str, Any], mixin: str) -> str:
        timestamp = int(time.time())
        values = {
            str(key): _WBI_CLEAN_RE.sub("", str(value))
            for key, value in params.items()
            if value is not None
        }
        values["wts"] = str(timestamp)
        query = "&".join(
            f"{urllib.parse.quote(key, safe='')}="
            f"{urllib.parse.quote(values[key], safe='')}"
            for key in sorted(values)
        )
        digest = hashlib.md5(f"{query}{mixin}".encode()).hexdigest()
        return f"{query}&w_rid={digest}"

    @staticmethod
    def _parse_search_payload(payload: dict[str, Any]) -> list[SearchItem]:
        data = payload.get("data") or {}
        raw_items = data.get("result") or data.get("results") or []
        if isinstance(raw_items, dict):
            raw_items = raw_items.get("result") or raw_items.get("data") or []
        if not isinstance(raw_items, list):
            return []

        results: list[SearchItem] = []
        seen: set[str] = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            raw_bvid = str(raw.get("bvid") or "").strip()
            bvid = extract_bvid(raw_bvid) if _BV_RE.fullmatch(raw_bvid) else None
            if not bvid or bvid in seen:
                continue
            title = clean_text(raw.get("title"))
            if not title:
                continue
            seen.add(bvid)
            pic = str(raw.get("pic") or "")
            if pic.startswith("//"):
                pic = f"https:{pic}"
            results.append(
                SearchItem(
                    bvid=bvid,
                    title=title,
                    author=clean_text(raw.get("author")),
                    duration=parse_duration(raw.get("duration")),
                    play=max(0, _as_int(raw.get("play"))),
                    pubdate=max(0, _as_int(raw.get("pubdate"))),
                    description=clean_text(raw.get("description")),
                    tag=clean_text(raw.get("tag")),
                    pic=pic,
                    search_rank=len(results),
                )
            )
        return results

    async def search(self, keyword: str, page: int = 1) -> list[SearchItem]:
        """Search videos and return normalized results in Bilibili order."""

        keyword = (keyword or "").strip()
        if not keyword:
            return []
        for attempt in range(2):
            try:
                mixin = await self._get_wbi_mixin()
                query = self._sign_wbi(
                    {"search_type": "video", "keyword": keyword, "page": page},
                    mixin,
                )
                payload = await self._request_json(
                    f"{_SEARCH_URL}?{query}",
                    referer="https://search.bilibili.com/",
                )
                # A successful empty search is not a transport failure. Let
                # callers try variants or show the normal no-results message.
                return self._parse_search_payload(payload)
            except BiliError:
                if attempt == 0:
                    try:
                        await self._refresh_identity()
                    except BiliError:
                        break

        payload = await self._request_json(
            _LEGACY_SEARCH_URL,
            params={"search_type": "video", "keyword": keyword, "page": page},
            referer="https://search.bilibili.com/",
        )
        return self._parse_search_payload(payload)

    async def search_with_variants(
        self,
        keyword: str,
        page: int = 1,
    ) -> list[SearchItem]:
        """Search the keyword plus domain-specific variants, deduplicated.

        The first occurrence of a BV id wins, so the original query's order is
        preserved; later variants only add candidates.
        """

        variants = _search_variants(keyword)
        if not variants:
            return []
        merged: list[SearchItem] = []
        seen: set[str] = set()
        for variant in variants:
            try:
                items = await self.search(variant, page)
            except BiliError:
                if variant == variants[0]:
                    raise
                continue
            for item in items:
                if item.bvid in seen:
                    continue
                seen.add(item.bvid)
                item.search_rank = len(merged)
                merged.append(item)
        return merged

    async def resolve_bvid(self, text: str) -> str | None:
        """Resolve a BV id or a Bilibili/b23 short link in user input."""

        bvid = extract_bvid(text)
        if bvid:
            return bvid
        url_match = _URL_RE.search(text or "")
        if not url_match:
            return None
        url = url_match[0].rstrip(_LINK_TRAILING)
        if not url.lower().startswith(("http://", "https://")):
            url = f"https://{url}"
        if self._shortlink_client is None:
            self._shortlink_client = httpx.AsyncClient(
                timeout=self._timeout,
                proxy=self._proxy,
                follow_redirects=False,
            )
        client = self._shortlink_client

        for hop in range(_SHORT_LINK_REDIRECTS + 1):
            try:
                parts = urllib.parse.urlsplit(url)
                host = parts.hostname or ""
                if (
                    parts.scheme not in {"http", "https"}
                    or "\\" in url
                    or parts.username is not None
                    or parts.password is not None
                    or parts.port not in (None, 443 if parts.scheme == "https" else 80)
                    or not (
                        host in {"b23.tv", "bilibili.com"}
                        or host.endswith(".bilibili.com")
                    )
                ):
                    raise BiliError("link")
                if bvid := extract_bvid(parts.path):
                    return bvid
                if hop == _SHORT_LINK_REDIRECTS:
                    break
                request = client.build_request(
                    "GET", url, headers={"User-Agent": USER_AGENT}
                )
                # The resolver has no account cookies. Discard any cookies set by earlier hops too.
                request.headers.pop("Cookie", None)
                response = await client.send(
                    request, stream=True, follow_redirects=False
                )
                try:
                    location = response.headers.get("location")
                    if not response.is_redirect or not location:
                        raise BiliError("link")
                    url = urllib.parse.urljoin(url, location)
                finally:
                    await response.aclose()
            except httpx.TimeoutException:
                raise BiliError("timeout") from None
            except (ValueError, httpx.InvalidURL, httpx.HTTPError):
                raise BiliError("link") from None
        raise BiliError("link")

    async def get_view(self, bvid: str) -> VideoDetail:
        """Fetch title, duration, first page cid and owner information."""

        bvid = (bvid or "").strip()
        if not _BV_RE.fullmatch(bvid):
            raise BiliError("link")
        bvid = f"BV{bvid[2:]}"
        payload = await self._request_json(
            _VIEW_URL,
            params={"bvid": bvid},
            referer=f"https://www.bilibili.com/video/{bvid}/",
        )
        data = payload.get("data") or {}
        pages = data.get("pages") or []
        first_page = pages[0] if pages and isinstance(pages[0], dict) else {}
        cid = _as_int(first_page.get("cid") or data.get("cid"))
        if not cid:
            raise BiliError("access")
        owner = data.get("owner") or {}
        duration = _as_int(first_page.get("duration")) or _as_int(data.get("duration"))
        return VideoDetail(
            bvid=bvid,
            aid=_as_int(data.get("aid")),
            cid=cid,
            title=clean_text(data.get("title")) or bvid,
            author=clean_text(owner.get("name")),
            duration=max(0, duration),
            description=clean_text(data.get("desc")),
            cover=str(data.get("pic") or ""),
            pubdate=max(0, _as_int(data.get("pubdate"))),
            page_count=max(1, len(pages)),
        )

    async def _get_playurl(self, detail: VideoDetail, fnval: int) -> dict[str, Any]:
        params = {
            "bvid": detail.bvid,
            "cid": detail.cid,
            "qn": 127 if fnval != 1 else 80,
            "fnval": fnval,
            "fourk": 1,
            "platform": "pc",
            "high_quality": 1,
        }
        payload = await self._request_json(
            _PLAYURL_URL,
            params=params,
            referer=f"https://www.bilibili.com/video/{detail.bvid}/",
        )
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise BiliError("format")
        return data

    async def get_media_candidates(
        self,
        detail: VideoDetail,
        *,
        max_height: int = 1080,
        ffmpeg_available: bool = True,
    ) -> list[MediaCandidate]:
        """Return downloadable sources, best quality first.

        Bilibili serves DASH (separate video/audio) for most videos, but an
        anonymous visitor can sometimes get a higher-resolution progressive MP4
        than the anonymous DASH response.  Both are queried and the better one
        is kept.  DASH candidates require ffmpeg for the final mux.
        """

        dash_error: BiliError | None = None
        progressive_error: BiliError | None = None
        dash_data: dict[str, Any] = {}
        progressive_data: dict[str, Any] = {}

        try:
            dash_data = await self._get_playurl(detail, 4048)
        except BiliError as exc:
            dash_error = exc
        try:
            progressive_data = await self._get_playurl(detail, 1)
        except BiliError as exc:
            progressive_error = exc

        if not dash_data and not progressive_data:
            raise dash_error or progressive_error or BiliError("format")

        candidates: list[MediaCandidate] = []
        dash = dash_data.get("dash") or {}
        dash_videos = dash.get("video") or []
        standard = dash.get("audio") or []
        audio_tracks = [
            (raw, 1)
            for raw in standard
            if isinstance(raw, dict) and (_first_url(raw) or _backup_urls(raw))
        ]
        for extra_key in ("dolby", "flac"):
            extra = dash.get(extra_key) or {}
            tracks = extra.get("audio") if isinstance(extra, dict) else None
            for raw in tracks if isinstance(tracks, list) else [tracks]:
                if isinstance(raw, dict) and (_first_url(raw) or _backup_urls(raw)):
                    audio_tracks.append((raw, 0))
        audio_data, _ = max(
            audio_tracks,
            key=lambda track: (
                str(track[0].get("codecs") or track[0].get("codec") or "")
                .casefold()
                .startswith(("mp4a", "aac")),
                track[1],
                _as_int(track[0].get("bandwidth")),
            ),
            default=({}, 0),
        )
        audio_backups = _backup_urls(audio_data)
        audio_url = _first_url(audio_data) or (
            audio_backups.pop(0) if audio_backups else None
        )
        audio_bandwidth = _as_int(audio_data.get("bandwidth"))

        dash_needs_ffmpeg = above_height_limit = False
        for raw in dash_videos:
            if not isinstance(raw, dict):
                continue
            video_backups = _backup_urls(raw)
            video_url = _first_url(raw) or (
                video_backups.pop(0) if video_backups else ""
            )
            if not video_url:
                continue
            quality_id = _as_int(raw.get("id"))
            height = _as_int(raw.get("height")) or _QUALITY_HEIGHTS.get(quality_id, 0)
            if not ffmpeg_available:
                dash_needs_ffmpeg = True
                continue
            if max_height > 0 and height > max_height:
                above_height_limit = True
                continue
            bandwidth = _as_int(raw.get("bandwidth"))
            estimated = int(
                (bandwidth + audio_bandwidth) * max(1, detail.duration) / 8 * 1.03
            )
            codecid = _as_int(raw.get("codecid"))
            candidates.append(
                MediaCandidate(
                    video_url=video_url,
                    video_backups=video_backups,
                    audio_url=audio_url,
                    audio_backups=audio_backups,
                    height=height,
                    quality=_QUALITY_LABELS.get(
                        quality_id, f"{height}P" if height else "未知画质"
                    ),
                    codec=_CODEC_NAMES.get(codecid, "未知编码"),
                    estimated_bytes=estimated,
                    needs_merge=True,
                    duration=detail.duration,
                )
            )

        durl = progressive_data.get("durl") or []
        if len(durl) == 1 and isinstance(durl[0], dict):
            raw = durl[0]
            video_backups = _backup_urls(raw)
            video_url = str(raw.get("url") or "") or (
                video_backups.pop(0) if video_backups else ""
            )
            if video_url:
                quality_id = _as_int(progressive_data.get("quality"))
                height = _QUALITY_HEIGHTS.get(quality_id, 0)
                if max_height <= 0 or height <= max_height:
                    estimated = _as_int(raw.get("size"))
                    if estimated <= 0:
                        estimated = int(detail.duration * 400000 / 8)
                    candidates.append(
                        MediaCandidate(
                            video_url=video_url,
                            video_backups=video_backups,
                            audio_url=None,
                            audio_backups=[],
                            height=height,
                            quality=_QUALITY_LABELS.get(
                                quality_id, f"{height}P" if height else "未知画质"
                            ),
                            codec="H.264",
                            estimated_bytes=estimated,
                            needs_merge=False,
                            duration=detail.duration,
                        )
                    )
                else:
                    above_height_limit = True

        if not candidates:
            if dash_needs_ffmpeg:
                raise BiliError("ffmpeg")
            if above_height_limit:
                raise BiliError("quality")
            raise dash_error or progressive_error or BiliError("format")

        # Higher resolution first, then merged DASH, then H.264, then bitrate.
        codec_order = {"H.264": 2, "H.265": 1, "AV1": 0}
        candidates.sort(
            key=lambda item: (
                item.height,
                1 if item.needs_merge else 0,
                codec_order.get(item.codec, 0),
                item.estimated_bytes,
            ),
            reverse=True,
        )
        return candidates
