import asyncio
import base64
import json
import random
import re
import time
import logging
import os
import shlex
import shutil
import signal
import socket
import urllib.parse
import urllib.request
from threading import Thread
from typing import Any

import discord
import yt_dlp
from music_commands import parse_track_request
from youtube_piped import get_audio_stream as get_piped_audio_stream, search_video as search_piped_youtube
from youtube_cookie_monitor import (
    check_youtube_cookie_status as inspect_youtube_cookie_status,
    has_ytdlp_auth_cookies,
)
from youtube_local_download import (
    cleanup_local_download,
    download_youtube_audio,
)
from youtube_cookie_pool import (
    load_cookie_profiles,
    load_preferred_cookie_id,
    order_cookie_profiles,
    save_preferred_cookie_id,
)
from discord.ext import commands, tasks
from flask import Flask

TOKEN = os.getenv("DISCORD_TOKEN")
PREFIX = "!"
DATA_DIR = os.getenv("BOT_DATA_DIR", "/data" if os.path.isdir("/data") else ".")
STATS_FILE = os.getenv("VOICE_STATS_FILE", os.path.join(DATA_DIR, "voice_stats.json"))
STATS_WEEK_SECONDS = 7 * 24 * 60 * 60
STATS_UPDATE_SECONDS = 10 * 60
MAX_QUEUE = 50
EXTRACT_TIMEOUT = 45

SHORT_COMMANDS = {"ش", "وقف", "ك", "كمل", "س", "سكب", "كرر"}

Track = dict[str, str]


def get_command_prefix(_bot: commands.Bot, message: discord.Message) -> str | list[str]:
    parts = message.content.strip().split(maxsplit=1)
    if parts and parts[0] in SHORT_COMMANDS:
        return ""
    # Keep existing ! prefix commands; setup is registered as a Discord slash command.
    return PREFIX


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("werkzeug").setLevel(logging.WARNING)
logger = logging.getLogger("discord_music_bot")

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True


ACTIVE_LOOP: asyncio.AbstractEventLoop | None = None
SHUTDOWN_REQUESTED = False
STARTUP_NOTIFICATION_SENT = False
GATEWAY_DISCONNECTED = False


class MusicBot(commands.Bot):
    async def setup_hook(self) -> None:
        global ACTIVE_LOOP
        ACTIVE_LOOP = asyncio.get_running_loop()
        # Keep temporary-room settings alongside the other bot state.
        os.environ.setdefault(
            "TEMP_VOICE_CONFIG_FILE",
            os.path.join(DATA_DIR, "temp_voice_config.json"),
        )
        # Render sends SIGTERM for ordinary service restarts/deployments. Try to
        # notify the configured Discord channel before shutting down cleanly.
        if hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, handle_shutdown_signal)
            except (OSError, ValueError):
                logger.exception("Could not register graceful shutdown handler")
        # Load the temporary voice-room feature before connecting to Discord.
        await self.load_extension("temp_voice")
        # Fixed custom_ids make the player panel persistent across restarts.
        self.add_view(PlayerView())


# Keep a bounded Discord message cache. The bot does not use cached message
# history for its music, voice-room, or moderation features; those features
# fetch history from Discord when needed. A smaller cache reduces idle RAM use.
bot = MusicBot(command_prefix=get_command_prefix, intents=intents, max_messages=100)

# yt-dlp YouTube clients, in order. "default" is yt-dlp's own current client set (it already
# includes a web_embedded fallback); an explicit tv_downgraded,tv list returned no audio for some
# videos ("Requested format is not available"), so it is not used.
# Neither needs a PO Token, so the PO Token server can stay off on small plans.
# Override with YTDLP_YOUTUBE_CLIENTS="a,b,c".
DEFAULT_YOUTUBE_PLAYER_CLIENTS = ["default", "web_embedded"]
# Playback tries these one stage at a time: each client family needs its own JS challenge
# solve (about 300 MB at 0.15 vCPU / 512 MB), so asking for both at once nearly hit the memory
# limit. Measured on Render: "default" resolves in 21-25 s, "web_embedded" in 42-45 s, so the
# faster one goes first and the second stage only runs when the first returns no audio.
YOUTUBE_CLIENT_STAGES = [["default"], ["web_embedded"]]


def youtube_player_clients() -> list[str]:
    raw = os.getenv("YTDLP_YOUTUBE_CLIENTS", "")
    clients = [part.strip() for part in raw.split(",") if part.strip()]
    return clients or list(DEFAULT_YOUTUBE_PLAYER_CLIENTS)


BASE_YTDL = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    # Railway/container IPv4 is generally more reliable for media hosts.
    "source_address": "0.0.0.0",
    "socket_timeout": 25,
    "retries": 1,
    "extractor_retries": 1,
    "fragment_retries": 1,
    # Temporary diagnostic mode: reveal whether yt-dlp loads bgutil and requests a PO Token.
    # Turn this off after checking Railway logs to avoid verbose routine logs.
    "verbose": os.getenv("YTDLP_VERBOSE", "").strip() == "1",
    "extractor_args": {"youtube": {"player_client": youtube_player_clients()}},
    # Let yt-dlp use Deno to solve YouTube JavaScript player challenges.
    "js_runtimes": {"deno": {}},
}
# --- Optional YouTube access settings -------------------------------------
# YOUTUBE_COOKIES accepts raw Netscape cookies.txt contents from Railway.
# YT_COOKIES_B64 remains supported for backwards compatibility.
_yt_proxy = os.getenv("YT_PROXY", "").strip()
if _yt_proxy:
    BASE_YTDL["proxy"] = _yt_proxy
    BASE_YTDL.pop("source_address", None)

YOUTUBE_COOKIE_PROFILES = load_cookie_profiles(DATA_DIR)
YOUTUBE_COOKIES_CONFIGURED = bool(YOUTUBE_COOKIE_PROFILES)
YOUTUBE_COOKIE_FILE: str | None = (
    YOUTUBE_COOKIE_PROFILES[0]["path"] if YOUTUBE_COOKIE_PROFILES else None
)
YOUTUBE_COOKIE_PREFERENCE_FILE = os.path.join(
    DATA_DIR, "youtube_cookie_preference.json"
)


def preferred_youtube_cookie_profile() -> dict[str, str] | None:
    valid_ids = {profile["id"] for profile in YOUTUBE_COOKIE_PROFILES}
    preferred_id = load_preferred_cookie_id(
        YOUTUBE_COOKIE_PREFERENCE_FILE, valid_ids
    )
    return next(
        (profile for profile in YOUTUBE_COOKIE_PROFILES if profile["id"] == preferred_id),
        None,
    )



# Keep cookies isolated to direct YouTube links, matching the previously working setup.
COOKIE_YTDL_OPTIONS = (
    {**BASE_YTDL, "cookiefile": YOUTUBE_COOKIE_FILE}
    if YOUTUBE_COOKIE_FILE else None
)
ytdl_search = yt_dlp.YoutubeDL({**BASE_YTDL, "extract_flat": "in_playlist"})
ytdl_stream = yt_dlp.YoutubeDL(BASE_YTDL)
ytdl_cookie_search = (
    yt_dlp.YoutubeDL({**COOKIE_YTDL_OPTIONS, "extract_flat": "in_playlist"})
    if COOKIE_YTDL_OPTIONS else None
)
ytdl_cookie_stream = (
    yt_dlp.YoutubeDL(COOKIE_YTDL_OPTIONS)
    if COOKIE_YTDL_OPTIONS else None
)
if ytdl_cookie_stream is not None:
    try:
        _yt_cookiejar = ytdl_cookie_stream.cookiejar
        _yt_cookie_list = [
            cookie for cookie in _yt_cookiejar
            if str(getattr(cookie, "domain", "")).lstrip(".").lower() == "youtube.com"
            or str(getattr(cookie, "domain", "")).lstrip(".").lower().endswith(".youtube.com")
        ]
        logger.info(
            "yt-dlp cookiejar diagnostics: youtube_cookie_count=%d, authenticated=%s",
            len(_yt_cookie_list),
            has_ytdlp_auth_cookies(_yt_cookie_list),
        )
    except Exception as _cookie_diagnostic_error:
        logger.warning(
            "yt-dlp could not load the configured cookie jar (error=%s)",
            type(_cookie_diagnostic_error).__name__,
        )
# Keep mweb as one alternate path; its GVS requests use the existing bgutil PO Token provider.
YOUTUBE_FALLBACK_CLIENTS = ("mweb",)
# Keep alternate extractors lazy: most requests succeed with the primary client,
# so do not allocate extra YoutubeDL instances until a fallback is actually needed.
ytdl_search_fallbacks: dict[str, yt_dlp.YoutubeDL] = {}
ytdl_stream_fallbacks: dict[str, yt_dlp.YoutubeDL] = {}


def get_fallback_ytdl(client: str, *, flat: bool = False) -> yt_dlp.YoutubeDL:
    cache = ytdl_search_fallbacks if flat else ytdl_stream_fallbacks
    if client not in YOUTUBE_FALLBACK_CLIENTS:
        raise ValueError("Unsupported YouTube fallback client")
    if client not in cache:
        options = {
            **BASE_YTDL,
            "extractor_args": {"youtube": {"player_client": [client]}},
        }
        if flat:
            options["extract_flat"] = "in_playlist"
        cache[client] = yt_dlp.YoutubeDL(options)
    return cache[client]


ytdl_lock = asyncio.Lock()

async def run_ytdlp_serialized(
    function: Any,
    *args: Any,
    timeout: float,
    **kwargs: Any,
) -> Any:
    """Run one blocking yt-dlp job at a time, retaining the lock after timeout.

    Cancelling asyncio.to_thread() does not stop its worker thread. Shield the
    worker and transfer lock release to a cleanup task when the caller times out
    or is cancelled, so a later request cannot overlap the still-running job.
    """
    lock_wait_timeout = min(
        max(0.1, float(os.getenv("YTDLP_LOCK_WAIT_SECONDS", "5"))),
        max(0.1, timeout),
    )
    try:
        await asyncio.wait_for(ytdl_lock.acquire(), timeout=lock_wait_timeout)
    except TimeoutError as lock_error:
        logger.warning(
            "YT_DLP_LOCK busy: previous extraction is still running; skipping this attempt"
        )
        raise TimeoutError("A previous yt-dlp worker is still running") from lock_error
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        result = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
    except BaseException:
        if worker.done():
            ytdl_lock.release()
        else:
            async def release_after_worker() -> None:
                try:
                    await worker
                except BaseException:
                    pass
                finally:
                    ytdl_lock.release()

            asyncio.create_task(release_after_worker())
        raise
    else:
        ytdl_lock.release()
        return result


FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS_AFTER = "-vn"
INTRO_SOUND_FILE = os.getenv("INTRO_SOUND_FILE", "join_sound.mp3")
intro_guilds: set[int] = set()

queues: dict[int, list[tuple[Track, discord.abc.Messageable]]] = {}
now_playing: dict[int, Track] = {}
repeat_guilds: set[int] = set()
queue_repeat_guilds: set[int] = set()
skipped_guilds: set[int] = set()
last_announced: dict[int, Track] = {}
history: dict[int, list[Track]] = {}
volumes: dict[int, float] = {}
panels: dict[int, discord.Message] = {}
DEFAULT_VOLUME = 0.5
MIN_VOLUME = 0.1
MAX_VOLUME = 1.5
VOLUME_STEP = 0.2  # 0.1 was only ~2 dB at the default level: clicks were hard to hear
voice_locks: dict[int, asyncio.Lock] = {}
voice_connection_locks: dict[int, asyncio.Lock] = {}
STATE_FILE = os.getenv("STATE_FILE", os.path.join(DATA_DIR, "voice_state.json"))
ROLE_OWNERS_FILE = os.getenv("ROLE_OWNERS_FILE", os.path.join(DATA_DIR, "created_roles.json"))
NOTIFICATION_CHANNELS_FILE = os.getenv(
    "NOTIFICATION_CHANNELS_FILE",
    os.path.join(DATA_DIR, "notification_channels.json"),
)


def load_targets() -> dict[int, int]:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return {int(k): int(v) for k, v in json.load(f).items()}
    except (OSError, ValueError):
        return {}


voice_targets: dict[int, int] = load_targets()


def load_notification_channels() -> dict[int, int]:
    try:
        with open(NOTIFICATION_CHANNELS_FILE, encoding="utf-8") as file:
            raw = json.load(file)
        return {int(guild_id): int(channel_id) for guild_id, channel_id in raw.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_notification_channels() -> bool:
    try:
        parent = os.path.dirname(NOTIFICATION_CHANNELS_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temporary_path = f"{NOTIFICATION_CHANNELS_FILE}.tmp"
        with open(temporary_path, "w", encoding="utf-8") as file:
            json.dump(
                {str(guild_id): channel_id for guild_id, channel_id in notification_channels.items()},
                file,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(temporary_path, NOTIFICATION_CHANNELS_FILE)
        return True
    except OSError:
        logger.exception("Could not save notification channel settings")
        return False


notification_channels: dict[int, int] = load_notification_channels()
YOUTUBE_COOKIE_STATUS_FILE = os.getenv(
    "YOUTUBE_COOKIE_STATUS_FILE",
    os.path.join(DATA_DIR, "youtube_cookie_status.json"),
)


def load_youtube_cookie_monitor_state() -> dict[str, Any]:
    try:
        with open(YOUTUBE_COOKIE_STATUS_FILE, encoding="utf-8") as file:
            value = json.load(file)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_youtube_cookie_monitor_state(state: dict[str, Any]) -> None:
    try:
        parent = os.path.dirname(YOUTUBE_COOKIE_STATUS_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temporary_path = f"{YOUTUBE_COOKIE_STATUS_FILE}.tmp"
        with open(temporary_path, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)
        os.replace(temporary_path, YOUTUBE_COOKIE_STATUS_FILE)
    except OSError:
        logger.exception("Could not save YouTube cookie monitor state")


youtube_cookie_monitor_state = load_youtube_cookie_monitor_state()
youtube_cookie_check_lock = asyncio.Lock()


async def send_guild_notification(guild: discord.Guild, message: str) -> bool:
    channel_id = notification_channels.get(guild.id)
    if not channel_id:
        return False
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.DiscordException:
            logger.warning(
                "Notification channel %s is unavailable in guild %s",
                channel_id,
                guild.id,
            )
            return False
    if not isinstance(channel, discord.TextChannel):
        logger.warning("Notification channel %s is not a text channel", channel_id)
        return False
    try:
        await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
        return True
    except discord.DiscordException:
        logger.exception(
            "Could not send a bot-status notification to channel %s", channel_id
        )
        return False


async def notify_all_guilds(message: str) -> None:
    for guild in list(bot.guilds):
        try:
            await send_guild_notification(guild, message)
        except Exception:
            logger.exception("Unexpected notification failure for guild %s", guild.id)


def youtube_cookie_status_message(result: dict[str, Any]) -> str:
    status = result.get("status", "unknown")
    detail = str(result.get("detail", "")).strip()
    messages = {
        "missing": "لم أجد كوكيز يوتيوب في إعدادات البوت.",
        "malformed": "قيمة كوكيز يوتيوب موجودة لكنها غير مقروءة أو لا تحتوي بيانات جلسة معروفة.",
        "expired": "انتهت صلاحية كوكيز يوتيوب أو لم تعد جلسة الدخول صالحة.",
        "invalid": "يوتيوب أفاد بأن جلسة تسجيل الدخول غير صالحة.",
        "expiring": "بعض كوكيز جلسة يوتيوب تقترب من تاريخ الانتهاء.",
        "valid": "تم التحقق من جلسة يوتيوب، وتبدو الكوكيز صالحة حاليًا.",
        "unknown": "تعذر التأكد من صلاحية جلسة يوتيوب. هذا لا يعني بالضرورة أن الكوكيز منتهية.",
    }
    return f"{messages.get(status, messages['unknown'])} {detail}".strip()


async def run_youtube_cookie_check() -> dict[str, Any]:
    async with youtube_cookie_check_lock:
        result = await asyncio.to_thread(
            inspect_youtube_cookie_status,
            (
                preferred_youtube_cookie_profile()
                or (YOUTUBE_COOKIE_PROFILES[0] if YOUTUBE_COOKIE_PROFILES else {})
            ).get("path"),
            YOUTUBE_COOKIES_CONFIGURED,
        )
        status = str(result.get("status", "unknown"))
        previous = youtube_cookie_monitor_state.get("status")
        youtube_cookie_monitor_state.update(
            {"status": status, "checked_at": time.time()}
        )
        save_youtube_cookie_monitor_state(youtube_cookie_monitor_state)

        warning_statuses = {
            "missing", "malformed", "expired", "invalid", "expiring"
        }
        if status in warning_statuses and status != previous:
            await notify_all_guilds(
                "**تنبيه كوكيز يوتيوب**\n"
                + youtube_cookie_status_message(result)
                + "\nإذا احتجت تحديثها، حدّث YOUTUBE_COOKIES في Railway ثم أعد نشر الخدمة. لا تشارك محتوى الكوكيز مع أي شخص."
            )
        elif status == "valid" and previous in warning_statuses:
            await notify_all_guilds(
                "**تم التحقق من كوكيز يوتيوب**\nعادت جلسة يوتيوب لتبدو صالحة."
            )
        elif status == "unknown" and previous == "valid":
            await notify_all_guilds(
                "**تعذر فحص كوكيز يوتيوب مؤقتًا**\n"
                + youtube_cookie_status_message(result)
            )
        logger.info("YouTube cookie monitor result: %s", status)
        return result


def cgroup_memory_mb() -> tuple[str, str]:
    """Container memory (current, peak) in MB, or "n/a" when cgroup files are unavailable."""

    def read(paths: list[str]) -> str:
        for path in paths:
            try:
                with open(path, encoding="utf-8") as handle:
                    return f"{int(handle.read().strip()) / 1048576:.0f}MB"
            except (OSError, ValueError):
                continue
        return "n/a"

    return (
        read(["/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"]),
        read(["/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"]),
    )


def process_memory_summary(limit: int = 5) -> str:
    """Top processes by resident memory, e.g. "deno=210MB python=118MB" (Linux /proc)."""
    totals: dict[str, int] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return "n/a"
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            name = ""
            rss_kb = 0
            with open(f"/proc/{entry}/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("Name:"):
                        name = line.split(None, 1)[1].strip()
                    elif line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
            if name and rss_kb:
                totals[name] = totals.get(name, 0) + rss_kb
        except (OSError, ValueError, IndexError):
            continue
    top = sorted(totals.items(), key=lambda item: item[1], reverse=True)[:limit]
    return " ".join(f"{name}={kb // 1024}MB" for name, kb in top) or "n/a"


async def sample_memory_while_running(interval: float = 1.0) -> None:
    while True:
        logger.info("SELFTEST mem=%s procs: %s", cgroup_memory_mb()[0], process_memory_summary())
        await asyncio.sleep(interval)


def configured_youtube_selftest_query() -> str:
    """Return the diagnostic query only when an operator explicitly enables self-tests."""
    if os.getenv("YT_SELFTEST_ENABLE", "").strip() != "1":
        return ""
    return os.getenv("YT_SELFTEST_QUERY", "").strip()


async def run_youtube_selftest(query: str, clients: str = "") -> None:
    """Operator diagnostic, enabled only when YT_SELFTEST_ENABLE=1 and YT_SELFTEST_QUERY is set.

    Runs the real search -> stream resolution path once and fetches 5 seconds of audio with
    FFmpeg, logging each stage and the container memory. It never logs URLs or cookies.
    """
    case_started = time.monotonic()
    logger.info("SELFTEST start: mem(current,peak)=%s", cgroup_memory_mb())
    sampler_task = asyncio.create_task(sample_memory_while_running())
    stream: dict[str, Any] | None = None
    try:
        track = await find_track(query)
        if clients:
            track["youtube_clients"] = clients
        logger.info(
            "SELFTEST search ok: via_piped=%s clients=%s",
            track.get("piped_fallback") == "true",
            clients or "default",
        )
        if track.get("piped_fallback") == "true":
            stream = await asyncio.to_thread(
                get_piped_audio_stream, track["webpage"], track.get("piped_api") or None
            )
        elif is_youtube_query(track["webpage"]):
            stream = await resolve_youtube_stream(track)
        else:
            stream = await extract_info(track["webpage"])
        if not stream or not stream.get("url"):
            raise ValueError("no usable stream returned")
        url = str(stream["url"])
        local = bool(stream.get("local_file"))
        logger.info(
            "SELFTEST stream ok: local_file=%s host=%s mem=%s elapsed=%.1fs",
            local,
            "local" if local else urllib.parse.urlparse(url).hostname,
            cgroup_memory_mb(),
            time.monotonic() - case_started,
        )
        command = ["ffmpeg", "-v", "error", "-t", "5"]
        headers = stream.get("http_headers") or {}
        if headers and not local:
            command += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
        command += ["-i", url, "-f", "null", "-"]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except asyncio.TimeoutError:
            process.kill()
            raise
        logger.info(
            "SELFTEST ffmpeg 5s fetch: returncode=%s stderr=%r",
            process.returncode,
            stderr.decode(errors="replace").strip()[:200],
        )
    except Exception as exc:
        first_line = (str(exc).splitlines() or [""])[0][:300]
        logger.error("SELFTEST failed: %s: %s", type(exc).__name__, first_line)
    finally:
        sampler_task.cancel()
        if stream:
            cleanup_local_download(stream.get("local_media_dir"))
        logger.info("SELFTEST done: mem(current,peak)=%s", cgroup_memory_mb())


async def run_youtube_selftests(queries: str) -> None:
    for index, query in enumerate([part.strip() for part in queries.split("|") if part.strip()], 1):
        query, _, clients = query.partition("@@")
        logger.info("SELFTEST case %s", index)
        await run_youtube_selftest(query.strip(), clients.strip())


async def graceful_shutdown(signum: int) -> None:
    logger.warning("Received signal %s; shutting down gracefully", signum)
    try:
        # Stop voice players first so FFmpeg releases any open local media files.
        for guild in list(bot.guilds):
            voice_client = guild.voice_client
            if voice_client is not None:
                try:
                    if voice_client.is_playing() or voice_client.is_paused():
                        voice_client.stop()
                    if voice_client.is_connected():
                        await voice_client.disconnect(force=True)
                except discord.DiscordException:
                    logger.exception("Could not disconnect voice client in guild %s", guild.id)

        # The after-play callback normally handles this; repeat cleanup here as
        # a final safeguard for SIGTERM during a deployment or container stop.
        for track in list(now_playing.values()):
            cleanup_local_download(track.pop("local_media_dir", None))
            track.pop("local_media_file", None)
        for queued_tracks in list(queues.values()):
            for track, _channel in queued_tracks:
                cleanup_local_download(track.pop("local_media_dir", None))
                track.pop("local_media_file", None)

        await bot.close()
    except Exception:
        logger.exception("Error while closing the bot gracefully")


def handle_shutdown_signal(signum: int, _frame: Any) -> None:
    global SHUTDOWN_REQUESTED
    if SHUTDOWN_REQUESTED:
        return
    SHUTDOWN_REQUESTED = True
    loop = ACTIVE_LOOP
    if loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.create_task(graceful_shutdown(signum))
            )
        except RuntimeError:
            logger.exception("Could not schedule graceful shutdown")


def load_created_roles() -> dict[int, dict[int, int]]:
    try:
        with open(ROLE_OWNERS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        return {
            int(guild_id): {int(user_id): int(role_id) for user_id, role_id in users.items()}
            for guild_id, users in raw.items()
            if isinstance(users, dict)
        }
    except (OSError, ValueError, TypeError):
        return {}


def save_created_roles() -> None:
    try:
        temp_path = f"{ROLE_OWNERS_FILE}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(
                {str(guild_id): {str(user_id): role_id for user_id, role_id in users.items()}
                 for guild_id, users in created_roles.items()},
                f,
                ensure_ascii=False,
            )
        os.replace(temp_path, ROLE_OWNERS_FILE)
    except OSError:
        logger.exception("Could not save created role ownership")


created_roles: dict[int, dict[int, int]] = load_created_roles()


def load_voice_stats() -> dict[int, dict[str, Any]]:
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        result: dict[int, dict[str, Any]] = {}
        for guild_key, value in raw.items():
            if not isinstance(value, dict):
                continue
            result[int(guild_key)] = {
                "channel_id": int(value["channel_id"]) if value.get("channel_id") else None,
                "enabled": bool(value.get("enabled", True)),
                "period_start": float(value.get("period_start", time.time())),
                "last_tick": float(value.get("last_tick", time.time())),
                "last_report": float(value.get("last_report", value.get("period_start", time.time()))),
                "message_ids": [int(mid) for mid in value.get("message_ids", []) if str(mid).isdigit()],
                "seconds": {str(k): max(0.0, float(v)) for k, v in value.get("seconds", {}).items()},
                "member_seconds": {
                    str(channel_id): {
                        str(member_id): max(0.0, float(member_seconds))
                        for member_id, member_seconds in members.items()
                    }
                    for channel_id, members in value.get("member_seconds", {}).items()
                    if isinstance(members, dict)
                },
            }
        return result
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def save_voice_stats() -> None:
    try:
        temp_path = f"{STATS_FILE}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in voice_stats.items()}, f, ensure_ascii=False)
        os.replace(temp_path, STATS_FILE)
    except OSError:
        logger.exception("Could not save voice activity stats")


voice_stats: dict[int, dict[str, Any]] = load_voice_stats()
stats_active_channels: dict[int, set[int]] = {}


def excluded_temporary_voice_channel_ids(guild: discord.Guild) -> set[int]:
    """Return temporary voice rooms and their generator channel, which are excluded from stats."""
    excluded: set[int] = set()
    cog = bot.get_cog("TemporaryVoice")
    if cog is not None:
        excluded.update(getattr(cog, "temporary_channel_ids", set()))
        settings = getattr(cog, "config", {}).get(guild.id, {})
        generator_id = settings.get("generator_channel_id")
        if generator_id:
            excluded.add(int(generator_id))

    # Also recognize temporary rooms by their stable name prefix, including during
    # the short period before the extension rebuilds its registry after a restart.
    for channel in guild.channels:
        if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            if channel.name.startswith("🔊・"):
                excluded.add(channel.id)
    return excluded


def active_human_voice_channels(guild: discord.Guild) -> set[int]:
    """Return active non-bot voice/stage channels, excluding temporary rooms."""
    excluded = excluded_temporary_voice_channel_ids(guild)
    active: set[int] = set()
    for channel in guild.channels:
        if (
            isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
            and channel.id not in excluded
            and any(not member.bot for member in channel.members)
        ):
            active.add(channel.id)
    return active


def format_activity(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours} ساعة و{minutes} دقيقة"


async def publish_weekly_stats(guild: discord.Guild, record: dict[str, Any]) -> None:
    channel_id = record.get("channel_id")
    target = guild.get_channel(int(channel_id)) if channel_id else None
    if not isinstance(target, discord.TextChannel):
        logger.warning("Weekly voice stats channel is missing for guild %s", guild.id)
        return

    excluded_channel_ids = excluded_temporary_voice_channel_ids(guild)
    # Only rank voice/stage channels that currently exist and are not temporary.
    # This also removes stale IDs from deleted temporary rooms left in older stats.
    eligible_channel_ids = {
        channel.id for channel in guild.channels
        if isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
        and channel.id not in excluded_channel_ids
    }
    stored_seconds = record.get("seconds", {})
    record["seconds"] = {
        str(channel_id): float(seconds)
        for channel_id, seconds in stored_seconds.items()
        if str(channel_id).isdigit() and int(channel_id) in eligible_channel_ids
    }
    totals = record["seconds"]
    channel_ids = eligible_channel_ids
    ranked = sorted(
        ((voice_channel_id, totals.get(str(voice_channel_id), 0.0)) for voice_channel_id in channel_ids),
        key=lambda item: item[1],
        reverse=True,
    )[:3]

    medals = {1: "🎖️", 2: "🥈", 3: "🥉"}
    rank_names = {1: "المركز الأول", 2: "المركز الثاني", 3: "المركز الثالث"}
    lines: list[str] = []
    member_seconds = record.setdefault("member_seconds", {})
    for rank, (voice_channel_id, seconds) in enumerate(ranked, 1):
        voice_channel = guild.get_channel(voice_channel_id)
        name = voice_channel.name if voice_channel else f"روم محذوف ({voice_channel_id})"
        channel_members = member_seconds.get(str(voice_channel_id), {})
        top_member = None
        if isinstance(channel_members, dict) and channel_members:
            ranked_members = sorted(
                (
                    (int(member_id), float(member_time))
                    for member_id, member_time in channel_members.items()
                    if str(member_id).isdigit()
                ),
                key=lambda item: item[1],
                reverse=True,
            )
            for member_id, member_time in ranked_members:
                candidate = guild.get_member(member_id)
                if candidate is not None and not candidate.bot:
                    top_member = (candidate, member_time)
                    break
        member_line = (
            f"**👤 أكثر عضو متفاعل: {top_member[0].display_name}**\n"
            f"**⏳ مدة وجوده في الروم: {format_activity(top_member[1])}**"
            if top_member else "**👤 أكثر عضو متفاعل: لا توجد بيانات بعد**"
        )
        lines.append(
            f"## {medals[rank]} {rank_names[rank]}\n"
            f"# 🔊 {name}\n"
            f"**⏱️ مدة نشاط الروم: {format_activity(seconds)}**\n"
            f"{member_line}"
        )

    # إجمالي نشاط الرومات الداخلة في الترتيب فقط، باستثناء الرومات المؤقتة.
    total_seconds = sum(totals.values())
    description = "\n\n━━━━━━━━━━━━━━━━━━━━\n\n".join(lines) if lines else "## لا توجد رومات صوتية مسجلة."

    period_start = float(record.get("period_start", time.time()))
    period_end = period_start + STATS_WEEK_SECONDS
    message_ids = list(record.get("message_ids", []))
    embed = discord.Embed(
        title="🏆 أفضل 3 رومات صوتية نشاطًا",
        description=description,
        color=0x5865F2,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="📊 إجمالي نشاط جميع الرومات",
        value=f"# {format_activity(total_seconds)}",
        inline=False,
    )
    embed.set_footer(
        text="تحديث الترتيب كل 10 دقائق • تصفير الإحصائيات كل 7 أيام • الرومات المؤقتة وقناة إنشائها غير مشمولة"
    )

    new_message_ids: list[int] = []
    try:
        message = None
        if message_ids:
            try:
                message = await target.fetch_message(int(message_ids[0]))
                await message.edit(embed=embed)
            except discord.NotFound:
                message = None
        if message is None:
            message = await target.send(embed=embed)
        new_message_ids.append(message.id)
    except discord.DiscordException:
        logger.exception("Could not publish voice stats")
        return

    # Remove extra pages created by an older version, if any.
    for stale_id in message_ids[1:]:
        try:
            stale = await target.fetch_message(int(stale_id))
            await stale.delete()
        except discord.DiscordException:
            pass
    record["message_ids"] = new_message_ids
    save_voice_stats()


def set_target(guild_id: int, channel_id: int | None) -> None:
    if channel_id is None:
        voice_targets.pop(guild_id, None)
    else:
        voice_targets[guild_id] = channel_id
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in voice_targets.items()}, f)
    except OSError:
        logger.warning("Could not save voice state")


voice_reconnect_tasks: dict[int, asyncio.Task[None]] = {}


# --- YouTube circuit breaker ------------------------------------------------
# When YouTube answers "Sign in to confirm you're not a bot", the host IP is
# flagged. Retrying on every request is slow (up to EXTRACT_TIMEOUT each) and
# makes the flag worse, so pause YouTube for a while and use SoundCloud.
YT_BLOCK_COOLDOWN = int(os.getenv("YT_BLOCK_COOLDOWN", "600") or "600")
_youtube_blocked_until = 0.0


def youtube_is_paused() -> bool:
    return time.monotonic() < _youtube_blocked_until


def looks_like_youtube_block(error: BaseException) -> bool:
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            "confirm you\u2019re not a bot",
            "confirm you're not a bot",
            "sign in to confirm",
            "po token",
            "not a bot",
        )
    )

def pause_youtube(error: BaseException) -> None:
    global _youtube_blocked_until
    if not youtube_is_paused():
        logger.warning(
            "YouTube bot-check detected; pausing YouTube for %ss and using SoundCloud",
            YT_BLOCK_COOLDOWN,
        )
    _youtube_blocked_until = time.monotonic() + YT_BLOCK_COOLDOWN


def is_youtube_query(query: str) -> bool:
    lowered = query.lower()
    return (
        any(host in lowered for host in (
            "youtube.com", "youtu.be", "youtube-nocookie.com"
        ))
        or lowered.startswith(("ytsearch", "youtube:"))
    )


async def extract_info(
    query: str, *, flat: bool = False, use_youtube_cookies: bool = False
) -> dict[str, Any] | None:
    use_cookies = use_youtube_cookies and is_youtube_query(query)
    cookie_ydl = ytdl_cookie_search if flat else ytdl_cookie_stream
    default_ydl = (
        cookie_ydl if use_cookies and cookie_ydl is not None
        else (ytdl_search if flat else ytdl_stream)
    )
    if use_cookies and cookie_ydl is None:
        logger.warning("Direct YouTube request requested cookies, but no valid cookie file is configured")
    if is_youtube_query(query) and youtube_is_paused():
        raise RuntimeError("YouTube is temporarily paused after a bot-check; using SoundCloud")
    search_started = time.monotonic()
    try:
        result = await run_ytdlp_serialized(
            default_ydl.extract_info,
            query,
            download=False,
            timeout=EXTRACT_TIMEOUT,
        )
        logger.info(
            "SEARCH_TIMING flat=%s ms=%d", flat, (time.monotonic() - search_started) * 1000
        )
        return result
    except Exception as extraction_error:
        if is_youtube_query(query) and looks_like_youtube_block(extraction_error):
            pause_youtube(extraction_error)
        logger.warning(
            "Media extraction failed; handing off to the single fallback path: %s",
            extraction_error,
        )
        raise

async def extract_youtube_info_with_client(
    query: str, client: str
) -> dict[str, Any] | None:
    """Extract a fresh stream using one explicit alternate YouTube player client."""
    ydl = get_fallback_ytdl(client, flat=False)
    return await run_ytdlp_serialized(
        ydl.extract_info,
        query,
        download=False,
        timeout=EXTRACT_TIMEOUT,
    )


def build_queries(search: str) -> list[str]:
    if search.startswith(("http://", "https://")):
        return [search]
    # Fetch several title matches so an unavailable first result does not end the search.
    return [f"ytsearch3:{search}"]


async def youtube_title_from_oembed(url: str) -> str | None:
    """Get a public YouTube title without asking yt-dlp to extract the blocked page."""
    def request_title() -> str | None:
        endpoint = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
            {"url": url, "format": "json"}
        )
        request = urllib.request.Request(
            endpoint,
            headers={"User-Agent": "Mozilla/5.0 (compatible; MusicBot/1.0)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                payload = json.loads(response.read().decode("utf-8"))
            title = payload.get("title")
            return title.strip() if isinstance(title, str) and title.strip() else None
        except Exception as exc:
            logger.warning("Could not read YouTube public metadata: %s", exc)
            return None
    title = await asyncio.to_thread(request_title)
    if title:
        return title

    # Second free source in case oEmbed is blocked from this host.
    def request_title_noembed() -> str | None:
        endpoint = "https://noembed.com/embed?" + urllib.parse.urlencode({"url": url})
        request = urllib.request.Request(
            endpoint, headers={"User-Agent": "Mozilla/5.0 (compatible; MusicBot/1.0)"}
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                payload = json.loads(response.read().decode("utf-8"))
            value = payload.get("title")
            return value.strip() if isinstance(value, str) and value.strip() else None
        except Exception as exc:
            logger.warning("Could not read title from the backup source: %s", exc)
            return None
    return await asyncio.to_thread(request_title_noembed)



async def find_named_fallback(title: str, *, prefer_soundcloud: bool = False) -> Track | None:
    """Search by title on YouTube first, then SoundCloud; never log cookie contents."""
    title = title.strip()
    if not title:
        return None

    sources = [("soundcloud", f"scsearch5:{title}")] if prefer_soundcloud else [
        ("youtube", f"ytsearch1:{title}"),
        ("soundcloud", f"scsearch3:{title}"),
    ]
    for source_name, query in sources:
        try:
            # Title searches must stay cookie-free; cookies are reserved for direct links.
            data = await extract_info(query, flat=True, use_youtube_cookies=False)
        except Exception as exc:
            logger.warning("%s title search failed: %s", source_name, exc)
            continue

        entries = data.get("entries") if isinstance(data, dict) else None
        candidates = entries if entries is not None else ([data] if data else [])
        for entry in candidates:
            if not isinstance(entry, dict):
                continue
            webpage = entry.get("webpage_url") or entry.get("original_url") or entry.get("url")
            video_id = entry.get("id")
            if source_name == "youtube" and isinstance(video_id, str) and video_id and (
                not isinstance(webpage, str) or not webpage.startswith(("http://", "https://"))
            ):
                webpage = f"https://www.youtube.com/watch?v={video_id}"
            if not isinstance(webpage, str) or not webpage.startswith(("http://", "https://")):
                continue
            return {
                "title": str(entry.get("title") or title),
                "webpage": webpage,
                "fallback_stage": source_name,
            }
    return None


async def piped_search_track(search: str) -> Track | None:
    """Search YouTube through Piped; the track then streams through Piped too."""
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(search_piped_youtube, search), timeout=10
        )
    except Exception as exc:
        logger.warning("Piped search failed: %s", exc)
        return None
    if not isinstance(result, dict) or not result.get("webpage"):
        return None
    return {
        "title": str(result.get("title") or search),
        "webpage": str(result["webpage"]),
        "piped_fallback": "true",
        "piped_api": str(result.get("api_base") or ""),
    }


YOUTUBE_VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})")


def canonical_youtube_video_url(url: str) -> str | None:
    """Canonical watch URL for a single-video YouTube link, or None (playlists, channels...)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.path.startswith(("/playlist", "/channel", "/@", "/c/", "/user/")):
        return None
    match = YOUTUBE_VIDEO_ID_RE.search(url)
    return f"https://www.youtube.com/watch?v={match.group(1)}" if match else None


async def find_track(
    search: str,
    status_channel: discord.abc.Messageable | None = None,
    *,
    soundcloud_only: bool = False,
) -> Track:
    last_error: Exception | None = None
    direct_youtube_url = search.startswith(("http://", "https://")) and is_youtube_query(search)

    if soundcloud_only and search.startswith(("http://", "https://")):
        if "soundcloud.com" not in search.lower():
            raise ValueError("أمر ش س يشغّل ساوند كلاود فقط. أرسل اسم الأغنية أو رابطًا من ساوند كلاود.")
        queries = [search]
    elif soundcloud_only:
        queries = [f"scsearch1:{search}"]
    else:
        if youtube_is_paused():
            if not search.startswith(("http://", "https://")):
                piped_track = await piped_search_track(search)
                if piped_track:
                    logger.info("YouTube is paused; using Piped search for %s", search)
                    return piped_track
            logger.info("YouTube is paused; falling back to SoundCloud search for %s", search)
            queries = [f"scsearch1:{search}"]
        else:
            queries = build_queries(search)

    canonical_url = canonical_youtube_video_url(search) if direct_youtube_url else None
    if canonical_url and not soundcloud_only and not youtube_is_paused():
        # The title comes from public oEmbed, so the slow yt-dlp extraction happens once, when
        # the track is played, instead of twice (and a metadata failure can no longer divert a
        # working link to SoundCloud).
        title = await youtube_title_from_oembed(canonical_url)
        return {
            "title": title or "أغنية من يوتيوب",
            "webpage": canonical_url,
            "requested_direct_youtube": "true",
        }

    for query in queries:
        try:
            data = await extract_info(
                query, flat=True, use_youtube_cookies=direct_youtube_url
            )
        except Exception as exc:
            last_error = exc
            logger.warning("Search failed for %s: %s", query, exc)
            continue

        extra_youtube_candidates: list[dict[str, str]] = []
        if data and data.get("entries") is not None:
            entries = [entry for entry in data["entries"] if isinstance(entry, dict)]
            if soundcloud_only:
                data = entries[0] if entries else None
            else:
                candidates: list[dict[str, str]] = []
                seen_video_ids: set[str] = set()
                for entry in entries:
                    webpage = (
                        entry.get("webpage_url")
                        or entry.get("original_url")
                        or entry.get("url")
                    )
                    video_id = str(entry.get("id") or "").strip()
                    if (
                        (not isinstance(webpage, str) or not webpage.startswith(("http://", "https://")))
                        and video_id
                    ):
                        webpage = f"https://www.youtube.com/watch?v={video_id}"
                    if not isinstance(webpage, str) or not is_youtube_query(webpage):
                        continue
                    if video_id and video_id in seen_video_ids:
                        continue
                    if video_id:
                        seen_video_ids.add(video_id)
                    candidates.append({
                        "title": str(entry.get("title") or search),
                        "webpage": webpage,
                    })
                data = candidates[0] if candidates else None
                extra_youtube_candidates = candidates[1:]

        if not data:
            continue
        webpage = (
            data.get("webpage_url")
            or data.get("original_url")
            or data.get("url")
            or data.get("webpage")
        )
        video_id = str(data.get("id") or "").strip()
        if (
            (not isinstance(webpage, str) or not webpage.startswith(("http://", "https://")))
            and video_id and not soundcloud_only
        ):
            webpage = f"https://www.youtube.com/watch?v={video_id}"
        if not isinstance(webpage, str) or not webpage.startswith(("http://", "https://")):
            continue
        track: Track = {
            "title": str(data.get("title") or "أغنية بدون اسم"),
            "webpage": webpage,
        }
        if direct_youtube_url:
            track["requested_direct_youtube"] = "true"
        if soundcloud_only:
            track["soundcloud_only"] = "true"
        if extra_youtube_candidates:
            track["youtube_candidates"] = json.dumps(
                extra_youtube_candidates, ensure_ascii=False
            )
        return track

    if soundcloud_only:
        if last_error:
            logger.error("SoundCloud-only search failed", exc_info=last_error)
        raise ValueError("ما حصلت الأغنية في ساوند كلاود. جرّب اسمًا أوضح أو رابط ساوند كلاود آخر.")

    if not search.startswith(("http://", "https://")):
        piped_track = await piped_search_track(search)
        if piped_track:
            logger.info("yt-dlp YouTube search failed; using Piped search result")
            return piped_track

    if direct_youtube_url:
        try:
            piped_stream = await asyncio.to_thread(get_piped_audio_stream, search)
        except Exception as piped_error:
            logger.warning("Piped direct-link fallback failed: %s", piped_error)
            piped_stream = None
        if piped_stream:
            title = (
                piped_stream.get("title")
                or await youtube_title_from_oembed(search)
                or "أغنية من يوتيوب"
            )
            return {
                "title": str(title),
                "webpage": search,
                "requested_direct_youtube": "true",
                "piped_fallback": "true",
                "piped_api": str(piped_stream.get("api_base") or ""),
            }
        if status_channel is not None:
            await send_safely(
                status_channel,
                "ما حصلت الأغنية في يوتيوب، بدور عليها في ساوند كلاود...",
            )
        title = await youtube_title_from_oembed(search)
        if title:
            fallback = await find_named_fallback(title, prefer_soundcloud=True)
            if fallback:
                logger.info("Direct YouTube URL failed; queued SoundCloud title fallback")
                return fallback

    try:
        sc_fallback = await find_named_fallback(search, prefer_soundcloud=True)
        if sc_fallback:
            logger.info("All YouTube queries failed; using SoundCloud title fallback")
            return sc_fallback
    except Exception:
        logger.exception("SoundCloud fallback also failed")

    if last_error:
        logger.error("All searches failed", exc_info=last_error)
    raise ValueError("ما قدرت أشغل الرابط أو ألقى الأغنية في يوتيوب أو ساوند كلاود. جرّب اسمًا أوضح أو رابطًا آخر.")

def next_youtube_candidate(track: Track) -> Track | None:
    """Return the next untried YouTube title-search result, if one remains."""
    try:
        candidates = json.loads(track.get("youtube_candidates", "[]"))
    except (TypeError, ValueError):
        return None
    if not isinstance(candidates, list):
        return None
    while candidates:
        candidate = candidates.pop(0)
        if not isinstance(candidate, dict):
            continue
        webpage = candidate.get("webpage")
        if not isinstance(webpage, str) or not is_youtube_query(webpage):
            continue
        retry = dict(track)
        retry["title"] = str(candidate.get("title") or track.get("title") or "أغنية بدون اسم")
        retry["webpage"] = webpage
        retry["youtube_candidates"] = json.dumps(candidates, ensure_ascii=False)
        retry["fallback_stage"] = "youtube_candidate"
        retry.pop("piped_fallback", None)
        retry.pop("piped_api", None)
        retry.pop("requested_direct_youtube", None)
        return retry
    return None


async def send_safely(channel: discord.abc.Messageable, message: str) -> None:
    try:
        await channel.send(message)
    except discord.DiscordException:
        logger.exception("Could not send a message to the request channel")


class TrackedFFmpegPCMAudio(discord.FFmpegPCMAudio):
    """Keep FFmpeg's exit code available after discord.py cleans up the process."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.exit_code: int | None = None
        super().__init__(*args, **kwargs)

    def cleanup(self) -> None:
        process = getattr(self, "_process", None)
        # FFmpeg cleanup can be called repeatedly; after the first call
        # discord.py may replace the process with a sentinel lacking poll().
        if hasattr(process, "poll"):
            try:
                code = process.poll()
                if code is not None:
                    self.exit_code = code
            except (OSError, ValueError, AttributeError):
                pass
        super().cleanup()


def build_ffmpeg_source(
    stream: dict[str, Any], volume: float
) -> discord.PCMVolumeTransformer:
    # A local yt-dlp download must not inherit HTTP reconnect options or headers.
    before = "" if stream.get("local_file") else FFMPEG_BEFORE
    headers = stream.get("http_headers") or {}
    if headers and not stream.get("local_file"):
        header_str = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        before += f" -headers {shlex.quote(header_str)}"
    source = TrackedFFmpegPCMAudio(
        stream["url"], before_options=before, options=FFMPEG_OPTIONS_AFTER
    )
    return discord.PCMVolumeTransformer(source, volume=volume)


def format_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return ""
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def queue_text(guild_id: int) -> str:
    queue = queues.get(guild_id, [])
    current = now_playing.get(guild_id)
    heading = f"🎵 تعمل الآن: **{current['title']}**\n" if current else ""
    if not queue:
        return heading or "قائمة الانتظار فارغة."
    lines = [
        f"{index}. {track['title']}"
        for index, (track, _channel) in enumerate(queue[:15], 1)
    ]
    extra = f"\n… و{len(queue) - 15} أخرى" if len(queue) > 15 else ""
    return heading + "**قائمة الانتظار:**\n" + "\n".join(lines) + extra


async def clear_panel(guild_id: int) -> None:
    """يشيل الأزرار من اللوحة القديمة عشان ما تبقى أزرار ميتة."""
    message = panels.pop(guild_id, None)
    if message:
        try:
            await message.edit(view=None)
        except discord.DiscordException:
            pass


QUEUE_PAGE_SIZE = 10


def _queue_track_title(track: Track) -> str:
    title = " ".join(str(track.get("title") or "أغنية بدون اسم").split())
    return title or "أغنية بدون اسم"


def _queue_track_requester(track: Track) -> str:
    return " ".join(str(track.get("requester") or "غير معروف").split())[:70]


class QueueTrackSelect(discord.ui.Select):
    """Select one queued track for a safe remove or move-to-front action."""

    def __init__(
        self,
        queue_view: "QueueView",
        entries: list[tuple[int, Track]],
    ) -> None:
        self.track_refs: dict[str, Track] = {}
        options: list[discord.SelectOption] = []
        for absolute_index, track in entries:
            value = str(absolute_index)
            self.track_refs[value] = track
            title = _queue_track_title(track)
            requester = _queue_track_requester(track)
            options.append(
                discord.SelectOption(
                    label=f"{absolute_index + 1:02d}. {title}"[:100],
                    value=value,
                    description=f"طلبها: {requester}"[:100],
                    default=track is queue_view.selected_track,
                )
            )
        super().__init__(
            placeholder="اختر أغنية لإدارتها",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, QueueView):
            return
        selected = self.track_refs.get(self.values[0])
        current_queue = queues.get(view.guild_id, [])
        if selected is None or not any(track is selected for track, _ in current_queue):
            view.selected_track = None
            await view._refresh(interaction, "تغيّرت القائمة قبل اختيار الأغنية. حدّث القائمة ثم اختر من جديد.")
            return
        view.selected_track = selected
        await view._refresh(
            interaction,
            f"تم تحديد: **{_queue_track_title(selected)[:150]}**. اختر الإجراء المناسب.",
        )


class QueueView(discord.ui.View):
    """Compact, paginated queue manager for mobile and desktop."""

    def __init__(self, guild_id: int, page: int = 0) -> None:
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.page = page
        self.selected_track: Track | None = None
        self._build()

    def _total_pages(self) -> int:
        count = len(queues.get(self.guild_id, []))
        return max(1, -(-count // QUEUE_PAGE_SIZE))

    def _selected_index(self, queue: list[tuple[Track, discord.abc.Messageable]]) -> int | None:
        if self.selected_track is None:
            return None
        for index, (track, _channel) in enumerate(queue):
            if track is self.selected_track:
                return index
        return None

    def _add_button(
        self,
        *,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
        row: int,
        callback: Any,
        disabled: bool = False,
    ) -> None:
        button = discord.ui.Button(
            label=label,
            emoji=emoji,
            style=style,
            row=row,
            disabled=disabled,
        )
        button.callback = callback
        self.add_item(button)

    def _build(self) -> None:
        self.clear_items()
        queue = queues.get(self.guild_id, [])
        pages = self._total_pages()
        self.page = max(0, min(self.page, pages - 1))
        start = self.page * QUEUE_PAGE_SIZE
        page_entries = [
            (start + offset, track)
            for offset, (track, _channel) in enumerate(
                queue[start:start + QUEUE_PAGE_SIZE]
            )
        ]

        selected_index = self._selected_index(queue)
        if selected_index is None:
            self.selected_track = None

        if page_entries:
            self.add_item(QueueTrackSelect(self, page_entries))

        has_selection = self.selected_track is not None
        self._add_button(
            label="اجعلها التالية",
            emoji="⏭️",
            style=discord.ButtonStyle.primary,
            row=1,
            callback=self._move_selected_next,
            disabled=not has_selection,
        )
        self._add_button(
            label="إزالة المحددة",
            emoji="❌",
            style=discord.ButtonStyle.danger,
            row=1,
            callback=self._remove_selected,
            disabled=not has_selection,
        )

        self._add_button(
            label="السابق",
            emoji="◀️",
            style=discord.ButtonStyle.secondary,
            row=2,
            callback=self._prev_page,
            disabled=self.page == 0,
        )
        self._add_button(
            label=f"{self.page + 1} / {pages}",
            emoji="📄",
            style=discord.ButtonStyle.secondary,
            row=2,
            callback=self._noop,
            disabled=True,
        )
        self._add_button(
            label="التالي",
            emoji="▶️",
            style=discord.ButtonStyle.secondary,
            row=2,
            callback=self._next_page,
            disabled=self.page >= pages - 1,
        )

        self._add_button(
            label="تحديث",
            emoji="🔄",
            style=discord.ButtonStyle.secondary,
            row=3,
            callback=self._refresh_button,
        )
        self._add_button(
            label="تفريغ الطابور",
            emoji="🗑️",
            style=discord.ButtonStyle.danger,
            row=3,
            callback=self._ask_clear_queue,
            disabled=not queue,
        )

    def make_embed(self, notice: str | None = None) -> discord.Embed:
        queue = queues.get(self.guild_id, [])
        current = now_playing.get(self.guild_id)
        pages = self._total_pages()
        embed = discord.Embed(
            title=f"قائمة الانتظار  •  {len(queue)} أغنية",
            color=0xE32636,
        )

        description_parts: list[str] = []
        if current:
            current_title = _queue_track_title(current)
            current_url = current.get("webpage")
            if current_url and str(current_url).startswith(("http://", "https://")):
                description_parts.append(
                    f"**تعمل الآن:** [{current_title[:180]}]({current_url})"
                )
            else:
                description_parts.append(f"**تعمل الآن:** {current_title[:180]}")
        else:
            description_parts.append("**لا توجد أغنية تعمل حاليًا.**")

        if notice:
            description_parts.append(notice)
        elif queue:
            description_parts.append("اختر أغنية من القائمة، ثم قدّمها لتكون التالية أو أزلها.")
        else:
            description_parts.append("الطابور فارغ. أضف أغنية وسيتم عرضها هنا.")

        embed.description = "\n\n".join(description_parts)

        if queue:
            start = self.page * QUEUE_PAGE_SIZE
            visible = queue[start:start + QUEUE_PAGE_SIZE]
            for offset, (track, _channel) in enumerate(visible):
                absolute_number = start + offset + 1
                title = _queue_track_title(track)[:230]
                requester = _queue_track_requester(track)
                webpage = track.get("webpage", "")
                if webpage and str(webpage).startswith(("http://", "https://")):
                    value = f"الذي طلبها: {requester}  •  [فتح المصدر]({webpage})"
                else:
                    value = f"الذي طلبها: {requester}"
                if track is self.selected_track:
                    title = f"◀ {title}"
                embed.add_field(
                    name=f"{absolute_number:02d}  •  {title}",
                    value=value[:1024],
                    inline=False,
                )

        selected_index = self._selected_index(queue)
        selected_note = (
            f"  •  المحددة: رقم {selected_index + 1}"
            if selected_index is not None else ""
        )
        embed.set_footer(
            text=f"الصفحة {self.page + 1}/{pages}  •  يعرض {QUEUE_PAGE_SIZE} أغنيات في الصفحة{selected_note}"
        )
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        voice_client = interaction.guild.voice_client if interaction.guild else None
        user_voice = getattr(interaction.user, "voice", None)
        if (
            not voice_client
            or not user_voice
            or user_voice.channel != voice_client.channel
        ):
            await interaction.response.send_message(
                "يجب أن تكون في نفس الروم الصوتي مع البوت لاستخدام إدارة الطابور.",
                ephemeral=True,
            )
            return False
        return True

    async def _refresh(
        self,
        interaction: discord.Interaction,
        notice: str | None = None,
    ) -> None:
        self._build()
        await interaction.response.edit_message(
            embed=self.make_embed(notice),
            view=self,
        )

    async def _noop(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

    async def _prev_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.selected_track = None
        await self._refresh(interaction)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        self.page = min(self._total_pages() - 1, self.page + 1)
        self.selected_track = None
        await self._refresh(interaction)

    async def _refresh_button(self, interaction: discord.Interaction) -> None:
        await self._refresh(interaction, "تم تحديث القائمة من الطابور الحالي.")

    async def _remove_selected(self, interaction: discord.Interaction) -> None:
        queue = queues.get(self.guild_id, [])
        index = self._selected_index(queue)
        if index is None:
            self.selected_track = None
            await self._refresh(interaction, "لم تعد الأغنية المحددة موجودة. اختر أغنية أخرى.")
            return
        removed_track, _channel = queue.pop(index)
        self.selected_track = None
        await self._refresh(
            interaction,
            f"تمت إزالة **{_queue_track_title(removed_track)[:150]}** من الطابور.",
        )

    async def _move_selected_next(self, interaction: discord.Interaction) -> None:
        queue = queues.get(self.guild_id, [])
        index = self._selected_index(queue)
        if index is None:
            self.selected_track = None
            await self._refresh(interaction, "لم تعد الأغنية المحددة موجودة. اختر أغنية أخرى.")
            return
        if index == 0:
            await self._refresh(interaction, "هذه الأغنية هي التالية بالفعل.")
            return
        item = queue.pop(index)
        queue.insert(0, item)
        self.selected_track = item[0]
        self.page = 0
        await self._refresh(
            interaction,
            f"تم تقديم **{_queue_track_title(item[0])[:150]}** لتكون الأغنية التالية بعد الحالية.",
        )

    async def _ask_clear_queue(self, interaction: discord.Interaction) -> None:
        confirm_view = QueueClearConfirmView(self.guild_id, self.page)
        confirm_embed = discord.Embed(
            title="تأكيد تفريغ الطابور",
            description=(
                "سيتم حذف جميع الأغاني القادمة من قائمة الانتظار.\n"
                "الأغنية التي تعمل الآن لن تتوقف."
            ),
            color=0xE32636,
        )
        await interaction.response.edit_message(embed=confirm_embed, view=confirm_view)


class QueueClearConfirmView(discord.ui.View):
    def __init__(self, guild_id: int, return_page: int = 0) -> None:
        super().__init__(timeout=60)
        self.guild_id = guild_id
        self.return_page = return_page

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        voice_client = interaction.guild.voice_client if interaction.guild else None
        user_voice = getattr(interaction.user, "voice", None)
        if (
            not voice_client
            or not user_voice
            or user_voice.channel != voice_client.channel
        ):
            await interaction.response.send_message(
                "يجب أن تكون في نفس الروم الصوتي مع البوت لتأكيد العملية.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="نعم، أفرغ الطابور",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        row=0,
    )
    async def confirm_clear(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        queue = queues.setdefault(self.guild_id, [])
        removed_count = len(queue)
        queue.clear()
        view = QueueView(self.guild_id)
        await interaction.response.edit_message(
            embed=view.make_embed(
                f"تم حذف {removed_count} أغنية قادمة. الأغنية الحالية مستمرة."
            ),
            view=view,
        )

    @discord.ui.button(
        label="إلغاء",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def cancel_clear(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        view = QueueView(self.guild_id, self.return_page)
        await interaction.response.edit_message(
            embed=view.make_embed("تم إلغاء تفريغ الطابور."),
            view=view,
        )


def _apply_music_emojis(view: discord.ui.View, guild: discord.Guild) -> None:
    """Apply the server's music emoji set and use compact icon-only controls."""
    emojis = {emoji.name: emoji for emoji in guild.emojis}
    button_emojis = {
        "previous_button": "music_previous",
        "restart_button": "music_restart",
        "stop_button": "music_stop",
        "pause_button": "music_pause",
        "skip_button": "music_next",
        "repeat_button": "music_repeat",
        "queue_button": "music_queue",
        "shuffle_button": "music_shuffle",
        "volume_down_button": "music_mute",
        "volume_up_button": "music_headphones",
    }
    for attribute, emoji_name in button_emojis.items():
        button = getattr(view, attribute, None)
        if not isinstance(button, discord.ui.Button):
            continue
        emoji = emojis.get(emoji_name)
        if emoji is not None:
            button.emoji = emoji
        button.label = None


def player_footer_text(guild_id: int) -> str:
    volume = round(volumes.get(guild_id, DEFAULT_VOLUME) * 100)
    if guild_id in repeat_guilds:
        repeat = "تكرار الأغنية"
    elif guild_id in queue_repeat_guilds:
        repeat = "تكرار الطابور"
    else:
        repeat = "التكرار متوقف"
    return f"مستوى الصوت: {volume}%  •  {repeat}"


class PlayerView(discord.ui.View):
    """Player panel buttons.

    The view is stateless: fixed custom_ids, the guild comes from the interaction and the embed
    from the message. That lets setup_hook register it with bot.add_view(), so panels posted
    before a restart keep answering instead of showing "This interaction failed".
    """

    def __init__(self, guild_id: int | None = None) -> None:
        super().__init__(timeout=None)
        if guild_id is not None and guild_id in queue_repeat_guilds:
            self.repeat_button.style = discord.ButtonStyle.danger
        elif guild_id is not None and guild_id in repeat_guilds:
            self.repeat_button.style = discord.ButtonStyle.primary
        else:
            self.repeat_button.style = discord.ButtonStyle.secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        voice_client = interaction.guild.voice_client if interaction.guild else None
        user_voice = getattr(interaction.user, "voice", None)
        logger.info(
            "PLAYER_CHECK guild=%s user=%s voice=%s bot_voice=%s",
            interaction.guild.id if interaction.guild else None,
            interaction.user.id,
            getattr(user_voice, "channel", None),
            getattr(voice_client, "channel", None),
        )
        if (
            not voice_client
            or not user_voice
            or user_voice.channel != voice_client.channel
        ):
            await interaction.response.send_message(
                "يجب أن تكون في نفس الروم الصوتي مع البوت.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(
        label="السابق", emoji="⏮️", style=discord.ButtonStyle.secondary, row=0,
        custom_id="player:previous",
    )
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild_id = interaction.guild.id
        voice_client = interaction.guild.voice_client
        current = now_playing.get(guild_id)
        if not voice_client or not current:
            await interaction.response.send_message(
                "ما فيه أغنية تعمل حاليًا.", ephemeral=True
            )
            return
        played = history.setdefault(guild_id, [])
        if played and played[-1] is current:
            played.pop()
        previous = played.pop() if played else None
        queue = queues.setdefault(guild_id, [])
        queue.insert(0, (current, interaction.channel))
        if previous:
            queue.insert(0, (previous, interaction.channel))
        skipped_guilds.add(guild_id)
        voice_client.stop()
        await interaction.response.defer()

    @discord.ui.button(
        label="إعادة التشغيل",
        emoji="🔄",
        style=discord.ButtonStyle.secondary,
        row=0,
        custom_id="player:restart",
    )
    async def restart_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild_id = interaction.guild.id
        voice_client = interaction.guild.voice_client
        current = now_playing.get(guild_id)
        if not voice_client or not current:
            await interaction.response.send_message(
                "ما فيه أغنية تعمل حاليًا لإعادة تشغيلها.",
                ephemeral=True,
            )
            return
        if not (voice_client.is_playing() or voice_client.is_paused()):
            await interaction.response.send_message(
                "التشغيل متوقف حاليًا؛ لا توجد أغنية لإعادتها.",
                ephemeral=True,
            )
            return
        # Re-queue the exact current track first. The skip marker prevents
        # repeat modes and failure fallbacks from duplicating or replacing it.
        queues.setdefault(guild_id, []).insert(0, (current, interaction.channel))
        skipped_guilds.add(guild_id)
        voice_client.stop()
        await interaction.response.defer()

    @discord.ui.button(
        label="إيقاف", emoji="⏹️", style=discord.ButtonStyle.secondary, row=0,
        custom_id="player:stop",
    )
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild_id = interaction.guild.id
        voice_client = interaction.guild.voice_client
        queues.pop(guild_id, None)
        repeat_guilds.discard(guild_id)
        queue_repeat_guilds.discard(guild_id)
        if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
            skipped_guilds.add(guild_id)
            voice_client.stop()
        await interaction.response.send_message("⏹️ تم إيقاف التشغيل ومسح الطابور.")

    @discord.ui.button(
        label="إيقاف مؤقت", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0,
        custom_id="player:pause",
    )
    async def pause_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        voice_client = interaction.guild.voice_client
        if voice_client and voice_client.is_playing():
            voice_client.pause()
        elif voice_client and voice_client.is_paused():
            voice_client.resume()
        else:
            await interaction.response.send_message(
                "ما فيه أغنية تعمل حاليًا.", ephemeral=True
            )
            return
        await interaction.response.edit_message(view=build_player_view(interaction.guild))

    @discord.ui.button(
        label="التالي", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0,
        custom_id="player:skip",
    )
    async def skip_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        voice_client = interaction.guild.voice_client
        if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
            skipped_guilds.add(interaction.guild.id)
            voice_client.stop()
            await interaction.response.defer()
        else:
            await interaction.response.send_message(
                "ما فيه أغنية لتخطيها.", ephemeral=True
            )

    async def _change_volume(
        self, interaction: discord.Interaction, delta: float
    ) -> None:
        guild_id = interaction.guild.id
        voice_client = interaction.guild.voice_client
        logger.info(
            "VOL_CLICK guild=%s delta=%s source_type=%s",
            guild_id,
            delta,
            type(voice_client.source).__name__ if voice_client else None,
        )
        current = volumes.get(guild_id, DEFAULT_VOLUME)
        volume = round(min(MAX_VOLUME, max(MIN_VOLUME, current + delta)), 2)
        volumes[guild_id] = volume
        if voice_client and isinstance(
            voice_client.source, discord.PCMVolumeTransformer
        ):
            voice_client.source.volume = volume
        logger.info("VOL_APPLIED guild=%s volume=%s", guild_id, volume)
        await interaction.response.edit_message(
            embed=panel_embed_with_footer(interaction),
            view=build_player_view(interaction.guild),
        )

    @discord.ui.button(
        label="خفض الصوت", emoji="🔉", style=discord.ButtonStyle.secondary, row=1,
        custom_id="player:volume_down",
    )
    async def volume_down_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume(interaction, -VOLUME_STEP)

    @discord.ui.button(
        label="التكرار متوقف",
        emoji="🔁",
        style=discord.ButtonStyle.secondary,
        row=1,
        custom_id="player:repeat",
    )
    async def repeat_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild_id = interaction.guild.id
        if guild_id not in repeat_guilds and guild_id not in queue_repeat_guilds:
            repeat_guilds.add(guild_id)
        elif guild_id in repeat_guilds:
            repeat_guilds.discard(guild_id)
            queue_repeat_guilds.add(guild_id)
        else:
            queue_repeat_guilds.discard(guild_id)
            repeat_guilds.discard(guild_id)
        await interaction.response.edit_message(
            embed=panel_embed_with_footer(interaction),
            view=build_player_view(interaction.guild),
        )

    @discord.ui.button(
        label="قائمة الانتظار", emoji="📜", style=discord.ButtonStyle.secondary, row=1,
        custom_id="player:queue",
    )
    async def queue_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        view = QueueView(interaction.guild.id)
        await interaction.response.send_message(
            embed=view.make_embed(),
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(
        label="التبديل العشوائي", emoji="🔀", style=discord.ButtonStyle.secondary, row=1,
        custom_id="player:shuffle",
    )
    async def shuffle_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        queue = queues.get(interaction.guild.id, [])
        if len(queue) < 2:
            await interaction.response.send_message(
                "أضف أغنيتين على الأقل إلى قائمة الانتظار لاستخدام التبديل العشوائي.",
                ephemeral=True,
            )
            return
        random.shuffle(queue)
        await interaction.response.send_message(
            "تم خلط الأغاني القادمة في قائمة الانتظار.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="رفع الصوت", emoji="🔊", style=discord.ButtonStyle.secondary, row=1,
        custom_id="player:volume_up",
    )
    async def volume_up_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume(interaction, VOLUME_STEP)


def build_player_view(guild: discord.Guild) -> PlayerView:
    """Fresh panel view reflecting the current repeat/pause state and the server's emojis."""
    view = PlayerView(guild.id)
    _apply_music_emojis(view, guild)
    voice_client = guild.voice_client
    if voice_client is not None and voice_client.is_paused():
        view.pause_button.emoji = next(
            (emoji for emoji in guild.emojis if emoji.name == "music_play"),
            "▶️",
        )
    return view


def panel_embed_with_footer(interaction: discord.Interaction) -> discord.Embed:
    """The panel's own embed (from the message) with the footer refreshed from current state."""
    message = interaction.message
    base = message.embeds[0] if message is not None and message.embeds else None
    embed = base.copy() if base is not None else discord.Embed(color=0xE32636)
    embed.set_footer(text=player_footer_text(interaction.guild.id))
    return embed


async def show_panel(
    guild: discord.Guild,
    channel: discord.abc.Messageable,
    track: Track,
    stream: dict[str, Any],
) -> None:
    # Keep the active player panel at the bottom of the text channel:
    # remove the previous panel, then post exactly one fresh panel for this track.
    old_panel = panels.pop(guild.id, None)
    if old_panel is not None:
        try:
            await old_panel.delete()
        except discord.NotFound:
            pass
        except discord.DiscordException:
            logger.warning("Could not delete the previous player panel")
    safe_title = " ".join(track["title"].replace("[", "(").replace("]", ")").split())
    artist = str(stream.get("uploader") or "مصدر الموسيقى").strip()[:70]
    duration = format_duration(stream.get("duration")) or "غير محددة"
    requester = str(track.get("requester") or "غير معروف").strip()[:45]
    details = f"{artist}  •  {duration}  •  طلبها {requester}"
    embed = discord.Embed(
        description=f"**[{safe_title[:170]}]({track['webpage']})**\n{details[:240]}",
        color=0xE32636,
    )
    bot_emoji = next(
        (emoji for emoji in guild.emojis if emoji.name == "music_bot"),
        None,
    )
    if bot_emoji:
        embed.set_author(name="NOW PLAYING  •  يعمل الآن", icon_url=str(bot_emoji.url))
    else:
        embed.set_author(name="NOW PLAYING  •  يعمل الآن")
    if stream.get("thumbnail"):
        embed.set_thumbnail(url=stream["thumbnail"])
    embed.set_footer(text=player_footer_text(guild.id))
    try:
        player_view = build_player_view(guild)
        panels[guild.id] = await channel.send(
            embed=embed,
            view=player_view,
        )
    except discord.DiscordException:
        logger.exception("Could not send the player panel")


# Short-lived cache of resolved yt-dlp streams, keyed by video id. Re-resolving costs 25-70 s on
# a 0.15 vCPU host, which made repeat/restart/previous as slow as a brand new song. Local-file
# results are never cached (their directory is deleted after playback) and entries are evicted
# when playback of that URL fails. YT_STREAM_CACHE_TTL_SECONDS=0 disables the cache.
STREAM_CACHE_MAX_ENTRIES = 20
_stream_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def stream_cache_ttl() -> float:
    try:
        return max(0.0, float(os.getenv("YT_STREAM_CACHE_TTL_SECONDS", "600")))
    except ValueError:
        return 600.0


def youtube_video_id(url: str) -> str | None:
    match = YOUTUBE_VIDEO_ID_RE.search(url or "")
    return match.group(1) if match else None


def get_cached_stream(track: Track) -> dict[str, Any] | None:
    video_id = youtube_video_id(track.get("webpage", ""))
    entry = _stream_cache.get(video_id) if video_id else None
    if entry is None:
        return None
    stored_at, stream = entry
    if time.monotonic() - stored_at > stream_cache_ttl():
        _stream_cache.pop(video_id, None)
        return None
    return dict(stream)


def cache_stream(track: Track, stream: dict[str, Any]) -> None:
    video_id = youtube_video_id(track.get("webpage", ""))
    url = str(stream.get("url") or "")
    if (
        not video_id
        or stream_cache_ttl() <= 0
        or stream.get("local_file")
        or not url.startswith(("https://", "http://"))
    ):
        return
    _stream_cache.pop(video_id, None)
    _stream_cache[video_id] = (time.monotonic(), dict(stream))
    while len(_stream_cache) > STREAM_CACHE_MAX_ENTRIES:
        _stream_cache.pop(next(iter(_stream_cache)))


def evict_cached_stream(track: Track) -> None:
    video_id = youtube_video_id(track.get("webpage", ""))
    if video_id:
        _stream_cache.pop(video_id, None)


async def resolve_youtube_stream(track: Track) -> dict[str, Any]:
    """Resolve playable audio for a YouTube track: yt-dlp first, then Piped."""
    force_local_download = track.get("force_local_download") == "true"
    cached = None if force_local_download else get_cached_stream(track)
    if cached is not None:
        track["local_media_dir"] = ""
        track["local_media_file"] = ""
        logger.info("YT_RESOLVE video=%s source=cache", youtube_video_id(track.get("webpage", "")))
        return cached
    resolve_started = time.monotonic()
    if youtube_is_paused():
        raise RuntimeError(
            "YouTube is temporarily paused after a bot-check; using fallback sources"
        )
    # Reuse the last profile that actually played audio. Until a profile succeeds,
    # ordinary title searches keep the fast cookie-free first attempt.
    preferred_cookie = preferred_youtube_cookie_profile()
    initial_cookie = preferred_cookie or (
        YOUTUBE_COOKIE_PROFILES[0]
        if (
            track.get("requested_direct_youtube") == "true"
            or force_local_download
        ) and YOUTUBE_COOKIE_PROFILES
        else None
    )
    # A remembered profile must not silently authenticate ordinary title searches.
    # Title searches start cookie-free; the profile pool is consulted only after a bot-check.
    use_cookies = bool(initial_cookie) and (
        track.get("requested_direct_youtube") == "true"
        or force_local_download
    )
    base_options = dict(BASE_YTDL)
    if use_cookies and initial_cookie is not None:
        base_options["cookiefile"] = initial_cookie["path"]
    selected_client = track.get("youtube_client")
    override_clients = [
        part.strip() for part in str(track.get("youtube_clients") or "").split(",") if part.strip()
    ]
    if override_clients:
        stages = [override_clients]
    elif selected_client in YOUTUBE_FALLBACK_CLIENTS:
        stages = [[selected_client]]
    else:
        stages = [list(stage) for stage in YOUTUBE_CLIENT_STAGES]
    try:
        stream = None
        for index, clients in enumerate(stages):
            ydl_options = dict(base_options)
            ydl_options["extractor_args"] = {"youtube": {"player_client": clients}}
            stage_started = time.monotonic()
            try:
                stream = await run_ytdlp_serialized(
                    download_youtube_audio,
                    track["webpage"],
                    ydl_options,
                    force_download=force_local_download,
                    timeout=float(os.getenv("YOUTUBE_RESOLVE_TIMEOUT_SECONDS", "120")),
                )
                if not stream or not stream.get("url"):
                    raise ValueError("yt-dlp did not return a usable audio stream")
                if use_cookies and initial_cookie is not None:
                    save_preferred_cookie_id(
                        YOUTUBE_COOKIE_PREFERENCE_FILE, initial_cookie["id"]
                    )
                logger.info(
                    "YT_RESOLVE video=%s clients=%s result=ok cookie_profile=%s stage_ms=%d total_ms=%d",
                    youtube_video_id(track.get("webpage", "")),
                    ",".join(clients),
                    initial_cookie["id"] if use_cookies and initial_cookie else "none",
                    (time.monotonic() - stage_started) * 1000,
                    (time.monotonic() - resolve_started) * 1000,
                )
                break
            except Exception as stage_error:
                logger.info(
                    "YT_RESOLVE video=%s clients=%s result=%s stage_ms=%d why=%s",
                    youtube_video_id(track.get("webpage", "")),
                    ",".join(clients),
                    type(stage_error).__name__,
                    (time.monotonic() - stage_started) * 1000,
                    (str(stage_error).splitlines() or [""])[0][:160],
                )
                # Only a bot-check justifies authenticated retries for a title search.
                # Format/HTTP failures move to the next client or Piped without cycling cookies.
                if looks_like_youtube_block(stage_error):
                    tried_cookie_ids = {initial_cookie["id"]} if use_cookies and initial_cookie else set()
                    cookie_profiles = order_cookie_profiles(
                        YOUTUBE_COOKIE_PROFILES,
                        preferred_cookie["id"] if preferred_cookie else None,
                    )
                    cookie_success = False
                    for cookie_profile in cookie_profiles:
                        if cookie_profile["id"] in tried_cookie_ids:
                            continue
                        cookie_options = dict(BASE_YTDL)
                        cookie_options["cookiefile"] = cookie_profile["path"]
                        cookie_options["extractor_args"] = {
                            "youtube": {"player_client": clients}
                        }
                        cookie_started = time.monotonic()
                        try:
                            cookie_stream = await run_ytdlp_serialized(
                                download_youtube_audio,
                                track["webpage"],
                                cookie_options,
                                # Prefer a short-lived direct stream URL after the cookie retry.
                                # The existing force-local retry remains available if FFmpeg
                                # later rejects the CDN URL.
                                force_download=force_local_download,
                                timeout=float(os.getenv("YOUTUBE_RESOLVE_TIMEOUT_SECONDS", "120")),
                            )
                            if not cookie_stream or not cookie_stream.get("url"):
                                raise ValueError("Cookie profile returned no playable audio")
                            stream = cookie_stream
                            use_cookies = True
                            initial_cookie = cookie_profile
                            save_preferred_cookie_id(
                                YOUTUBE_COOKIE_PREFERENCE_FILE, cookie_profile["id"]
                            )
                            logger.warning(
                                "YT_COOKIE_RETRY video=%s result=ok profile=%s clients=%s local_file=%s elapsed_ms=%d",
                                youtube_video_id(track.get("webpage", "")),
                                cookie_profile["id"],
                                ",".join(clients),
                                bool(stream.get("local_file")),
                                (time.monotonic() - cookie_started) * 1000,
                            )
                            cookie_success = True
                            break
                        except Exception as cookie_error:
                            logger.warning(
                                "YT_COOKIE_RETRY video=%s result=%s profile=%s elapsed_ms=%d",
                                youtube_video_id(track.get("webpage", "")),
                                type(cookie_error).__name__,
                                cookie_profile["id"],
                                (time.monotonic() - cookie_started) * 1000,
                            )
                            if isinstance(cookie_error, TimeoutError):
                                break
                    if cookie_success:
                        break

                last_stage = index + 1 >= len(stages)
                if (
                    last_stage
                    or looks_like_youtube_block(stage_error)
                    or isinstance(stage_error, TimeoutError)
                ):
                    raise
                logger.info(
                    "yt-dlp clients %s gave no audio (%s); trying the next client set",
                    ",".join(clients),
                    type(stage_error).__name__,
                )
    except Exception as ytdlp_error:
        if looks_like_youtube_block(ytdlp_error):
            pause_youtube(ytdlp_error)
        logger.warning(
            "yt-dlp could not resolve %s (%s); trying Piped",
            track.get("title", "unknown track"),
            type(ytdlp_error).__name__,
        )
        stream = await asyncio.to_thread(
            get_piped_audio_stream, track["webpage"], track.get("piped_api") or None
        )
        if not stream or not stream.get("url"):
            raise ytdlp_error
        track["piped_fallback"] = "true"
        track["piped_api"] = str(stream.get("api_base") or "")
        return stream
    track["local_media_dir"] = str(stream.get("local_media_dir") or "")
    track["local_media_file"] = str(stream.get("url") or "") if stream.get("local_file") else ""
    cache_stream(track, stream)
    return stream


def dave_status(voice_client: discord.VoiceClient) -> str:
    """DAVE (voice E2EE) state; ready=False while audio is playing means listeners hear silence."""
    try:
        connection = voice_client._connection
        session = getattr(connection, "dave_session", None)
        return (
            f"dave_version={getattr(connection, 'dave_protocol_version', None)} "
            f"ready={getattr(session, 'ready', None)}"
        )
    except Exception as exc:  # diagnostics only
        return f"unavailable ({type(exc).__name__})"


async def log_dave_status_later(voice_client: discord.VoiceClient, delay: float = 3.0) -> None:
    await asyncio.sleep(delay)
    logger.info("VOICE %s connected=%s", dave_status(voice_client), voice_client.is_connected())


async def send_preparing_notice(
    channel: discord.abc.Messageable | None, track: Track
) -> discord.Message | None:
    """YouTube preparation can take tens of seconds on small hosts; say so instead of staying silent."""
    if channel is None:
        return None
    try:
        return await channel.send(
            f"⏳ جاري تحضير **{track.get('title') or 'الأغنية'}** من يوتيوب، قد ياخذ حتى دقيقة..."
        )
    except discord.DiscordException:
        return None


async def delete_quietly(message: discord.Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except discord.DiscordException:
        pass


async def play_next(guild: discord.Guild) -> None:
    lock = voice_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        voice_client = guild.voice_client
        if not voice_client or not voice_client.is_connected():
            return
        # A requested song always takes priority over the short join sound.
        if guild.id in intro_guilds:
            intro_guilds.discard(guild.id)
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
        if voice_client.is_playing() or voice_client.is_paused():
            return
        queue = queues.setdefault(guild.id, [])
        if not queue:
            now_playing.pop(guild.id, None)
            # Keep the last player panel and its controls visible while idle.
            return
        while queue:
            track, requester_channel = queue.pop(0)
            stream: dict[str, Any] | None = None
            try:
                try:
                    if track.get("piped_fallback") == "true":
                        # Queued by advance_after_track / find_track: stream through Piped
                        # instead of repeating the yt-dlp extraction that already failed.
                        stream = await asyncio.to_thread(
                            get_piped_audio_stream,
                            track["webpage"],
                            track.get("piped_api") or None,
                        )
                        if not stream or not stream.get("url"):
                            raise ValueError("Piped did not return a usable audio stream")
                    elif is_youtube_query(track.get("webpage", "")):
                        notice = await send_preparing_notice(requester_channel, track)
                        try:
                            stream = await resolve_youtube_stream(track)
                        finally:
                            await delete_quietly(notice)
                    else:
                        stream = await extract_info(track["webpage"])
                except Exception as primary_error:
                    logger.warning("Primary extraction failed for %s: %s", track.get("title"), primary_error)
                    raise
                if not stream or not stream.get("url"):
                    raise ValueError("لم أتمكن من الحصول على رابط البث.")
                source = build_ffmpeg_source(
                    stream, volumes.get(guild.id, DEFAULT_VOLUME)
                )
                now_playing[guild.id] = track

                def after_play(
                    error: Exception | None,
                    _track: Track = track,
                    _channel: discord.abc.Messageable = requester_channel,
                    _source: discord.PCMVolumeTransformer = source,
                ) -> None:
                    # FFmpeg can exit with HTTP 403 while discord.py reports no
                    # decoder exception. Check its process return code as well so
                    # the existing SoundCloud fallback actually runs.
                    original_source = getattr(_source, "original", None)
                    process = getattr(original_source, "_process", None)
                    return_code = getattr(original_source, "exit_code", None)
                    if return_code is None and process is not None:
                        return_code = process.poll()
                    playback_ok = error is None and return_code in (None, 0)
                    # Remove local media only after FFmpeg has closed the file.
                    cleanup_local_download(_track.pop("local_media_dir", None))
                    _track.pop("local_media_file", None)
                    if error:
                        logger.error("Playback error: %s", error)
                    if return_code not in (None, 0):
                        logger.warning(
                            "FFmpeg exited unsuccessfully for %s (return code %s)",
                            _track.get("title", "unknown track"),
                            return_code,
                        )
                    future = asyncio.run_coroutine_threadsafe(
                        advance_after_track(guild, _track, _channel, playback_ok),
                        bot.loop,
                    )

                    def report_failure(done: Any) -> None:
                        try:
                            done.result()
                        except Exception:
                            logger.exception("Could not start the next track")

                    future.add_done_callback(report_failure)

                voice_client.play(source, after=after_play)
                asyncio.create_task(log_dave_status_later(voice_client))
                played = history.setdefault(guild.id, [])
                if not played or played[-1] is not track:
                    played.append(track)
                    del played[:-20]
                if last_announced.get(guild.id) is not track:
                    last_announced[guild.id] = track
                    await show_panel(guild, requester_channel, track, stream)
                return
            except Exception as playback_error:
                cleanup_local_download(track.pop("local_media_dir", None))
                track.pop("local_media_file", None)
                logger.exception("Could not play track: %s", track["title"])
                if now_playing.get(guild.id) is track:
                    now_playing.pop(guild.id, None)
                error_text = str(playback_error).lower()
                # Do not retry the same failed YouTube track through several clients.
                # One SoundCloud title lookup below is cheaper and avoids request loops.
                fallback_stage = track.get("fallback_stage")
                candidate = (
                    next_youtube_candidate(track)
                    if is_youtube_query(track.get("webpage", ""))
                    and track.get("soundcloud_only") != "true"
                    and not youtube_is_paused()
                    else None
                )
                if candidate:
                    candidate["requester"] = track.get("requester", "")
                    queues.setdefault(guild.id, []).insert(0, (candidate, requester_channel))
                    await send_safely(
                        requester_channel,
                        "تعذر تشغيل نتيجة يوتيوب الأولى؛ أجرب نتيجة أخرى بالاسم نفسه...",
                    )
                    continue

                if fallback_stage != "soundcloud":
                    try:
                        fallback = await find_named_fallback(
                            track.get("title", ""),
                            prefer_soundcloud=(
                                track.get("soundcloud_only") == "true"
                                or is_youtube_query(track.get("webpage", ""))
                                or bool(track.get("requested_direct_youtube"))
                                or fallback_stage == "youtube"
                            ),
                        )
                    except Exception:
                        logger.exception("Title fallback search failed")
                        fallback = None
                    if fallback:
                        if track.get("soundcloud_only") == "true":
                            fallback["soundcloud_only"] = "true"
                        fallback["requester"] = track.get("requester", "")
                        queues.setdefault(guild.id, []).insert(0, (fallback, requester_channel))
                        if (
                            fallback.get("fallback_stage") == "soundcloud"
                            and (
                                is_youtube_query(track.get("webpage", ""))
                                or track.get("soundcloud_only") == "true"
                            )
                        ):
                            await send_safely(
                                requester_channel,
                                "ما حصلت الأغنية في يوتيوب، بدور عليها في ساوند كلاود...",
                            )
                        else:
                            await send_safely(
                                requester_channel,
                                f"تعذر تشغيل الرابط؛ أجرب الآن **{fallback['title']}** من "
                                f"{'يوتيوب' if fallback.get('fallback_stage') == 'youtube' else 'ساوند كلاود'}.",
                            )
                        continue

                if "youtube is temporarily paused" in error_text:
                    reason = "يوتيوب موقوف مؤقتاً بعد تحقق البوت، أنتقل لساوند كلاود."
                elif "sign in to confirm you're not a bot" in error_text or "confirm you're not a bot" in error_text:
                    reason = "يوتيوب طلب تحققًا من البوت، لذلك سأنتقل إلى البحث في ساوند كلاود."
                elif "http error 403" in error_text or "status code 403" in error_text:
                    reason = "المصدر رفض رابط البث (403)، وقد يكون الرابط أو عنوان الاستضافة مقيّدًا."
                elif "requested format is not available" in error_text or "requested format" in error_text:
                    reason = "لم تتوفر صيغة صوت قابلة للتشغيل من هذا المصدر."
                else:
                    reason = "فشل استخراج الصوت من الرابط."
                await send_safely(
                    requester_channel,
                    f"تعذر تشغيل **{track['title']}**. {reason} سأنتقل للأغنية التالية.",
                )
        now_playing.pop(guild.id, None)
        await clear_panel(guild.id)


async def advance_after_track(
    guild: discord.Guild,
    finished_track: Track,
    requester_channel: discord.abc.Messageable,
    finished_ok: bool,
) -> None:
    if not finished_ok:
        # A failed playback may mean the cached URL went bad; resolve it afresh next time.
        evict_cached_stream(finished_track)

    # Direct Googlevideo URLs can expire or be rejected when FFmpeg opens them.
    # Retry one time by downloading the selected YouTube result with yt-dlp
    # (using account cookies when configured), then play the local file.
    if (
        not finished_ok
        and guild.id not in skipped_guilds
        and is_youtube_query(finished_track.get("webpage", ""))
        and finished_track.get("piped_fallback") != "true"
        and not finished_track.get("local_media_file")
        and finished_track.get("force_local_download") != "true"
        and not youtube_is_paused()
    ):
        retry_track = dict(finished_track)
        retry_track["force_local_download"] = "true"
        retry_track["requester"] = finished_track.get("requester", "")
        queues.setdefault(guild.id, []).insert(0, (retry_track, requester_channel))
        await send_safely(
            requester_channel,
            "تعذر استمرار رابط البث المباشر؛ أعيد تجهيز نفس نتيجة يوتيوب كملف صوتي محلي...",
        )
        if now_playing.get(guild.id) is finished_track:
            now_playing.pop(guild.id, None)
        await play_next(guild)
        return

    # Try remaining YouTube title-search results before abandoning the title for SoundCloud.
    if (
        not finished_ok
        and guild.id not in skipped_guilds
        and is_youtube_query(finished_track.get("webpage", ""))
        and finished_track.get("soundcloud_only") != "true"
        and not youtube_is_paused()
    ):
        candidate = next_youtube_candidate(finished_track)
        if candidate:
            candidate["requester"] = finished_track.get("requester", "")
            queues.setdefault(guild.id, []).insert(0, (candidate, requester_channel))
            await send_safely(
                requester_channel,
                "تعذر استمرار نتيجة يوتيوب؛ أجرب نتيجة أخرى بالاسم نفسه...",
            )
            if now_playing.get(guild.id) is finished_track:
                now_playing.pop(guild.id, None)
            await play_next(guild)
            return

    # A SoundCloud-only request may retry on SoundCloud, but never on YouTube or Piped.
    if (
        not finished_ok
        and guild.id not in skipped_guilds
        and finished_track.get("soundcloud_only") == "true"
        and finished_track.get("fallback_stage") != "soundcloud"
    ):
        fallback = await find_named_fallback(
            finished_track.get("title", ""),
            prefer_soundcloud=True,
        )
        if fallback:
            fallback["soundcloud_only"] = "true"
            fallback["requester"] = finished_track.get("requester", "")
            queues.setdefault(guild.id, []).insert(0, (fallback, requester_channel))
            await send_safely(
                requester_channel,
                "تعذر تشغيل نتيجة ساوند كلاود؛ أجرب نتيجة أخرى من ساوند كلاود فقط...",
            )
        if now_playing.get(guild.id) is finished_track:
            now_playing.pop(guild.id, None)
        await play_next(guild)
        return

    # If extraction worked but FFmpeg later received a CDN 403, try one
    # external Piped stream before the existing SoundCloud fallback.
    piped_fallback_queued = False
    if (
        not finished_ok
        and guild.id not in skipped_guilds
        and is_youtube_query(finished_track.get("webpage", ""))
        and finished_track.get("piped_fallback") != "true"
        and finished_track.get("fallback_stage") != "soundcloud"
    ):
        try:
            piped_stream = await asyncio.to_thread(
                get_piped_audio_stream,
                finished_track.get("webpage", ""),
                finished_track.get("piped_api") or None,
            )
            if piped_stream:
                retry_track = dict(finished_track)
                retry_track["piped_fallback"] = "true"
                retry_track["piped_api"] = str(piped_stream.get("api_base") or "")
                queues.setdefault(guild.id, []).insert(0, (retry_track, requester_channel))
                piped_fallback_queued = True
                await send_safely(
                    requester_channel,
                    "رفض رابط الصوت المباشر من يوتيوب؛ أجرب الآن مسار بث بديلًا.",
                )
        except Exception as piped_error:
            logger.warning("Piped playback fallback failed: %s", piped_error)

    # If Piped cannot provide the audio, keep the existing one-shot SoundCloud fallback.
    if (
        not piped_fallback_queued
        and not finished_ok
        and guild.id not in skipped_guilds
        and is_youtube_query(finished_track.get("webpage", ""))
        and finished_track.get("fallback_stage") != "soundcloud"
    ):
        fallback = None
        try:
            fallback = await find_named_fallback(
                finished_track.get("title", ""),
                prefer_soundcloud=True,
            )
        except Exception:
            logger.exception("SoundCloud fallback search failed after playback error")
        if fallback:
            fallback["requester"] = finished_track.get("requester", "")
            queues.setdefault(guild.id, []).insert(0, (fallback, requester_channel))
            await send_safely(
                requester_channel,
                "تعذر تشغيل الأغنية من يوتيوب؛ أبحث عن نسخة في ساوند كلاود وأجربها مرة واحدة.",
            )
        else:
            await send_safely(
                requester_channel,
                "تعذر تشغيل الأغنية من يوتيوب ولم أجد نسخة مناسبة في ساوند كلاود. سأنتقل للأغنية التالية.",
            )

    if now_playing.get(guild.id) is finished_track:
        now_playing.pop(guild.id, None)
    skipped = guild.id in skipped_guilds
    skipped_guilds.discard(guild.id)
    if finished_ok and not skipped:
        if guild.id in repeat_guilds:
            queues.setdefault(guild.id, []).insert(0, (finished_track, requester_channel))
        elif guild.id in queue_repeat_guilds:
            queues.setdefault(guild.id, []).append((finished_track, requester_channel))
    await play_next(guild)


def user_shares_bot_voice_channel(ctx: commands.Context) -> bool:
    return bool(
        ctx.guild
        and ctx.voice_client
        and ctx.author.voice
        and ctx.author.voice.channel == ctx.voice_client.channel
    )


def stop_join_sound(guild: discord.Guild, voice_client: discord.VoiceClient) -> None:
    """Stop the automatic join sound without affecting normal music playback."""
    if guild.id in intro_guilds:
        intro_guilds.discard(guild.id)
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()


def start_join_sound(guild: discord.Guild, voice_client: discord.VoiceClient) -> None:
    """Play the local MP3 once after joining, only when no requested music is waiting."""
    if not os.path.isfile(INTRO_SOUND_FILE):
        logger.warning("Join sound file is missing: %s", INTRO_SOUND_FILE)
        return
    if queues.get(guild.id) or now_playing.get(guild.id):
        return
    if voice_client.is_playing() or voice_client.is_paused():
        return
    try:
        source = discord.FFmpegPCMAudio(INTRO_SOUND_FILE, options="-vn")
        intro_guilds.add(guild.id)
        loop = bot.loop

        def after_intro(error: Exception | None) -> None:
            if error:
                logger.warning("Join sound playback failed: %s", error)
            loop.call_soon_threadsafe(intro_guilds.discard, guild.id)

        voice_client.play(source, after=after_intro)
    except (OSError, discord.DiscordException):
        intro_guilds.discard(guild.id)
        logger.exception("Could not play the automatic join sound")


async def connect_voice(
    guild: discord.Guild, channel: discord.VoiceChannel | discord.StageChannel
) -> discord.VoiceClient:
    lock = voice_connection_locks.setdefault(guild.id, asyncio.Lock())
    entered_or_moved = False
    async with lock:
        # Persist the requested room before connecting so transient failures can retry.
        set_target(guild.id, channel.id)
        try:
            voice_client = guild.voice_client
            if voice_client and voice_client.is_connected():
                if voice_client.channel.id != channel.id:
                    await voice_client.move_to(channel, timeout=25.0)
                    entered_or_moved = True
            else:
                if voice_client:
                    await voice_client.disconnect(force=True)
                voice_client = await channel.connect(timeout=25.0, reconnect=True)
                entered_or_moved = True
        except Exception:
            logger.warning(
                "Voice connection to channel %s failed; keeping the saved target for retry.",
                channel.id,
            )
            raise
    if entered_or_moved:
        start_join_sound(guild, voice_client)
    return voice_client


async def reconnect_to_voice(guild_id: int, channel_id: int) -> None:
    attempt = 0
    while voice_targets.get(guild_id) == channel_id:
        attempt += 1
        await asyncio.sleep(min(2 ** min(attempt, 6), 60))
        if voice_targets.get(guild_id) != channel_id:
            return
        guild = bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            logger.warning(
                "Saved voice channel %s is unavailable in guild %s; keeping the target "
                "and retrying. Use !اخرج to clear it intentionally.",
                channel_id,
                guild_id,
            )
            continue
        try:
            voice_client = guild.voice_client
            if (
                voice_client
                and voice_client.is_connected()
                and voice_client.channel.id == channel_id
            ):
                return
            await connect_voice(guild, channel)
            if queues.get(guild_id):
                await play_next(guild)
            return
        except Exception:
            logger.exception("Voice reconnection attempt %s failed", attempt)


def ensure_reconnect(guild_id: int) -> None:
    target_id = voice_targets.get(guild_id)
    if target_id is None:
        return
    current_task = voice_reconnect_tasks.get(guild_id)
    if current_task and not current_task.done():
        return
    task = asyncio.create_task(reconnect_to_voice(guild_id, target_id))
    voice_reconnect_tasks[guild_id] = task

    def clear_task(done: asyncio.Task[None]) -> None:
        if voice_reconnect_tasks.get(guild_id) is done:
            voice_reconnect_tasks.pop(guild_id, None)

    task.add_done_callback(clear_task)


@tasks.loop(hours=12)
async def youtube_cookie_watchdog() -> None:
    try:
        await run_youtube_cookie_check()
    except Exception:
        logger.exception("Automatic YouTube cookie check failed")


@youtube_cookie_watchdog.before_loop
async def before_youtube_cookie_watchdog() -> None:
    await bot.wait_until_ready()


@tasks.loop(seconds=30)
async def voice_watchdog() -> None:
    for guild_id, channel_id in list(voice_targets.items()):
        guild = bot.get_guild(guild_id)
        if not guild:
            continue
        voice_client = guild.voice_client
        if not (
            voice_client
            and voice_client.is_connected()
            and voice_client.channel.id == channel_id
        ):
            ensure_reconnect(guild_id)


@tasks.loop(seconds=30)
async def voice_stats_watchdog() -> None:
    now = time.time()
    for guild in bot.guilds:
        record = voice_stats.get(guild.id)
        if not record or not record.get("channel_id") or not record.get("enabled", True):
            continue

        period_start = float(record.get("period_start", now))
        last_tick = float(record.get("last_tick", now))
        last_report = float(record.get("last_report", period_start))
        active_before = stats_active_channels.get(guild.id, active_human_voice_channels(guild))
        deadline = period_start + STATS_WEEK_SECONDS

        # Count activity only up to the end of the current 7-day period.
        tick_end = min(now, deadline)
        elapsed = max(0.0, tick_end - last_tick)
        seconds = record.setdefault("seconds", {})
        for voice_channel_id in active_before:
            key = str(voice_channel_id)
            seconds[key] = float(seconds.get(key, 0.0)) + elapsed

        # Track time per human member in each eligible voice room, excluding temp rooms.
        member_seconds = record.setdefault("member_seconds", {})
        excluded_ids = excluded_temporary_voice_channel_ids(guild)
        for voice_channel in guild.channels:
            if (
                not isinstance(voice_channel, (discord.VoiceChannel, discord.StageChannel))
                or voice_channel.id in excluded_ids
            ):
                continue
            channel_key = str(voice_channel.id)
            channel_totals = member_seconds.setdefault(channel_key, {})
            for voice_member in voice_channel.members:
                if voice_member.bot:
                    continue
                member_key = str(voice_member.id)
                channel_totals[member_key] = float(channel_totals.get(member_key, 0.0)) + elapsed

        if now >= deadline:
            # Publish the completed week's ranking, then start a clean 7-day period.
            await publish_weekly_stats(guild, record)
            record["seconds"] = {}
            record["member_seconds"] = {}
            record["period_start"] = now
            record["last_tick"] = now
            record["last_report"] = now
            stats_active_channels[guild.id] = active_human_voice_channels(guild)
        else:
            record["last_tick"] = now
            stats_active_channels[guild.id] = active_human_voice_channels(guild)

            # Refresh the top-three ranking every 10 minutes without resetting the weekly totals.
            if now - last_report >= STATS_UPDATE_SECONDS:
                await publish_weekly_stats(guild, record)
                record["last_report"] = now

    save_voice_stats()

@voice_stats_watchdog.before_loop
async def before_voice_stats_watchdog() -> None:
    await bot.wait_until_ready()


@bot.event
async def on_ready() -> None:
    global STARTUP_NOTIFICATION_SENT, GATEWAY_DISCONNECTED
    logger.info("تم تسجيل الدخول باسم %s", bot.user)
    STARTUP_NOTIFICATION_SENT = True
    GATEWAY_DISCONNECTED = False
    if not getattr(bot, "_role_panel_view_registered", False):
        bot.add_view(RolePanelView())
        bot._role_panel_view_registered = True
    try:
        synced = await bot.tree.sync()
        logger.info("تم مزامنة %s من أوامر السلاش", len(synced))
    except Exception:
        logger.exception("تعذرت مزامنة أوامر السلاش")
    # أعد تشغيل مراقبة الاتصال لضمان رجوع البوت للروم المحفوظ بعد الانقطاع أو إعادة التشغيل.
    if not voice_watchdog.is_running():
        voice_watchdog.start()
    if not youtube_cookie_watchdog.is_running():
        youtube_cookie_watchdog.start()
    selftest_query = configured_youtube_selftest_query()
    if selftest_query and not getattr(bot, "_selftest_started", False):
        bot._selftest_started = True
        # Several queries may be separated by "|"; they run one after another.
        asyncio.create_task(run_youtube_selftests(selftest_query))

    # Start fresh activity sampling on reconnect so downtime is never counted.
    now = time.time()
    for guild in bot.guilds:
        record = voice_stats.get(guild.id)
        if record and record.get("channel_id"):
            record["last_tick"] = now
            stats_active_channels[guild.id] = active_human_voice_channels(guild)
    save_voice_stats()
    if not voice_stats_watchdog.is_running():
        voice_stats_watchdog.start()


@bot.event
async def on_disconnect() -> None:
    global GATEWAY_DISCONNECTED
    if SHUTDOWN_REQUESTED or GATEWAY_DISCONNECTED:
        return
    GATEWAY_DISCONNECTED = True
    logger.warning("انقطع اتصال البوت مؤقتًا؛ سيحاول الاتصال مجددًا تلقائيًا.")


@bot.event
async def on_resumed() -> None:
    global GATEWAY_DISCONNECTED
    if GATEWAY_DISCONNECTED and not SHUTDOWN_REQUESTED:
        GATEWAY_DISCONNECTED = False
        logger.info("عاد اتصال البوت إلى Discord بعد الانقطاع.")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    # Track human joins/leaves immediately so brief visits are not missed by polling.
    guild_id = member.guild.id
    record = voice_stats.get(guild_id)
    if record and record.get("channel_id") and record.get("enabled", True) and before.channel != after.channel:
        now = time.time()
        last_tick = float(record.get("last_tick", now))
        elapsed = max(0.0, now - last_tick)
        seconds = record.setdefault("seconds", {})
        for voice_channel_id in stats_active_channels.get(guild_id, set()):
            key = str(voice_channel_id)
            seconds[key] = float(seconds.get(key, 0.0)) + elapsed
        record["last_tick"] = now

        for channel in (before.channel, after.channel):
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                continue
            if any(not person.bot for person in channel.members):
                stats_active_channels.setdefault(guild_id, set()).add(channel.id)
            else:
                stats_active_channels.setdefault(guild_id, set()).discard(channel.id)
        save_voice_stats()

    # إذا كان الحدث يخص البوت نفسه، أعد الاتصال بالروم المحفوظ عند الانفصال أو النقل.
    # أمر !اخرج يمسح الهدف المحفوظ أولًا، لذلك لن يعيده البوت بعد استخدام الأمر.
    if bot.user and member.id == bot.user.id and before.channel != after.channel:
        ensure_reconnect(guild_id)


class RoleCreateModal(discord.ui.Modal, title="إنشاء رتبتك الخاصة"):
    role_name = discord.ui.TextInput(
        label="اسم الرتبة",
        placeholder="اكتب اسم الرتبة",
        min_length=1,
        max_length=100,
        required=True,
    )
    role_color = discord.ui.TextInput(
        label="لون الرتبة (HEX)",
        placeholder="#5865F2",
        min_length=6,
        max_length=7,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("هذا الزر يعمل داخل السيرفر فقط.", ephemeral=True)
            return

        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_roles:
            await interaction.response.send_message(
                "البوت يحتاج صلاحية **Manage Roles (إدارة الرتب)**.", ephemeral=True
            )
            return

        if member.id == guild.owner_id:
            await interaction.response.send_message(
                "ما أقدر أنشئ رتبة أعلى من مالك السيرفر.", ephemeral=True
            )
            return

        # الرتبة الجديدة تكون فوق أعلى رتبة مع العضو مباشرة،
        # إلا إذا كانت أعلى رتبة معه فيها Administrator فتكون تحتها مباشرة.
        top_role = member.top_role
        if top_role.permissions.administrator:
            # position = موقع رتبة الإدارة: الرتبة الجديدة تأخذ مكانها وتُدفع رتبة الإدارة للأعلى
            target_position = top_role.position
        else:
            target_position = top_role.position + 1

        if target_position < 1 or bot_member.top_role.position <= target_position:
            await interaction.response.send_message(
                "ما أقدر أرتب الرتبة بالمكان المطلوب. ارفع رتبة البوت فوق أعلى رتبة عندك، ثم جرّب مرة ثانية.",
                ephemeral=True,
            )
            return

        name = str(self.role_name.value).strip()
        color_text = str(self.role_color.value).strip().removeprefix("#")
        if len(color_text) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in color_text):
            await interaction.response.send_message(
                "اللون غير صحيح. اكتب لون HEX مثل `#5865F2`.", ephemeral=True
            )
            return
        if not name:
            await interaction.response.send_message("اكتب اسمًا للرتبة.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        new_role: discord.Role | None = None
        try:
            new_role = await guild.create_role(
                name=name,
                colour=discord.Colour(int(color_text, 16)),
                permissions=discord.Permissions.none(),
                mentionable=False,
                hoist=False,
                reason=f"Self-service role requested by {member} ({member.id})",
            )
            await new_role.edit(
                position=target_position,
                reason="Place self-service role according to member's Administrator role hierarchy",
            )
            await member.add_roles(new_role, reason="Self-service role creation")

            guild_owners = created_roles.setdefault(guild.id, {})
            previous_id = guild_owners.get(member.id)
            if previous_id and previous_id != new_role.id:
                previous_role = guild.get_role(previous_id)
                if previous_role is not None:
                    try:
                        await member.remove_roles(previous_role, reason="Replacing previous self-service role")
                    except discord.DiscordException:
                        logger.warning("Could not remove previous self-service role %s", previous_role.id)
                    # Never delete an Administrator role or a managed/integration role.
                    if not previous_role.managed and not previous_role.permissions.administrator:
                        try:
                            await previous_role.delete(reason="Replaced by a newer self-service role")
                        except discord.DiscordException:
                            logger.warning("Could not delete previous self-service role %s", previous_role.id)
            guild_owners[member.id] = new_role.id
            save_created_roles()
            await interaction.followup.send(
                f"تم إنشاء {new_role.mention} وإعطاؤها لك. إذا أنشأت رتبة جديدة لاحقًا، ستُستبدل رتبتك السابقة.",
                ephemeral=True,
            )
        except discord.Forbidden:
            if new_role is not None:
                try:
                    await new_role.delete(reason="Cleanup after failed self-service role creation")
                except discord.DiscordException:
                    pass
            await interaction.followup.send(
                "ما قدرت أنشئ الرتبة أو أرتبها. تأكد أن رتبة البوت أعلى من رتبتك وأعلى من الرتب التي يحاول إدارتها.",
                ephemeral=True,
            )
        except discord.DiscordException:
            logger.exception("Failed to create self-service role for %s", member.id)
            if new_role is not None and new_role not in member.roles:
                try:
                    await new_role.delete(reason="Cleanup after failed self-service role creation")
                except discord.DiscordException:
                    pass
            await interaction.followup.send("صار خطأ أثناء إنشاء الرتبة. تأكد من صلاحيات البوت وحاول مرة ثانية.", ephemeral=True)


class RolePanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="إنشاء رتبة",
        style=discord.ButtonStyle.primary,
        custom_id="self_service_role:create",
    )
    async def create_role_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(RoleCreateModal())


@bot.tree.command(
    name="فحص_كوكيز",
    description="فحص حالة كوكيز يوتيوب يدويًا",
)
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
async def youtube_cookies_check_command(interaction: discord.Interaction) -> None:
    member = interaction.user
    if not isinstance(member, discord.Member) or not (
        member.guild_permissions.manage_guild
        or member.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "تحتاج صلاحية إدارة السيرفر لاستخدام هذا الأمر.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await run_youtube_cookie_check()
        await interaction.followup.send(
            "**نتيجة فحص كوكيز يوتيوب**\n" + youtube_cookie_status_message(result),
            ephemeral=True,
        )
    except Exception:
        logger.exception("Manual YouTube cookie check failed")
        await interaction.followup.send(
            "تعذر إكمال الفحص. راجع سجلات Railway، ولم يتم عرض أي محتوى من الكوكيز.",
            ephemeral=True,
        )


@bot.tree.command(
    name="اشعارات",
    description="تحديد روم إشعارات تشغيل البوت وانقطاع الاتصال",
)
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
@discord.app_commands.describe(
    channel="اختر روم الإشعارات، أو اتركه فارغًا لاستخدام الروم الذي كتبت فيه الأمر"
)
async def setup_notifications(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await interaction.response.send_message(
            "هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True
        )
        return
    if not (
        member.guild_permissions.manage_guild
        or member.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "تحتاج صلاحية إدارة السيرفر لاستخدام هذا الأمر.", ephemeral=True
        )
        return
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message(
            "اختر رومًا كتابيًا داخل السيرفر.", ephemeral=True
        )
        return
    bot_member = guild.me
    if bot_member is None:
        await interaction.response.send_message(
            "تعذر التحقق من صلاحيات البوت داخل السيرفر.", ephemeral=True
        )
        return
    permissions = target.permissions_for(bot_member)
    if not permissions.view_channel or not permissions.send_messages:
        await interaction.response.send_message(
            "أحتاج صلاحية مشاهدة الروم وإرسال الرسائل فيه.", ephemeral=True
        )
        return

    old_channel_id = notification_channels.get(guild.id)
    notification_channels[guild.id] = target.id
    if not save_notification_channels():
        if old_channel_id is None:
            notification_channels.pop(guild.id, None)
        else:
            notification_channels[guild.id] = old_channel_id
        await interaction.response.send_message(
            "لم أستطع حفظ الإعدادات الدائمة. تحقق من تخزين البوت ثم حاول مرة ثانية.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        f"تم تحديد {target.mention} كروم لإشعارات تشغيل البوت وانقطاعه وعودته. "
        "الإعداد محفوظ حتى بعد إعادة تشغيل الاستضافة.",
        ephemeral=True,
    )
    await send_guild_notification(
        guild,
        "تم تفعيل هذا الروم لإشعارات حالة البوت. ستصلك رسالة عند تشغيله أو انقطاعه أو عودة الاتصال.",
    )


@bot.tree.command(
    name="اعلان_تحديث",
    description="إرسال إعلان منسق عن إضافة أو تحديث جديد في روم الإشعارات",
)
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
@discord.app_commands.describe(
    العنوان="عنوان مختصر للتحديث",
    التفاصيل="اشرح الإضافة أو الإصلاح الذي تم فعليًا",
)
async def announce_bot_update(
    interaction: discord.Interaction,
    العنوان: str,
    التفاصيل: str,
) -> None:
    """Send an explicitly authored changelog entry without polling or background work."""
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await interaction.response.send_message(
            "هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True
        )
        return
    if not (
        member.guild_permissions.manage_guild
        or member.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "تحتاج صلاحية إدارة السيرفر لنشر تحديث.", ephemeral=True
        )
        return

    title = العنوان.strip()
    details = التفاصيل.strip()
    if not 3 <= len(title) <= 100 or not 5 <= len(details) <= 1500:
        await interaction.response.send_message(
            "خلّ العنوان بين 3 و100 حرف، والتفاصيل بين 5 و1500 حرف.",
            ephemeral=True,
        )
        return

    channel_id = notification_channels.get(guild.id)
    target = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(target, discord.TextChannel) and channel_id:
        try:
            fetched = await bot.fetch_channel(channel_id)
            target = fetched if isinstance(fetched, discord.TextChannel) else None
        except discord.DiscordException:
            target = None
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message(
            "حدد روم الإشعارات أولًا باستخدام الأمر /اشعارات.", ephemeral=True
        )
        return

    bot_member = guild.me
    permissions = target.permissions_for(bot_member) if bot_member else None
    if not permissions or not permissions.view_channel or not permissions.send_messages:
        await interaction.response.send_message(
            "أحتاج صلاحية مشاهدة روم الإشعارات وإرسال الرسائل فيه.", ephemeral=True
        )
        return

    embed = discord.Embed(
        title=f"تحديث جديد | {title}",
        description=details,
        color=0x5865F2,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name="سجل تحديثات البوت")
    embed.set_footer(text="إعلان تحديث رسمي")
    try:
        await target.send(
            content="**وصل تحديث جديد للبوت**",
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.DiscordException:
        logger.exception("Could not publish update announcement in guild %s", guild.id)
        await interaction.response.send_message(
            "تعذر نشر الإعلان. تحقق من صلاحيات البوت في روم الإشعارات.", ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"تم نشر إعلان التحديث في {target.mention}.", ephemeral=True
    )


@bot.tree.command(name="setup_role", description="إعداد لوحة إنشاء الرتب في هذه القناة")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
async def setup_role_panel(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("هذا الأمر داخل السيرفر فقط.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "تحتاج صلاحية إدارة السيرفر لاستخدام هذا الأمر.", ephemeral=True
        )
        return
    embed = discord.Embed(
        title="إنشاء رتبة خاصة",
        description="اضغط الزر واكتب اسم رتبتك ولونها مثل `#5865F2`.",
        color=0x5865F2,
    )
    await interaction.response.send_message(embed=embed, view=RolePanelView())


@bot.tree.command(name="setup", description="تفعيل إحصائيات الرومات الصوتية في هذه القناة")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
async def setup_voice_stats(interaction: discord.Interaction) -> None:
    """Set the text channel where weekly voice activity rankings are posted."""
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("اكتب الأمر داخل شات نصي في السيرفر.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "تحتاج صلاحية **إدارة السيرفر (Manage Server)** لاستخدام هذا الأمر.",
            ephemeral=True,
        )
        return

    now = time.time()
    record = voice_stats.get(interaction.guild.id)
    if not record or not record.get("channel_id"):
        record = {
            "channel_id": interaction.channel.id,
            "enabled": True,
            "period_start": now,
            "last_tick": now,
            "last_report": now,
            "message_ids": [],
            "seconds": {},
        }
        voice_stats[interaction.guild.id] = record
    else:
        # Changing the report channel keeps the current week's accumulated totals.
        record["channel_id"] = interaction.channel.id
        record["enabled"] = True
        record["last_tick"] = now

    stats_active_channels[interaction.guild.id] = active_human_voice_channels(interaction.guild)
    save_voice_stats()
    embed = discord.Embed(
        title="تم تفعيل إحصائيات الرومات الصوتية",
        description=(
            "بدأ حساب مدة وجود الأعضاء في جميع الرومات الصوتية، حتى لو كانوا صامتين.\n"
            "سيتم تحديث ترتيب الرومات كل 10 دقائق، وتصفير الإحصائيات وبدء أسبوع جديد كل 7 أيام في هذا الشات."
        ),
        color=0x57F287,
    )
    embed.add_field(name="تحديث القائمة", value="كل 10 دقائق", inline=True)
    embed.add_field(name="تصفير الإحصائيات", value="كل 7 أيام", inline=True)
    embed.add_field(name="طريقة الحساب", value="وجود عضو واحد على الأقل في الروم", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="إيقاف_إحصائيات_الرومات", description="إيقاف احتساب وتحديث إحصائيات الرومات الصوتية")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
async def stop_voice_stats(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("هذا الأمر داخل السيرفر فقط.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("تحتاج صلاحية إدارة السيرفر لاستخدام هذا الأمر.", ephemeral=True)
        return
    record = voice_stats.get(guild.id)
    if not record or not record.get("channel_id"):
        await interaction.response.send_message("إحصائيات الرومات غير مُعدة. استخدم /setup أولًا.", ephemeral=True)
        return
    if not record.get("enabled", True):
        await interaction.response.send_message("إحصائيات الرومات متوقفة بالفعل. البيانات السابقة محفوظة.", ephemeral=True)
        return

    now = time.time()
    elapsed = max(0.0, now - float(record.get("last_tick", now)))
    for channel_id in stats_active_channels.get(guild.id, set()):
        key = str(channel_id)
        record.setdefault("seconds", {})[key] = float(record["seconds"].get(key, 0.0)) + elapsed

    member_seconds = record.setdefault("member_seconds", {})
    excluded_ids = excluded_temporary_voice_channel_ids(guild)
    for voice_channel in guild.channels:
        if not isinstance(voice_channel, (discord.VoiceChannel, discord.StageChannel)) or voice_channel.id in excluded_ids:
            continue
        channel_totals = member_seconds.setdefault(str(voice_channel.id), {})
        for member in voice_channel.members:
            if not member.bot:
                key = str(member.id)
                channel_totals[key] = float(channel_totals.get(key, 0.0)) + elapsed

    record["last_tick"] = now
    record["enabled"] = False
    save_voice_stats()
    await interaction.response.send_message("تم إيقاف إحصائيات الرومات الصوتية. حُفظت البيانات السابقة ولن تُحسب مدة التوقف.")

@bot.tree.command(name="تشغيل_إحصائيات_الرومات", description="استئناف إحصائيات الرومات الصوتية")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_guild=True)
async def resume_voice_stats(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("هذا الأمر داخل السيرفر فقط.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("تحتاج صلاحية إدارة السيرفر لاستخدام هذا الأمر.", ephemeral=True)
        return
    record = voice_stats.get(guild.id)
    if not record or not record.get("channel_id"):
        await interaction.response.send_message("إحصائيات الرومات غير مُعدة. استخدم /setup أولًا.", ephemeral=True)
        return
    if record.get("enabled", True):
        await interaction.response.send_message("إحصائيات الرومات تعمل بالفعل.", ephemeral=True)
        return

    now = time.time()
    record["last_tick"] = now
    record["last_report"] = now
    record["enabled"] = True
    stats_active_channels[guild.id] = active_human_voice_channels(guild)
    save_voice_stats()
    await interaction.response.send_message("تم تشغيل إحصائيات الرومات الصوتية مجددًا. بدأ الحساب من الآن، والبيانات السابقة محفوظة.")




@bot.tree.command(name="حذف", description="حذف رسائل حسب العدد أو العضو أو الروم")
@discord.app_commands.guild_only()
@discord.app_commands.describe(
    العدد="عدد الرسائل (اختياري، من 1 إلى 100). إذا تركته مع العضو أو الروم فسيحذف كل الرسائل المطابقة",
    العضو="اختياري: حذف رسائل هذا العضو فقط",
    الروم="اختياري: الروم الذي تريد الحذف منه، وإلا فالروم الحالي",
)
@discord.app_commands.default_permissions(manage_messages=True)
async def delete_messages(
    interaction: discord.Interaction,
    العدد: discord.app_commands.Range[int, 1, 100] | None = None,
    العضو: discord.Member | None = None,
    الروم: discord.TextChannel | None = None,
) -> None:
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_messages:
        await interaction.response.send_message(
            "تحتاج صلاحية **إدارة الرسائل (Manage Messages)** لاستخدام الأمر.",
            ephemeral=True,
        )
        return

    target = الروم or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("حدد رومًا نصيًا صالحًا.", ephemeral=True)
        return

    bot_member = guild.me
    permissions = target.permissions_for(bot_member) if bot_member else None
    if not permissions or not permissions.view_channel or not permissions.read_message_history or not permissions.manage_messages:
        await interaction.response.send_message(
            f"أحتاج في {target.mention} صلاحيات عرض الروم وقراءة سجل الرسائل وإدارة الرسائل.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        # إذا لم يحدد المستخدم العدد، فوجود عضو أو روم يعني حذف كل الرسائل المطابقة.
        # أما /حذف بلا أي خيارات فيحذف آخر 100 رسالة فقط لتجنب حذف الروم كاملًا بالخطأ.
        limit = العدد if العدد is not None else (100 if العضو is None and الروم is None else None)
        matches: list[discord.Message] = []
        async for message in target.history(limit=None):
            if العضو is None or message.author.id == العضو.id:
                matches.append(message)
                if limit is not None and len(matches) >= limit:
                    break

        if not matches:
            await interaction.followup.send("ما لقيت رسائل مطابقة للحذف.", ephemeral=True)
            return

        # Discord لا يسمح بالحذف الجماعي للرسائل الأقدم من 14 يومًا.
        now = discord.utils.utcnow()
        recent = [m for m in matches if (now - m.created_at).days < 14]
        old = [m for m in matches if (now - m.created_at).days >= 14]

        deleted_count = 0
        if recent:
            for start in range(0, len(recent), 100):
                batch = recent[start:start + 100]
                if len(batch) == 1:
                    await batch[0].delete()
                else:
                    await target.delete_messages(batch)
                deleted_count += len(batch)
        for message in old:
            await message.delete()
            deleted_count += 1

        who = f" للعضو {العضو.mention}" if العضو else ""
        await interaction.followup.send(
            f"تم حذف **{deleted_count}** رسالة من {target.mention}{who}.",
            ephemeral=True,
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "ما قدرت أحذف الرسائل. تأكد أن رتبة البوت تسمح له بإدارة الرسائل في هذا الروم.",
            ephemeral=True,
        )
    except discord.HTTPException:
        logger.exception("Message deletion failed")
        await interaction.followup.send(
            "صار خطأ أثناء الحذف؛ قد تكون بعض الرسائل حُذفت بالفعل. تحقق من صلاحيات البوت وحاول مرة ثانية.",
            ephemeral=True,
        )



@bot.command(name="ادخل")
@commands.guild_only()
async def join_voice(ctx: commands.Context) -> None:
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("ادخل رومًا صوتيًا أولًا ثم اكتب `!ادخل`.")
        return
    channel = ctx.author.voice.channel
    locked_channel_id = voice_targets.get(ctx.guild.id)
    current_voice = ctx.guild.voice_client
    if locked_channel_id is None and current_voice and current_voice.is_connected():
        locked_channel_id = current_voice.channel.id
    if locked_channel_id is not None and locked_channel_id != channel.id:
        locked_channel = ctx.guild.get_channel(locked_channel_id)
        locked_name = locked_channel.name if isinstance(
            locked_channel, (discord.VoiceChannel, discord.StageChannel)
        ) else "الروم الصوتي المحفوظ"
        await ctx.send(
            f"أنا مثبت في **{locked_name}** ولن أغيّر الروم تلقائيًا. "
            "إذا تبي تغييره، اكتب !اخرج ثم !ادخل من الروم الجديد."
        )
        return
    permissions = channel.permissions_for(ctx.guild.me)
    if not permissions.view_channel or not permissions.connect:
        await ctx.send(
            "ما أقدر أدخل هذا الروم. اطلب من مسؤول السيرفر السماح للبوت "
            "بصلاحية **View Channel** و **Connect**."
        )
        return
    await ctx.send(f"⏳ أحاول دخول الروم الصوتي **{channel.name}**...")
    try:
        await connect_voice(ctx.guild, channel)
    except Exception:
        logger.exception("Unexpected error while joining the voice channel")
        await ctx.send("تعذر دخول الروم بسبب خطأ غير متوقع.")
        return
    await ctx.send(f"دخلت الروم الصوتي: **{channel.name}**")


@bot.command(name="ش")
@commands.guild_only()
async def play_song(ctx: commands.Context, *, search: str | None = None) -> None:
    if not search:
        await ctx.send("اكتب اسم الأغنية بعد الأمر، مثل: `ش ي اسم الأغنية` ليوتيوب أو `ش س اسم الأغنية` لساوند كلاود فقط.")
        return
    search, soundcloud_only = parse_track_request(search)
    if not search:
        source_command = "`ش س`" if soundcloud_only else "`ش ي`"
        await ctx.send(f"اكتب اسم الأغنية بعد {source_command}.")
        return
    if "spotify.com" in search:
        await ctx.send(
            "روابط سبوتيفاي غير مدعومة مباشرة. اكتب اسم الأغنية وأنا أبحث عنها."
        )
        return
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("ادخل رومًا صوتيًا أولًا.")
        return
    if len(queues.get(ctx.guild.id, [])) >= MAX_QUEUE:
        await ctx.send(f"الطابور ممتلئ (الحد الأقصى {MAX_QUEUE} أغنية).")
        return
    channel = ctx.author.voice.channel
    locked_channel_id = voice_targets.get(ctx.guild.id)
    current_voice = ctx.guild.voice_client
    if locked_channel_id is None and current_voice and current_voice.is_connected():
        locked_channel_id = current_voice.channel.id
    if locked_channel_id is not None and locked_channel_id != channel.id:
        locked_channel = ctx.guild.get_channel(locked_channel_id)
        locked_name = locked_channel.name if isinstance(
            locked_channel, (discord.VoiceChannel, discord.StageChannel)
        ) else "الروم الصوتي المحفوظ"
        await ctx.send(
            f"البوت مثبت في **{locked_name}** ولن ينتقل تلقائيًا. "
            "إذا تبي تغييره، اكتب !اخرج أولًا ثم اطلب الأغنية من الروم الجديد."
        )
        return
    try:
        voice_client = await connect_voice(ctx.guild, channel)
    except Exception:
        logger.exception("Could not join the voice channel")
        await ctx.send("تعذر دخول الروم الصوتي.")
        return
    # A song request interrupts the automatic join sound immediately, before search/extraction.
    stop_join_sound(ctx.guild, voice_client)
    await ctx.send(f"أبحث عن **{search}**...")
    try:
        if soundcloud_only:
            await ctx.send(f"أبحث عن **{search}** في ساوند كلاود فقط، بدون البحث في يوتيوب...")
        track = await find_track(
            search,
            status_channel=ctx.channel,
            soundcloud_only=soundcloud_only,
        )
    except ValueError as exc:
        await ctx.send(str(exc))
        return
    except Exception:
        logger.exception("Search crashed")
        await ctx.send("صار خطأ أثناء البحث، جرّب مرة ثانية.")
        return
    track["requester"] = ctx.author.display_name
    queues.setdefault(ctx.guild.id, []).append((track, ctx.channel))
    if voice_client.is_playing() or voice_client.is_paused():
        await ctx.send(f"أُضيفت إلى الطابور: **{track['title']}**")
    else:
        await play_next(ctx.guild)


@bot.command(name="وقف")
@commands.guild_only()
async def pause_song(ctx: commands.Context) -> None:
    voice_client = ctx.voice_client
    if not user_shares_bot_voice_channel(ctx):
        await ctx.send("يجب أن تكون في نفس الروم الصوتي مع البوت.")
    elif voice_client and voice_client.is_playing():
        voice_client.pause()
        await ctx.send("تم إيقاف الأغنية مؤقتًا.")
    else:
        await ctx.send("ما فيه أغنية تعمل حاليًا.")


@bot.command(name="ك", aliases=["كمل"])
@commands.guild_only()
async def resume_song(ctx: commands.Context) -> None:
    if not user_shares_bot_voice_channel(ctx):
        await ctx.send("يجب أن تكون في نفس الروم الصوتي مع البوت.")
    elif ctx.voice_client and ctx.voice_client.is_paused():
        ctx.voice_client.resume()
        await ctx.send("تم استكمال الأغنية.")
    else:
        await ctx.send("ما فيه أغنية متوقفة مؤقتًا.")


@bot.command(name="س", aliases=["سكب"])
@commands.guild_only()
async def skip_song(ctx: commands.Context) -> None:
    if not user_shares_bot_voice_channel(ctx):
        await ctx.send("يجب أن تكون في نفس الروم الصوتي مع البوت.")
    elif ctx.voice_client and (
        ctx.voice_client.is_playing() or ctx.voice_client.is_paused()
    ):
        skipped_guilds.add(ctx.guild.id)
        ctx.voice_client.stop()
        await ctx.send("تم تخطي الأغنية.")
    else:
        await ctx.send("ما فيه أغنية لتخطيها.")


@bot.command(name="كرر")
@commands.guild_only()
async def toggle_repeat(
    ctx: commands.Context, mode: str | None = None
) -> None:
    if not user_shares_bot_voice_channel(ctx):
        await ctx.send("يجب أن تكون في نفس الروم الصوتي مع البوت.")
        return
    guild_id = ctx.guild.id
    if mode and mode.lower() in {"ط", "طابور"}:
        if guild_id in queue_repeat_guilds:
            queue_repeat_guilds.discard(guild_id)
            await ctx.send("تم إيقاف تكرار الطابور.")
        else:
            queue_repeat_guilds.add(guild_id)
            repeat_guilds.discard(guild_id)
            await ctx.send("تم تفعيل تكرار الطابور كاملًا.")
        return
    if guild_id in repeat_guilds:
        repeat_guilds.discard(guild_id)
        await ctx.send("تم إيقاف تكرار الأغنية الحالية.")
    else:
        repeat_guilds.add(guild_id)
        queue_repeat_guilds.discard(guild_id)
        await ctx.send("تم تفعيل تكرار الأغنية الحالية.")


@bot.command(name="طابور")
@commands.guild_only()
async def show_queue(ctx: commands.Context) -> None:
    view = QueueView(ctx.guild.id)
    await ctx.send(embed=view.make_embed(), view=view)


@bot.command(name="اخرج")
@commands.guild_only()
async def leave_voice(ctx: commands.Context) -> None:
    guild_id = ctx.guild.id
    set_target(guild_id, None)
    reconnect_task = voice_reconnect_tasks.pop(guild_id, None)
    if reconnect_task and not reconnect_task.done():
        reconnect_task.cancel()
    if not ctx.voice_client:
        await ctx.send("أنا لست في روم صوتي.")
        return
    queues.pop(guild_id, None)
    now_playing.pop(guild_id, None)
    repeat_guilds.discard(guild_id)
    queue_repeat_guilds.discard(guild_id)
    skipped_guilds.discard(guild_id)
    last_announced.pop(guild_id, None)
    history.pop(guild_id, None)
    await clear_panel(guild_id)
    await ctx.voice_client.disconnect(force=True)
    await ctx.send("خرجت من الروم الصوتي.")


@bot.event
async def on_command_error(
    ctx: commands.Context, error: commands.CommandError
) -> None:
    if isinstance(error, commands.NoPrivateMessage):
        await ctx.send("هذه الأوامر تعمل داخل السيرفر فقط.")
    elif isinstance(error, commands.CommandNotFound):
        return
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("تحتاج صلاحية **إدارة السيرفر (Manage Server)** لاستخدام هذا الأمر.")
    elif isinstance(error, commands.CommandInvokeError):
        logger.error("Command %s failed", ctx.command, exc_info=error.original)
    else:
        logger.warning("Command error: %s", error)


def ensure_single_instance(port: int) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("0.0.0.0", port))
    except OSError:
        raise SystemExit(
            f"المنفذ {port} مشغول: فيه نسخة ثانية من البوت تعمل. "
            "أوقفها أولًا (Stop) ثم شغّل نسخة واحدة فقط."
        )
    finally:
        probe.close()


def keep_alive() -> None:
    app = Flask(__name__)

    @app.route("/")
    def home() -> str:
        return "I'm alive"

    port = int(os.getenv("PORT", "8080"))
    ensure_single_instance(port)
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=port),
        daemon=True,
    ).start()


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN missing")
    if TOKEN != TOKEN.strip():
        raise RuntimeError("DISCORD_TOKEN has leading/trailing whitespace")
    if len(TOKEN) < 50:
        raise RuntimeError("DISCORD_TOKEN looks invalid (too short)")
    # Never log any part of the token; its length is sufficient for diagnostics.
    logger.info("DISCORD_TOKEN present (length=%d)", len(TOKEN))
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("FFmpeg غير موجود.")
    # In Render Web Services, start.sh owns a separate health server so
    # the HTTP port stays open while Discord login is backing off.
    if os.getenv("EXTERNAL_HEALTH_SERVER") != "1":
        keep_alive()
    try:
        bot.run(TOKEN, log_handler=None)
    except discord.errors.HTTPException as exc:
        if exc.status == 429:
            response = getattr(exc, "response", None)
            headers = getattr(response, "headers", {}) or {}
            retry_after = headers.get("Retry-After")
            retry_after_seconds = None
            if retry_after is not None:
                try:
                    retry_after_seconds = max(0.0, float(retry_after))
                except (TypeError, ValueError):
                    logger.warning("Discord returned an unparseable Retry-After header: %r", retry_after)

            scope = headers.get("X-RateLimit-Scope", "unknown")
            global_limit = headers.get("X-RateLimit-Global", "unknown")
            via = headers.get("Via")
            cf_ray = headers.get("CF-Ray", "unavailable")
            server = headers.get("Server", "unavailable")

            if retry_after_seconds is not None:
                logger.critical(
                    "Discord 429 Too Many Requests during login. Retry-After=%.2f seconds (%.2f minutes).",
                    retry_after_seconds,
                    retry_after_seconds / 60,
                )
            else:
                logger.critical(
                    "Discord 429 Too Many Requests during login. No numeric Retry-After header was exposed."
                )

            logger.critical(
                "Discord 429 diagnostics: scope=%s X-RateLimit-Global=%s Via-present=%s CF-Ray=%s Server=%s",
                scope,
                global_limit,
                bool(via),
                cf_ray,
                server,
            )
            if not via:
                logger.critical(
                    "The response has no Via header. discord.py treats this pattern as likely Cloudflare/network-level blocking; "
                    "this is evidence, not proof, of an IP-level restriction."
                )
            elif scope == "global" or global_limit == "true":
                logger.critical(
                    "Discord identifies this as an authenticated global API rate limit. This is generally bot/application-scoped, not proof of an IP ban."
                )
            logger.critical(
                "Automatic login retries are disabled. Keep this container idle and manually restart Render only after reviewing these diagnostics."
            )
            import sys
            sys.exit(75)
        raise