"""
发送 B站弹幕：视频（含番剧分集）与直播间。需要扫码登录后的 SESSDATA + bili_jct。

接口参考 bilibili-api-python（video.send_danmaku / live.send_danmaku）。
"""

import re
import time
from typing import Dict, Optional

from .bilibili_api import post_form_json

VIDEO_DANMAKU_URL = "https://api.bilibili.com/x/v2/dm/post"
LIVE_DANMAKU_URL = "https://api.live.bilibili.com/msg/send"

DANMAKU_MODES = {"scroll": 1, "bottom": 4, "top": 5}
VIDEO_DANMAKU_MAX_CHARS = 100
WHITE = 0xFFFFFF


def require_login(cookies: Optional[dict]) -> str:
    """返回 csrf（bili_jct）；未登录时报错。"""
    cookies = cookies or {}
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        raise RuntimeError("发送弹幕需要登录 B站，管理员可发送 /B站登录 扫码")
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
