"""Search Bilibili and send the most relevant result as an MP4."""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import stat
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.star import star_map

from .bilibili import (
    BiliClient,
    BiliError,
    MediaCandidate,
    SearchItem,
    VideoDetail,
    describe_error,
    extract_search_query,
    has_video_delivery_intent,
    human_duration,
    human_size,
    is_video_request,
    rank_results,
)
from .downloader import (
    FileTooLargeError,
    MediaDownloadError,
    find_ffmpeg,
    prepare_candidate,
    run_file_io,
    safe_output_name,
)

_VIDEO_PLATFORMS = {"aiocqhttp", "qq_official", "webchat", "telegram"}
_MAX_REQUEST_CHARS = 2048
_CACHE_PRUNE_INTERVAL = 5 * 60
_ACCEPTED_REQUEST = "_bili_video_request_accepted"
# Shared with astrbot_plugin_bili_whale without depending on it being loaded.
_BILI_TOOL_DISPATCHED = "_bili_tool_dispatched"
_DOWNLOAD_TOOL = "bilibili_download_video"
_DISPLAY_ADDRESS_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://[^\s]+|[a-z]:[\\/][^\s]+|\\\\[^\s]+|"
    r"(?<!\S)/(?:[^\s/]+/)*[^\s/]+",
    re.I,
)


class _NaturalLanguageFilter(filter.CustomFilter):
    """Check plugin settings and intent during AstrBot's wake phase."""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        metadata = star_map.get(__name__)
        plugin = metadata.star_cls if metadata else None
        return bool(plugin and plugin._matches_natural_language(event))


class BiliVideoPlugin(Star):
    """搜索 B 站视频，选出最匹配的一个并下载合并为 MP4 发送。

    用法：
        /b站视频 <关键词>          搜索并发送置信度最高的视频
        /b站视频 <BV号或视频链接>   直接下载指定视频

    首次使用建议在插件配置里填写 SESSDATA，可获得更高画质。
    """

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config or {}
        try:
            data_dir = StarTools.get_data_dir("astrbot_plugin_bili_video")
        except (OSError, RuntimeError):
            raise BiliError("storage") from None
        self._cache_dir = data_dir / "cache"
        self._videos_dir = data_dir / "videos"
        self._cache_ttl = self._config_int("cache_ttl_hours", 24, 1) * 3600
        self._video_ttl = self._config_int("video_ttl_hours", 72, 1) * 3600
        self._max_video_bytes = self._config_int("max_videos_mb", 500, 1) * 1024**2
        self._next_cache_prune = float("-inf")
        self._storage_lock = asyncio.Lock()
        self._active_workdirs: set[Path] = set()
        self._active_videos: set[Path] = set()

        self._sessdata = str(self.config.get("sessdata", "") or "").strip()
        self._buvid3 = str(self.config.get("buvid3", "") or "").strip()
        self._proxy = str(self.config.get("proxy", "") or "").strip()
        self._request_timeout = float(self._config_int("request_timeout", 25, 5))
        self._download_timeout = self._config_int(
            "download_timeout_seconds", 180, 5, 900
        )
        self._user_cooldown = self._config_int("user_cooldown_seconds", 30, 0, 3600)
        self._max_height = self._config_int("max_height", 1080, 0)
        self._max_file_mb = self._config_float("max_file_mb", 100.0, 0.0)
        self._upload_limit_mb = self._config_float(
            "video_upload_limit_mb",
            100.0,
            0.0,
        )
        self._min_confidence = (
            self._config_float("min_confidence", 30.0, 0.0, 100.0) / 100.0
        )
        natural_language_value = self.config.get("enable_natural_language", True)
        if isinstance(natural_language_value, str):
            natural_language_value = natural_language_value.strip().lower() not in {
                "false",
                "0",
                "no",
                "off",
                "",
            }
        self._enable_natural_language = bool(natural_language_value)
        bare_link = self.config.get("auto_download_bare_link", False)
        self._auto_download_bare_link = (
            bare_link.strip().casefold() in {"true", "1", "yes", "on"}
            if isinstance(bare_link, str)
            else bool(bare_link)
        )
        concurrency = self._config_int("max_concurrent_downloads", 1, 1, 5)
        self._download_sem = asyncio.Semaphore(concurrency)
        self._max_requests = concurrency + self._config_int(
            "max_queued_downloads", 4, 0, 20
        )
        self._requests: set[asyncio.Task] = set()
        self._user_until: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._client: BiliClient | None = None
        self._closing = False
        self._ffmpeg_path: str | None = None

    def _config_int(
        self,
        key: str,
        default: int,
        minimum: int = 0,
        maximum: int | None = None,
    ) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    def _config_float(
        self,
        key: str,
        default: float,
        minimum: float = 0.0,
        maximum: float | None = None,
    ) -> float:
        try:
            value = float(self.config.get(key, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        if not math.isfinite(value):
            value = default
        value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    @property
    def _effective_limit_mb(self) -> float:
        limits = [
            value for value in (self._max_file_mb, self._upload_limit_mb) if value > 0
        ]
        return min(limits) if limits else 0.0

    @property
    def _max_file_bytes(self) -> int:
        if self._effective_limit_mb <= 0:
            return 0
        return int(self._effective_limit_mb * 1024 * 1024)

    async def initialize(self) -> None:
        """Resolve ffmpeg and remove cache entries left by old runs."""

        self._ffmpeg_path = await asyncio.to_thread(
            find_ffmpeg,
            str(self.config.get("ffmpeg_path", "") or ""),
        )
        if self._ffmpeg_path:
            logger.info("[BiliVideo] ffmpeg is available for DASH streams")
        else:
            logger.warning(
                "[BiliVideo] ffmpeg unavailable; only progressive MP4 is supported"
            )
        await self._prune_storage()

    async def terminate(self) -> None:
        self._closing = True
        requests = tuple(self._requests)
        for task in requests:
            task.cancel()
        if requests:
            await asyncio.gather(*requests, return_exceptions=True)
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:
                logger.warning(
                    "[BiliVideo] Client close failed: %s", describe_error(exc)[0]
                )

    async def _prune_storage(self) -> None:
        async with self._storage_lock:
            await run_file_io(self._prune_videos, set(self._active_videos))
            now = time.monotonic()
            if now >= self._next_cache_prune:
                self._next_cache_prune = now + _CACHE_PRUNE_INTERVAL
                await run_file_io(self._prune_cache, set(self._active_workdirs))

    def _prune_cache(self, protected: set[Path]) -> None:
        cutoff = time.time() - self._cache_ttl
        try:
            if self._cache_dir.resolve() != self._cache_dir:
                return
            entries = list(self._cache_dir.iterdir())
        except (OSError, RuntimeError):
            return
        for entry in entries:
            try:
                if (
                    entry in protected
                    or entry.resolve() != entry
                    or entry.stat().st_mtime >= cutoff
                ):
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
            except (OSError, RuntimeError):
                logger.debug("[BiliVideo] Could not prune a cache entry")

    def _prune_videos(self, protected: set[Path]) -> None:
        """Evict expired videos and the least recently used files over the quota."""
        cutoff = time.time() - self._video_ttl
        entries = []
        try:
            if self._videos_dir.resolve() != self._videos_dir:
                return
            files = list(self._videos_dir.iterdir())
        except (OSError, RuntimeError):
            return
        for path in files:
            if path.suffix.casefold() != ".mp4":
                continue
            try:
                info = path.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                entries.append((info.st_mtime, info.st_size, path))
        total = sum(size for _, size, _ in entries)
        for used_at, size, path in sorted(entries):
            if path in protected or (
                used_at >= cutoff and total <= self._max_video_bytes
            ):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug(
                    "[BiliVideo] Could not prune an expired or over-quota video"
                )
                continue
            total -= size

    async def _safe_send(
        self, event: AstrMessageEvent, text: str, *, proactive: bool = False
    ) -> None:
        try:
            message = event.plain_result(text)
            if proactive:
                await self.context.send_message(event.unified_msg_origin, message)
            else:
                await event.send(message)
        except Exception as exc:
            logger.debug(
                "[BiliVideo] Progress delivery failed: %s", describe_error(exc)[0]
            )

    @staticmethod
    def _shorten(text: str, limit: int) -> str:
        text = " ".join(_DISPLAY_ADDRESS_RE.sub("[地址]", str(text or "")).split())
        return text if len(text) <= limit else f"{text[: limit - 1]}…"

    def _format_choices(self, ranked: list[SearchItem]) -> str:
        lines = [
            f"🤔 没有找到足够可信的结果（最高仅 {ranked[0].confidence * 100:.1f}%）。",
            "",
        ]
        for index, item in enumerate(ranked[:3], start=1):
            lines.append(
                f"{index}. {self._shorten(item.title, 46)} "
                f"（{item.confidence * 100:.1f}%）"
            )
            lines.append(f"   {item.url}")
        lines.extend(
            [
                "",
                "请把视频标题、UP 主或更具体的关键词再告诉我一次。",
            ]
        )
        return "\n".join(lines)

    def _pick_candidates(
        self,
        candidates: list[MediaCandidate],
    ) -> list[MediaCandidate]:
        """Keep candidates that are likely to fit the upload limit."""

        max_bytes = self._max_file_bytes
        if not candidates:
            return []
        if not max_bytes:
            return candidates
        fitting = [
            candidate
            for candidate in candidates
            if candidate.estimated_bytes <= max_bytes
        ]
        if fitting:
            return fitting
        return [min(candidates, key=lambda item: item.estimated_bytes)]

    async def _fetch_candidates(
        self,
        client: BiliClient,
        detail: VideoDetail,
    ) -> list[MediaCandidate]:
        return await client.get_media_candidates(
            detail,
            max_height=self._max_height,
            ffmpeg_available=bool(self._ffmpeg_path),
        )

    def _store_video(self, source: Path, output_name: str) -> Path:
        """Move a finished MP4 into the plugin's persistent videos folder."""

        if (
            self._videos_dir.resolve() != self._videos_dir
            or Path(output_name).name != output_name
        ):
            raise BiliError("storage")
        self._videos_dir.mkdir(parents=True, exist_ok=True)
        destination = self._videos_dir / output_name
        while True:
            try:
                try:
                    os.link(source, destination)
                except FileExistsError:
                    raise
                except OSError:
                    # A different volume or filesystem may not support hard links.
                    output = destination.open("xb")
                    try:
                        with output:
                            with source.open("rb") as incoming:
                                shutil.copyfileobj(incoming, output)
                    except BaseException:
                        destination.unlink(missing_ok=True)
                        raise
                break
            except FileExistsError:
                destination = self._videos_dir / (
                    f"{Path(output_name).stem}_{uuid.uuid4().hex[:12]}.mp4"
                )
        try:
            source.unlink()
        except OSError:
            # The request's cache cleanup will retry removing the source.
            pass
        return destination

    async def _download_best_candidate(
        self,
        client: BiliClient,
        detail: VideoDetail,
        candidates: list[MediaCandidate],
        workdir: Path,
        output_name: str,
    ) -> tuple[Path, MediaCandidate]:
        last_error: MediaDownloadError | None = None
        fitting = self._pick_candidates(candidates)
        attempts: list[MediaCandidate] = []
        seen_heights: set[int] = set()
        for candidate in fitting:
            if candidate.height not in seen_heights:
                attempts.append(candidate)
                seen_heights.add(candidate.height)
                if len(attempts) == 3:
                    break
        # Keep codec/CDN alternatives if there are fewer resolution tiers.
        attempts.extend(item for item in fitting if item not in attempts)
        attempts = attempts[:3]

        for candidate in attempts:
            try:
                logger.info(
                    "[BiliVideo] Downloading %s at %s (estimated %.1f MB)",
                    detail.bvid,
                    candidate.quality,
                    candidate.estimated_bytes / 1024 / 1024,
                )
                path = await prepare_candidate(
                    client.http,
                    candidate,
                    workdir,
                    output_name=output_name,
                    ffmpeg=self._ffmpeg_path,
                    max_bytes=self._max_file_bytes,
                    timeout=self._request_timeout,
                )
                return path, candidate
            except FileTooLargeError as exc:
                last_error = exc
                logger.info("[BiliVideo] Candidate exceeded the size limit")
            except MediaDownloadError as exc:
                if exc.kind == "storage":
                    raise
                last_error = exc
                logger.warning(
                    "[BiliVideo] Candidate download failed: %s", describe_error(exc)[0]
                )
        raise last_error or MediaDownloadError("format")

    async def _download_video(
        self,
        client: BiliClient,
        detail: VideoDetail,
        candidates: list[MediaCandidate],
    ) -> tuple[Path, MediaCandidate]:
        workdir = self._cache_dir / uuid.uuid4().hex
        output_name = safe_output_name(detail.title, detail.bvid)
        if await asyncio.to_thread(self._cache_dir.resolve) != self._cache_dir:
            raise BiliError("storage")
        stored = None
        self._active_workdirs.add(workdir)
        try:
            async with self._download_sem:
                path, selected = await asyncio.wait_for(
                    self._download_best_candidate(
                        client, detail, candidates, workdir, output_name
                    ),
                    timeout=self._download_timeout,
                )
            async with self._storage_lock:
                stored = await run_file_io(self._store_video, path, output_name)
                self._active_videos.add(stored)
            return stored, selected
        finally:
            try:
                await run_file_io(shutil.rmtree, workdir, ignore_errors=True)
            except BaseException:
                if stored is not None:
                    self._active_videos.discard(stored)
                raise
            finally:
                self._active_workdirs.discard(workdir)

    async def _serve_text(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        background: bool = False,
    ) -> AsyncIterator[MessageEventResult]:
        if self._closing:
            yield event.plain_result("视频插件正在重载，请稍后重试。")
            return
        dispatched = event.get_extra(_BILI_TOOL_DISPATCHED) if background else None
        if dispatched and dispatched != _DOWNLOAD_TOOL:
            yield event.plain_result(
                "本轮已受理另一项 B 站操作，请勿在同一轮同时调用浏览和下载工具。"
            )
            return
        if event.get_extra(_ACCEPTED_REQUEST):
            yield event.plain_result("本轮已受理一个 B 站视频请求，请等待发送结果。")
            return
        if len(text) > _MAX_REQUEST_CHARS:
            yield event.plain_result("请缩短关键词，或直接发送 BV 号。")
            return
        now = time.monotonic()
        while self._user_until and next(iter(self._user_until.values())) <= now:
            self._user_until.popitem(last=False)
        key = (
            event.get_platform_id(),
            event.get_sender_id() or event.unified_msg_origin,
        )
        if (deadline := self._user_until.get(key, 0.0)) > now:
            yield event.plain_result(
                f"请等待 {math.ceil(deadline - now)} 秒再请求视频。"
            )
            return
        if len(self._requests) >= self._max_requests:
            yield event.plain_result("视频队列已满，请稍后再试。")
            return
        if self._user_cooldown:
            self._user_until[key] = now + self._user_cooldown
            if len(self._user_until) > 2048:
                self._user_until.popitem(last=False)

        task = asyncio.create_task(
            self._run_request(event, text, background=background),
            name="bili-video-request",
        )
        self._requests.add(task)
        event.set_extra(_ACCEPTED_REQUEST, True)
        task.add_done_callback(self._request_done)
        if background:
            event.set_extra(_BILI_TOOL_DISPATCHED, _DOWNLOAD_TOOL)
            yield event.plain_result("已受理 B 站视频下载，发送结果会发到当前会话。")
            return
        try:
            result = await task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if not self._closing or (caller is not None and caller.cancelling()):
                raise
            return
        if result is not None:
            yield result

    async def _run_request(
        self, event: AstrMessageEvent, text: str, *, background: bool
    ) -> MessageEventResult | None:
        # The WebChat request stream can end before a background download completes.
        proactive = background and event.get_platform_name() == "webchat"
        try:
            result = await self._handle_request(event, text, proactive=proactive)
            if background and result is not None:
                await self._safe_send(
                    event, result.get_plain_text(), proactive=proactive
                )
                return None
            return result
        finally:
            try:
                await self._prune_storage()
            except Exception as exc:
                logger.warning(
                    "[BiliVideo] Storage cleanup failed: %s", describe_error(exc)[0]
                )

    def _request_done(self, task: asyncio.Task) -> None:
        self._requests.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning(
                "[BiliVideo] Request task failed: %s", describe_error(error)[0]
            )

    @filter.command("b站视频", alias={"B站视频", "搜视频", "bvid"})
    async def bili_video(self, event: AstrMessageEvent, query: GreedyStr):
        """搜索 B 站视频，下载并发送置信度最高的 MP4。"""

        if event.is_stopped():
            return
        try:
            text = str(query or "").strip()
            if not text:
                yield event.plain_result(
                    "使用 /b站视频 <关键词、BV 号或链接>。也可用 /搜视频 或 /bvid。"
                )
                return
            async with aclosing(self._serve_text(event, text)) as results:
                async for result in results:
                    yield result
        finally:
            event.stop_event()

    def _matches_natural_language(self, event: AstrMessageEvent) -> bool:
        text = (event.get_message_str() or "").strip()
        return (
            self._enable_natural_language
            and not self._closing
            and not event.is_stopped()
            and not event.get_extra("_consumed_wake_prefix")
            and 0 < len(text) <= _MAX_REQUEST_CHARS
            and not text.startswith(("/", "／"))
            and (event.is_private_chat() or event.is_at_or_wake_command)
            and is_video_request(
                text, auto_download_bare_link=self._auto_download_bare_link
            )
        )

    @filter.custom_filter(_NaturalLanguageFilter, priority=-10)
    async def bili_natural_language(self, event: AstrMessageEvent):
        """Handle explicit Bilibili video requests after command plugins."""
        if event.get_extra(
            "_consumed_wake_prefix"
        ) or not self._matches_natural_language(event):
            return

        # Yield first and stop afterwards.  Stopping before the result is
        # yielded would make the pipeline skip the respond stage and drop the
        # video entirely.
        try:
            async with aclosing(
                self._serve_text(event, event.get_message_str().strip())
            ) as results:
                async for result in results:
                    yield result
        finally:
            event.stop_event()

    @filter.llm_tool(name=_DOWNLOAD_TOOL)
    async def bilibili_download_video(self, event: AstrMessageEvent, query: str) -> str:
        """仅在用户明确要求下载并发送某个 B 站视频的 MP4 文件时使用。

        可以按用户给出的关键词搜索，或使用对话中已经明确的视频链接或 BV 号。
        自主刷 B 站、逛站、按兴趣探索和写日记交给 bilibili_browse。只分享链接
        或讨论视频内容时继续对话。工具回执表示请求已受理，发送结果会另行通知。

        Args:
            query(string): 用户指定的视频关键词、BV 号或 B 站视频链接。

        Returns:
            接单回执或当前请求的拒绝原因。
        """
        if event.is_stopped() or not (
            event.is_private_chat() or event.is_at_or_wake_command
        ):
            return "请在私聊或 @ 机器人时提出视频下载请求。"
        if event.get_platform_name() not in _VIDEO_PLATFORMS:
            return "当前平台暂不支持发送 MP4 视频文件。"
        text = (event.get_message_str() or "").strip()
        if (
            not text
            or len(text) > _MAX_REQUEST_CHARS
            or not has_video_delivery_intent(text)
        ):
            return "请先确认用户明确要求下载或发送 MP4 视频文件。"
        if not isinstance(query, str) or not (query := query.strip()):
            return "请提供 B 站视频的标题、BV 号或链接。"

        async with aclosing(self._serve_text(event, query, background=True)) as results:
            return (await anext(results)).get_plain_text()

    async def _handle_request(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        proactive: bool = False,
    ) -> MessageEventResult | None:
        started_at = time.monotonic()
        detail: VideoDetail | None = None
        output: Path | None = None
        confidence = 1.0
        source_note = "BV 直达"
        try:
            if self._client is None:
                self._client = BiliClient(
                    sessdata=self._sessdata,
                    buvid3=self._buvid3,
                    proxy=self._proxy,
                    timeout=self._request_timeout,
                )
            client = self._client
            bvid = await client.resolve_bvid(text)
            if bvid:
                await self._safe_send(
                    event, "🎬 正在读取 B 站视频信息…", proactive=proactive
                )
                detail = await client.get_view(bvid)
            else:
                if re.search(r"https?://", text, re.I):
                    raise BiliError("link")
                keyword = extract_search_query(text)
                if not keyword:
                    return event.plain_result(
                        "想看什么 B 站视频？给我一个关键词、BV 号或链接。"
                    )
                await self._safe_send(
                    event, "🔎 正在 B 站搜索视频…", proactive=proactive
                )
                results = await client.search_with_variants(keyword)
                if not results and keyword != text:
                    results = await client.search_with_variants(text)
                if not results:
                    return event.plain_result(
                        "❌ 没有搜到视频，换个关键词或直接发 BV 号试试。"
                    )
                ranked = rank_results(keyword, results)
                top = ranked[0]
                if top.confidence < self._min_confidence:
                    return event.plain_result(self._format_choices(ranked))

                confidence = top.confidence
                source_note = "搜索匹配"
                detail = await client.get_view(top.bvid)
                await self._safe_send(
                    event,
                    "🎯 已锁定最匹配的视频\n"
                    f"📺 {self._shorten(detail.title, 60)}\n"
                    f"👤 {self._shorten(detail.author, 30) or '未知 UP'} · "
                    f"⏱ {human_duration(detail.duration)}\n"
                    f"📈 匹配度 {confidence * 100:.1f}%",
                    proactive=proactive,
                )

            candidates = await self._fetch_candidates(client, detail)
            if not candidates:
                raise BiliError("format")
            best = self._pick_candidates(candidates)[0]
            max_bytes = self._max_file_bytes
            if max_bytes and best.estimated_bytes > max_bytes * 1.25:
                return event.plain_result(
                    "⚠️ 这个视频按当前画质预计 "
                    f"{human_size(best.estimated_bytes)}，超过插件限制 "
                    f"{self._effective_limit_mb:.0f} MB。可以换个短视频或降低画质。\n"
                    f"🔗 {detail.url}"
                )
            queue_note = (
                "⏳ 等待下载位 · " if self._download_sem.locked() else "📥 正在下载 "
            )
            await self._safe_send(
                event,
                f"{queue_note}{best.quality} · {best.codec} · 预计 {human_size(best.estimated_bytes)}…",
                proactive=proactive,
            )
            output, selected = await self._download_video(client, detail, candidates)
            size = (await asyncio.to_thread(output.stat)).st_size
            elapsed = time.monotonic() - started_at
            page_note = "（第 1 P）" if detail.page_count > 1 else ""
            summary = (
                "✅ B 站视频已准备好\n"
                f"📺 {self._shorten(detail.title, 70)}{page_note}\n"
                f"👤 {self._shorten(detail.author, 30) or '未知 UP'} · "
                f"⏱ {human_duration(detail.duration)}\n"
                f"🎞 {selected.quality} · {selected.codec} · {human_size(size)} · {elapsed:.0f}s\n"
                f"📈 匹配度 {confidence * 100:.1f}% · {source_note}\n"
                f"🔗 {detail.url}"
            )

            platform = event.get_platform_name()
            if platform not in _VIDEO_PLATFORMS:
                return event.plain_result(f"{summary}\n可通过上方链接观看。")
            if platform == "aiocqhttp":
                await self._safe_send(event, summary)
                parts = [Comp.Video.fromFileSystem(path=str(output))]
            else:
                parts = [
                    Comp.Plain(summary),
                    Comp.Video.fromFileSystem(path=str(output)),
                ]
            try:
                # Send within this boundary so transport errors never expose the local media path.
                message = event.chain_result(parts).use_t2i(False)
                sent: object = (
                    await self.context.send_message(event.unified_msg_origin, message)
                    if proactive
                    else await event.send(message)
                )
                if sent is False:
                    raise BiliError("send")
            except Exception:
                raise BiliError("send") from None
            try:
                await run_file_io(os.utime, output, None)
            except OSError:
                pass
            return None
        except Exception as exc:
            code, friendly = describe_error(exc)
            logger.warning("[BiliVideo] Request failed: %s", code)
            link = f"\n🔗 {detail.url}" if detail else ""
            return event.plain_result(f"❌ {friendly}{link}")
        finally:
            if output is not None:
                self._active_videos.discard(output)
