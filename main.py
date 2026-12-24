"""
BiliVideo 视频总结插件

订阅 B站 UP主，定时/手动生成 AI 视频总结并推送到聊天
"""

import asyncio
import json
import os
import re
import uuid
from typing import List

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.message_components import Plain, Image, Reply
from astrbot.api import llm_tool, logger
from astrbot.api.provider import ProviderRequest

from .services.subscription import SubscriptionManager
from .services.bilibili_api import (
    get_comments,
    get_latest_videos,
    get_up_info,
    get_video_comments,
    get_video_info,
    resolve_short_url,
    search_up_by_name,
)
from .services.bilibili_resources import (
    find_episode,
    format_bangumi_season,
    format_ts,
    get_article,
    get_audio,
    get_bangumi_season,
    get_bvid_by_aid,
    get_live_room,
    get_live_stream,
    get_opus,
    get_user_card,
    get_user_live_room,
    search_by_type,
)
from .services.bilibili_danmaku import (
    LIVE_MAX_SECONDS,
    format_video_danmaku,
    get_live_history,
    get_video_danmaku,
    listen_live_danmaku,
    peak_minutes,
    sample_evenly,
)
from .services.bilibili_interact import (
    VIDEO_DANMAKU_MAX_CHARS,
    clean_text as clean_danmaku_text,
    parse_color as parse_danmaku_color,
    parse_mode as parse_danmaku_mode,
    parse_progress as parse_danmaku_progress,
    require_login as require_danmaku_login,
    send_comment,
    send_live_danmaku,
    send_video_danmaku,
)
from .services.bilibili_login import BilibiliLogin
from .services.note_service import NoteService
from .utils.url_parser import (
    detect_platform,
    extract_bilibili_mid,
    parse_bilibili_target,
)
from .utils.md_to_image import render_note_image_async
from .utils.env_manager import EnvManager
from .utils.browser import close_browser


class BiliVideoPlugin(Star):
    """BiliVideo 视频总结插件"""

    def __init__(self, context: Context, config: dict):
        super().__init__(context)

        self.data_dir = str(StarTools.get_data_dir("astrbot_plugin_bilivideo"))
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(os.path.join(self.data_dir, "images"), exist_ok=True)

        self.config = config

        self._debug_mode = bool(self.config.get("debug_mode", False))
        if self._debug_mode:
            logger.info("═══════════ [BiliVideo] Debug 模式已启用 ═══════════")

        self._log("══════ [BiliVideo] 插件初始化开始 ══════")
        secret_keys = {"cookies", "llm_api_key", "local_multimodal_infra_token"}
        self._log(
            f"配置内容: { {k: v for k, v in self.config.items() if k not in secret_keys} }"
        )

        # Playwright 环境管理器
        self.env_manager = EnvManager(self.data_dir)
        self._playwright_ready = False

        # B站扫码登录服务
        self.bili_login = BilibiliLogin(self.data_dir)
        self.bili_cookies = self.bili_login.get_cookies()
        self._log(f"Cookie 状态: {'已加载, keys=' + str(list(self.bili_cookies.keys())) if self.bili_cookies else '无'}")

        # 解析群聊访问控制 - 总结功能
        self.access_mode = self.config.get("access_mode", "blacklist")
        self.group_list = self._parse_list(
            str(self.config.get("group_list", ""))
        )
        self._log(f"总结功能访问控制: mode={self.access_mode}, group_list={self.group_list}")

        # 解析群聊访问控制 - B站链接识别
        self.detect_access_mode = self.config.get("detect_access_mode", "blacklist")
        self.detect_group_list = self._parse_list(
            str(self.config.get("detect_group_list", ""))
        )
        self._log(f"B站链接识别访问控制: mode={self.detect_access_mode}, group_list={self.detect_group_list}")

        # 初始化服务
        local_infra_base_url, local_infra_token, local_infra_model = (
            self._local_infra_settings()
        )
        self.subscription_mgr = SubscriptionManager(self.data_dir)
        self.note_service = NoteService(
            data_dir=self.data_dir,
            cookies=self.bili_cookies if self.bili_cookies else None,
            asr_provider=str(self.config.get("asr_provider", "bcut")),
            local_infra_base_url=local_infra_base_url,
            local_infra_token=local_infra_token,
            local_infra_model=local_infra_model,
            asr_timeout=int(self.config.get("asr_timeout", 600)),
            timestamp_granularity_sec=int(
                self.config.get("asr_timestamp_granularity_sec", 10)
            ),
            speaker_diarization=bool(
                self.config.get("asr_speaker_diarization", True)
            ),
            local_infra_settings=self._local_infra_settings,
        )

        # 从配置加载推送目标（与命令添加的合并，不重复）
        self._load_push_targets_from_config()

        # 定时任务
        self._check_task = None
        self._side_tasks: set[asyncio.Task] = set()
        self._running = False

        # 启动定时检查
        if self.config.get("enable_auto_push", True):
            self._running = True
            self._check_task = asyncio.create_task(self._scheduled_check_loop())
            self._log("定时检查任务已启动")
        else:
            self._log("定时推送已禁用")

        # LLM Provider 配置
        self.llm_provider = self.config.get("llm_provider", "astrbot")
        self.llm_api_base = str(self.config.get("llm_api_base", "")).rstrip("/")
        self.llm_api_key = str(self.config.get("llm_api_key", ""))
        self.llm_model = str(self.config.get("llm_model", "gpt-4o-mini"))
        self._log(f"LLM Provider: {self.llm_provider}")

        # B站链接自动识别
        self.enable_miniapp_detect = bool(self.config.get("enable_miniapp_detect", False))
        self._log(f"B站链接自动识别: {'启用' if self.enable_miniapp_detect else '禁用'}")
        self._log("提示: 可用 /识别开关 命令实时切换")

        self._log("══════ [BiliVideo] 插件初始化完成 ══════")

        if self.bili_login.is_logged_in():
            logger.info("BiliVideo 插件已加载（B站已登录）")
        else:
            logger.info("BiliVideo 插件已加载（B站未登录，请发送 /B站登录 扫码）")

    # ==================== 工具方法 ====================

    def _log(self, msg: str):
        """Debug 日志输出 —— 使用 logger.info 确保始终可见"""
        if self._debug_mode:
            logger.info(f"[BiliVideo/DBG] {msg}")

    def _log_always(self, msg: str):
        """始终输出的日志"""
        logger.info(f"[BiliVideo] {msg}")

    async def _init_playwright(self):
        """初始化 Playwright 环境"""
        if self.env_manager.is_installed():
            self._playwright_ready = True
            self._log("[Playwright] 已安装，跳过初始化")
            return True

        try:
            await self.env_manager.install_dependencies()
            self._playwright_ready = self.env_manager.is_installed()
            return self._playwright_ready
        except Exception as e:
            logger.error(f"Playwright 初始化失败: {e}")
            return False

    _SHORT_LINK_HOSTS = ("b23.tv", "bili2233.cn", "bili22.cn", "bili23.cn", "bili33.cn")

    async def _resolve_tool_target(self, value: str):
        """识别 B站资源 ID/链接，短链先解析；返回 (kind, id) 或 None。"""
        value = (value or "").strip()
        if any(host in value.lower() for host in self._SHORT_LINK_HOSTS):
            short = re.search(r"https?://\S+", value)
            value = await resolve_short_url(short.group(0) if short else f"https://{value}") or value
        return parse_bilibili_target(value)

    async def _resolve_bangumi_episode(self, kind: str, value: str) -> dict:
        """ep/ss 号解析为具体分集；多集剧集的 ss 号无法确定分集。"""
        cookies = self.bili_cookies or None
        if kind == "episode":
            season = await get_bangumi_season(ep_id=int(value), cookies=cookies)
            episode = find_episode(season, int(value))
            if not episode:
                raise RuntimeError(f"未找到分集 ep{value}")
            return episode
        season = await get_bangumi_season(season_id=int(value), cookies=cookies)
        episodes = season.get("episodes") or []
        if len(episodes) != 1:
            raise ValueError(
                f"ss{value} 共 {len(episodes)} 集，请提供具体分集 ep 号或链接"
                "（可先调用 bilibili_get_bangumi_info 查看分集列表）"
            )
        return find_episode(season, episodes[0].get("ep_id") or episodes[0].get("id"))

    async def _resolve_tool_bvid(self, video: str) -> str:
        """把 BV/av 号、视频链接、番剧分集 ep 链接或 b23 短链统一为 BV 号。"""
        kind, value = await self._resolve_tool_target(video) or (None, None)
        if kind == "video":
            return value
        if kind == "video_aid":
            return await get_bvid_by_aid(int(value), cookies=self.bili_cookies or None)
        if kind in ("episode", "season"):
            episode = await self._resolve_bangumi_episode(kind, value)
            if not episode.get("bvid"):
                raise RuntimeError(f"分集 ep{episode.get('ep_id')} 没有对应的视频")
            return episode["bvid"]
        raise ValueError("请提供有效的 B站 BV/av 号、视频链接、番剧分集 ep 链接或 b23.tv 短链")

    async def _resolve_comment_target(self, target: str) -> tuple:
        """评论区目标 → (kind, id, oid, comment_type)。"""
        cookies = self.bili_cookies or None
        kind, value = await self._resolve_tool_target(target) or (None, None)
        if kind == "video_aid":
            oid, comment_type = int(value), 1
        elif kind in ("video", "episode", "season"):
            bvid = await self._resolve_tool_bvid(target)
            info = await get_video_info(bvid, cookies=cookies)
            if not info:
                raise RuntimeError(f"未找到视频 {bvid}")
            oid, comment_type = int(info["aid"]), 1
        elif kind == "article":
            oid, comment_type = int(value), 12
        elif kind == "audio":
            oid, comment_type = int(value), 14
        elif kind == "opus":
            opus = await get_opus(value, cookies=cookies)
            if not opus["comment_type"] or not opus["comment_oid"]:
                raise RuntimeError("该动态没有评论区")
            oid, comment_type = int(opus["comment_oid"]), opus["comment_type"]
        else:
            raise ValueError("请提供视频、番剧分集、专栏、动态或音频的 ID/链接")
        return kind, value, oid, comment_type

    @staticmethod
    def _pick_video_page(video: str, info: dict, page: int = 0) -> tuple:
        """分 P 序号（从 1 开始，0 表示取链接里的 ?p=，没有则第 1 P）→ (序号, 分 P 信息)。"""
        pages = info.get("pages") or []
        if not page:
            url_page = re.search(r"[?&]p=(\d+)", video or "")
            page = int(url_page.group(1)) if url_page else 1
        page = int(page)
        if not 1 <= page <= len(pages):
            raise ValueError(f"视频共 {len(pages)} P，page 应在 1-{len(pages)} 之间")
        return page, pages[page - 1]

    async def _resolve_tool_room_id(self, room: str) -> int:
        """直播间号/短号、直播间链接、主播空间链接或 UID:数字 → 直播间号（可能是短号）。"""
        value = (room or "").strip()
        uid_match = re.fullmatch(r"(?i)uid[:：]?\s*(\d+)", value)
        target = None
        if not value.isdigit() and not uid_match:
            target = await self._resolve_tool_target(value)
        if value.isdigit():
            return int(value)
        if target and target[0] == "live":
            return int(target[1])
        if uid_match or (target and target[0] == "user"):
            mid = uid_match.group(1) if uid_match else target[1]
            user_room = await get_user_live_room(mid, cookies=self.bili_cookies or None)
            if not user_room:
                raise RuntimeError(f"用户 {mid} 没有开通直播间")
            return int(user_room["room_id"])
        raise ValueError("请提供直播间号、直播间链接、主播空间链接或 UID:数字")

    async def _resolve_tool_mid(self, user: str) -> str:
        """UID、空间链接、UID:xxx 或昵称 → UID。"""
        value = (user or "").strip()
        if not value:
            raise ValueError("user 不能为空")
        match = re.fullmatch(r"(?i)(?:uid[:：]?\s*)?(\d+)", value)
        if match:
            return match.group(1)
        target = await self._resolve_tool_target(value)
        if target and target[0] == "user":
            return target[1]
        found = await search_up_by_name(value, cookies=self.bili_cookies or None)
        if not found or not found.get("mid"):
            raise RuntimeError(f"未找到用户: {value}")
        return found["mid"]

    @staticmethod
    def _tool_json(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    def _tool_denied(self, event: AstrMessageEvent) -> str | None:
        if self._check_access(event):
            return None
        return self._tool_json({"success": False, "error": "当前会话无权使用 B站工具"})

    def _guest_comment_note(self, comments: dict) -> dict:
        if not self.bili_cookies:
            comments["note"] = (
                "B站未登录，评论区仅返回前几条且无法翻页；管理员可发送 /B站登录 扫码获取完整评论"
            )
        return comments

    @staticmethod
    def _clip_text(text: str, max_chars: int, low: int = 1000, high: int = 50000) -> dict:
        max_chars = min(high, max(low, int(max_chars)))
        text = text or ""
        return {
            "content": text[:max_chars],
            "text_length": len(text),
            "truncated": len(text) > max_chars,
        }

    @staticmethod
    def _transcript_tool_payload(transcript, max_chars: int) -> dict:
        max_chars = min(50000, max(1000, int(max_chars)))
        lines = []
        used = 0
        returned_segments = 0
        for segment in transcript.segments:
            total_seconds = max(0, int(segment.start))
            hours, remainder = divmod(total_seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            timestamp = (
                f"{hours:02d}:{minutes:02d}:{seconds:02d}"
                if hours
                else f"{minutes:02d}:{seconds:02d}"
            )
            speaker = f" [{segment.speaker}]" if segment.speaker else ""
            line = f"[{timestamp}]{speaker} {segment.text.strip()}"
            if used + len(line) + 1 > max_chars:
                remaining = max_chars - used
                if remaining > 0:
                    lines.append(line[:remaining])
                break
            lines.append(line)
            used += len(line) + 1
            returned_segments += 1

        raw = transcript.raw if isinstance(transcript.raw, dict) else {}
        source_used = raw.get("source") or "unknown"
        return {
            "source": source_used,
            "language": transcript.language,
            "content": "\n".join(lines),
            "text_length": len(transcript.full_text),
            "total_segments": len(transcript.segments),
            "returned_segments": returned_segments,
            "truncated": returned_segments < len(transcript.segments),
        }

    # ==================== Agent 工具 ====================

    @llm_tool("bilibili_search")
    async def bilibili_search(
        self,
        event: AstrMessageEvent,
        keyword: str,
        search_type: str = "video",
        page: int = 1,
        limit: int = 10,
        order: str = "",
    ) -> str:
        """按类型搜索 B站内容：视频、用户/UP主、直播、番剧、影视、专栏、音乐。找到目标后再用对应的详情工具读取。

        Args:
            keyword(string): 搜索关键词。
            search_type(string): 可选。搜索类型：video(视频，默认)、user(用户/UP主)、live(直播间+主播)、live_room(仅直播间)、live_user(仅主播)、bangumi(番剧)、movie(影视：电影/电视剧/纪录片/综艺)、article(专栏文章)、music(音乐区视频)。
            page(number): 可选。结果页码，默认 1，每页最多 20 条。
            limit(number): 可选。返回数量，范围 1-20，默认 10；live 类型对直播间和主播分别生效。
            order(string): 可选。排序，留空为默认。video/music：totalrank(综合)、click(播放)、pubdate(最新)、dm(弹幕)、stow(收藏)、scores(评论)；article：totalrank、click、pubdate、attention(点赞)、scores；live/live_room：online(人气)、live_time(最新开播)；user：fans(粉丝数)、level(等级)。

        Returns:
            str: JSON 格式的搜索结果。
        """
        if denied := self._tool_denied(event):
            return denied
        try:
            result = await search_by_type(
                keyword,
                search_type=search_type,
                page=page,
                limit=limit,
                order=order,
                cookies=self.bili_cookies or None,
            )
            return self._tool_json(
                {"success": True, "keyword": keyword, "count": len(result["results"]), **result}
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 搜索失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_video_info")
    async def bilibili_get_video_info(
        self,
        event: AstrMessageEvent,
        video: str,
        include_comments: bool = False,
        comment_limit: int = 10,
        comment_sort: str = "hot",
        comment_offset: str = "",
    ) -> str:
        """获取 B站视频详情（也支持番剧/影视分集），可选拉取评论区。适合在提取内容前核对标题、UP主、简介、时长和播放数据，或了解观众评价、评论区讨论。

        Args:
            video(string): BV/av 号、完整视频链接、番剧分集 ep 号/链接或 b23.tv 短链。
            include_comments(boolean): 可选。是否同时拉取评论区，默认 false。用户询问评论、观众反馈、弹幕外的讨论时设为 true。
            comment_limit(number): 可选。每页主楼评论数量，范围 1-20，默认 10（首页置顶评论额外附加）。每条主楼附带最多 3 条楼中楼。
            comment_sort(string): 可选。评论排序：hot(按热度，默认，含置顶评论) 或 time(按时间最新)。
            comment_offset(string): 可选。评论翻页游标，填上一次结果中的 comments.next_offset；首页留空。

        Returns:
            str: JSON 格式的视频详情；include_comments 为 true 时包含 comments 字段。
        """
        if denied := self._tool_denied(event):
            return denied
        try:
            bvid = await self._resolve_tool_bvid(video)
            info = await get_video_info(bvid, cookies=self.bili_cookies or None)
            if not info:
                raise RuntimeError(f"未找到视频 {bvid}")
            info["url"] = f"https://www.bilibili.com/video/{bvid}"
            result = {"success": True, "video": info}
            if include_comments or comment_offset:
                try:
                    result["comments"] = self._guest_comment_note(
                        await get_video_comments(
                            info["aid"],
                            limit=comment_limit,
                            sort=comment_sort,
                            offset=comment_offset,
                            cookies=self.bili_cookies or None,
                        )
                    )
                except Exception as e:
                    result["comments_error"] = str(e)
            return self._tool_json(result)
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取视频详情失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_video_content")
    async def bilibili_get_video_content(
        self,
        event: AstrMessageEvent,
        video: str,
        source: str = "auto",
        max_chars: int = 20000,
    ) -> str:
        """提取 B站视频（含番剧/影视分集、音乐视频）的字幕或 ASR 转写，返回带时间戳的内容。先搜索再阅读视频时调用。

        Args:
            video(string): BV/av 号、完整视频链接、番剧分集 ep 号/链接或 b23.tv 短链。
            source(string): 可选。auto 优先平台字幕、无字幕时 ASR；subtitle 只取字幕；asr 强制使用配置的 ASR 提供商。
            max_chars(number): 可选。返回内容最大字符数，范围 1000-50000，默认 20000。

        Returns:
            str: JSON 格式的视频信息、内容来源和带时间戳文本。
        """
        if denied := self._tool_denied(event):
            return denied
        try:
            bvid = await self._resolve_tool_bvid(video)
            video_url = f"https://www.bilibili.com/video/{bvid}"
            info_task = get_video_info(bvid, cookies=self.bili_cookies or None)
            transcript_task = self.note_service.extract_content(
                video_url,
                source=source,
                quality=self.config.get("download_quality", "fast"),
            )
            info, transcript = await asyncio.gather(info_task, transcript_task)
            content = self._transcript_tool_payload(transcript, max_chars)
            return self._tool_json(
                {
                    "success": True,
                    "bvid": bvid,
                    "url": video_url,
                    "title": (info or {}).get("title", ""),
                    "uploader": (info or {}).get("owner_name", ""),
                    "duration": (info or {}).get("duration", 0),
                    **content,
                }
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 提取视频内容失败: {e}", exc_info=True)
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_user_info")
    async def bilibili_get_user_info(
        self,
        event: AstrMessageEvent,
        user: str,
        include_videos: bool = False,
        video_limit: int = 5,
    ) -> str:
        """获取 B站用户/UP主资料：昵称、签名、等级、粉丝、投稿数、认证、直播间，可选附带最新投稿。

        Args:
            user(string): UID、空间链接(space.bilibili.com/...) 或昵称；昵称会先搜索匹配用户。
            include_videos(boolean): 可选。是否附带最新投稿视频，默认 false。
            video_limit(number): 可选。最新投稿数量，范围 1-20，默认 5。

        Returns:
            str: JSON 格式的用户资料。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            mid = await self._resolve_tool_mid(user)
            result = {"success": True, "user": await get_user_card(mid, cookies=cookies)}
            try:
                result["user"]["live_room"] = await get_user_live_room(mid, cookies=cookies)
            except Exception as e:
                self._log(f"[Tool] 获取用户直播间失败: {e}")
            if include_videos:
                videos = await get_latest_videos(
                    mid, count=min(20, max(1, int(video_limit))), cookies=cookies
                )
                for video in videos:
                    video["pubdate"] = format_ts(video.get("pubdate"))
                    video["url"] = f"https://www.bilibili.com/video/{video['bvid']}"
                result["latest_videos"] = videos
                if not videos and not self.bili_cookies:
                    result["latest_videos_note"] = (
                        "B站未登录时投稿列表常被风控拦截；管理员可发送 /B站登录 扫码"
                    )
            return self._tool_json(result)
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取用户信息失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_live_room")
    async def bilibili_get_live_room(self, event: AstrMessageEvent, room: str) -> str:
        """获取 B站直播间信息：标题、直播状态、开播时间、分区、人气、关注数、简介和主播资料。

        Args:
            room(string): 直播间号（支持短号）、直播间链接(live.bilibili.com/...)；也可传主播空间链接或 "UID:数字" 按主播查直播间。

        Returns:
            str: JSON 格式的直播间信息。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            room_id = await self._resolve_tool_room_id(room)
            return self._tool_json(
                {"success": True, "live_room": await get_live_room(room_id, cookies=cookies)}
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取直播间信息失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_live_stream")
    async def bilibili_get_live_stream(
        self,
        event: AstrMessageEvent,
        room: str,
        quality: int = 10000,
    ) -> str:
        """获取 B站直播间的实时拉流地址，用于"看直播"：拿到地址后在沙箱里用 ffmpeg 截帧、录片段或抽音频，再用已有的图片/语音理解能力分析内容。地址带签名、绑定本机出口且会过期，只在沙箱内拉流用，不要发给用户；过期或拉流失败时重新调用本工具。

        Args:
            room(string): 直播间号（支持短号）、直播间链接(live.bilibili.com/...)；也可传主播空间链接或 "UID:数字" 按主播查直播间。
            quality(number): 可选。期望清晰度 qn：10000 原画(默认)、400 蓝光、250 超清、150 高清、80 流畅；实际以返回的 quality 为准，未登录时 B站通常最高给到超清。

        Returns:
            str: JSON 格式的直播间信息、拉流地址（flv 优先，HLS 备选）和 ffmpeg 用法示例。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            room_info = await get_live_room(
                await self._resolve_tool_room_id(room), cookies=cookies
            )
            stream = await get_live_stream(
                int(room_info["room_id"]), qn=int(quality or 10000), cookies=cookies
            )
            result = {
                "success": True,
                "room": {
                    key: room_info.get(key)
                    for key in ("room_id", "title", "area", "online", "live_time", "url")
                },
                "anchor": (room_info.get("anchor") or {}).get("name", ""),
                **stream,
                "ffmpeg_input": (
                    f"-referer {stream['headers']['Referer']} "
                    f"-user_agent '{stream['headers']['User-Agent']}' -i '<url>'"
                ),
                "usage": "把 <url> 换成 streams[0].url（失败时换 backup_url 或下一条）；flv 可 -c copy 存 .flv",
                "ffmpeg_examples": {
                    "frame": "ffmpeg <ffmpeg_input> -frames:v 1 -y frame.jpg",
                    "frames_every_5s_for_30s": "ffmpeg <ffmpeg_input> -t 30 -vf fps=1/5 -y frame_%02d.jpg",
                    "clip_30s": "ffmpeg <ffmpeg_input> -t 30 -c copy -y clip.flv",
                    "audio_30s_16k_wav": "ffmpeg <ffmpeg_input> -t 30 -vn -ac 1 -ar 16000 -y audio.wav",
                },
            }
            if not self.bili_cookies:
                result["note"] = "B站未登录，清晰度通常被限制在超清；管理员可发送 /B站登录 扫码"
            return self._tool_json(result)
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取直播流失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_bangumi_info")
    async def bilibili_get_bangumi_info(
        self,
        event: AstrMessageEvent,
        bangumi: str,
        episode_offset: int = 0,
        episode_limit: int = 30,
    ) -> str:
        """获取 B站番剧/影视（电影、电视剧、纪录片、国创、综艺）详情：简介、评分、播放数据、更新进度、声优/演职人员和分集列表。分集的评论区用 bilibili_get_comments，字幕/转写用 bilibili_get_video_content，传分集的 ep 链接或 BV 号即可。

        Args:
            bangumi(string): 剧集 ss 号、分集 ep 号、md 号或对应链接（如 bilibili.com/bangumi/play/ep123）。
            episode_offset(number): 可选。分集列表起始位置，默认 0，用于长篇剧集翻页。
            episode_limit(number): 可选。返回的分集数量，范围 1-100，默认 30。

        Returns:
            str: JSON 格式的剧集详情；传入 ep 时附带 current_episode。
        """
        if denied := self._tool_denied(event):
            return denied
        try:
            kind, value = await self._resolve_tool_target(bangumi) or (None, None)
            keys = {"season": "season_id", "episode": "ep_id", "media": "media_id"}
            if kind not in keys:
                raise ValueError("请提供番剧/影视的 ss、ep、md 号或对应链接")
            season = await get_bangumi_season(
                **{keys[kind]: int(value)}, cookies=self.bili_cookies or None
            )
            info = format_bangumi_season(season, episode_offset, episode_limit)
            if kind == "episode":
                info["current_episode"] = find_episode(season, int(value))
            return self._tool_json({"success": True, "bangumi": info})
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取番剧信息失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_article")
    async def bilibili_get_article(
        self,
        event: AstrMessageEvent,
        article: str,
        max_chars: int = 20000,
    ) -> str:
        """获取 B站专栏文章或图文动态的详情与正文（图片以 [图片] 占位）。评论区用 bilibili_get_comments。

        Args:
            article(string): 专栏 cv 号、专栏链接(bilibili.com/read/cv...)、opus 链接(bilibili.com/opus/...) 或动态链接(t.bilibili.com/...)。
            max_chars(number): 可选。正文最大字符数，范围 1000-50000，默认 20000。

        Returns:
            str: JSON 格式的文章信息和正文。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            kind, value = await self._resolve_tool_target(article) or (None, None)
            if kind == "article":
                data = await get_article(int(value), cookies=cookies)
            elif kind == "opus":
                data = await get_opus(value, cookies=cookies)
            else:
                raise ValueError("请提供专栏 cv 号、专栏链接、opus 链接或动态链接")
            data.update(self._clip_text(data.get("content") or "", max_chars))
            return self._tool_json({"success": True, "article": data})
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取专栏失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_music")
    async def bilibili_get_music(
        self,
        event: AstrMessageEvent,
        song: str,
        include_lyrics: bool = True,
        max_chars: int = 10000,
    ) -> str:
        """获取 B站音频（au 号）详情和带时间轴的歌词。音乐区视频（BV 号）请用 bilibili_get_video_info / bilibili_get_video_content。

        Args:
            song(string): 音频 au 号或链接(bilibili.com/audio/au...)。
            include_lyrics(boolean): 可选。是否返回歌词，默认 true。
            max_chars(number): 可选。歌词最大字符数，范围 500-50000，默认 10000。

        Returns:
            str: JSON 格式的音频信息；若关联了视频会给出 bvid，可继续获取视频转写。
        """
        if denied := self._tool_denied(event):
            return denied
        try:
            kind, value = await self._resolve_tool_target(song) or (None, None)
            if kind == "video":
                raise ValueError("这是视频 BV 号，请使用 bilibili_get_video_info / bilibili_get_video_content")
            if kind != "audio":
                raise ValueError("请提供音频 au 号或音频链接")
            data = await get_audio(
                int(value), include_lyrics=include_lyrics, cookies=self.bili_cookies or None
            )
            if include_lyrics:
                lyrics = self._clip_text(data.pop("lyrics", ""), max_chars, low=500)
                data["lyrics"] = lyrics["content"]
                data["lyrics_truncated"] = lyrics["truncated"]
            return self._tool_json({"success": True, "music": data})
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取音频失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_comments")
    async def bilibili_get_comments(
        self,
        event: AstrMessageEvent,
        target: str,
        limit: int = 10,
        sort: str = "hot",
        offset: str = "",
    ) -> str:
        """获取 B站评论区：视频、番剧/影视分集、专栏、图文动态、音频均可。返回主楼评论（含置顶标记、IP 属地、最多 3 条楼中楼）。

        Args:
            target(string): BV/av 号、视频链接、分集 ep 号/链接、专栏 cv 号/链接、opus/动态链接、音频 au 号/链接或 b23.tv 短链。
            limit(number): 可选。每页主楼评论数量，范围 1-20，默认 10（首页置顶评论额外附加）。
            sort(string): 可选。hot(按热度，默认，含置顶评论) 或 time(按时间最新)。
            offset(string): 可选。翻页游标，填上一次结果中的 next_offset；首页留空。

        Returns:
            str: JSON 格式的评论列表。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            kind, value, oid, comment_type = await self._resolve_comment_target(target)
            comments = await get_comments(
                oid,
                comment_type,
                limit=limit,
                sort=sort,
                offset=offset,
                cookies=cookies,
            )
            return self._tool_json(
                {
                    "success": True,
                    "target": {"kind": kind, "id": value, "oid": oid, "comment_type": comment_type},
                    "comments": self._guest_comment_note(comments),
                }
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 获取评论失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_video_danmaku")
    async def bilibili_get_video_danmaku(
        self,
        event: AstrMessageEvent,
        video: str,
        page: int = 0,
        start: str = "",
        end: str = "",
        keyword: str = "",
        limit: int = 200,
    ) -> str:
        """读取 B站视频（含番剧/影视分集）的弹幕，按视频时间排序，附弹幕最密集的高能时段。适合了解观众实时反应、找名场面、看某段剧情时大家在说什么。

        Args:
            video(string): BV/av 号、完整视频链接、番剧分集 ep 号/链接或 b23.tv 短链。
            page(number): 可选。多 P 视频的分 P 序号，从 1 开始；默认取链接里的 ?p= 参数，没有则为第 1 P。
            start(string): 可选。起始时间点：秒数或 mm:ss / hh:mm:ss，默认从头。
            end(string): 可选。结束时间点，格式同 start，默认到结尾；一次最多读 2 小时。
            keyword(string): 可选。只返回包含该关键词的弹幕（不区分大小写）。
            limit(number): 可选。最多返回条数，范围 1-1000，默认 200；超出时按时间均匀抽样，高能时段仍按全部弹幕统计。

        Returns:
            str: JSON 格式的弹幕列表（"[mm:ss] 内容"，顶部/底部弹幕带标记）和统计。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            limit = min(1000, max(1, int(limit)))
            begin = parse_danmaku_progress(start)
            stop = parse_danmaku_progress(end)
            if stop and stop <= begin:
                raise ValueError("end 需要晚于 start")
            bvid = await self._resolve_tool_bvid(video)
            info = await get_video_info(bvid, cookies=cookies)
            if not info:
                raise RuntimeError(f"未找到视频 {bvid}")
            page, part = self._pick_video_page(video, info, page)
            duration = int(part.get("duration") or 0)
            if duration and begin >= duration:
                raise ValueError(f"start 超出该 P 时长 {duration} 秒")
            result = await get_video_danmaku(
                int(part["cid"]), duration, begin, stop, cookies=cookies
            )
            items = result["items"]
            if keyword.strip():
                needle = keyword.strip().lower()
                items = [item for item in items if needle in item["text"].lower()]
            picked = sample_evenly(items, limit)
            payload = {
                "success": True,
                "bvid": bvid,
                "title": info.get("title", ""),
                "page": page,
                "duration": duration,
                "range": [begin, result["truncated_at"] or stop or duration],
                "matched": len(items),
                "returned": len(picked),
                "sampled": len(picked) < len(items),
                "peaks": peak_minutes([item["t"] for item in items]),
                "danmaku": [format_video_danmaku(item) for item in picked],
            }
            if result["source"] == "xml_sample":
                payload["note"] = "分段弹幕接口不可用，已退回 XML 接口（B站只给最多几千条抽样）"
            if result["truncated_at"]:
                payload["truncated"] = f"一次最多读 2 小时，只读到 {result['truncated_at']} 秒；用 start 继续读后面"
            return self._tool_json(payload)
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 读取视频弹幕失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_get_live_danmaku")
    async def bilibili_get_live_danmaku(
        self,
        event: AstrMessageEvent,
        room: str,
        seconds: int = 15,
        limit: int = 100,
    ) -> str:
        """读取 B站直播间的弹幕：先给最近的历史弹幕，再实时监听一段时间，收集弹幕和醒目留言(SC)、礼物数。配合 bilibili_get_live_stream 截帧/抽音频，可以了解直播内容和观众反应。监听期间工具会阻塞对应秒数。

        Args:
            room(string): 直播间号（支持短号）、直播间链接(live.bilibili.com/...)；也可传主播空间链接或 "UID:数字" 按主播查直播间。
            seconds(number): 可选。实时监听秒数，范围 0-60，默认 15；0 表示只取历史弹幕。未开播时不监听。
            limit(number): 可选。实时弹幕最多返回条数，范围 1-500，默认 100（超出只计数）。

        Returns:
            str: JSON 格式的历史弹幕、实时弹幕（"[时:分:秒] 昵称: 内容"）、醒目留言和统计。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            seconds = min(LIVE_MAX_SECONDS, max(0, int(seconds)))
            limit = min(500, max(1, int(limit)))
            room_info = await get_live_room(
                await self._resolve_tool_room_id(room), cookies=cookies
            )
            room_id = int(room_info["room_id"])
            result = {
                "success": True,
                "room_id": room_id,
                "title": room_info.get("title", ""),
                "anchor": (room_info.get("anchor") or {}).get("name", ""),
                "live_status": room_info.get("live_status", ""),
            }
            try:
                result["history"] = await get_live_history(room_id, cookies=cookies)
            except Exception as e:
                result["history_error"] = str(e)
            if seconds and room_info.get("live_status") == "直播中":
                live = await listen_live_danmaku(room_id, seconds, limit, cookies=cookies)
                masked = live.pop("names_masked", False)
                result["listened_seconds"] = seconds
                result.update(live)
                if masked:
                    result["note"] = "B站未登录，昵称被打码；管理员可发送 /B站登录 扫码"
            elif seconds:
                result["note"] = "直播间未开播，没有实时弹幕"
            return self._tool_json(result)
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 读取直播弹幕失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_send_video_danmaku")
    async def bilibili_send_video_danmaku(
        self,
        event: AstrMessageEvent,
        video: str,
        text: str,
        time: str = "0",
        page: int = 0,
        mode: str = "scroll",
        color: str = "",
    ) -> str:
        """用已登录的 B站账号向视频（含番剧/影视分集）发送一条弹幕。弹幕公开可见且无法撤回，只在用户明确要求发弹幕时调用，内容按用户要求填写。

        Args:
            video(string): BV/av 号、完整视频链接、番剧分集 ep 号/链接或 b23.tv 短链。
            text(string): 弹幕内容，最多 100 字，换行会被替换为空格。
            time(string): 可选。弹幕出现的视频时间点：秒数（如 "90"）或 mm:ss / hh:mm:ss，默认 0。
            page(number): 可选。多 P 视频的分 P 序号，从 1 开始；默认取链接里的 ?p= 参数，没有则为第 1 P。
            mode(string): 可选。scroll(滚动，默认)、top(顶部)、bottom(底部)；顶部/底部需要账号等级足够。
            color(string): 可选。6 位十六进制颜色如 FE0302，默认白色；彩色弹幕需要账号等级足够。

        Returns:
            str: JSON 格式的发送结果，含弹幕 ID。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            require_danmaku_login(cookies)
            content = clean_danmaku_text(text, VIDEO_DANMAKU_MAX_CHARS)
            mode_value = parse_danmaku_mode(mode)
            color_value = parse_danmaku_color(color)
            seconds = parse_danmaku_progress(time)
            bvid = await self._resolve_tool_bvid(video)
            info = await get_video_info(bvid, cookies=cookies)
            if not info:
                raise RuntimeError(f"未找到视频 {bvid}")
            page, part = self._pick_video_page(video, info, page)
            duration = int(part.get("duration") or 0)
            if duration and seconds > duration:
                raise ValueError(f"time 超出该 P 时长 {duration} 秒")
            result = await send_video_danmaku(
                aid=int(info["aid"]),
                bvid=bvid,
                cid=int(part["cid"]),
                text=content,
                progress_ms=int(seconds * 1000),
                mode=mode_value,
                color=color_value,
                cookies=cookies,
            )
            logger.info(f"[BiliVideo/Tool] 已向 {bvid} P{page} 发送弹幕: {content}")
            return self._tool_json(
                {
                    "success": True,
                    "bvid": bvid,
                    "title": info.get("title", ""),
                    "page": page,
                    "time_sec": seconds,
                    "text": content,
                    **result,
                    "url": f"https://www.bilibili.com/video/{bvid}?p={page}&t={int(seconds)}",
                }
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 发送视频弹幕失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_send_live_danmaku")
    async def bilibili_send_live_danmaku(
        self,
        event: AstrMessageEvent,
        room: str,
        text: str,
    ) -> str:
        """用已登录的 B站账号向直播间发送一条弹幕。弹幕公开可见且无法撤回，只在用户明确要求发弹幕时调用，内容按用户要求填写。

        Args:
            room(string): 直播间号（支持短号）、直播间链接(live.bilibili.com/...)；也可传主播空间链接或 "UID:数字" 按主播查直播间。
            text(string): 弹幕内容，换行会被替换为空格；长度上限由账号等级决定（通常 20-40 字），超出时 B站会拒绝。

        Returns:
            str: JSON 格式的发送结果。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            require_danmaku_login(cookies)
            content = clean_danmaku_text(text)
            room_info = await get_live_room(
                await self._resolve_tool_room_id(room), cookies=cookies
            )
            room_id = int(room_info["room_id"])
            await send_live_danmaku(room_id=room_id, text=content, cookies=cookies)
            logger.info(f"[BiliVideo/Tool] 已向直播间 {room_id} 发送弹幕: {content}")
            return self._tool_json(
                {
                    "success": True,
                    "room_id": room_id,
                    "title": room_info.get("title", ""),
                    "anchor": (room_info.get("anchor") or {}).get("name", ""),
                    "live_status": room_info.get("live_status", ""),
                    "text": content,
                    "url": room_info.get("url", ""),
                }
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 发送直播弹幕失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    @llm_tool("bilibili_send_comment")
    async def bilibili_send_comment(
        self,
        event: AstrMessageEvent,
        target: str,
        text: str,
        root: str = "",
        parent: str = "",
    ) -> str:
        """用已登录的 B站账号在评论区发表评论或回复：视频、番剧/影视分集、专栏、图文动态、音频均可。评论公开可见，只在用户明确要求发评论/回复时调用，内容按用户要求填写。

        Args:
            target(string): BV/av 号、视频链接、分集 ep 号/链接、专栏 cv 号/链接、opus/动态链接、音频 au 号/链接或 b23.tv 短链。
            text(string): 评论内容，可以换行。
            root(string): 可选。回复某条主楼评论时填它的 rpid（来自 bilibili_get_comments）；留空则直接在评论区发主楼评论。
            parent(string): 可选。回复楼中楼时填那条楼中楼的 rpid，同时 root 填它所在主楼的 rpid。

        Returns:
            str: JSON 格式的发送结果，含新评论的 rpid。
        """
        if denied := self._tool_denied(event):
            return denied
        cookies = self.bili_cookies or None
        try:
            require_danmaku_login(cookies)
            content = (text or "").strip()
            if not content:
                raise ValueError("评论内容不能为空")
            root_id, parent_id = (str(v or "").strip() for v in (root, parent))
            if not all(v.isdigit() for v in (root_id, parent_id) if v):
                raise ValueError("root / parent 应为评论 rpid 数字")
            kind, value, oid, comment_type = await self._resolve_comment_target(target)
            result = await send_comment(
                oid=oid,
                comment_type=comment_type,
                text=content,
                root=int(root_id or 0),
                parent=int(parent_id or 0),
                cookies=cookies,
            )
            logger.info(
                f"[BiliVideo/Tool] 已在 {kind}:{value} 评论区发送评论 rpid={result['rpid']}: {content[:50]}"
            )
            return self._tool_json(
                {
                    "success": True,
                    "target": {"kind": kind, "id": value, "oid": oid, "comment_type": comment_type},
                    "root": root_id,
                    "parent": parent_id or root_id,
                    "text": content,
                    **result,
                }
            )
        except Exception as e:
            logger.error(f"[BiliVideo/Tool] 发送评论失败: {e}")
            return self._tool_json({"success": False, "error": str(e)})

    def _load_push_targets_from_config(self):
        """从配置文件加载推送目标到 SubscriptionManager"""
        prefix = self.config.get("platform_prefix", "aiocqhttp")
        push_groups = str(self.config.get("push_groups", "")).strip()
        push_users = str(self.config.get("push_users", "")).strip()

        if push_groups:
            for gid in push_groups.split(","):
                gid = gid.strip()
                if gid and gid.isdigit():
                    origin = f"{prefix}:GroupMessage:{gid}"
                    self.subscription_mgr.add_push_target(origin, f"群{gid}")

        if push_users:
            for uid in push_users.split(","):
                uid = uid.strip()
                if uid and uid.isdigit():
                    origin = f"{prefix}:FriendMessage:{uid}"
                    self.subscription_mgr.add_push_target(origin, f"QQ{uid}")

    def _local_infra_settings(self) -> tuple[str, str, str]:
        """local-multimodal-infra 的地址、令牌与 ASR 模型。

        AstrBot 已在“模型提供商 → 本地多模态服务”中启用本地多模态服务时使用
        那里的地址和令牌（ASR 模型留空时也用那里“语音识别”选用的模型），
        否则使用本插件自己的配置。
        """
        base_url = str(
            self.config.get(
                "local_multimodal_infra_base_url", "http://127.0.0.1:17890"
            )
        )
        token = str(self.config.get("local_multimodal_infra_token", ""))
        model = str(
            self.config.get("local_multimodal_infra_model", "sensevoice-small-onnx")
        ).strip()
        try:
            from astrbot.api.local_infra import get_local_infra, service_model
        except ImportError:  # AstrBot 不带一级本地多模态服务
            return base_url, token, model
        infra = get_local_infra()
        if infra is None:
            return base_url, token, model
        if not model:
            model = service_model("stt").get("model") or ""
        return infra.base_url, infra.token, model

    @staticmethod
    def _parse_list(text: str) -> set:
        """解析逗号分隔的列表为 set"""
        if not text or not text.strip():
            return set()
        return {item.strip() for item in text.split(',') if item.strip()}

    def _format_video_info(self, info: dict, bvid: str) -> str:
        """使用模板格式化视频信息，支持 detect_show_* 配置项的向后兼容"""
        template = self.config.get("video_info_template", "")
        
        def fmt_num(n):
            if n >= 10000:
                return f"{n / 10000:.1f}万"
            return str(n)
        
        import time as _time
        pubdate = ""
        if info.get('pubdate'):
            try:
                pubdate = _time.strftime('%Y-%m-%d %H:%M', _time.localtime(info['pubdate']))
            except Exception:
                pass
        
        desc = info.get('desc', '')
        if len(desc) > 100:
            desc = desc[:100] + "..."
        
        video_url = f"https://www.bilibili.com/video/{bvid}"
        
        if template:
            return template.format(
                title=info.get('title', ''),
                uploader=info.get('owner_name', ''),
                desc=desc,
                pubdate=pubdate,
                view=fmt_num(info.get('view', 0)),
                danmaku=fmt_num(info.get('danmaku', 0)),
                like=fmt_num(info.get('like', 0)),
                url=video_url,
                cover=info.get('pic', '')
            )
        
        lines = []
        lines.append(f"📺 {info['title']}")
        
        if self.config.get("detect_show_uploader", True):
            lines.append(f"👤 UP主: {info['owner_name']}")
        
        if self.config.get("detect_show_desc", True) and info.get('desc'):
            lines.append(f"📝 简介: {desc}")
        
        if self.config.get("detect_show_pubtime", True) and pubdate:
            lines.append(f"📅 发布: {pubdate}")
        
        if self.config.get("detect_show_stats", True):
            lines.append(
                f"▶️ {fmt_num(info['view'])}播放  "
                f"💬 {fmt_num(info['danmaku'])}弹幕  "
                f"👍 {fmt_num(info['like'])}点赞"
            )
        
        if self.config.get("detect_show_link", True):
            lines.append(f"🔗 {video_url}")
        
        return "\n".join(lines)

    def _check_access(self, event: AstrMessageEvent) -> bool:
        """检查群是否有权使用总结功能（仅群维度，不看个人）"""
        try:
            origin = getattr(event, 'unified_msg_origin', '') or ''
            self._log(f"[AccessCheck/总结] mode={self.access_mode}, origin={origin}, group_list={self.group_list}")

            if self.access_mode == 'all':
                self._log("[AccessCheck/总结] 模式=all, 放行")
                return True

            if not self.group_list:
                self._log("[AccessCheck/总结] group_list 为空, 放行")
                return True

            if self.access_mode == 'whitelist':
                for gid in self.group_list:
                    if f':{gid}' in origin or origin.endswith(gid):
                        self._log(f"[AccessCheck/总结] 白名单命中: {gid}")
                        return True
                self._log("[AccessCheck/总结] 白名单未命中, 拒绝")
                return False

            elif self.access_mode == 'blacklist':
                for gid in self.group_list:
                    if f':{gid}' in origin or origin.endswith(gid):
                        self._log(f"[AccessCheck/总结] 黑名单命中: {gid}, 拒绝")
                        return False
                self._log("[AccessCheck/总结] 黑名单未命中, 放行")
                return True

        except Exception as e:
            logger.warning(f"访问控制检查异常: {e}")

        return True

    def _check_detect_access(self, event: AstrMessageEvent) -> bool:
        """检查群是否有权使用B站链接识别功能（仅群维度，不看个人）"""
        try:
            origin = getattr(event, 'unified_msg_origin', '') or ''
            self._log(f"[AccessCheck/识别] mode={self.detect_access_mode}, origin={origin}, group_list={self.detect_group_list}")

            if self.detect_access_mode == 'all':
                self._log("[AccessCheck/识别] 模式=all, 放行")
                return True

            if not self.detect_group_list:
                self._log("[AccessCheck/识别] group_list 为空, 放行")
                return True

            if self.detect_access_mode == 'whitelist':
                for gid in self.detect_group_list:
                    if f':{gid}' in origin or origin.endswith(gid):
                        self._log(f"[AccessCheck/识别] 白名单命中: {gid}")
                        return True
                self._log("[AccessCheck/识别] 白名单未命中, 拒绝")
                return False

            elif self.detect_access_mode == 'blacklist':
                for gid in self.detect_group_list:
                    if f':{gid}' in origin or origin.endswith(gid):
                        self._log(f"[AccessCheck/识别] 黑名单命中: {gid}, 拒绝")
                        return False
                self._log("[AccessCheck/识别] 黑名单未命中, 放行")
                return True

        except Exception as e:
            logger.warning(f"访问控制检查异常: {e}")

        return True

    @staticmethod
    def _parse_args(message_str) -> str:
        """从完整消息中提取命令后的参数"""
        if not message_str:
            return ""
        parts = str(message_str).strip().split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    async def _render_and_get_chain(self, note_parts: List[str], bvid: str = "") -> List:
        """
        将总结渲染为图片或文本，支持分段内容（并发渲染 + 浏览器复用）
        
        :param note_parts: 分段的总结文本列表
        :param bvid: BV号，用于标记消息
        :return: 消息链组件列表（图片或文本）
        """
        if len(note_parts) == 1 and str(note_parts[0]).strip() == "❌ 总结失败":
            self._log("[Render] 总结生成失败，仅返回错误提示")
            return [Plain("❌ 总结失败")]

        result = []
        
        if bvid:
            result.append(Plain(f"📺 {bvid} 的总结如下："))
        
        if not self.config.get("output_image", True):
            self._log("[Render] output_image=False, 使用纯文本")
            for i, part in enumerate(note_parts):
                if len(note_parts) > 1:
                    result.append(Plain(f"[{i+1}/{len(note_parts)}]\n{part}"))
                else:
                    result.append(Plain(part))
            return result

        if not self._playwright_ready:
            self._log("[Render] 首次使用，初始化 Playwright...")
            if not await self._init_playwright():
                self._log("[Render] Playwright 初始化失败, 回退到纯文本")
                for i, part in enumerate(note_parts):
                    if len(note_parts) > 1:
                        result.append(Plain(f"[{i+1}/{len(note_parts)}]\n{part}"))
                    else:
                        result.append(Plain(part))
                return result

        import time
        import asyncio
        is_mobile = bool(self.config.get("mobile_output", False))
        render_timeout = self.config.get("render_timeout", 60) * 1000
        
        self._log(f"[Render] 开始并发渲染 {len(note_parts)} 段, mobile={is_mobile}, timeout={render_timeout}ms")
        
        async def render_single(i: int, note_text: str) -> tuple:
            img_filename = f"note_{int(time.time() * 1000)}_{i}.png"
            img_path = os.path.join(self.data_dir, "images", img_filename)
            self._log(f"[Render] 渲染第 {i+1}/{len(note_parts)} 段: {img_path}")
            
            rendered = await render_note_image_async(note_text, img_path, is_mobile=is_mobile, timeout=render_timeout)
            return i, rendered, note_text, img_path
        
        tasks = [render_single(i, note_text) for i, note_text in enumerate(note_parts)]
        results = await asyncio.gather(*tasks)
        
        results.sort(key=lambda x: x[0])
        
        for i, rendered, note_text, img_path in results:
            if rendered and os.path.exists(img_path):
                self._log(f"[Render] 图片渲染成功: {os.path.getsize(img_path)} bytes")
                result.append(Image.fromFileSystem(img_path))
            else:
                self._log("[Render] 图片渲染失败, 回退到纯文本")
                if len(note_parts) > 1:
                    result.append(Plain(f"[{i+1}/{len(note_parts)}]\n{note_text}"))
                else:
                    result.append(Plain(note_text))
        
        return result

    # ==================== B站链接自动识别 ====================

    _LLM_SIDE_MESSAGES_KEY = "bilivideo_llm_side_messages"
    _LLM_SIDE_FLUSH_TASK_KEY = "bilivideo_llm_side_flush_task"

    def _track_side_task(self, coroutine, name: str) -> asyncio.Task:
        """跟踪旁路任务，确保卸载插件时能够清理。"""
        task = asyncio.create_task(coroutine, name=name)
        self._side_tasks.add(task)

        def on_done(done_task: asyncio.Task):
            self._side_tasks.discard(done_task)
            if done_task.cancelled():
                return
            try:
                error = done_task.exception()
            except asyncio.CancelledError:
                return
            if error:
                logger.error(f"[BiliVideo] 旁路任务 {name} 失败: {error}")

        task.add_done_callback(on_done)
        return task

    def _queue_llm_side_message(
        self,
        event: AstrMessageEvent,
        chain: MessageChain | list,
    ) -> None:
        """排队旁路消息，不让视频状态结果占用默认 LLM 回复槽。"""
        message = chain if isinstance(chain, MessageChain) else MessageChain(chain=chain)
        pending = event.get_extra(self._LLM_SIDE_MESSAGES_KEY, [])
        if not isinstance(pending, list):
            pending = []
        pending.append(message)
        event.set_extra(self._LLM_SIDE_MESSAGES_KEY, pending)

        existing = event.get_extra(self._LLM_SIDE_FLUSH_TASK_KEY)
        if existing and not existing.done():
            return
        task = self._track_side_task(
            self._flush_llm_side_messages_later(event),
            "bilivideo-llm-side-flush",
        )
        event.set_extra(self._LLM_SIDE_FLUSH_TASK_KEY, task)

    async def _flush_llm_side_messages(self, event: AstrMessageEvent) -> None:
        pending = event.get_extra(self._LLM_SIDE_MESSAGES_KEY, [])
        event.set_extra(self._LLM_SIDE_MESSAGES_KEY, [])
        if not isinstance(pending, list):
            return
        for chain in pending:
            await event.send(chain)

    async def _flush_llm_side_messages_later(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """无可用 LLM 时也保证旁路消息最终会发出。"""
        await asyncio.sleep(0.05)
        await self._flush_llm_side_messages(event)

    @filter.on_llm_request()
    async def flush_bilibili_status_before_llm(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """LLM 已进入请求链后发送视频状态，不再影响默认 LLM 决策。"""
        del req
        await self._flush_llm_side_messages(event)

    async def _run_auto_summary_side_response(
        self,
        event: AstrMessageEvent,
        video_url: str,
        bvid: str,
    ) -> None:
        try:
            note = await self._generate_note(video_url)
            result = await self._render_and_get_chain(note, bvid=bvid)
            await event.send(MessageChain(chain=result))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._log(f"[AutoDetect] 自动总结失败: {error}")
            await event.send(MessageChain(chain=[Plain(f"❌ 自动总结失败: {error}")]))

    @filter.command("识别开关", alias={"detect_toggle", "切换识别"})
    async def toggle_detect_cmd(self, event: AstrMessageEvent):
        """实时切换B站链接自动识别开关"""
        self.enable_miniapp_detect = not self.enable_miniapp_detect
        # 同步到 config 字典（重载插件时保持一致）
        self.config["enable_miniapp_detect"] = self.enable_miniapp_detect
        try:
            if hasattr(self.config, 'save_config'):
                self.config.save_config()
        except Exception:
            pass
        status = "✅ 已开启" if self.enable_miniapp_detect else "❌ 已关闭"
        yield event.plain_result(f"B站链接自动识别: {status}")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_all_message(self, event: AstrMessageEvent):
        """自动识别消息中的B站视频链接并推送视频信息"""
        if not self.enable_miniapp_detect:
            return

        # 跳过命令消息
        raw_msg = event.message_str or ""
        if raw_msg.strip().startswith("/"):
            return

        # 访问控制（B站链接识别独立配置）
        if not self._check_detect_access(event):
            return

        bili_url = ""
        bvid = None

        # ---- 1. 尝试从 raw_message 提取 QQ 小程序 / JSON 卡片 ----
        try:
            if hasattr(event, 'message_obj') and event.message_obj:
                raw = getattr(event.message_obj, 'raw_message', None)
                if raw:
                    bili_url = self._extract_bili_url_from_raw(raw)

                # 遍历消息组件的 raw / data 属性
                if not bili_url and event.message_obj.message:
                    for comp in event.message_obj.message:
                        comp_raw = getattr(comp, 'raw', None) or getattr(comp, 'data', None)
                        if comp_raw:
                            bili_url = self._extract_bili_url_from_raw(comp_raw)
                            if bili_url:
                                break

                # 兜底：尝试将每个组件转为字符串后解析 JSON
                if not bili_url and event.message_obj.message:
                    for comp in event.message_obj.message:
                        comp_str = str(comp)
                        if 'bilibili' in comp_str.lower() or 'b23.tv' in comp_str.lower():
                            logger.info(f"[AutoDetect] 尝试 str(comp) 解析, len={len(comp_str)}")
                            # 尝试直接 JSON 解析
                            bili_url = self._try_parse_json_for_url(comp_str)
                            if bili_url:
                                break
                            # 尝试从字符串中直接用正则匹配 URL
                            url_match = re.search(r'https?://[^\s\"\'\}\]]+bilibili\.com/video/(BV[0-9A-Za-z]{10})', comp_str)
                            if url_match:
                                bvid = url_match.group(1)
                                logger.info(f"[AutoDetect] 从 str(comp) 正则匹配到 BV: {bvid}")
                                break
                            url_match = re.search(r'https?://b23\.tv/\S+', comp_str)
                            if url_match:
                                bili_url = url_match.group(0).rstrip('"}\']')
                                logger.info(f"[AutoDetect] 从 str(comp) 匹配到短链: {bili_url}")
                                break
                            # qqdocurl 可能直接在字符串中
                            qqdoc_match = re.search(r'"qqdocurl"\s*:\s*"(https?://[^"]+)"', comp_str)
                            if qqdoc_match:
                                bili_url = qqdoc_match.group(1)
                                logger.info(f"[AutoDetect] 从 str(comp) 匹配到 qqdocurl: {bili_url}")
                                break
        except Exception as e:
            logger.error(f"[AutoDetect] 解析消息异常: {e}", exc_info=True)

        # ---- 2. message_str 可能本身就是 JSON ----
        if not bili_url and not bvid and raw_msg.strip().startswith("{"):
            bili_url = self._try_parse_json_for_url(raw_msg.strip())

        # ---- 3. 如果从 JSON 拿到了 URL，提取 BV 号 ----
        if bili_url:
            self._log(f"[AutoDetect] 从 JSON 卡片提取到 URL: {bili_url}")
            bv_match = re.search(r'(BV[0-9A-Za-z]{10})', bili_url)
            if bv_match:
                bvid = bv_match.group(1)
            elif 'b23.tv' in bili_url or 'bili' in bili_url:
                resolved = await resolve_short_url(bili_url)
                if resolved:
                    self._log(f"[AutoDetect] 短链解析结果: {resolved}")
                    bv_match = re.search(r'(BV[0-9A-Za-z]{10})', resolved)
                    if bv_match:
                        bvid = bv_match.group(1)

        # ---- 4. 从纯文本中提取 ----
        if not bvid:
            all_text = raw_msg
            try:
                if hasattr(event, 'message_obj') and event.message_obj:
                    parts = []
                    for comp in (event.message_obj.message or []):
                        if hasattr(comp, 'text'):
                            parts.append(comp.text)
                        elif isinstance(comp, str):
                            parts.append(comp)
                    if parts:
                        all_text = " ".join(parts)
            except Exception:
                pass

            # BV 号
            bv_match = re.search(r'(BV[0-9A-Za-z]{10})', all_text)
            if bv_match:
                bvid = bv_match.group(1)

            # bilibili.com 长链
            if not bvid:
                url_match = re.search(r'https?://(?:www\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10})', all_text)
                if url_match:
                    bvid = url_match.group(1)

            # b23.tv 短链 (异步解析)
            if not bvid:
                short_match = re.search(r'https?://b23\.tv/\S+', all_text)
                if short_match:
                    resolved = await resolve_short_url(short_match.group(0))
                    if resolved:
                        bv_match = re.search(r'(BV[0-9A-Za-z]{10})', resolved)
                        if bv_match:
                            bvid = bv_match.group(1)

        if not bvid:
            return

        self._log_always(f"[AutoDetect] 检测到 BV 号: {bvid}")
        allow_default_llm = bool(event.is_at_or_wake_command)
        
        try:
            history = await self._find_bvid_history(event, bvid)
            self._log_always(f"[AutoDetect] 历史查询结果: {history}")
            
            video_url = f"https://www.bilibili.com/video/{bvid}"
            
            need_push_info = not history["video_info"] and not history["summary"]
            need_summary = not history["summary"] and self.config.get("detect_auto_summary", False)
            
            if history["summary"]:
                self._log_always("[AutoDetect] 已有总结，跳过")
                return
            
            if history["video_info"] and not need_summary:
                self._log_always("[AutoDetect] 已有视频信息，跳过")
                return

            if need_push_info:
                try:
                    info = await get_video_info(bvid, cookies=self.bili_cookies)
                    if not info:
                        return
                    
                    chain = []
                    if self.config.get("detect_show_cover", True):
                        pic_url = info.get("pic", "")
                        if pic_url:
                            if pic_url.startswith("//"):
                                pic_url = "https:" + pic_url
                            chain.append(Image.fromURL(pic_url))
                    chain.append(Plain(self._format_video_info(info, bvid)))
                    if allow_default_llm:
                        self._queue_llm_side_message(event, chain)
                    else:
                        yield event.chain_result(chain)
                except Exception as e:
                    self._log(f"[AutoDetect] 推送视频信息失败: {e}")

            if need_summary:
                self._log_always(f"[AutoDetect] 生成总结: {video_url}")
                progress_msg = self.config.get("summary_progress_template", "⏳ 正在生成总结，请稍候（可能需要1-3分钟）...")
                if allow_default_llm:
                    self._queue_llm_side_message(event, [Plain(progress_msg)])
                    self._track_side_task(
                        self._run_auto_summary_side_response(
                            event,
                            video_url,
                            bvid,
                        ),
                        f"bilivideo-auto-summary-{bvid}",
                    )
                    return
                yield event.plain_result(progress_msg)
                try:
                    note = await self._generate_note(video_url)
                    result = await self._render_and_get_chain(note, bvid=bvid)
                    yield event.chain_result(result)
                except Exception as se:
                    self._log(f"[AutoDetect] 自动总结失败: {se}")
                    yield event.plain_result(f"❌ 自动总结失败: {se}")
        except Exception as e:
            self._log(f"[AutoDetect] 处理异常: {e}")
            logger.error(f"B站链接自动识别处理异常: {e}", exc_info=True)

    # ---- 小程序 URL 提取辅助方法 ----

    def _extract_bili_url_from_raw(self, raw) -> str:
        """从 raw_message 中提取 B站 URL，支持 dict/list/str 格式"""
        if raw is None:
            return ""

        # raw 是 dict（已解析的 JSON 或 OneBot 消息段）
        if isinstance(raw, dict):
            url = self._find_bili_qqdocurl(raw)
            if url:
                return url
            # OneBot 消息段: {"type":"json","data":{"data":"{...}"}}
            if raw.get("type") == "json":
                inner = raw.get("data", {})
                if isinstance(inner, dict):
                    json_str = inner.get("data", "")
                    if isinstance(json_str, str):
                        return self._try_parse_json_for_url(json_str)
                elif isinstance(inner, str):
                    return self._try_parse_json_for_url(inner)

        # raw 是 list（OneBot 消息段列表）
        if isinstance(raw, list):
            for seg in raw:
                if not isinstance(seg, dict):
                    continue
                if seg.get("type") == "json":
                    inner = seg.get("data", {})
                    if isinstance(inner, dict):
                        json_str = inner.get("data", "")
                        if isinstance(json_str, str):
                            url = self._try_parse_json_for_url(json_str)
                            if url:
                                return url
                    elif isinstance(inner, str):
                        url = self._try_parse_json_for_url(inner)
                        if url:
                            return url

        # raw 是 str
        if isinstance(raw, str):
            raw_str = raw.strip()
            # 纯 JSON 字符串
            if raw_str.startswith("{"):
                url = self._try_parse_json_for_url(raw_str)
                if url:
                    return url
            # CQ 码: [CQ:json,data=...]
            cq_match = re.search(r'\[CQ:json,data=(.*?)\]', raw_str, re.S)
            if cq_match:
                cq_data = cq_match.group(1)
                cq_data = (
                    cq_data
                    .replace("&amp;", "&")
                    .replace("&#44;", ",")
                    .replace("&#91;", "[")
                    .replace("&#93;", "]")
                )
                url = self._try_parse_json_for_url(cq_data)
                if url:
                    return url

        return ""

    def _try_parse_json_for_url(self, text: str) -> str:
        """尝试从 JSON 字符串中提取 B站 URL"""
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return self._find_bili_qqdocurl(data)
        except (json.JSONDecodeError, TypeError):
            pass
        return ""

    def _find_bili_qqdocurl(self, data: dict) -> str:
        """从已解析的 JSON dict 中查找 B站相关的 URL"""
        meta = data.get("meta")
        if not isinstance(meta, dict):
            return ""
        for _key, val in meta.items():
            if isinstance(val, dict):
                url = val.get("qqdocurl", "") or val.get("jumpUrl", "") or val.get("url", "")
                if url and self._is_bili_domain(url):
                    return url
        return ""

    @staticmethod
    def _is_bili_domain(url: str) -> bool:
        """检查 URL 是否属于 B站 相关域名"""
        import urllib.parse
        try:
            host = urllib.parse.urlparse(url).hostname or ""
            host = host.lower().rstrip(".")
            bili_domains = ("bilibili.com", "b23.tv", "bili2233.cn", "bili22.cn", "bili23.cn", "bili33.cn")
            return any(host == d or host.endswith("." + d) for d in bili_domains)
        except Exception:
            return False

    # ==================== 命令处理 ====================

    @filter.command("总结帮助", alias={"BiliVideo help", "总结help", "总结帮助"})
    async def show_help(self, event: AstrMessageEvent):
        """显示插件帮助信息"""
        login_status = "✅ 已登录" if self.bili_login.is_logged_in() else "❌ 未登录"
        help_text = (
            "📝 biliVideo 视频总结助手 v1.0.0\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🔐 B站登录状态: {login_status}\n"
            "\n"
            "📌 登录命令:\n"
            "  /B站登录 → 扫码登录B站\n"
            "  /B站登出 → 退出B站登录\n"
            "\n"
            "📌 基本命令:\n"
            "  /总结 <B站视频链接或BV号>\n"
            "    → 为指定视频生成AI总结（已有总结时直接引用）\n"
            "  /重新总结 <B站视频链接或BV号>\n"
            "    → 无视已有总结记录，重新生成AI总结\n"
            "  /最新视频 <UP主UID、空间链接或昵称>\n"
            "    → 获取UP主最新视频并生成总结\n"
            "\n"
            "📌 订阅管理:\n"
            "  /订阅 <UP主UID、空间链接或昵称>\n"
            "    → 订阅UP主，有新视频自动推送总结\n"
            "  /取消订阅 <UP主UID、空间链接或昵称>\n"
            "    → 取消订阅\n"
            "  /订阅列表\n"
            "    → 查看当前订阅的UP主\n"
            "  /检查更新\n"
            "    → 手动检查订阅UP主的新视频\n"
            "\n"
            "📌 推送目标:\n"
            "  /添加推送群 <群号>\n"
            "    → 将QQ群加入推送列表\n"
            "  /添加推送号 <QQ号>\n"
            "    → 将QQ号加入推送列表\n"
            "  /推送列表\n"
            "    → 查看当前推送目标\n"
            "  /移除推送 <群号或QQ号>\n"
            "    → 移除推送目标\n"
            "\n"
            "💡 示例:\n"
            "  /总结 https://www.bilibili.com/video/BV1xx...\n"
            "  /总结 BV1xx411c7mD\n"
            "  /重新总结 BV1xx411c7mD\n"
            "  /订阅 123456789\n"
            "  /添加推送群 123456789\n"
            "\n"
            "ℹ️ 总结默认以图片形式发送，可在配置中切换\n"
        )
        yield event.plain_result(help_text)

    @filter.command("B站登录", alias={"bili_login", "哔哩登录", "B站扫码登录", "扫码登录"})
    async def bili_login_cmd(self, event: AstrMessageEvent):
        """B站扫码登录"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return

        if self.bili_login.is_logged_in():
            yield event.plain_result("✅ B站已登录！如需重新登录请先 /B站登出")
            return

        yield event.plain_result("🔄 正在生成B站登录二维码...")

        # 申请二维码
        qr_data = await self.bili_login.generate_qrcode()
        if not qr_data:
            yield event.plain_result("❌ 生成二维码失败，请稍后重试")
            return

        qr_url = qr_data.get("url", "")
        qrcode_key = qr_data.get("qrcode_key", "")

        if not qr_url or not qrcode_key:
            yield event.plain_result("❌ 获取二维码数据失败")
            return

        # 本地生成二维码图片
        try:
            try:
                import segno
            except ImportError:
                yield event.plain_result("❌ 缺少 segno 依赖，请运行: pip install segno")
                return

            qr_filename = f"login_qr_{uuid.uuid4().hex[:8]}.png"
            qr_path = os.path.join(self.data_dir, qr_filename)
            qr = segno.make(qr_url)
            qr.save(qr_path, scale=10, border=4)
        except Exception as e:
            logger.error(f"生成二维码图片失败: {e}")
            yield event.plain_result(f"❌ 生成二维码图片失败: {e}")
            return

        # 发送二维码图片
        chain = [
            Plain("📱 请使用B站App扫描下方二维码登录\n⏳ 二维码有效期3分钟\n"),
            Image.fromFileSystem(qr_path),
        ]
        yield event.chain_result(chain)

        # 轮询登录结果
        result = await self.bili_login.do_login_flow(qrcode_key, timeout=180)

        if result["status"] == "success":
            # 更新 cookies
            self.bili_cookies = self.bili_login.get_cookies()
            # 重新初始化 NoteService
            self.note_service = NoteService(
                data_dir=self.data_dir,
                cookies=self.bili_cookies,
            )
            yield event.plain_result("✅ B站登录成功！现在可以使用所有功能了。")
        elif result["status"] == "expired":
            yield event.plain_result("⏰ 二维码已过期，请重新发送 /B站登录")
        elif result["status"] == "timeout":
            yield event.plain_result("⏰ 登录超时，请重新发送 /B站登录")
        else:
            yield event.plain_result("❌ 登录失败，请重新发送 /B站登录")

        # 清理二维码图片
        try:
            os.remove(qr_path)
        except Exception:
            pass

    @filter.command("B站登出", alias={"bili_logout", "哔哩登出"})
    async def bili_logout_cmd(self, event: AstrMessageEvent):
        """退出B站登录"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return

        if not self.bili_login.is_logged_in():
            yield event.plain_result("ℹ️ 当前未登录B站")
            return

        self.bili_login.logout()
        self.bili_cookies = {}
        yield event.plain_result("✅ 已退出B站登录")

    @filter.command("总结", alias={"BiliVideo", "视频总结", "总结", "重新总结", "resummary"})
    async def generate_note_cmd(self, event: AstrMessageEvent):
        """手动为视频生成总结"""
        self._log("═══════ [总结命令] 开始处理 ═══════")

        if not self._check_access(event):
            self._log("[总结命令] 访问控制不通过, 结束")
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return

        raw_msg = event.message_str or ""
        self._log(f"[总结命令] event.message_str = '{raw_msg}'")
        self._log(f"[总结命令] event.message_str type = {type(raw_msg)}")
        self._log(f"[总结命令] event.message_str repr = {repr(raw_msg)}")

        full_text = raw_msg
        try:
            if hasattr(event, 'message_obj') and event.message_obj:
                chain = event.message_obj.message
                self._log(f"[总结命令] message_obj.message 链长度 = {len(chain) if chain else 0}")
                for i, comp in enumerate(chain or []):
                    self._log(f"[总结命令] 消息组件[{i}]: type={type(comp).__name__}, str={str(comp)[:200]}")
                plain_texts = []
                for comp in (chain or []):
                    if hasattr(comp, 'text'):
                        plain_texts.append(comp.text)
                    elif isinstance(comp, str):
                        plain_texts.append(comp)
                if plain_texts:
                    full_text = " ".join(plain_texts)
                    self._log(f"[总结命令] 从 message_obj 拼接文本: '{full_text}'")
        except Exception as e:
            self._log(f"[总结命令] 解析 message_obj 异常: {e}")

        force_regenerate = self._is_force_summary_command(raw_msg, full_text)
        self._log(f"[总结命令] force_regenerate={force_regenerate}")
        logger.info(f"总结命令收到消息: {raw_msg}")

        video_url = ""
        bvid = None

        reply_bvid = self._extract_bvid_from_reply(event)
        if reply_bvid:
            video_url = f"https://www.bilibili.com/video/{reply_bvid}"
            bvid = reply_bvid
            self._log(f"[总结命令] 从引用消息中提取到 BV={bvid}")

        args = self._parse_args(raw_msg)
        self._log(f"[总结命令] 方式1 _parse_args 结果: '{args}'")
        if not video_url and args:
            first_arg = args.split()[0]
            self._log(f"[总结命令] 方式1 第一个参数: '{first_arg}'")
            if 'bilibili.com' in first_arg or 'b23.tv' in first_arg:
                video_url = first_arg
                self._log(f"[总结命令] 方式1 命中URL: '{video_url}'")

        if not video_url:
            url_match = re.search(
                r'https?://(?:www\.)?bilibili\.com/video/[A-Za-z0-9/?=&_.]+',
                raw_msg
            )
            if url_match:
                video_url = url_match.group(0)
                self._log(f"[总结命令] 方式2 从raw_msg正则匹配: '{video_url}'")
            else:
                self._log("[总结命令] 方式2 raw_msg中未匹配到bilibili URL")

        if not video_url and full_text != raw_msg:
            url_match = re.search(
                r'https?://(?:www\.)?bilibili\.com/video/[A-Za-z0-9/?=&_.]+',
                full_text
            )
            if url_match:
                video_url = url_match.group(0)
                self._log(f"[总结命令] 方式3 从full_text正则匹配: '{video_url}'")
            else:
                self._log("[总结命令] 方式3 full_text中未匹配到bilibili URL")

        if not video_url:
            for text_src in [raw_msg, full_text]:
                short_match = re.search(r'https?://b23\.tv/\S+', text_src)
                if short_match:
                    video_url = short_match.group(0)
                    self._log(f"[总结命令] 方式4 短链匹配: '{video_url}'")
                    break
            if not video_url:
                self._log("[总结命令] 方式4 未匹配到 b23.tv 短链")

        if not video_url:
            bv_match = re.search(r'(BV[0-9A-Za-z]{10})', raw_msg + " " + full_text)
            if bv_match:
                video_url = f"https://www.bilibili.com/video/{bv_match.group(1)}"
                self._log(f"[总结命令] 方式5 从BV号构建URL: '{video_url}'")
            else:
                self._log("[总结命令] 方式5 未找到BV号")

        if not video_url:
            self._log("[总结命令] 所有方式均未提取到URL")
            self._log("═══════ [总结命令] 结束(无URL) ═══════")
            return

        video_url = video_url.rstrip('>')
        platform = detect_platform(video_url)
        self._log(f"[总结命令] 最终URL='{video_url}', platform='{platform}'")
        if platform != "bilibili":
            self._log("═══════ [总结命令] 结束(非B站) ═══════")
            yield event.plain_result("❌ 目前仅支持B站视频链接")
            return

        bv_match = re.search(r'(BV[0-9A-Za-z]{10})', video_url)
        if bv_match:
            bvid = bv_match.group(1)

        self._log_always(f"[总结命令] 提取到 bvid={bvid}")

        if bvid and not force_regenerate:
            history = await self._find_bvid_history(event, bvid)
            if history["summary"]:
                self._log_always(f"[总结命令] 已有总结: {history['summary']}")
                yield event.chain_result([
                    Reply(id=history["summary"]),
                    Plain("✅ 该视频已完成总结")
                ])
                self._log_always("═══════ [总结命令] 结束(引用旧总结) ═══════")
                return
        elif bvid:
            self._log_always("[总结命令] 重新总结指令命中，跳过去重检查")

        progress_msg = self.config.get(
            "summary_progress_template",
            "⏳ 正在生成总结，请稍候（可能需要1-3分钟）..."
        )
        yield event.plain_result(progress_msg)

        self._log(f"[总结命令] 调用 _generate_note: {video_url}")
        note = await self._generate_note(video_url)
        self._log(f"[总结命令] 总结生成完成, 共 {len(note)} 段")

        result = await self._render_and_get_chain(note, bvid=bvid or "")
        self._log(f"[总结命令] 输出组件数: {len(result)}")
        self._log_always("═══════ [总结命令] 结束(成功) ═══════")
        yield event.chain_result(result)

    @staticmethod
    def _is_force_summary_command(*texts: str) -> bool:
        """判断是否使用了强制重新总结指令。"""
        force_commands = ("/重新总结", "重新总结", "/resummary", "resummary")
        for text in texts:
            stripped = str(text or "").strip()
            if any(
                stripped == command or stripped.startswith(f"{command} ")
                for command in force_commands
            ):
                return True
        return False

    def _extract_bvid_from_reply(self, event: AstrMessageEvent) -> str | None:
        """从引用消息中提取 BV 号"""
        try:
            messages = event.get_messages()
            self._log_always(f"[ReplyExtract] 消息链长度: {len(messages)}")
            for comp in messages:
                if isinstance(comp, Reply):
                    reply_text = comp.message_str or ""
                    self._log_always(f"[ReplyExtract] 引用消息文本: {reply_text[:100]}...")
                    bv_match = re.search(r'(BV[0-9A-Za-z]{10})', reply_text)
                    if bv_match:
                        self._log_always(f"[ReplyExtract] 从引用消息文本中找到 BV={bv_match.group(1)}")
                        return bv_match.group(1)
                    
                    if comp.chain:
                        self._log_always(f"[ReplyExtract] 引用消息 chain 长度: {len(comp.chain)}")
                        for item in comp.chain:
                            if hasattr(item, 'text'):
                                bv_match = re.search(r'(BV[0-9A-Za-z]{10})', item.text)
                                if bv_match:
                                    self._log_always(f"[ReplyExtract] 从引用消息 chain 中找到 BV={bv_match.group(1)}")
                                    return bv_match.group(1)
                            elif isinstance(item, str):
                                bv_match = re.search(r'(BV[0-9A-Za-z]{10})', item)
                                if bv_match:
                                    return bv_match.group(1)
                    
                    self._log_always("[ReplyExtract] 引用消息中未找到 BV 号")
                    return None
        except Exception as e:
            self._log_always(f"[ReplyExtract] 解析引用消息异常: {e}")
        return None

    async def _find_bvid_history(self, event: AstrMessageEvent, bvid: str) -> dict:
        """
        查询 bot 最近 50 条消息中与目标 BV 相关的内容
        
        Returns:
            {"summary": msg_id or None, "video_info": msg_id or None}
        """
        result = {"summary": None, "video_info": None}
        
        try:
            bot_self_id = None
            try:
                bot_self_id = event.get_self_id()
            except Exception:
                pass
            
            bot = getattr(event, 'bot', None)
            group_id = event.get_group_id()
            is_group = bool(group_id)
            
            self._log_always(f"[HistoryCheck] BV={bvid}, bot_self_id={bot_self_id}, is_group={is_group}")
            
            if bot and is_group and group_id:
                try:
                    all_messages = []
                    message_seq = 0
                    
                    for _ in range(3):
                        resp = await bot.api.call_action("get_group_msg_history", group_id=group_id, count=50, message_seq=message_seq)
                        round_messages = resp.get("messages", [])
                        if not round_messages:
                            break
                        all_messages.extend(round_messages)
                        if len(all_messages) >= 50:
                            break
                        message_seq = round_messages[-1].get("message_seq", 0)
                    
                    self._log_always(f"[HistoryCheck] NapCat 获取 {len(all_messages)} 条消息")
                    
                    for msg in all_messages:
                        sender_id = str(msg.get("sender", {}).get("user_id", ""))
                        if sender_id != str(bot_self_id) and sender_id != "bot":
                            continue
                        
                        content = msg.get("raw_message", "") or ""
                        msg_data = msg.get("message", [])
                        if isinstance(msg_data, list):
                            for item in msg_data:
                                if isinstance(item, dict):
                                    content += " " + (item.get("text", "") or item.get("data", {}).get("text", ""))
                        
                        if bvid not in content:
                            continue
                        
                        msg_id = str(msg.get("message_id", "") or msg.get("seq", ""))
                        
                        if (f"📺 {bvid} 的总结如下" in content or "总结如下" in content) and not result["summary"]:
                            self._log_always(f"[HistoryCheck] 找到总结: {msg_id}")
                            result["summary"] = msg_id
                        elif f"bilibili.com/video/{bvid}" in content and not result["video_info"]:
                            self._log_always(f"[HistoryCheck] 找到视频信息: {msg_id}")
                            result["video_info"] = msg_id
                    
                    return result
                    
                except Exception as e:
                    self._log_always(f"[HistoryCheck] NapCat 失败: {e}，回退 PlatformMessageHistory")

            history_mgr = self.context.message_history_manager
            if not history_mgr:
                return result
            
            umo = event.unified_msg_origin
            parts = umo.split(':')
            if len(parts) < 3:
                return result
            
            history = await history_mgr.get(parts[0], parts[2], page=1, page_size=50)
            self._log_always(f"[HistoryCheck] PlatformMessageHistory 获取 {len(history)} 条")
            
            for record in reversed(history):
                content = record.content
                if not isinstance(content, dict):
                    continue
                
                sender_id = record.sender_id
                if sender_id != "bot" and str(sender_id) != str(bot_self_id):
                    continue
                
                chain = content.get('chain', []) or content.get('message', [])
                msg_str = content.get('message_str', '')
                full_content = msg_str + " " + " ".join(
                    item.get('text', '') if isinstance(item, dict) else str(item)
                    for item in chain
                )
                
                if bvid not in full_content:
                    continue
                
                msg_id = str(record.id)
                
                if (f"📺 {bvid} 的总结如下" in full_content or "总结如下" in full_content) and not result["summary"]:
                    self._log_always(f"[HistoryCheck] 找到总结: {msg_id}")
                    result["summary"] = msg_id
                elif f"bilibili.com/video/{bvid}" in full_content and not result["video_info"]:
                    self._log_always(f"[HistoryCheck] 找到视频信息: {msg_id}")
                    result["video_info"] = msg_id
            
            return result
            
        except Exception as e:
            self._log_always(f"[HistoryCheck] 异常: {e}")
            return result

    @filter.command("最新视频", alias={"latest"})
    async def latest_video_cmd(self, event: AstrMessageEvent):
        """获取UP主最新视频并生成总结"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args:
            yield event.plain_result("❌ 请提供UP主UID、空间链接或昵称\n用法: /最新视频 <UP主UID或昵称>")
            return

        mid = extract_bilibili_mid(args)
        if not mid:
            # 尝试按名称搜索UP主
            yield event.plain_result(f"🔍 正在搜索UP主: {args}...")
            search_result = await search_up_by_name(args, cookies=self.bili_cookies)
            if search_result:
                mid = search_result["mid"]
                yield event.plain_result(f"✅ 找到UP主【{search_result['name']}】(UID:{mid})")
            else:
                yield event.plain_result(
                    "❌ 无法识别UP主\n"
                    "支持: 纯数字UID、空间链接、或UP主昵称"
                )
                return

        yield event.plain_result(f"⏳ 正在获取UP主 (UID:{mid}) 的最新视频...")

        videos = await get_latest_videos(mid, count=1, cookies=self.bili_cookies)
        if not videos:
            yield event.plain_result("❌ 未找到该UP主的视频")
            return

        video = videos[0]
        video_url = f"https://www.bilibili.com/video/{video['bvid']}"
        bvid = video['bvid']

        history = await self._find_bvid_history(event, bvid)
        if history["summary"]:
            yield event.chain_result([
                Reply(id=history["summary"]),
                Plain("✅ 该视频已完成总结")
            ])
            return

        progress_msg = self.config.get(
            "summary_progress_template",
            "⏳ 正在生成总结，请稍候（可能需要1-3分钟）..."
        )
        yield event.plain_result(
            f"📺 找到最新视频: {video['title']}\n{progress_msg}"
        )

        note = await self._generate_note(video_url)
        result = await self._render_and_get_chain(note, bvid=bvid)
        yield event.chain_result(result)

    @filter.command("订阅", alias={"subscribe", "关注UP"})
    async def subscribe_cmd(self, event: AstrMessageEvent):
        """订阅UP主"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args:
            yield event.plain_result("❌ 请提供UP主UID、空间链接或昵称\n用法: /订阅 <UP主UID或昵称>")
            return

        search_result = None
        mid = extract_bilibili_mid(args)
        if not mid:
            # 尝试按名称搜索UP主
            yield event.plain_result(f"🔍 正在搜索UP主: {args}...")
            search_result = await search_up_by_name(args, cookies=self.bili_cookies)
            if search_result:
                mid = search_result["mid"]
                yield event.plain_result(f"✅ 找到UP主【{search_result['name']}】(UID:{mid})")
            else:
                yield event.plain_result(
                    "❌ 无法识别UP主\n"
                    "支持: 纯数字UID、空间链接、或UP主昵称"
                )
                return

        # 检查订阅上限
        max_subs = self.config.get("max_subscriptions", 20)
        origin = event.unified_msg_origin
        current_count = self.subscription_mgr.get_subscription_count(origin)
        if current_count >= max_subs:
            yield event.plain_result(f"❌ 已达到最大订阅数 ({max_subs})")
            return

        # 获取 UP主 信息（失败时多级回退）
        up_info = await get_up_info(mid, cookies=self.bili_cookies)
        if not up_info:
            if search_result and search_result.get("name"):
                logger.warning(f"get_up_info 失败 (UID:{mid})，回退使用搜索结果名称")
            else:
                # 尝试从最新视频中获取UP主名称
                logger.warning(f"get_up_info 失败 (UID:{mid})，尝试从视频获取UP主名称")
                try:
                    videos = await get_latest_videos(mid, count=1, cookies=self.bili_cookies)
                    if videos and videos[0].get("bvid"):
                        vi = await get_video_info(videos[0]["bvid"], cookies=self.bili_cookies)
                        if vi and vi.get("owner_name"):
                            search_result = {"mid": mid, "name": vi["owner_name"]}
                            logger.info(f"从视频获取到UP主名称: {search_result['name']}")
                        else:
                            search_result = {"mid": mid, "name": f"UP主_{mid}"}
                            logger.warning("无法获取UP主名称，使用 UID 兜底")
                    else:
                        # 最后的兜底：使用 UID 作为名称
                        search_result = {"mid": mid, "name": f"UP主_{mid}"}
                        logger.warning("无法获取UP主名称，使用 UID 兜底")
                except Exception as e:
                    search_result = {"mid": mid, "name": f"UP主_{mid}"}
                    logger.warning(f"获取视频列表失败: {e}，使用 UID 兜底")

        name = up_info["name"] if up_info else search_result["name"]

        # 添加订阅
        success = self.subscription_mgr.add_subscription(origin, mid, name)
        if success:
            # 记录最新视频 BVID，避免重复推送已有视频
            videos = await get_latest_videos(mid, count=1, cookies=self.bili_cookies)
            if videos:
                self.subscription_mgr.update_last_video(origin, mid, videos[0]["bvid"])

            yield event.plain_result(
                f"✅ 已订阅 UP主【{name}】(UID:{mid})\n"
                f"有新视频时将自动推送总结"
            )
        else:
            yield event.plain_result(f"⚠️ 已经订阅了 UP主【{name}】(UID:{mid})")

    @filter.command("取消订阅", alias={"unsubscribe", "取关UP"})
    async def unsubscribe_cmd(self, event: AstrMessageEvent):
        """取消订阅UP主"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args:
            yield event.plain_result("❌ 请提供UP主UID、空间链接或昵称\n用法: /取消订阅 <UP主UID或昵称>")
            return

        mid = extract_bilibili_mid(args)
        if not mid:
            # 尝试按名称搜索UP主
            yield event.plain_result(f"🔍 正在搜索UP主: {args}...")
            search_result = await search_up_by_name(args, cookies=self.bili_cookies)
            if search_result:
                mid = search_result["mid"]
                yield event.plain_result(f"✅ 找到UP主【{search_result['name']}】(UID:{mid})")
            else:
                yield event.plain_result(
                    "❌ 无法识别UP主\n"
                    "支持: 纯数字UID、空间链接、或UP主昵称"
                )
                return

        origin = event.unified_msg_origin
        success = self.subscription_mgr.remove_subscription(origin, mid)

        if success:
            yield event.plain_result(f"✅ 已取消订阅 (UID:{mid})")
        else:
            yield event.plain_result(f"⚠️ 未找到该订阅 (UID:{mid})")

    @filter.command("订阅列表", alias={"sublist", "订阅列表查看"})
    async def list_subscriptions_cmd(self, event: AstrMessageEvent):
        """查看订阅列表"""
        origin = event.unified_msg_origin
        subs = self.subscription_mgr.get_subscriptions(origin)

        if not subs:
            yield event.plain_result("📋 当前没有订阅任何UP主\n使用 /订阅 <UID或昵称> 添加订阅")
            return

        lines = ["📋 当前订阅列表:"]
        lines.append("━━━━━━━━━━━━━━━━━━━")
        for i, up in enumerate(subs, 1):
            lines.append(f"  {i}. {up['name']} (UID:{up['mid']})")

        lines.append(f"\n共 {len(subs)} 个订阅")
        yield event.plain_result("\n".join(lines))

    @filter.command("检查更新", alias={"check", "手动检查"})
    async def manual_check_cmd(self, event: AstrMessageEvent):
        """手动触发一次订阅检查"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return

        origin = event.unified_msg_origin
        subs = self.subscription_mgr.get_subscriptions(origin)

        if not subs:
            yield event.plain_result("📋 当前没有订阅任何UP主，无法检查更新")
            return

        yield event.plain_result(
            f"🔍 正在检查 {len(subs)} 个UP主的更新...\n"
            f"这可能需要一些时间，请耐心等待"
        )

        found_new = 0
        for up in subs:
            try:
                mid = up["mid"]
                last_bvid = up.get("last_bvid", "")

                videos = await get_latest_videos(mid, count=1, cookies=self.bili_cookies)
                if not videos:
                    continue

                latest = videos[0]
                latest_bvid = latest["bvid"]

                if latest_bvid == last_bvid:
                    continue  # 没有新视频

                if not last_bvid:
                    # 首次检查，只记录不推送
                    self.subscription_mgr.update_last_video(origin, mid, latest_bvid)
                    continue

                # 有新视频！
                found_new += 1
                progress_msg = self.config.get(
                    "summary_progress_template",
                    "⏳ 正在生成总结，请稍候（可能需要1-3分钟）..."
                )
                yield event.plain_result(
                    f"🔔 UP主【{up['name']}】有新视频!\n"
                    f"📺 {latest['title']}\n"
                    f"{progress_msg}"
                )

                video_url = f"https://www.bilibili.com/video/{latest_bvid}"
                note = await self._generate_note(video_url)
                result = await self._render_and_get_chain(note)
                yield event.chain_result(result)

                # 更新已推送记录
                self.subscription_mgr.update_last_video(origin, mid, latest_bvid)

                await asyncio.sleep(2)  # 避免请求过快
            except Exception as e:
                logger.error(f"手动检查UP主 {up.get('name', '?')} 失败: {e}")

        if found_new == 0:
            yield event.plain_result("✅ 检查完成，所有订阅的UP主暂无新视频")
        else:
            yield event.plain_result(f"✅ 检查完成，共发现 {found_new} 个新视频")

    # ==================== 推送目标管理 ====================

    def _detect_platform_prefix(self, origin: str) -> str:
        """
        从 unified_msg_origin 中提取平台前缀
        例如 'aiocqhttp:GroupMessage:123' -> 'aiocqhttp'
        """
        parts = origin.split(':')
        return parts[0] if parts else ''

    def _build_group_origin(self, origin: str, group_id: str) -> str:
        """根据当前平台构建群消息 origin"""
        prefix = self._detect_platform_prefix(origin)
        return f"{prefix}:GroupMessage:{group_id}"

    def _build_user_origin(self, origin: str, user_id: str) -> str:
        """根据当前平台构建私聊 origin"""
        prefix = self._detect_platform_prefix(origin)
        return f"{prefix}:FriendMessage:{user_id}"

    @filter.command("添加推送群", alias={"add_push_group"})
    async def add_push_group_cmd(self, event: AstrMessageEvent):
        """添加QQ群到推送列表"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args or not args.strip().isdigit():
            yield event.plain_result("❌ 请提供QQ群号\n用法: /添加推送群 <群号>")
            return

        group_id = args.strip()
        target_origin = self._build_group_origin(event.unified_msg_origin, group_id)
        success = self.subscription_mgr.add_push_target(target_origin, f"群{group_id}")
        if success:
            yield event.plain_result(f"✅ 已添加推送目标: 群 {group_id}")
        else:
            yield event.plain_result(f"⚠️ 群 {group_id} 已在推送列表中")

    @filter.command("添加推送号", alias={"add_push_user"})
    async def add_push_user_cmd(self, event: AstrMessageEvent):
        """添加QQ号到推送列表"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args or not args.strip().isdigit():
            yield event.plain_result("❌ 请提供QQ号\n用法: /添加推送号 <QQ号>")
            return

        user_id = args.strip()
        target_origin = self._build_user_origin(event.unified_msg_origin, user_id)
        success = self.subscription_mgr.add_push_target(target_origin, f"QQ{user_id}")
        if success:
            yield event.plain_result(f"✅ 已添加推送目标: QQ {user_id}")
        else:
            yield event.plain_result(f"⚠️ QQ {user_id} 已在推送列表中")

    @filter.command("推送列表", alias={"push_list", "推送目标"})
    async def push_list_cmd(self, event: AstrMessageEvent):
        """查看推送目标列表"""
        targets = self.subscription_mgr.get_push_targets()
        if not targets:
            yield event.plain_result(
                "📋 当前没有配置推送目标\n"
                "使用 /添加推送群 <群号> 或 /添加推送号 <QQ号> 添加\n"
                "⚠️ 未配置推送目标时，总结将推送到发起订阅的群"
            )
            return

        lines = ["📋 当前推送目标:"]
        lines.append("━━━━━━━━━━━━━━━━━━━")
        for i, t in enumerate(targets, 1):
            lines.append(f"  {i}. {t['label']}")
        lines.append(f"\n共 {len(targets)} 个推送目标")
        yield event.plain_result("\n".join(lines))

    @filter.command("移除推送", alias={"remove_push", "删除推送"})
    async def remove_push_cmd(self, event: AstrMessageEvent):
        """移除推送目标"""
        if not self._check_access(event):
            yield event.plain_result("⛔ 你没有权限使用此插件")
            return
        args = self._parse_args(event.message_str)
        if not args:
            yield event.plain_result("❌ 请提供要移除的群号或QQ号\n用法: /移除推送 <群号或QQ号>")
            return

        target_id = args.strip()
        # 尝试按 label 匹配
        label_group = f"群{target_id}"
        label_user = f"QQ{target_id}"
        success = self.subscription_mgr.remove_push_target(label_group)
        if not success:
            success = self.subscription_mgr.remove_push_target(label_user)
        if not success:
            success = self.subscription_mgr.remove_push_target(target_id)

        if success:
            yield event.plain_result(f"✅ 已移除推送目标: {target_id}")
        else:
            yield event.plain_result(f"⚠️ 未找到该推送目标: {target_id}")

    # ==================== 核心逻辑 ====================

    async def _generate_note(self, video_url: str) -> List[str]:
        """生成总结的统一调用入口，返回分段列表"""
        self._log("═══════ [生成总结] 开始 ═══════")
        style = self.config.get("note_style", "detailed")
        enable_link = self.config.get("enable_link", True)
        enable_summary = self.config.get("enable_summary", True)
        quality = self.config.get("download_quality", "fast")
        max_length = self.config.get("max_note_length", 3000)
        enable_split = self.config.get("enable_split_send", True)
        split_max_length = self.config.get("split_max_length", 2500)
        split_by_heading = self.config.get("split_by_heading", True)
        
        self._log(
            f"[生成总结] 参数: url={video_url}, style={style}, "
            f"enable_link={enable_link}, enable_summary={enable_summary}, "
            f"quality={quality}, max_length={max_length}, "
            f"enable_split={enable_split}, split_max_length={split_max_length}"
        )

        try:
            result = await self.note_service.generate_note(
                video_url=video_url,
                llm_ask_func=self._ask_llm,
                style=style,
                enable_link=enable_link,
                enable_summary=enable_summary,
                quality=quality,
                max_length=max_length,
                enable_split=enable_split,
                split_max_length=split_max_length,
                split_by_heading=split_by_heading,
            )
            self._log(f"[生成总结] 完成, 共 {len(result)} 段")
            self._log("═══════ [生成总结] 结束 ═══════")
            return result
        except Exception as e:
            self._log(f"[生成总结] 异常: {e}")
            self._log("═══════ [生成总结] 结束(异常) ═══════")
            logger.error(f"总结生成异常: {e}", exc_info=True)
            return ["❌ 总结失败"]

    async def _ask_llm(self, prompt: str) -> str:
        """根据配置调用 LLM（AstrBot 内置 或 OpenAI 兼容 API）"""
        if self.llm_provider == "openai_compatible":
            return await self._ask_llm_openai_compatible(prompt)
        return await self._ask_llm_astrbot(prompt)

    async def _ask_llm_astrbot(self, prompt: str) -> str:
        """调用 AstrBot 内置 LLM"""
        try:
            self._log(f"[AskLLM/AstrBot] prompt 长度={len(prompt)}, 前100字: {prompt[:100]}...")
            provider = self.context.get_using_provider()
            self._log(f"[AskLLM/AstrBot] provider={type(provider).__name__ if provider else 'None'}")
            if not provider:
                return "❌ 未配置 LLM Provider，请在 AstrBot 设置中配置"

            response = await provider.text_chat(
                prompt=prompt,
                session_id="BiliVideo_plugin",
            )
            self._log(f"[AskLLM/AstrBot] response type={type(response).__name__}")

            if hasattr(response, 'completion_text'):
                result = response.completion_text
                self._log(f"[AskLLM/AstrBot] 使用 completion_text, 长度={len(result) if result else 0}")
                return result
            elif isinstance(response, str):
                self._log(f"[AskLLM/AstrBot] response 是 str, 长度={len(response)}")
                return response
            else:
                self._log("[AskLLM/AstrBot] response 转 str")
                return str(response)

        except Exception as e:
            logger.error(f"LLM 调用失败 (AstrBot): {e}", exc_info=True)
            return f"❌ LLM 调用失败: {str(e)}"

    async def _ask_llm_openai_compatible(self, prompt: str) -> str:
        """调用 OpenAI 兼容 API"""
        try:
            if not self.llm_api_base or not self.llm_api_key:
                return "❌ 请先配置 llm_api_base 和 llm_api_key"

            self._log(f"[AskLLM/OpenAI] prompt 长度={len(prompt)}, model={self.llm_model}")
            url = f"{self.llm_api_base}/chat/completions"
            headers = {
                "Authorization": f"Bearer {self.llm_api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": self.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": True,
            }

            import aiohttp as _aiohttp
            timeout = _aiohttp.ClientTimeout(
                total=None,
                sock_connect=30,
                sock_read=600,
            )
            async with _aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.error(f"OpenAI 兼容 API 返回 HTTP {resp.status}: {body[:500]}")
                        return f"❌ LLM API 返回错误 (HTTP {resp.status})"

                    import codecs

                    chunks: list[str] = []
                    buffer = ""
                    utf8_decoder = codecs.getincrementaldecoder("utf-8")()

                    def parse_sse_line(line: str) -> bool:
                        line = line.strip()
                        if not line or line.startswith(":"):
                            return False
                        if not line.startswith("data:"):
                            return False

                        data_text = line[5:].strip()
                        if data_text == "[DONE]":
                            return True

                        try:
                            data = json.loads(data_text)
                        except json.JSONDecodeError:
                            self._log(f"[AskLLM/OpenAI] 忽略无法解析的 SSE 数据: {data_text[:100]}")
                            return False

                        for choice in data.get("choices", []):
                            delta = choice.get("delta") or {}
                            content_piece = delta.get("content")
                            if content_piece:
                                chunks.append(content_piece)

                            # 兼容部分服务商在流式响应中仍返回 message.content 的情况
                            message = choice.get("message") or {}
                            content_piece = message.get("content")
                            if content_piece:
                                chunks.append(content_piece)

                        return False

                    async for raw_chunk in resp.content.iter_any():
                        if not raw_chunk:
                            continue
                        buffer += utf8_decoder.decode(raw_chunk)

                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            if parse_sse_line(line):
                                content = "".join(chunks)
                                self._log(f"[AskLLM/OpenAI] SSE 响应长度={len(content)}")
                                return content

                    buffer += utf8_decoder.decode(b"", final=True)
                    if buffer and parse_sse_line(buffer):
                        content = "".join(chunks)
                        self._log(f"[AskLLM/OpenAI] SSE 响应长度={len(content)}")
                        return content

                    content = "".join(chunks)
                    self._log(f"[AskLLM/OpenAI] SSE 响应结束, 长度={len(content)}")
                    return content

        except Exception as e:
            logger.error(f"LLM 调用失败 (OpenAI Compatible): {e}", exc_info=True)
            return f"❌ LLM 调用失败: {str(e)}"

    # ==================== 定时任务 ====================

    async def _scheduled_check_loop(self):
        """定时检查订阅UP主的新视频"""
        await asyncio.sleep(10)  # 启动后等待10秒再开始

        while self._running:
            try:
                await self._check_new_videos()
            except Exception as e:
                logger.error(f"定时检查异常: {e}", exc_info=True)

            interval = self.config.get("check_interval_minutes", 30)
            await asyncio.sleep(interval * 60)

    async def _check_new_videos(self):
        """检查所有订阅是否有新视频"""
        all_subs = self.subscription_mgr.get_all_subscriptions()

        if not all_subs:
            return

        logger.info(f"开始定时检查，共 {len(all_subs)} 个会话的订阅")

        for origin, up_list in all_subs.items():
            for up in up_list:
                try:
                    await self._check_up_new_video(origin, up)
                    await asyncio.sleep(2)  # 避免请求过快
                except Exception as e:
                    logger.error(f"检查UP主 {up['name']} 新视频失败: {e}")

    async def _check_up_new_video(self, origin: str, up: dict):
        """检查单个UP主是否有新视频"""
        mid = up["mid"]
        last_bvid = up.get("last_bvid", "")

        videos = await get_latest_videos(mid, count=1, cookies=self.bili_cookies)
        if not videos:
            return

        latest = videos[0]
        latest_bvid = latest["bvid"]

        if latest_bvid == last_bvid:
            return  # 没有新视频

        if not last_bvid:
            # 首次检查，只记录不推送
            self.subscription_mgr.update_last_video(origin, mid, latest_bvid)
            return

        # 有新视频！
        logger.info(f"UP主 {up['name']} 有新视频: {latest['title']}")

        video_url = f"https://www.bilibili.com/video/{latest_bvid}"

        # 生成总结
        note = await self._generate_note(video_url)

        # 推送消息
        push_header = f"🔔 UP主【{up['name']}】发布了新视频!\n"
        result = await self._render_and_get_chain(note)
        chain_components = [Plain(push_header)] + result

        # 获取推送目标：优先使用配置的推送目标，否则推到订阅来源
        push_origins = self.subscription_mgr.get_push_origins()
        if not push_origins:
            push_origins = [origin]

        for target in push_origins:
            try:
                mc = MessageChain(chain=chain_components)
                await self.context.send_message(target, mc)
                logger.info(f"已推送新视频总结给 {target}")
            except Exception as e:
                logger.error(f"推送消息到 {target} 失败: {e}")

        # 更新已推送记录
        self.subscription_mgr.update_last_video(origin, mid, latest_bvid)

    # ==================== 生命周期 ====================

    async def terminate(self):
        """插件卸载时停止定时任务并清理资源"""
        self._running = False
        if self._check_task and not self._check_task.done():
            self._check_task.cancel()
            try:
                await self._check_task
            except asyncio.CancelledError:
                pass

        side_tasks = list(self._side_tasks)
        for task in side_tasks:
            task.cancel()
        if side_tasks:
            await asyncio.gather(*side_tasks, return_exceptions=True)

        await close_browser()

        logger.info("BiliVideo 视频总结插件已卸载")
