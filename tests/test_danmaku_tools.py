import json

import pytest

import astrbot_plugin_biliVideo.main as main_module
from astrbot_plugin_biliVideo.main import BiliVideoPlugin
from astrbot_plugin_biliVideo.services import bilibili_danmaku
from astrbot_plugin_biliVideo.services.bilibili_danmaku import (
    parse_color,
    parse_progress,
)

LOGGED_IN = {"SESSDATA": "s", "bili_jct": "csrf123"}

VIDEO = {
    "aid": 170001,
    "title": "多P视频",
    "pages": [
        {"cid": 1001, "page": 1, "duration": 60},
        {"cid": 1002, "page": 2, "duration": 300},
    ],
}


def make_plugin(cookies=LOGGED_IN):
    plugin = BiliVideoPlugin.__new__(BiliVideoPlugin)
    plugin.bili_cookies = dict(cookies)
    plugin._check_access = lambda _event: True
    plugin._debug_mode = False
    plugin.config = {}
    return plugin


@pytest.mark.parametrize(
    "value, expected",
    [("", 0), ("90", 90), ("1:30", 90), ("01:02:03", 3723), ("12.5", 12.5)],
)
def test_parse_progress(value, expected):
    assert parse_progress(value) == expected


@pytest.mark.parametrize("value", ["1:75", "a", "-3", "1:2:3:4"])
def test_parse_progress_rejects(value):
    with pytest.raises(ValueError):
        parse_progress(value)


def test_parse_color():
    assert parse_color("") == 0xFFFFFF
    assert parse_color("#FE0302") == 0xFE0302
    with pytest.raises(ValueError):
        parse_color("red")


def patch_video(monkeypatch):
    sent = []

    async def fake_video_info(bvid, cookies=None):
        return VIDEO

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return {"dmid": "42", "visible": True}

    monkeypatch.setattr(main_module, "get_video_info", fake_video_info)
    monkeypatch.setattr(main_module, "send_video_danmaku", fake_send)
    return sent


@pytest.mark.asyncio
async def test_video_danmaku_uses_page_from_link(monkeypatch):
    sent = patch_video(monkeypatch)
    plugin = make_plugin()
    result = json.loads(
        await plugin.bilibili_send_video_danmaku(
            None,
            "https://www.bilibili.com/video/BV1yW4y1j7Ft?p=2",
            "前方\n高能",
            time="1:30",
            mode="top",
            color="FE0302",
        )
    )
    assert result["success"] and result["dmid"] == "42" and result["page"] == 2
    assert sent == [
        {
            "aid": 170001,
            "bvid": "BV1yW4y1j7Ft",
            "cid": 1002,
            "text": "前方 高能",
            "progress_ms": 90000,
            "mode": 5,
            "color": 0xFE0302,
            "cookies": LOGGED_IN,
        }
    ]


@pytest.mark.asyncio
async def test_video_danmaku_rejects_bad_input(monkeypatch):
    sent = patch_video(monkeypatch)
    plugin = make_plugin()
    cases = [
        dict(video="BV1yW4y1j7Ft", text="hi", time="61"),  # 超出 P1 时长
        dict(video="BV1yW4y1j7Ft", text="hi", page=3),
        dict(video="BV1yW4y1j7Ft", text="x" * 101),
        dict(video="BV1yW4y1j7Ft", text="   "),
        dict(video="BV1yW4y1j7Ft", text="hi", mode="left"),
    ]
    for case in cases:
        result = json.loads(await plugin.bilibili_send_video_danmaku(None, **case))
        assert result["success"] is False, case
    no_csrf = make_plugin({"SESSDATA": "s"})
    result = json.loads(await no_csrf.bilibili_send_video_danmaku(None, "BV1yW4y1j7Ft", "hi"))
    assert "登录" in result["error"]
    assert sent == []


@pytest.mark.asyncio
async def test_live_danmaku_resolves_short_id(monkeypatch):
    sent = []

    async def fake_live_room(room_id, cookies=None):
        assert room_id == 6
        return {
            "room_id": 7734200,
            "title": "测试直播",
            "live_status": "直播中",
            "anchor": {"name": "主播"},
            "url": "https://live.bilibili.com/7734200",
        }

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return {"message": ""}

    monkeypatch.setattr(main_module, "get_live_room", fake_live_room)
    monkeypatch.setattr(main_module, "send_live_danmaku", fake_send)
    plugin = make_plugin()
    result = json.loads(
        await plugin.bilibili_send_live_danmaku(None, "https://live.bilibili.com/6", "晚上好")
    )
    assert result["success"] and result["room_id"] == 7734200
    assert sent == [{"room_id": 7734200, "text": "晚上好", "cookies": LOGGED_IN}]


@pytest.mark.asyncio
async def test_send_functions_post_csrf_and_detect_filter(monkeypatch):
    posts = []
    replies = iter([{"code": 0, "data": {"dmid_str": "99"}}, {"code": 0, "message": ""}, {"code": 0, "message": "f"}])

    async def fake_post(url, data, cookies=None, referer=""):
        posts.append((url, data, referer))
        return next(replies)

    monkeypatch.setattr(bilibili_danmaku, "post_form_json", fake_post)
    video = await bilibili_danmaku.send_video_danmaku(
        aid=1, bvid="BV1", cid=2, text="hi", progress_ms=500, cookies=LOGGED_IN
    )
    assert video["dmid"] == "99"
    url, data, referer = posts[0]
    assert url == bilibili_danmaku.VIDEO_DANMAKU_URL
    assert (data["oid"], data["aid"], data["progress"], data["csrf"]) == (2, 1, 500, "csrf123")
    assert referer.endswith("/video/BV1")

    await bilibili_danmaku.send_live_danmaku(room_id=5, text="hi", cookies=LOGGED_IN)
    _, data, _ = posts[1]
    assert (data["roomid"], data["csrf"], data["csrf_token"]) == (5, "csrf123", "csrf123")

    with pytest.raises(RuntimeError, match="屏蔽词"):
        await bilibili_danmaku.send_live_danmaku(room_id=5, text="bad", cookies=LOGGED_IN)
