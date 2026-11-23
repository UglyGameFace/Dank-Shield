from __future__ import annotations

"""One-tap staff message presets derived from a server's own rules.

Rules source (fallback order, resolved at picker-open time — no DB schema):
1. guild config ``rules_channel_id`` / ``rule_channel_id`` /
   ``rules_text_channel_id`` (same keys Basic Verify uses,
   verification_new/basic_verify.py:254),
2. Discord-native ``guild.rules_channel`` (Community servers),
3. a text channel whose name contains "rules"/"rule".

Recent messages (content + embed text) from that channel are parsed into
individual rules. If nothing usable is found — no channel, no permission,
empty/malformed text — the generic category presets below are used, so any
server owner gets working presets. Nothing here is specific to one server.
"""

import re
import time
from dataclasses import dataclass
from typing import Any, Optional

MAX_PRESETS = 25  # Discord select-option limit
MAX_RULES = 23  # leaves room for 2 escalation presets alongside rules
MAX_RULE_TEXT = 500
_CACHE_TTL_SECONDS = 300.0
_HISTORY_LIMIT = 25

_cache: dict[int, tuple[float, str]] = {}


@dataclass(frozen=True)
class MessagePreset:
    key: str
    label: str
    rule_number: Optional[int]
    rule_text: str
    guidance: str = ""

    @property
    def short_title(self) -> str:
        return self.label


GENERIC_PRESETS: tuple[MessagePreset, ...] = (
    MessagePreset("generic_warning", "General warning", None, "Please follow the server rules.", "Consider this a friendly warning — next time may be a timeout."),
    MessagePreset("spam", "Spam / flooding / caps", None, "No spamming, flooding chat, or excessive caps.", "Please slow it down and keep it to one message at a time."),
    MessagePreset("harassment", "Harassment / drama", None, "No harassment, personal attacks, or stirring up drama.", "Take disagreements to DMs or drop it — continuing may be a timeout or kick."),
    MessagePreset("hate_speech", "Hate speech / slurs", None, "No hate speech, slurs, or discriminatory language — zero tolerance.", "That message was removed; doing it again may be an instant ban."),
    MessagePreset("nsfw_channel", "NSFW / sexual talk / wrong channel", None, "No explicit sexual talk in public chat — including talking about masturbating or your own sexual activity, describing sexual acts, fetish/kink talk, or sexual stories/comments aimed at members — and no soliciting nudes or hookups. NSFW photos, GIFs, links and audio belong only in NSFW channels, and no sex talk in voice.", "Please keep public chat clean and check channel descriptions before posting."),
    MessagePreset("self_promo", "Self-promo / advertising", None, "No self-promotion, server invites, or advertising without staff permission.", "Ask a staff member first next time, or it will be treated as spam."),
    MessagePreset("selling", "Selling / sourcing / illegal activity", None, "No buying, selling, sourcing, or trading anything illegal.", "This keeps the whole server safe; doing it again may be a ban."),
    MessagePreset("age", "Age requirement", None, "Members must meet this server's age requirement.", "If you do not meet it, staff have to remove you — no exceptions."),
    MessagePreset("voice", "Voice chat behaviour", None, "In voice: no ear-rape, soundboard spam, or talking over everyone.", "Keep it chill in voice or staff may move or timeout you."),
    MessagePreset("respect_staff", "Respect staff decisions", None, "When staff ask you to stop, that is the decision.", "If you want to appeal, do it calmly through staff channels instead of arguing in chat."),
    MessagePreset("final_warning", "Final warning / timeout", None, "You have been warned before and the behaviour is continuing.", "This is your final warning — the next infraction may be a kick or ban."),
    MessagePreset("kick_ban", "Kick / ban notice", None, "Repeated rule-breaking after warnings.", "You are being removed from the server; contact staff if you believe this was a mistake."),
)

_ESCALATION_KEYS = ("generic_warning", "final_warning")

_MENTION_RE = re.compile(r"<@[!&]?\d+>|<#\d+>")
_NUMBERED_RE = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*)?(?:rule\s*)?(\d{1,2})(?:\*\*)?\s*[.)\]:\-–]\s*(?:\*\*)?\s*(.+)$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*[-•*▪▸]\s+(.+)$")
_HEADER_RE = re.compile(r"^\s*(#{1,6}\s*)?(server rules|rules|📜|please read|welcome to)\b", re.IGNORECASE)


def sanitize_mentions(text: str) -> str:
    """Neutralise anything that could ping when re-sent in a DM."""
    out = _MENTION_RE.sub("@mention", str(text or ""))
    out = out.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    return out


def _clean_line(raw: str) -> str:
    text = sanitize_mentions(raw).strip()
    text = re.sub(r"\*\*|__|`", "", text).strip()
    return re.sub(r"\s+", " ", text)


def _title_for(text: str, number: Optional[int]) -> str:
    head = re.split(r"[:—–-]\s|\.\s", text, maxsplit=1)[0].strip()
    title = head if 3 <= len(head) <= 60 else text[:60].rstrip()
    prefix = f"Rule {number}: " if number else ""
    return (prefix + title)[:100]


def parse_rules_text(text: str) -> list[MessagePreset]:
    """Parse numbered, bulleted, or plain-line rule lists. Defensive: any
    malformed/empty input returns []."""
    if not text or not str(text).strip():
        return []
    structured: list[tuple[Optional[int], str]] = []
    plain: list[str] = []
    for raw in str(text).splitlines():
        line = _clean_line(raw)
        if not line or len(line) < 3 or set(line) <= set("-=*_~ "):
            continue
        m = _NUMBERED_RE.match(line)
        if m:
            structured.append((int(m.group(1)), m.group(2).strip()))
            continue
        b = _BULLET_RE.match(line)
        if b:
            structured.append((None, b.group(1).strip()))
            continue
        if _HEADER_RE.match(line) and len(line) < 60:
            continue
        plain.append(line)
    items = structured if structured else [(None, line) for line in plain if len(line) >= 10]
    presets: list[MessagePreset] = []
    for idx, (number, rule_text) in enumerate(items[:MAX_RULES], start=1):
        clean = rule_text[:MAX_RULE_TEXT].rstrip()
        if len(clean) < 3:
            continue
        n = number if number is not None else idx
        presets.append(MessagePreset(
            key=f"rule_{n}_{idx}", label=_title_for(clean, n),
            rule_number=n, rule_text=clean,
            guidance="Please follow this rule going forward — continuing may lead to a timeout, kick, or ban.",
        ))
    return presets


def build_presets(rules_text: str, *, server_name: str = "") -> list[MessagePreset]:
    """Rule-derived presets (+2 escalations) or the generic set on fallback."""
    _ = server_name
    parsed = parse_rules_text(rules_text)
    if not parsed:
        return list(GENERIC_PRESETS)[:MAX_PRESETS]
    by_key = {p.key: p for p in GENERIC_PRESETS}
    out = parsed[:MAX_RULES]
    for key in _ESCALATION_KEYS:
        if len(out) >= MAX_PRESETS:
            break
        out.append(by_key[key])
    return out[:MAX_PRESETS]


def render_preset(preset: MessagePreset, *, server_name: str, member_name: str = "") -> str:
    server = sanitize_mentions(server_name or "the server").strip() or "the server"
    who = f"Hi {sanitize_mentions(member_name)}, " if member_name else "Hi, "
    cite = f"Rule {preset.rule_number}" if preset.rule_number else preset.label
    text = (
        f"{who}a message from the staff team at **{server}**.\n\n"
        f"**{cite}:** {preset.rule_text}\n\n"
        f"{preset.guidance}\n\n"
        "If you think this was sent by mistake, reply here and staff will take a look. Thanks for understanding."
    )
    return sanitize_mentions(text)[:1500]


# --- runtime rules-channel resolution / fetch (never raises) ---

def _cfg_channel_id(cfg: Any, *keys: str) -> int:
    for key in keys:
        try:
            value = getattr(cfg, key, None)
            if value is None and hasattr(cfg, "get"):
                value = cfg.get(key)
            if value is None and isinstance(cfg, dict):
                value = cfg.get(key)
            if value:
                return int(str(value))
        except Exception:
            continue
    return 0


def resolve_rules_channel(guild: Any, cfg: Any = None) -> Optional[Any]:
    import discord  # local, matches surrounding modules' style

    cid = _cfg_channel_id(cfg, "rules_channel_id", "rule_channel_id", "rules_text_channel_id")
    if cid:
        ch = guild.get_channel(cid) if hasattr(guild, "get_channel") else None
        if isinstance(ch, discord.TextChannel):
            return ch
    native = getattr(guild, "rules_channel", None)
    if isinstance(native, discord.TextChannel):
        return native
    for ch in list(getattr(guild, "text_channels", []) or []):
        if isinstance(ch, discord.TextChannel) and "rule" in str(getattr(ch, "name", "")).lower().replace("_", "-"):
            return ch
    return None


async def fetch_rules_text(guild: Any, cfg: Any = None) -> str:
    channel = resolve_rules_channel(guild, cfg)
    if channel is None:
        return ""
    now = time.monotonic()
    hit = _cache.get(int(channel.id))
    if hit and now - hit[0] < _CACHE_TTL_SECONDS:
        return hit[1]
    parts: list[str] = []
    try:
        messages = []
        async for msg in channel.history(limit=_HISTORY_LIMIT, oldest_first=True):
            messages.append(msg)
        for msg in messages:
            if str(getattr(msg, "content", "") or "").strip():
                parts.append(str(msg.content))
            for emb in list(getattr(msg, "embeds", []) or []):
                for piece in (getattr(emb, "title", None), getattr(emb, "description", None)):
                    if piece:
                        parts.append(str(piece))
                for field in list(getattr(emb, "fields", []) or []):
                    parts.append(f"{getattr(field, 'name', '')}: {getattr(field, 'value', '')}")
    except Exception:
        return ""
    text = "\n".join(parts)[:20000]
    _cache[int(channel.id)] = (now, text)
    return text


__all__ = ["GENERIC_PRESETS", "MAX_PRESETS", "MessagePreset", "build_presets", "fetch_rules_text", "parse_rules_text", "render_preset", "resolve_rules_channel", "sanitize_mentions"]
