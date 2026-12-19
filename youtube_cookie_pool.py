"""Load and rotate a small pool of YouTube Netscape cookie files safely."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Mapping

MAX_COOKIE_PROFILES = 8


def _valid_netscape_cookie_text(raw: str) -> bool:
    rows = [
        line for line in raw.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    return bool(rows) and any("\t" in row for row in rows)


def load_cookie_profiles(
    data_dir: str,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Materialize YOUTUBE_COOKIES, YOUTUBE_COOKIES_2..8 as private files.

    YT_COOKIES_B64 remains a backwards-compatible alias for profile 1.
    Cookie values are never returned in diagnostics or logs.
    """
    env = os.environ if environ is None else environ
    raw_values: list[tuple[str, str]] = []
    primary = str(env.get("YOUTUBE_COOKIES", "") or "").strip()
    if primary:
        raw_values.append(("1", primary))
    else:
        legacy = str(env.get("YT_COOKIES_B64", "") or "").strip()
        if legacy:
            try:
                raw_values.append(("1", base64.b64decode(legacy, validate=True).decode("utf-8-sig")))
            except (ValueError, UnicodeDecodeError):
                pass

    for index in range(2, MAX_COOKIE_PROFILES + 1):
        value = str(env.get(f"YOUTUBE_COOKIES_{index}", "") or "").strip()
        if value:
            raw_values.append((str(index), value))

    root = Path(data_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return []
    profiles: list[dict[str, str]] = []
    for profile_id, raw in raw_values:
        text = raw.lstrip("\ufeff")
        if not _valid_netscape_cookie_text(text):
            continue
        path = root / f"yt_cookies_{profile_id}.txt"
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            temporary.write_text(text.rstrip() + "\n", encoding="utf-8")
            try:
                os.chmod(temporary, 0o600)
            except OSError:
                pass
            os.replace(temporary, path)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        profiles.append({"id": profile_id, "path": str(path)})
    return profiles


def load_preferred_cookie_id(state_file: str, valid_ids: set[str]) -> str | None:
    try:
        with open(state_file, encoding="utf-8") as handle:
            state = json.load(handle)
        value = str(state.get("preferred_cookie_id", ""))
        return value if value in valid_ids else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def order_cookie_profiles(
    profiles: list[dict[str, str]],
    preferred_id: str | None = None,
) -> list[dict[str, str]]:
    """Return preferred profile first, preserving configured order for the rest."""
    return sorted(
        profiles,
        key=lambda profile: 0 if profile.get("id") == preferred_id else 1,
    )


def save_preferred_cookie_id(state_file: str, profile_id: str) -> None:
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(
            json.dumps({"preferred_cookie_id": str(profile_id)}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
