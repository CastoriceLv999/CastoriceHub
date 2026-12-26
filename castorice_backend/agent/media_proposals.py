"""Side-effect-free requests for a paired host to show a native confirmation."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from .tools import ToolSpec, Rendered


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Song(Request):
    title: str = Field(min_length=1,max_length=64)
    artist: str = Field(default="",max_length=40)
    platform: Literal["","netease","qq","kugou"] = ""


class Screening(Request):
    title: str = Field(min_length=1,max_length=32)
    actor: str = Field(default="",max_length=24)
    kind: Literal["drama","variety","movie"] = "drama"
    platform: Literal["","腾讯视频","优酷","芒果TV","爱奇艺"] = ""
    season: int = Field(default=0,ge=0,le=99)
    episode: int = Field(default=0,ge=0,le=999)
    part: Literal["","上","中","下"] = ""


# Only identifiers are negotiated. Paired clients cannot supply prompts,
# function schemas, executable code or credentials.
MEDIA_TOOLS = ('request_radio', 'request_bili_live')


class Radio(Request):
    title: str = Field(min_length=1, max_length=64)


class Weather(Request):
    city: str = Field(default="",max_length=32)


class Clarify(Request):
    title: str = Field(min_length=1,max_length=32)
    options: list[Literal['song','movie','drama','variety']] = Field(min_length=2,max_length=4)


class Proposal(ToolSpec):
    """No account access, local read, network, file or playback operation."""


def proposals(*, bili=False, media_tools=()):
    async def propose(ctx, args):
        return "等待用户在应用内确认。尚未执行，不得声称已播放或已查询。"

    def spec(name, title, schema, description):
        return Proposal(name,{"zh-CN":title,"en-US":name},description=description,
                        parameters=schema,handler=propose,default=False,
                        render=lambda _,args,lang: Rendered(title,output=args))

    extra = [spec("request_bilibili", "请求在 B 站查找视频", Request,
                  "用户要求在 B 站搜索或播放视频时调用。应用用本轮原话核对作者和标题。参数为空，不填链接、BV 号或账号。")] if bili else []
    if 'request_radio' in media_tools:
        extra.append(spec('request_radio', '请求收听电台', Radio,
                          '用户要听网易云电台或播客的最新节目时使用。title 只填用户给出的电台名称，不填网址或节目编号。'))
    if 'request_bili_live' in media_tools:
        extra.append(spec('request_bili_live', '请求观看直播', Request,
                          '用户要求看 B 站或已知官方账号的直播时使用。参数为空。由应用从本轮原文解析账号，确认后核验开播状态。'))
    return extra + [
        spec("ask_media_kind","请用户选择播放类型",Clarify,
             "歌曲、电影、电视剧、综艺可能同名且上下文无法确定播放类型时，只调用此工具。title 为作品原名，options 只列有可能的类型。不得擅自选择或再调用播放工具。"),
        spec("request_song","请求播放歌曲",Song,
             "用户希望听歌或播放音乐时调用。填写歌曲名及用户给出的歌手和平台，未指定的平台留空。只提出请求，不打开网页。"),
        spec("request_screening","请求播放影视",Screening,
             "用户想看剧、综艺或电影时调用。拆分剧名、演员、季、集或期数，不要用启动应用或网页搜索代替。缺省数字填 0。"),
        spec("request_weather","请求查询天气",Weather,
             "查询今天的天气或气温。用户没有明确指定城市时 city 留空，由应用请用户确认地点，不要猜测位置。")
    ]
