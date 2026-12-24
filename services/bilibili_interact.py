"""
以登录账号在 B站发言：视频（含番剧分集）弹幕、直播间弹幕、评论区评论/回复。
需要扫码登录后的 SESSDATA + bili_jct。

接口参考 bilibili-api-python（video.send_danmaku / live.send_danmaku / comment.send_comment）。
"""

import json
import random
import re
import time
from typing import Dict, Optional

from .bilibili_api import post_form_json

VIDEO_DANMAKU_URL = "https://api.bilibili.com/x/v2/dm/post"
LIVE_DANMAKU_URL = "https://api.live.bilibili.com/msg/send"
COMMENT_ADD_URL = "https://api.bilibili.com/x/v2/reply/add"

DANMAKU_MODES = {"scroll": 1, "bottom": 4, "top": 5}
VIDEO_DANMAKU_MAX_CHARS = 100
WHITE = 0xFFFFFF


def require_login(cookies: Optional[dict]) -> str:
    """返回 csrf（bili_jct）；未登录时报错。"""
    cookies = cookies or {}
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        raise RuntimeError("发送弹幕/评论需要登录 B站，管理员可发送 /B站登录 扫码")
    return cookies["bili_jct"]


def clean_text(text: str, max_chars: int = 0) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        raise ValueError("弹幕内容不能为空")
    if max_chars and len(text) > max_chars:
        raise ValueError(f"弹幕内容 {len(text)} 字，超过上限 {max_chars} 字")
    return text


def parse_mode(mode: str) -> int:
    value = (mode or "scroll").strip().lower()
    if value not in DANMAKU_MODES:
        raise ValueError("mode 只能是 scroll(滚动)、top(顶部) 或 bottom(底部)")
    return DANMAKU_MODES[value]


def parse_color(color: str) -> int:
    value = (color or "").strip().lstrip("#")
    if not value:
        return WHITE
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ValueError("color 需为 6 位十六进制颜色，如 FFFFFF")
    return int(value, 16)


def parse_progress(value) -> float:
    """视频时间点：秒数，或 mm:ss / hh:mm:ss，返回秒。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return 0.0
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError("time 格式应为秒数、mm:ss 或 hh:mm:ss")
    try:
        numbers = [float(part) for part in parts]
    except ValueError as e:
        raise ValueError("time 格式应为秒数、mm:ss 或 hh:mm:ss") from e
    if any(n < 0 for n in numbers) or any(n >= 60 for n in numbers[1:]):
        raise ValueError("time 格式应为秒数、mm:ss 或 hh:mm:ss")
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


async def send_video_danmaku(
    *,
    aid: int,
    bvid: str,
    cid: int,
    text: str,
    progress_ms: int,
    mode: int = 1,
    color: int = WHITE,
    fontsize: int = 25,
    cookies: Optional[dict] = None,
) -> Dict:
    csrf = require_login(cookies)
    payload = await post_form_json(
        VIDEO_DANMAKU_URL,
        {
            "type": 1,
            "oid": int(cid),
            "msg": text,
            "aid": int(aid),
            "bvid": bvid,
            "progress": int(progress_ms),
            "color": int(color),
            "fontsize": int(fontsize),
            "pool": 0,
            "mode": int(mode),
            "rnd": int(time.time() * 1_000_000),
            "plat": 1,
            "csrf": csrf,
        },
        cookies=cookies,
        referer=f"https://www.bilibili.com/video/{bvid}",
    )
    data = payload.get("data") or {}
    return {
        "dmid": str(data.get("dmid_str") or data.get("dmid") or ""),
        "visible": data.get("visible", True),
    }


async def send_live_danmaku(
    *,
    room_id: int,
    text: str,
    mode: int = 1,
    color: int = WHITE,
    fontsize: int = 25,
    cookies: Optional[dict] = None,
) -> Dict:
    csrf = require_login(cookies)
    payload = await post_form_json(
        LIVE_DANMAKU_URL,
        {
            "bubble": 0,
            "msg": text,
            "color": int(color),
            "mode": int(mode),
            "fontsize": int(fontsize),
            "rnd": int(time.time()),
            "roomid": int(room_id),
            "csrf": csrf,
            "csrf_token": csrf,
        },
        cookies=cookies,
        referer=f"https://live.bilibili.com/{room_id}",
    )
    # code=0 但 message 为 f/k 时弹幕被屏蔽词拦截，没有真正发出
    message = str(payload.get("message") or payload.get("msg") or "")
    if message in ("f", "k"):
        raise RuntimeError("弹幕被 B站屏蔽词拦截，没有发出")
    return {"message": message}


def _dm_params() -> dict:
    """网页端鼠标轨迹风控参数（空轨迹），评论接口要求随 WBI 签名一起带上。"""
    letters = "ABCDEFGHIJK"
    return {
        "dm_img_list": "[]",
        "dm_img_str": "".join(random.sample(letters, 2)),
        "dm_cover_img_str": "".join(random.sample(letters, 2)),
        "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
        "web_location": 1550101,  # bilibili-api 对 WBI 接口的默认值
    }


async def send_comment(
    *,
    oid: int,
    comment_type: int,
    text: str,
    root: int = 0,
    parent: int = 0,
    cookies: Optional[dict] = None,
    referer: str = "https://www.bilibili.com",
) -> Dict:
    """发表评论；root 为主楼 rpid 时回复该楼，parent 为楼中楼 rpid 时回复那条楼中楼。"""
    csrf = require_login(cookies)
    if parent and not root:
        raise ValueError("回复楼中楼时需要同时提供主楼 root")
    data = {
        "oid": int(oid),
        "type": int(comment_type),
        "message": text,
        "plat": 1,
        "statistics": json.dumps({"appId": 100, "platform": 5}, separators=(",", ":")),
        "gaia_source": "main_web",
        "csrf": csrf,
    }
    if root:
        data["root"] = int(root)
        data["parent"] = int(parent or root)
    payload = await post_form_json(
        COMMENT_ADD_URL,
        data,
        cookies=cookies,
        referer=referer,
        params=_dm_params(),
        wbi=True,
    )
    result = payload.get("data") or {}
    if result.get("need_captcha"):
        raise RuntimeError("B站要求验证码，评论没有发出")
    return {
        "rpid": str(result.get("rpid_str") or result.get("rpid") or ""),
        "toast": result.get("success_toast") or "",
    }
