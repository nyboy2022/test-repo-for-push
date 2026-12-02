"""Backfill recent messages from one configured Discord channel to its webhook."""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

import delivery_record
from delivery_record import DeliveredIndex, snowflake_at
from discord_forwarder import is_valid_webhook_url, limit_embeds, message_content, message_link, lead_line, message_sources, reply_info, safe_username, split_content, webhook_id
from redaction import redact

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SENT_PATH = BASE_DIR / "backfill_sent.json"
API_ROOT = "https://discord.com/api/v9"
MAX_RATE_LIMIT_RETRIES = 8


class ChannelUnavailable(RuntimeError):
    """The account cannot read this channel, as opposed to a temporary failure."""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def clean_embed(source: dict[str, Any]) -> dict[str, Any]:
    embed: dict[str, Any] = {}
    for key, limit in (("title", 256), ("description", 4096)):
        if source.get(key): embed[key] = str(source[key])[:limit]
    for key in ("url", "color", "timestamp"):
        if source.get(key) is not None:
            embed[key] = source[key]
    for key, fields in {
        "author": ("name", "url", "icon_url"),
        "footer": ("text", "icon_url"),
        "image": ("url",),
        "thumbnail": ("url",),
    }.items():
        value = source.get(key)
        if isinstance(value, dict):
            cleaned = {name: value[name] for name in fields if value.get(name) is not None}
            if cleaned:
                embed[key] = cleaned
    output_fields = []
    for field in (source.get("fields") or [])[:25]:
        if isinstance(field, dict):
            output_fields.append({"name": str(field.get("name") or "​")[:256], "value": str(field.get("value") or "​")[:1024], "inline": bool(field.get("inline", False))})
    if output_fields:
        embed["fields"] = output_fields
    return embed


def avatar_url(author: dict[str, Any]) -> str | None:
    user_id, avatar = str(author.get("id") or ""), str(author.get("avatar") or "")
    if not user_id or not avatar:
        return None
    extension = "gif" if avatar.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.{extension}?size=128"


def webhook_wait_url(url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True)); query["wait"] = "true"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _retry_delay(response: requests.Response) -> float:
    try: return max(.25, min(float(response.json().get("retry_after", 1)), 30))
    except (ValueError, AttributeError, TypeError): return 1.0


def post_with_retry(session: requests.Session, url: str, payload: dict[str, Any], retries: int = 5) -> dict[str, Any]:
    """Returns the created message when the URL asks for it (wait=true), otherwise {}."""
    for attempt in range(retries + 1):
        try:
            response = session.post(url, json=payload, timeout=(5, 20))
        except requests.RequestException as exc:
            if attempt == retries: raise RuntimeError(f"Webhook request failed: {type(exc).__name__}") from None
            time.sleep(min(2 ** attempt, 15)); continue
        if response.status_code == 429:
            time.sleep(_retry_delay(response)); continue
        if response.status_code >= 500 and attempt < retries:
            time.sleep(min(2 ** attempt, 15)); continue
        if 200 <= response.status_code < 300:
            try:
                created = response.json()
                return created if isinstance(created, dict) else {}
            except (ValueError, AttributeError):
                return {}
        raise RuntimeError(f"Webhook returned HTTP {response.status_code}")
    raise RuntimeError("Webhook retry limit exceeded")


def get_with_rate_limit(session: requests.Session, url: str, **kwargs: Any) -> requests.Response:
    """Wait out HTTP 429 so rate limiting is never mistaken for a missing channel."""
    for _ in range(MAX_RATE_LIMIT_RETRIES):
        response = session.get(url, timeout=(5, 20), **kwargs)
        if response.status_code != 429:
            return response
        time.sleep(_retry_delay(response))
    raise RuntimeError("Discord API rate limit retries exhausted")


def fetch_recent(session: requests.Session, channel_id: str, cutoff: datetime) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []; before: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 100}
        if before: params["before"] = before
        response = get_with_rate_limit(session, f"{API_ROOT}/channels/{channel_id}/messages", params=params)
        if response.status_code in {403, 404}:
            raise ChannelUnavailable(f"HTTP {response.status_code}")
        if response.status_code != 200:
            raise RuntimeError(f"Discord history API returned HTTP {response.status_code}")
        page = response.json()
        if not isinstance(page, list) or not page: break
        messages.extend(item for item in page if parse_time(item["timestamp"]) >= cutoff)
        oldest = parse_time(page[-1]["timestamp"]); before = str(page[-1]["id"])
        if len(page) < 100 or oldest < cutoff: break
    messages.sort(key=lambda item: parse_time(item["timestamp"]))
    return messages


def should_forward(message: dict[str, Any], rule: dict[str, Any], options: dict[str, Any], own_user_id: str, destinations: set[str]) -> bool:
    """The same filters the live forwarder applies."""
    author = message.get("author") or {}
    if str(author.get("id")) == own_user_id: return False
    source_webhook = str(message.get("webhook_id") or "")
    if source_webhook in destinations: return False
    allow_automated = bool(rule.get("allow_automated", False))
    if source_webhook and not allow_automated: return False
    if bool(options.get("ignore_bots", True)) and author.get("bot") and not allow_automated: return False
    return True


def destination_ids(config: dict[str, Any]) -> set[str]:
    return {webhook_id(str(item.get("webhook_url") or "")) for item in config.get("forward_rules", [])} - {""}


def own_user_id(session: requests.Session) -> str:
    response = get_with_rate_limit(session, f"{API_ROOT}/users/@me")
    if response.status_code != 200: raise RuntimeError(f"Discord user API returned HTTP {response.status_code}")
    return str(response.json().get("id") or "")


def payloads_for(message: dict[str, Any], quote: str = "") -> list[dict[str, Any]]:
    author = message.get("author") or {}; display_name = author.get("global_name") or author.get("username") or "Discord"
    original_time = parse_time(message["timestamp"]).astimezone().strftime("%m-%d %H:%M")
    username = safe_username(f"[历史 {original_time}] {display_name}")
    content = "\n".join(part for part in (quote, message_content(message)) if part)
    parts = split_content(content); embeds = [clean_embed(item) for source in message_sources(message) for item in (source.get("embeds") or [])][:10]
    embeds = limit_embeds([item for item in embeds if item])
    if not parts: parts = ["" if embeds else "*(无文字)*"]
    result = []
    for index, part in enumerate(parts):
        payload: dict[str, Any] = {"username": username, "content": part, "allowed_mentions": {"parse": []}}
        avatar = avatar_url(author)
        if avatar: payload["avatar_url"] = avatar
        if index == 0 and embeds: payload["embeds"] = embeds
        result.append(payload)
    return result


class SentLog:
    """Remembers what was backfilled, per destination, so running a backfill twice sends nothing twice."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or SENT_PATH
        try: self.data = {key: set(value) for key, value in json.loads(self.path.read_text(encoding="utf-8")).items()}
        except (OSError, ValueError, AttributeError, TypeError): self.data = {}

    def has(self, hook_id: str, message_id: str) -> bool:
        return message_id in self.data.get(hook_id, set())

    def add(self, hook_id: str, message_id: str) -> None:
        self.data.setdefault(hook_id, set()).add(message_id)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({key: sorted(value) for key, value in self.data.items()}), encoding="utf-8")
        temporary.replace(self.path)


def find_rule(config: dict[str, Any], source_id: str, account_id: str | None) -> dict[str, Any]:
    rules = [item for item in config.get("forward_rules", []) if str(item.get("channel_id")) == source_id]
    if account_id: rules = [item for item in rules if str(item.get("account_id")) == account_id]
    if not rules: raise RuntimeError("No forwarding rule for this ID")
    if len(rules) > 1: raise RuntimeError("Several accounts have a rule for this ID; choose one with --account")
    return rules[0]


def account_token(config: dict[str, Any], rule: dict[str, Any]) -> str:
    accounts = config.get("accounts") or []
    account_id = str(rule.get("account_id") or (accounts[0].get("id") if accounts else "default"))
    account = next((item for item in accounts if str(item.get("id")) == account_id), None)
    return str((account or {}).get("user_token") or config.get("user_token") or "").strip()


CATEGORY_TYPE = 4
CATEGORY_CHILD_TYPES = {0, 5}
MAX_FETCH_PER_CHANNEL = 5000


@dataclass
class BackfillPlan:
    """What a backfill would send. Holds the webhook URL, so never return it to a browser as is."""
    rule: dict[str, Any]
    webhook_url: str
    hook_id: str
    source_id: str
    is_category: bool
    since: datetime
    channels: list[dict[str, Any]] = field(default_factory=list)
    messages: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    skipped: int = 0
    truncated: bool = False

    def summary(self) -> dict[str, Any]:
        times = [parse_time(message["timestamp"]) for _, message in self.messages]
        return {"source_id": self.source_id, "is_category": self.is_category, "webhook_id": self.hook_id, "since": self.since.isoformat(),
                "pending": len(self.messages), "skipped": self.skipped, "truncated": self.truncated,
                "first_at": min(times).isoformat() if times else None, "last_at": max(times).isoformat() if times else None,
                "channels": [{key: item.get(key) for key in ("id", "name", "pending", "skipped", "error")} for item in self.channels]}


def fetch_after(session: requests.Session, channel_id: str, after_id: int, cap: int = MAX_FETCH_PER_CHANNEL) -> tuple[list[dict[str, Any]], bool]:
    """Messages newer than after_id, oldest first. The flag says the cap cut the list short."""
    messages: list[dict[str, Any]] = []; cursor = after_id
    while True:
        response = get_with_rate_limit(session, f"{API_ROOT}/channels/{channel_id}/messages", params={"limit": 100, "after": str(cursor)})
        if response.status_code in {403, 404}:
            raise ChannelUnavailable(f"HTTP {response.status_code}")
        if response.status_code != 200:
            raise RuntimeError(f"Discord history API returned HTTP {response.status_code}")
        page = response.json()
        if not isinstance(page, list) or not page: break
        messages.extend(page); cursor = max(int(item["id"]) for item in page)
        if len(messages) >= cap: messages.sort(key=lambda item: int(item["id"])); return messages[:cap], True
        if len(page) < 100: break
    messages.sort(key=lambda item: int(item["id"]))
    return messages, False


def source_channels(session: requests.Session, source_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """A category stands for its text and announcement channels; anything else is itself."""
    response = get_with_rate_limit(session, f"{API_ROOT}/channels/{source_id}")
    if response.status_code in {403, 404}: raise ChannelUnavailable(f"HTTP {response.status_code}")
    if response.status_code != 200: raise RuntimeError(f"Discord channel API returned HTTP {response.status_code}")
    info = response.json()
    if int(info.get("type", -1)) != CATEGORY_TYPE:
        return False, [{"id": str(info.get("id") or source_id), "name": str(info.get("name") or "")}]
    listing = get_with_rate_limit(session, f"{API_ROOT}/guilds/{info.get('guild_id')}/channels")
    if listing.status_code != 200: raise RuntimeError(f"Guild channels API returned HTTP {listing.status_code}")
    children = [item for item in listing.json() if str(item.get("parent_id") or "") == str(source_id) and int(item.get("type", -1)) in CATEGORY_CHILD_TYPES]
    children.sort(key=lambda item: (int(item.get("position", 0)), str(item.get("id"))))
    return True, [{"id": str(item["id"]), "name": str(item.get("name") or "")} for item in children]


def source_session(token: str) -> requests.Session:
    session = requests.Session(); session.headers.update({"Authorization": token, "User-Agent": "Mozilla/5.0"}); return session


def plan_backfill(config: dict[str, Any], account_id: str | None, source_id: str, since: datetime, *, session: requests.Session | None = None,
                  sent: SentLog | None = None, delivered: DeliveredIndex | None = None, force: bool = False, max_messages: int | None = None,
                  keep: Callable[[dict[str, Any]], bool] | None = None) -> BackfillPlan:
    """Read-only: work out which messages since `since` still need to reach the rule's webhook."""
    rule = find_rule(config, str(source_id), account_id)
    webhook_url = str(rule.get("webhook_url") or "")
    if not is_valid_webhook_url(webhook_url): raise RuntimeError("Configured webhook is invalid")
    own_session = session is None
    if own_session:
        token = account_token(config, rule)
        if not token: raise RuntimeError("User Token is missing")
        session = source_session(token)
    assert session is not None
    sent = sent or SentLog(); delivered = delivered or DeliveredIndex.load()
    plan = BackfillPlan(rule=rule, webhook_url=webhook_url, hook_id=webhook_id(webhook_url), source_id=str(source_id), is_category=False, since=since)
    try:
        plan.is_category, channels = source_channels(session, str(source_id))
        me = own_user_id(session); destinations = destination_ids(config); options = config.get("options") or {}
        after = snowflake_at(since) - 1
        for channel in channels:
            entry = {**channel, "pending": 0, "skipped": 0, "error": None}; plan.channels.append(entry)
            try:
                messages, cut = fetch_after(session, channel["id"], after)
            except ChannelUnavailable as exc:
                entry["error"] = f"无法读取（{exc}）"; continue
            plan.truncated |= cut
            for message in messages:
                if not should_forward(message, rule, options, me, destinations) or (keep and not keep(message)): continue
                if not force and (sent.has(plan.hook_id, str(message["id"])) or delivered.delivered(plan.hook_id, channel["id"], str(message["id"]))):
                    entry["skipped"] += 1; plan.skipped += 1; continue
                entry["pending"] += 1; plan.messages.append((channel, message))
    finally:
        if own_session: session.close()
    plan.messages.sort(key=lambda pair: int(pair[1]["id"]))
    if max_messages is not None and len(plan.messages) > max_messages:
        plan.messages = plan.messages[:max_messages]; plan.truncated = True
    return plan


def webhook_details(session: requests.Session, webhook_url: str) -> dict[str, str]:
    """GET only reads the webhook's guild and channel, for links to earlier copies."""
    try:
        response = session.get(webhook_url, timeout=(5, 10))
        if response.status_code == 200:
            data = response.json(); return {"guild_id": str(data.get("guild_id") or ""), "channel_id": str(data.get("channel_id") or "")}
    except (requests.RequestException, ValueError, AttributeError):
        pass
    return {}


def send_backfill(plan: BackfillPlan, progress: Callable[[int, int, str], None] | None = None, cancelled: Callable[[], bool] | None = None,
                  session: requests.Session | None = None, sent: SentLog | None = None) -> int:
    """Send the plan oldest first. Returns how many messages were sent; raises on a webhook failure."""
    sent = sent or SentLog(); destination = session or requests.Session(); url = webhook_wait_url(plan.webhook_url); done = 0
    try: delivery_record.load_targets()
    except OSError: pass
    hook_info: dict[str, str] | None = None
    try:
        for channel, message in plan.messages:
            if cancelled and cancelled(): break
            link = None
            reply = reply_info(message)
            if reply:
                target = delivery_record.find_target(plan.hook_id, reply.source_id)
                if target and hook_info is None: hook_info = webhook_details(destination, plan.webhook_url)
                link = message_link((hook_info or {}).get("guild_id"), (hook_info or {}).get("channel_id"), target)
            quote = lead_line(reply, link, bool(plan.rule.get("mark_reply", False)))
            target_id = None
            for index, payload in enumerate(payloads_for(message, quote)):
                if plan.is_category: payload["username"] = safe_username(f"[#{channel.get('name') or channel['id']}] {payload['username']}")
                created = post_with_retry(destination, url, payload)
                if index == 0: target_id = created.get("id")
            sent.add(plan.hook_id, str(message["id"])); done += 1
            try: delivery_record.record(plan.hook_id, channel["id"], message["id"], target_id=target_id)
            except OSError: pass
            if progress: progress(done, len(plan.messages), str(message["id"]))
    finally:
        if session is None: destination.close()
    return done


def run_cli(description: str) -> int:
    parser = argparse.ArgumentParser(description=description); parser.add_argument("source_id", help="channel or category ID from a forwarding rule"); parser.add_argument("--days", type=float, default=4); parser.add_argument("--limit", type=int); parser.add_argument("--snapshots-only", action="store_true"); parser.add_argument("--dry-run", action="store_true"); parser.add_argument("--account"); parser.add_argument("--force", action="store_true", help="send messages again even if already delivered")
    args = parser.parse_args(); config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    plan = plan_backfill(config, args.account, args.source_id, since, force=args.force, keep=(lambda item: bool(item.get("message_snapshots"))) if args.snapshots_only else None)
    if args.limit is not None: plan.messages = plan.messages[-max(args.limit, 0):]
    for channel in plan.channels if plan.is_category else []:
        print(f"channel_id={channel['id']} name={channel['name']!r} messages={channel['pending']} skipped={channel['skipped']}" + (f" error={channel['error']}" if channel["error"] else ""))
    print(f"messages={len(plan.messages)} already_delivered={plan.skipped} since_utc={since:%Y-%m-%dT%H:%M:%SZ}" + (" truncated=yes" if plan.truncated else ""))
    if args.dry_run: return 0
    done = send_backfill(plan, progress=lambda index, total, message_id: print(f"forwarded={index}/{total} source_id={message_id}"))
    print(f"complete={done}"); return 0


def run_safely(function: Callable[[], int]) -> int:
    """Print failures without a traceback, which could carry a webhook URL."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        return function()
    except (RuntimeError, OSError, ValueError, requests.RequestException) as exc:
        print(redact(f"failed: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1


def main() -> int:
    return run_cli("Backfill a configured channel (or category) to its webhook, skipping messages already delivered.")


if __name__ == "__main__": raise SystemExit(run_safely(main))
