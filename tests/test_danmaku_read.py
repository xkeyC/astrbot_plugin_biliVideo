import json
import struct
import zlib

import pytest

import astrbot_plugin_biliVideo.main as main_module
from astrbot_plugin_biliVideo.main import BiliVideoPlugin
from astrbot_plugin_biliVideo.services import bilibili_danmaku
from astrbot_plugin_biliVideo.services.bilibili_danmaku import (
    format_video_danmaku,
    parse_dm_segment,
    parse_dm_xml,
    parse_live_message,
    peak_minutes,
    sample_evenly,
    ws_unpack,
)


def varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(no, value):
    if isinstance(value, int):
        return varint(no << 3) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(no << 3 | 2) + varint(len(data)) + data


def elem(progress_ms, text, mode=1):
    body = field(1, 123456789012) + field(2, progress_ms) + field(3, mode) + field(5, 16777215)
    body += field(6, "abcd") + field(7, text) + field(8, 1700000000) + field(12, "123456789012")
    return field(1, body)


def make_plugin():
    plugin = BiliVideoPlugin.__new__(BiliVideoPlugin)
    plugin.bili_cookies = {"SESSDATA": "s", "bili_jct": "c", "DedeUserID": "42"}
    plugin._check_access = lambda _event: True
    plugin._debug_mode = False
    plugin.config = {}
    return plugin


def test_parse_dm_segment_and_xml():
    items = parse_dm_segment(elem(61500, "前方高能") + elem(3000, "顶部", mode=5) + elem(1, ""))
    assert items == [{"t": 61.5, "text": "前方高能", "mode": 1}, {"t": 3.0, "text": "顶部", "mode": 5}]
    assert format_video_danmaku(items[1]) == "[00:03](顶) 顶部"
    assert format_video_danmaku({"t": 3725, "text": "x", "mode": 1}) == "[1:02:05] x"

    xml = '<i><d p="12.5,1,25,16777215,1,0,ab,1,10">a &amp; b</d><d p="bad">x</d><d p="3,4,25,1,1,0,ab,2,10">底</d></i>'
    assert parse_dm_xml(xml) == [{"t": 12.5, "text": "a & b", "mode": 1}, {"t": 3.0, "text": "底", "mode": 4}]


def test_sample_and_peaks():
    assert sample_evenly(list(range(10)), 5) == [0, 2, 4, 6, 8]
    assert sample_evenly([1, 2], 5) == [1, 2]
    peaks = peak_minutes([1, 2, 61, 62, 63, 130])
    assert peaks[0] == {"range": "01:00-02:00", "count": 3}
    assert peaks[1] == {"range": "00:00-01:00", "count": 2}


@pytest.mark.asyncio
async def test_get_video_danmaku_segments_range_and_fallback(monkeypatch):
    requested = []

    async def fake_fetch(session, url, params, cookies):
        requested.append((url, params.get("segment_index")))
        if url == bilibili_danmaku.SEG_URL:
            index = params["segment_index"]
            return elem((index - 1) * 360000 + 5000, f"seg{index}")
        return b""

    monkeypatch.setattr(bilibili_danmaku, "_fetch", fake_fetch)
    result = await bilibili_danmaku.get_video_danmaku(1, 1000, start=400, end=800)
    assert [i["text"] for i in result["items"]] == ["seg3"]  # seg2 在 365 秒，范围外
    assert requested == [(bilibili_danmaku.SEG_URL, 2), (bilibili_danmaku.SEG_URL, 3)]
    assert result["source"] == "segments"

    long = await bilibili_danmaku.get_video_danmaku(1, 10 * 3600)
    assert long["truncated_at"] == 20 * 360

    async def broken_fetch(session, url, params, cookies):
        if url == bilibili_danmaku.SEG_URL:
            return b'{"code":-352,"message":"risk"}'
        return '<d p="7,1,25,1,1,0,ab,1,10">兜底</d>'.encode()

    monkeypatch.setattr(bilibili_danmaku, "_fetch", broken_fetch)
    fallback = await bilibili_danmaku.get_video_danmaku(1, 100)
    assert fallback["source"] == "xml_sample" and fallback["items"][0]["text"] == "兜底"


def ws_packet(op, body, ver=0):
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    return struct.pack(">IHHII", 16 + len(data), 16, ver, op, 1) + data


def test_ws_unpack_and_live_messages():
    inner = ws_packet(5, {"cmd": "DANMU_MSG:4:0:2:2:2:0", "info": [[0, 1, 25, 1, 1798087486157], "哈哈", [7, "观众"]]})
    inner += ws_packet(5, {"cmd": "SEND_GIFT", "data": {"num": 3}})
    packets = ws_unpack(ws_packet(3, struct.pack(">I", 99)) + ws_packet(5, zlib.compress(inner), ver=2))
    assert [op for op, _ in packets] == [3, 5, 5]
    kind, line = parse_live_message(json.loads(packets[1][1]))
    assert kind == "danmaku" and line.endswith("] 观众: 哈哈")
    assert parse_live_message(json.loads(packets[2][1])) == ("gift", 3)
    sc = parse_live_message({"cmd": "SUPER_CHAT_MESSAGE", "data": {"price": 30, "message": "加油", "user_info": {"uname": "老板"}, "start_time": 1798087486}})
    assert sc[0] == "super_chat" and sc[1].endswith("¥30 老板: 加油")
    assert parse_live_message({"cmd": "INTERACT_WORD_V2"}) is None


@pytest.mark.asyncio
async def test_video_danmaku_tool_filters_and_samples(monkeypatch):
    async def fake_info(bvid, cookies=None):
        return {"title": "t", "pages": [{"cid": 9, "duration": 600}]}

    async def fake_danmaku(cid, duration, start=0, end=0, cookies=None):
        assert (cid, duration, start, end) == (9, 600, 60, 0)
        items = [{"t": 60 + i, "text": f"哈{i}" if i % 2 else f"嗯{i}", "mode": 1} for i in range(10)]
        return {"items": items, "source": "segments", "truncated_at": None}

    monkeypatch.setattr(main_module, "get_video_info", fake_info)
    monkeypatch.setattr(main_module, "get_video_danmaku", fake_danmaku)
    plugin = make_plugin()
    result = json.loads(await plugin.bilibili_get_video_danmaku(None, "BV1yW4y1j7Ft", start="1:00", keyword="哈", limit=2))
    assert result["success"] and result["matched"] == 5 and result["returned"] == 2 and result["sampled"]
    assert result["danmaku"] == ["[01:01] 哈1", "[01:05] 哈5"]
    assert result["range"] == [60, 600]

    bad = json.loads(await plugin.bilibili_get_video_danmaku(None, "BV1yW4y1j7Ft", start="20:00"))
    assert bad["success"] is False


@pytest.mark.asyncio
async def test_live_danmaku_tool(monkeypatch):
    calls = []

    async def fake_room(room_id, cookies=None):
        return {"room_id": 545068, "title": "t", "anchor": {"name": "a"}, "live_status": status}

    async def fake_history(room_id, cookies=None):
        return ["[12:00:00] x: 早"]

    async def fake_listen(room_id, seconds, limit, cookies=None):
        calls.append((room_id, seconds, limit))
        return {"danmaku": ["[12:00:01] y: 好"], "danmaku_total": 1, "super_chats": [], "gift_count": 0, "watched": 5, "names_masked": False}

    monkeypatch.setattr(main_module, "get_live_room", fake_room)
    monkeypatch.setattr(main_module, "get_live_history", fake_history)
    monkeypatch.setattr(main_module, "listen_live_danmaku", fake_listen)
    plugin = make_plugin()

    status = "直播中"
    result = json.loads(await plugin.bilibili_get_live_danmaku(None, "7777", seconds=999, limit=0))
    assert result["success"] and result["history"] and result["danmaku"] == ["[12:00:01] y: 好"]
    assert calls == [(545068, 60, 1)] and "note" not in result and "names_masked" not in result

    status = "未开播"
    result = json.loads(await plugin.bilibili_get_live_danmaku(None, "7777"))
    assert "未开播" in result["note"] and len(calls) == 1
