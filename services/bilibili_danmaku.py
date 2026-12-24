"""
读取 B站弹幕：视频（分段 protobuf，失败时退回 XML 抽样）与直播间（历史弹幕 + WebSocket 实时监听）。
"""

import asyncio
import html
import json
import re
import struct
import time
import zlib
from typing import Dict, Iterator, List, Optional, Tuple

import aiohttp

from .bilibili_api import _build_headers, request_json

SEG_URL = "https://api.bilibili.com/x/v2/dm/web/seg.so"
XML_URL = "https://api.bilibili.com/x/v1/dm/list.so"
SEGMENT_SEC = 360
MAX_SEGMENTS = 20
SEGMENT_CONCURRENCY = 4
MODES = {1: "scroll", 2: "scroll", 3: "scroll", 4: "bottom", 5: "top", 6: "reverse", 7: "advanced", 8: "code", 9: "bas"}

LIVE_HISTORY_URL = "https://api.live.bilibili.com/xlive/web-room/v1/dM/gethistory"
LIVE_DANMU_INFO_URL = "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"
LIVE_MAX_SECONDS = 60
_WS_HEARTBEAT_SEC = 30
_OP_HEARTBEAT, _OP_HEARTBEAT_REPLY, _OP_MESSAGE, _OP_AUTH, _OP_AUTH_REPLY = 2, 3, 5, 7, 8


# ==================== 通用 ====================


def format_clock(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def sample_evenly(items: list, limit: int) -> list:
    if len(items) <= limit:
        return items
    step = len(items) / limit
    return [items[int(i * step)] for i in range(limit)]


def peak_minutes(times: List[float], top: int = 5) -> List[Dict]:
    """弹幕最密集的几个一分钟区间（高能时刻）。"""
    counts: Dict[int, int] = {}
    for t in times:
        counts[int(t // 60)] = counts.get(int(t // 60), 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    return [
        {"range": f"{format_clock(m * 60)}-{format_clock(m * 60 + 60)}", "count": n}
        for m, n in ranked
    ]


# ==================== 视频弹幕 ====================


def _varint(buf: bytes, i: int) -> Tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7


def _proto_fields(buf: bytes) -> Iterator[Tuple[int, object]]:
    """最小 protobuf 解码：只处理 varint、64 位、长度前缀和 32 位字段。"""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value, i = buf[i:i + 8], i + 8
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = buf[i:i + size], i + size
        elif wire == 5:
            value, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"不支持的 protobuf wire type {wire}")
        yield field, value


def parse_dm_segment(buf: bytes) -> List[Dict]:
    """解析 seg.so 返回的 DmSegMobileReply（字段 1 为 DanmakuElem 列表）。"""
    items = []
    for field, raw in _proto_fields(buf):
        if field != 1 or not isinstance(raw, bytes):
            continue
        elem = {"progress": 0, "mode": 1, "content": ""}
        for sub, value in _proto_fields(raw):
            if sub == 2:
                elem["progress"] = value
            elif sub == 3:
                elem["mode"] = value
            elif sub == 7:
                elem["content"] = value.decode("utf-8", "replace")
            elif sub == 8:
                elem["ctime"] = value
        if elem["content"]:
            items.append({"t": elem["progress"] / 1000, "text": elem["content"], "mode": elem["mode"]})
    return items


def parse_dm_xml(text: str) -> List[Dict]:
    """解析 list.so 的 XML：<d p="时间,模式,字号,颜色,发送时间,...">内容</d>。"""
    items = []
    for p, content in re.findall(r'<d p="([^"]*)">([^<]*)</d>', text):
        parts = p.split(",")
        try:
            t, mode = float(parts[0]), int(parts[1])
        except (IndexError, ValueError):
            continue
        content = html.unescape(content)
        if content:
            items.append({"t": t, "text": content, "mode": mode})
    return items


async def _fetch(session: aiohttp.ClientSession, url: str, params: dict, cookies: Optional[dict]) -> bytes:
    async with session.get(url, params=params, headers=_build_headers(cookies)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return await resp.read()


async def get_video_danmaku(
    cid: int,
    duration: int,
    start: float = 0,
    end: float = 0,
    cookies: Optional[dict] = None,
) -> Dict:
    """取 [start, end) 秒内的弹幕；end 为 0 时到视频结尾。最多一次读 MAX_SEGMENTS 段（每段 6 分钟）。"""
    end = end or duration or SEGMENT_SEC
    first = int(start // SEGMENT_SEC) + 1
    last = max(first, int((max(end, start + 1) - 1) // SEGMENT_SEC) + 1)
    truncated_at = None
    if last - first + 1 > MAX_SEGMENTS:
        last = first + MAX_SEGMENTS - 1
        truncated_at = last * SEGMENT_SEC
        end = truncated_at

    semaphore = asyncio.Semaphore(SEGMENT_CONCURRENCY)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:

        async def segment(index: int) -> List[Dict]:
            async with semaphore:
                data = await _fetch(
                    session, SEG_URL, {"type": 1, "oid": cid, "segment_index": index}, cookies
                )
            if data[:1] == b"{":  # JSON 报错（如风控），交给 XML 兜底
                raise RuntimeError(json.loads(data).get("message") or "seg.so 返回错误")
            return parse_dm_segment(data)

        try:
            parts = await asyncio.gather(*(segment(i) for i in range(first, last + 1)))
            items, source = [item for part in parts for item in part], "segments"
        except Exception:
            text = (await _fetch(session, XML_URL, {"oid": cid}, cookies)).decode("utf-8", "replace")
            items, source = parse_dm_xml(text), "xml_sample"

    items = [item for item in items if start <= item["t"] < end]
    items.sort(key=lambda item: item["t"])
    return {"items": items, "source": source, "truncated_at": truncated_at}


_MODE_MARKS = {"top": "(顶)", "bottom": "(底)"}


def format_video_danmaku(item: Dict) -> str:
    mark = _MODE_MARKS.get(MODES.get(item.get("mode"), ""), "")
    return f"[{format_clock(item['t'])}]{mark} {item['text']}"


# ==================== 直播弹幕 ====================


def _ws_pack(op: int, body) -> bytes:
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    return struct.pack(">IHHII", 16 + len(data), 16, 1, op, 1) + data


def ws_unpack(data: bytes) -> List[Tuple[int, bytes]]:
    """拆分直播 WebSocket 包，protover 2 的 zlib 包递归展开。"""
    out = []
    while len(data) >= 16:
        size, header, ver, op, _ = struct.unpack(">IHHII", data[:16])
        if size < header or size > len(data):
            break
        body = data[header:size]
        if ver == 2:
            out += ws_unpack(zlib.decompress(body))
        else:
            out.append((op, body))
        data = data[size:]
    return out


def _clock(ms) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(int(ms) / 1000))
    except (TypeError, ValueError, OverflowError):
        return ""


def parse_live_message(message: dict) -> Optional[Tuple[str, object]]:
    """直播推送 → ("danmaku", 行) / ("super_chat", 行) / ("gift", 数量) / ("watched", 人数) / None。"""
    cmd = str(message.get("cmd") or "").split(":")[0]
    if cmd == "DANMU_MSG":
        info = message.get("info") or []
        try:
            meta, text, user = info[0], info[1], info[2]
        except (IndexError, TypeError):
            return None
        stamp = _clock(meta[4]) if len(meta) > 4 else ""
        return "danmaku", f"[{stamp}] {user[1] if len(user) > 1 else ''}: {text}"
    if cmd == "SUPER_CHAT_MESSAGE":
        data = message.get("data") or {}
        name = (data.get("user_info") or {}).get("uname", "")
        return "super_chat", f"[{_clock((data.get('start_time') or 0) * 1000)}] ¥{data.get('price', 0)} {name}: {data.get('message', '')}"
    if cmd.startswith("SEND_GIFT"):
        return "gift", int((message.get("data") or {}).get("num") or 1)
    if cmd == "WATCHED_CHANGE":
        return "watched", (message.get("data") or {}).get("num")
    return None


async def get_live_history(room_id: int, cookies: Optional[dict] = None) -> List[str]:
    """直播间最近的弹幕（B站只返回约 10 条；未登录时可能为空）。"""
    payload = await request_json(LIVE_HISTORY_URL, {"roomid": int(room_id)}, cookies=cookies)
    lines = []
    for item in (payload.get("data") or {}).get("room") or []:
        stamp = str(item.get("timeline") or "")[-8:]
        lines.append(f"[{stamp}] {item.get('nickname', '')}: {item.get('text', '')}")
    return lines


async def listen_live_danmaku(
    room_id: int,
    seconds: float,
    limit: int = 100,
    cookies: Optional[dict] = None,
) -> Dict:
    """连上直播弹幕 WebSocket 监听 seconds 秒，收集弹幕和醒目留言。"""
    cookies = cookies or {}
    info = await request_json(
        LIVE_DANMU_INFO_URL, {"id": int(room_id), "type": 0}, cookies=cookies, wbi=True
    )
    data = info.get("data") or {}
    hosts = data.get("host_list") or []
    if not hosts or not data.get("token"):
        raise RuntimeError("获取直播弹幕服务器失败")
    headers = _build_headers(cookies)
    buvid = re.search(r"buvid3=([^;]+)", headers.get("Cookie", ""))
    uid = int(cookies.get("DedeUserID") or 0) if cookies.get("SESSDATA") else 0
    auth = {
        "uid": uid,
        "roomid": int(room_id),
        "protover": 2,
        "buvid": buvid.group(1) if buvid else "",
        "platform": "web",
        "type": 2,
        "key": data["token"],
    }
    danmaku, super_chats, gifts, watched, total = [], [], 0, None, 0
    deadline = time.monotonic() + seconds
    last_error = None
    # 长连接不能用总超时，只限制建连
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for host in hosts[:3]:
            url = f"wss://{host['host']}:{host.get('wss_port', 443)}/sub"
            try:
                async with session.ws_connect(url, headers=headers) as ws:
                    await ws.send_bytes(_ws_pack(_OP_AUTH, auth))
                    await ws.send_bytes(_ws_pack(_OP_HEARTBEAT, b"[object Object]"))
                    next_beat = time.monotonic() + _WS_HEARTBEAT_SEC
                    while (now := time.monotonic()) < deadline:
                        if now >= next_beat:
                            await ws.send_bytes(_ws_pack(_OP_HEARTBEAT, b"[object Object]"))
                            next_beat = now + _WS_HEARTBEAT_SEC
                        try:
                            msg = await asyncio.wait_for(
                                ws.receive(), timeout=min(deadline, next_beat) - now
                            )
                        except asyncio.TimeoutError:
                            continue
                        if msg.type != aiohttp.WSMsgType.BINARY:
                            raise RuntimeError(f"弹幕连接中断: {msg.type.name}")
                        for op, body in ws_unpack(msg.data):
                            if op == _OP_AUTH_REPLY and json.loads(body or b"{}").get("code") not in (0, None):
                                raise RuntimeError(f"弹幕服务器鉴权失败: {body[:80]!r}")
                            if op != _OP_MESSAGE:
                                continue
                            parsed = parse_live_message(json.loads(body))
                            if not parsed:
                                continue
                            kind, value = parsed
                            if kind == "danmaku":
                                total += 1
                                if len(danmaku) < limit:
                                    danmaku.append(value)
                            elif kind == "super_chat":
                                super_chats.append(value)
                            elif kind == "gift":
                                gifts += value
                            elif kind == "watched":
                                watched = value
                last_error = None
                break
            except Exception as e:  # 换下一个服务器
                last_error = e
                if time.monotonic() >= deadline:
                    break
    if last_error and not danmaku and not super_chats:
        raise RuntimeError(f"监听直播弹幕失败: {last_error}")
    return {
        "danmaku": danmaku,
        "danmaku_total": total,
        "super_chats": super_chats,
        "gift_count": gifts,
        "watched": watched,
        "names_masked": uid == 0,
    }
