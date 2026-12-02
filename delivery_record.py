"""Which source messages already reached which webhook, so a backfill never sends them twice.

The live forwarder appends one line per delivered message; backfills read it. Lines hold only
numeric IDs (webhook ID, channel ID, message ID), never the webhook secret.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

BASE_DIR = Path(__file__).resolve().parent
DELIVERED_PATH = BASE_DIR / "delivered.log"
DISCORD_EPOCH_MS = 1420070400000
RETENTION_DAYS = 60
# webhook ID, source channel, source message, and (when known) the copy's message ID in the destination.
_LINE = re.compile(r"^(\d+) (\d+) (\d+)(?: (\d+))?$")
# Lines the forwarder logged before delivered.log existed; they carry no webhook ID.
_LOG_LINE = re.compile(r"转发成功 channel=(\d+) message=(\d+)")
_lock = threading.Lock()


def snowflake_time(snowflake: int | str) -> datetime:
    return datetime.fromtimestamp(((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000, tz=timezone.utc)


def snowflake_at(moment: datetime) -> int:
    """The smallest message ID Discord could give a message created at this moment."""
    return max(0, int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22


_targets: dict[tuple[str, str], str] = {}


def record(hook_id: str, channel_id: int | str, message_id: int | str, path: Path | None = None, target_id: int | str | None = None) -> None:
    """Append one delivery. Raises OSError; the caller decides how loudly to complain."""
    if not hook_id: return
    if target_id: _targets[(str(hook_id), str(message_id))] = str(target_id)
    with _lock, (path or DELIVERED_PATH).open("a", encoding="utf-8") as handle:
        handle.write(f"{hook_id} {channel_id} {message_id}" + (f" {target_id}" if target_id else "") + "\n")


def find_target(hook_id: str, message_id: int | str) -> str | None:
    """The destination copy of a source message, so a reply can link to it."""
    return _targets.get((str(hook_id), str(message_id)))


def load_targets(path: Path | None = None) -> int:
    """Remember destination copies across restarts. Returns how many are known."""
    try: lines = (path or DELIVERED_PATH).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError: return len(_targets)
    for line in lines:
        match = _LINE.match(line)
        if match and match.group(4): _targets[(match.group(1), match.group(3))] = match.group(4)
    return len(_targets)


def trim(path: Path | None = None, days: int = RETENTION_DAYS, now: float | None = None) -> int:
    """Drop entries older than the retention window. Returns how many lines were kept."""
    target = path or DELIVERED_PATH
    try: lines = target.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError: return 0
    cutoff = snowflake_at(datetime.fromtimestamp((now or time.time()) - days * 86400, tz=timezone.utc))
    kept = [line for line in lines if (match := _LINE.match(line)) and int(match.group(3)) >= cutoff]
    if len(kept) != len(lines):
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        temporary.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8"); temporary.replace(target)
    return len(kept)


class DeliveredIndex:
    """Everything known to be delivered: delivered.log plus older forwarder.log lines."""

    def __init__(self, by_hook: dict[str, set[str]] | None = None, by_channel: dict[str, set[str]] | None = None) -> None:
        self.by_hook = by_hook or {}; self.by_channel = by_channel or {}

    @classmethod
    def load(cls, delivered_path: Path | None = None, log_paths: Iterable[Path] | None = None) -> "DeliveredIndex":
        index = cls()
        try:
            for line in (delivered_path or DELIVERED_PATH).read_text(encoding="utf-8").splitlines():
                match = _LINE.match(line)
                if match:
                    index.by_hook.setdefault(match.group(1), set()).add(match.group(3))
                    index.by_channel.setdefault(match.group(2), set()).add(match.group(3))
        except FileNotFoundError:
            pass
        for log_path in (log_paths if log_paths is not None else sorted(BASE_DIR.glob("forwarder.log*"))):
            try:
                with Path(log_path).open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        if "转发成功" in line and (match := _LOG_LINE.search(line)):
                            index.by_channel.setdefault(match.group(1), set()).add(match.group(2))
            except OSError:
                continue
        return index

    def delivered(self, hook_id: str, channel_id: str, message_id: str) -> bool:
        """A forwarder.log line has no webhook ID, so a match on the source channel counts too."""
        return message_id in self.by_hook.get(hook_id, set()) or message_id in self.by_channel.get(channel_id, set())

    def last_delivered(self, channel_ids: Iterable[str]) -> datetime | None:
        latest = max((int(item) for channel in channel_ids for item in self.by_channel.get(str(channel), ())), default=0)
        return snowflake_time(latest) if latest else None
