import json

import pytest

import astrbot_plugin_biliVideo.main as main_module
from astrbot_plugin_biliVideo.main import BiliVideoPlugin
from astrbot_plugin_biliVideo.services import bilibili_interact
from astrbot_plugin_biliVideo.services.bilibili_interact import (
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

    monkeypatch.setattr(bilibili_interact, "post_form_json", fake_post)
    video = await bilibili_interact.send_video_danmaku(
        aid=1, bvid="BV1", cid=2, text="hi", progress_ms=500, cookies=LOGGED_IN
    )
    assert video["dmid"] == "99"
    url, data, referer = posts[0]
    assert url == bilibili_interact.VIDEO_DANMAKU_URL
    assert (data["oid"], data["aid"], data["progress"], data["csrf"]) == (2, 1, 500, "csrf123")
    assert referer.endswith("/video/BV1")

    await bilibili_interact.send_live_danmaku(room_id=5, text="hi", cookies=LOGGED_IN)
    _, data, _ = posts[1]
    assert (data["roomid"], data["csrf"], data["csrf_token"]) == (5, "csrf123", "csrf123")

    with pytest.raises(RuntimeError, match="屏蔽词"):
        await bilibili_interact.send_live_danmaku(room_id=5, text="bad", cookies=LOGGED_IN)


@pytest.mark.asyncio
async def test_comment_tool_routes_target_and_reply(monkeypatch):
    sent = []

    async def fake_video_info(bvid, cookies=None):
        return VIDEO

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return {"rpid": "555", "toast": "发送成功"}

    monkeypatch.setattr(main_module, "get_video_info", fake_video_info)
    monkeypatch.setattr(main_module, "send_comment", fake_send)
    plugin = make_plugin()

    result = json.loads(await plugin.bilibili_send_comment(None, "BV1yW4y1j7Ft", " 第一行\n第二行 "))
    assert result["success"] and result["rpid"] == "555"
    assert sent[-1] == {
        "oid": 170001,
        "comment_type": 1,
        "text": "第一行\n第二行",
        "root": 0,
        "parent": 0,
        "cookies": LOGGED_IN,
    }

    await plugin.bilibili_send_comment(None, "cv123", "回复", root="10", parent="11")
    assert (sent[-1]["oid"], sent[-1]["comment_type"], sent[-1]["root"], sent[-1]["parent"]) == (123, 12, 10, 11)

    for case in (dict(text=""), dict(text="hi", root="abc")):
        bad = json.loads(await plugin.bilibili_send_comment(None, "BV1yW4y1j7Ft", **case))
        assert bad["success"] is False
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_send_comment_signs_and_sets_reply_fields(monkeypatch):
    calls = []

    async def fake_post(url, data, cookies=None, referer="", params=None, wbi=False):
        calls.append((url, data, params, wbi))
        return {"code": 0, "data": {"rpid_str": "777", "success_toast": "发送成功"}}

    monkeypatch.setattr(bilibili_interact, "post_form_json", fake_post)
    result = await bilibili_interact.send_comment(
        oid=1, comment_type=1, text="hi", root=10, cookies=LOGGED_IN
    )
    assert result == {"rpid": "777", "toast": "发送成功"}
    url, data, params, wbi = calls[0]
    assert url == bilibili_interact.COMMENT_ADD_URL and wbi
    assert (data["root"], data["parent"], data["csrf"]) == (10, 10, "csrf123")
    assert "dm_img_list" in params

    await bilibili_interact.send_comment(oid=1, comment_type=1, text="hi", cookies=LOGGED_IN)
    assert "root" not in calls[1][1]
    with pytest.raises(ValueError):
        await bilibili_interact.send_comment(oid=1, comment_type=1, text="hi", parent=3, cookies=LOGGED_IN)
