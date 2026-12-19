"""Download YouTube media with yt-dlp before handing it to FFmpeg.

YouTube media URLs are short-lived and can be bound to the request headers/session
that created them. FFmpeg opening such a URL independently may receive HTTP 403.
This helper lets yt-dlp perform the media request and gives FFmpeg a local file.
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable


logger = logging.getLogger("discord_music_bot.youtube_download")


def _candidate_paths(info: Any) -> list[str]:
    """Collect file paths reported by yt-dlp without trusting arbitrary URLs."""
    if not isinstance(info, dict):
        return []
    candidates: list[str] = []
    for key in ("filepath", "_filename", "filename"):
        value = info.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    requested = info.get("requested_downloads")
    if isinstance(requested, list):
        for item in requested:
            if not isinstance(item, dict):
                continue
            for key in ("filepath", "_filename", "filename"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    candidates.append(value)
    return candidates


def download_youtube_audio(
    url: str,
    ydl_options: dict[str, Any] | None = None,
    *,
    force_download: bool = False,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Download one YouTube track and return metadata with a local audio path.

    The caller supplies the same yt-dlp format, JS-runtime, PO-token and cookie
    options used by the main extractor. A private temporary directory is used for each download. Live videos retain their
    direct stream URL and do not create a temporary download directory.
    """
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise ValueError("A valid YouTube URL is required")

    if ydl_factory is None:
        import yt_dlp  # Imported lazily so this helper can be unit-tested alone.
        ydl_factory = yt_dlp.YoutubeDL

    try:
        max_duration = max(60, int(os.getenv("YOUTUBE_MAX_DURATION_SECONDS", "7200")))
    except (TypeError, ValueError):
        max_duration = 7200
    try:
        max_filesize = max(5, int(os.getenv("YOUTUBE_MAX_FILESIZE_MB", "100"))) * 1024 * 1024
    except (TypeError, ValueError):
        max_filesize = 100 * 1024 * 1024

    work_dir = tempfile.mkdtemp(prefix="discord-youtube-")
    options = dict(ydl_options or {})
    options.update(
        {
            "outtmpl": os.path.join(work_dir, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "overwrites": True,
            "continuedl": False,
            "nopart": True,
            "max_filesize": max_filesize,
        }
    )

    ydl = None
    try:
        ydl = ydl_factory(options)
        clients = (
            (options.get("extractor_args") or {}).get("youtube", {}).get("player_client")
        )
        t0 = time.monotonic()
        # Extract once without downloading so live streams keep their existing
        # direct-stream behavior instead of waiting forever for a live recording.
        raw_info = ydl.extract_info(url, download=False, process=False)
        t1 = time.monotonic()
        logger.info(
            "YT_TIMING extract_ms=%d clients=%s",
            (t1 - t0) * 1000,
            ",".join(clients) if clients else "default",
        )
        if not isinstance(raw_info, dict):
            raise RuntimeError("yt-dlp returned no video information")

        duration = raw_info.get("duration")
        if isinstance(duration, (int, float)) and duration > max_duration:
            raise ValueError(
                f"Video duration exceeds the configured limit of {max_duration} seconds"
            )
        estimated_size = raw_info.get("filesize") or raw_info.get("filesize_approx")
        if isinstance(estimated_size, (int, float)) and estimated_size > max_filesize:
            raise ValueError(
                f"Video size exceeds the configured limit of {max_filesize} bytes"
            )

        live_status = str(raw_info.get("live_status") or "").lower()
        if raw_info.get("is_live") is True or live_status == "is_live":
            live_info = ydl.process_ie_result(raw_info, download=False)
            if not isinstance(live_info, dict) or not live_info.get("url"):
                raise RuntimeError("yt-dlp could not resolve the live stream URL")
            result = dict(live_info)
            result.update({"local_file": False, "live_stream": True})
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir = ""
            return result

        # First resolve the selected format without downloading the media.
        # FFmpeg can start immediately when yt-dlp supplies a usable direct URL
        # together with the headers required by that URL.
        info = ydl.process_ie_result(raw_info, download=False)
        logger.info("YT_TIMING select_format_ms=%d", (time.monotonic() - t1) * 1000)
        if (
            not force_download
            and isinstance(info, dict)
            and isinstance(info.get("url"), str)
            and info.get("url", "").startswith(("https://", "http://"))
            and isinstance(info.get("http_headers"), dict)
        ):
            result = dict(info)
            result.update({"local_file": False, "stream_url": True})
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir = ""
            return result

        # Keep the previous local-download path only as a compatibility fallback
        # for extractors that do not expose a usable direct stream URL.
        info = ydl.process_ie_result(raw_info, download=True)
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp did not return downloaded audio information")

        filepath = next(
            (
                path
                for path in _candidate_paths(info)
                if os.path.isfile(path) and os.path.getsize(path) > 0
            ),
            None,
        )
        if filepath is None:
            # Some extractor/download combinations omit filepath in their
            # returned info even though the file was written successfully.
            files = [
                path
                for path in Path(work_dir).iterdir()
                if path.is_file()
                and not path.name.endswith((".part", ".ytdl", ".json"))
                and path.stat().st_size > 0
            ]
            if len(files) == 1:
                filepath = str(files[0])

        if filepath is None:
            raise RuntimeError("yt-dlp finished without producing a local audio file")

        result = dict(info) if isinstance(info, dict) else {}
        result.update(
            {
                "url": os.path.abspath(filepath),
                "local_file": True,
                "local_media_dir": work_dir,
            }
        )
        return result
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    finally:
        if ydl is not None:
            close = getattr(ydl, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


def cleanup_local_download(directory: str | None) -> None:
    """Remove one temporary download directory; safe to call more than once."""
    if isinstance(directory, str) and directory:
        shutil.rmtree(directory, ignore_errors=True)
