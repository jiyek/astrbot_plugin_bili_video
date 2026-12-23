"""Download and mux Bilibili media streams into a playable MP4."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import httpx

from .bilibili import USER_AGENT, BiliError, MediaCandidate

_FFMPEG_TIMEOUT = 300.0
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class MediaDownloadError(BiliError):
    """Raised when a stream cannot be downloaded or muxed."""


class FileTooLargeError(MediaDownloadError):
    """Raised when a downloaded file exceeds the configured size limit."""

    def __init__(self) -> None:
        super().__init__("size")


async def run_file_io[T, **P](
    operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Let a started filesystem operation finish before cancellation tears down files.

    Args:
        operation: Blocking filesystem operation to run in a worker.
        args: Positional arguments passed to the operation.
        kwargs: Keyword arguments passed to the operation.

    Returns:
        The result of the worker operation.
    """
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


def find_ffmpeg(explicit_path: str = "") -> str | None:
    """Locate an ffmpeg executable.

    Search order: explicit config, ``FFMPEG`` environment variable, ``PATH``,
    the plugin's own ``bin`` directory, then imageio-ffmpeg's bundled binary.
    """

    candidates: list[str] = []
    explicit = str(explicit_path or "").strip().strip('"')
    if explicit:
        expanded = os.path.expanduser(explicit)
        if os.path.isdir(expanded):
            expanded = os.path.join(
                expanded,
                "ffmpeg.exe" if os.name == "nt" else "ffmpeg",
            )
        candidates.append(expanded)
    env_path = str(os.getenv("FFMPEG", "")).strip().strip('"')
    if env_path:
        candidates.append(os.path.expanduser(env_path))
    path_ffmpeg = shutil.which("ffmpeg")
    if path_ffmpeg:
        candidates.append(path_ffmpeg)
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates.append(str(Path(__file__).resolve().parent / "bin" / exe))
    try:
        import imageio_ffmpeg

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:  # noqa: BLE001 - fall back to progressive MP4
        pass

    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def safe_output_name(title: str, bvid: str, limit: int = 80) -> str:
    """Build a filesystem-safe MP4 name while keeping the title readable."""

    cleaned = _INVALID_FILENAME_RE.sub("_", str(title or "")).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip(" ._")
    return f"{cleaned or bvid}_{bvid}.mp4"


async def _download_one(
    client: httpx.AsyncClient,
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
) -> int:
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "*/*",
    }
    part = dest.with_name(f"{dest.name}.part")

    def write_chunk(chunk: bytes, *, append: bool) -> None:
        # Close the handle in the same worker operation, including on Windows.
        with part.open("ab" if append else "wb") as file:
            file.write(chunk)

    try:
        async with client.stream(
            "GET",
            url,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=min(20.0, timeout)),
        ) as response:
            if response.status_code not in (200, 206):
                raise MediaDownloadError("cdn", status=response.status_code)
            content_length = int(response.headers.get("content-length") or 0)
            if max_bytes and content_length > max_bytes:
                raise FileTooLargeError()
            written = 0
            async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                if max_bytes and written + len(chunk) > max_bytes:
                    raise FileTooLargeError()
                await run_file_io(write_chunk, chunk, append=written > 0)
                written += len(chunk)
            if written <= 0:
                raise MediaDownloadError("cdn")
        await run_file_io(part.replace, dest)
        return written
    except httpx.TimeoutException:
        raise MediaDownloadError("timeout") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise MediaDownloadError("cdn") from None
    except OSError:
        raise MediaDownloadError("storage") from None
    finally:
        try:
            await run_file_io(part.unlink, missing_ok=True)
        except OSError:
            pass


async def download_file(
    client: httpx.AsyncClient,
    candidate: MediaCandidate,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
) -> int:
    """Download a stream, trying the primary URL and then its CDN backups."""

    urls = [candidate.video_url, *candidate.video_backups]
    last_error = None
    for url in urls:
        if not url:
            continue
        try:
            return await _download_one(
                client,
                url,
                dest,
                max_bytes=max_bytes,
                timeout=timeout,
            )
        except FileTooLargeError:
            raise
        except MediaDownloadError as exc:
            last_error = exc
    raise last_error or MediaDownloadError("cdn")


async def download_audio(
    client: httpx.AsyncClient,
    candidate: MediaCandidate,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
) -> int:
    """Download the DASH audio track, trying its CDN backups."""

    urls = [candidate.audio_url or "", *candidate.audio_backups]
    last_error = None
    for url in urls:
        if not url:
            continue
        try:
            return await _download_one(
                client,
                url,
                dest,
                max_bytes=max_bytes,
                timeout=timeout,
            )
        except FileTooLargeError:
            raise
        except MediaDownloadError as exc:
            last_error = exc
    raise last_error or MediaDownloadError("cdn")


async def merge_media(
    video_path: Path,
    audio_path: Path | None,
    output_path: Path,
    *,
    ffmpeg: str,
    timeout: float = _FFMPEG_TIMEOUT,
) -> None:
    """Mux the downloaded tracks into an MP4 without re-encoding."""

    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(video_path),
    ]
    if audio_path is not None:
        command.extend(["-i", str(audio_path)])
        command.extend(["-map", "0:v:0", "-map", "1:a:0"])
    else:
        command.extend(["-map", "0:v:0"])
    command.extend(
        [
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-max_muxing_queue_size",
            "1024",
            "-f",
            "mp4",
            str(output_path),
        ]
    )
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise MediaDownloadError("ffmpeg") from None

    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except TimeoutError:
        raise MediaDownloadError("timeout") from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()

    if process.returncode != 0 or not await asyncio.to_thread(output_path.is_file):
        raise MediaDownloadError("mux")


async def prepare_candidate(
    client: httpx.AsyncClient,
    candidate: MediaCandidate,
    workdir: Path,
    *,
    output_name: str,
    ffmpeg: str | None,
    max_bytes: int,
    timeout: float,
) -> Path:
    """Download one candidate and return the finished MP4 path."""

    await run_file_io(workdir.mkdir, parents=True, exist_ok=True)
    output_path = workdir / output_name
    video_path = workdir / "video.m4s"
    audio_path = workdir / "audio.m4s"

    completed = False
    try:
        if candidate.needs_merge:
            if not ffmpeg:
                raise MediaDownloadError("ffmpeg")
            video_size = await download_file(
                client,
                candidate,
                video_path,
                max_bytes=max_bytes,
                timeout=timeout,
            )
            if candidate.audio_url:
                if max_bytes and video_size >= max_bytes:
                    raise FileTooLargeError()
                await download_audio(
                    client,
                    candidate,
                    audio_path,
                    max_bytes=max_bytes - video_size if max_bytes else 0,
                    timeout=timeout,
                )
            await merge_media(
                video_path,
                audio_path if candidate.audio_url else None,
                output_path,
                ffmpeg=ffmpeg,
            )
        else:
            await download_file(
                client,
                candidate,
                output_path,
                max_bytes=max_bytes,
                timeout=timeout,
            )

        size = (await asyncio.to_thread(output_path.stat)).st_size
        if size <= 0:
            raise MediaDownloadError("mux" if candidate.needs_merge else "cdn")
        if max_bytes and size > max_bytes:
            raise FileTooLargeError()
        completed = True
        return output_path
    finally:
        for path in (
            (video_path, audio_path)
            if completed
            else (video_path, audio_path, output_path)
        ):
            try:
                await run_file_io(path.unlink, missing_ok=True)
            except OSError:
                pass
