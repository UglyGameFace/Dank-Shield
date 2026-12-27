from __future__ import annotations

"""Verify that sensitive audit actions attributed to Dank Shield originated here.

The Discord audit log cannot distinguish a legitimate request from this running
process from a request made elsewhere using the same bot identity. This runtime
adds a short-lived, one-time nonce to locally issued audit-sensitive mutations.
A protected audit event attributed to Dank Shield is trusted only when that nonce
is still pending and its action/guild/target evidence matches.
"""

import contextvars
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping, Optional
from urllib.parse import unquote, urlparse

import discord

from . import anti_nuke
from . import anti_nuke_external_provenance as external_provenance

_INSTALL_FLAG = "_dank_antinuke_self_action_runtime_installed"
_HTTP_PATCH_FLAG = "_dank_antinuke_self_action_http_patched"
_WEBHOOK_PATCH_FLAG = "_dank_antinuke_self_action_webhook_patched"
_AUTH_TTL_SECONDS = 120.0
# A nonce that was genuinely minted here stays recognizable for a while
# after it leaves _PENDING (consumed, cancelled, or pruned). Audit entries
# can be replayed by the gateway, arrive after the pending TTL, or belong
# to a request that was cancelled locally after Discord already received
# it; without this ledger those genuine markers look exactly like forged
# ones and trigger a false self-ejection.
_SPENT_TTL_SECONDS = 300.0
_SPENT_MAX_ENTRIES = 4096
_SIDE_EFFECT_TTL_SECONDS = 15.0
_PROVENANCE_AMBIGUITY_SECONDS = 30.0
_REASON_BASE_LIMIT = 380
_MARKER_RE = re.compile(r"\[DSA:([0-9a-f]{24})\]", re.IGNORECASE)
# A truncated or malformed reserved marker is still *present*, not reasonless.
_MARKER_PREFIX_RE = re.compile(r"\[DSA:", re.IGNORECASE)
_API_PREFIX_RE = re.compile(r"^/api/v\d+")
_BOT_REMOVAL_REASON_PREFIXES = (
    "dank shield antinuke rollback: unauthorized bot addition",
    "dank shield antinuke: fast known-hostile bot re-add block",
    "dank shield antinuke: previously confirmed hostile bot re-added",
)

_PROTECTED_ACTIONS = frozenset(
    {
        "guild_update",
        "channel_create", "channel_update", "channel_delete",
        "overwrite_create", "overwrite_update", "overwrite_delete",
        "role_create", "role_update", "role_delete",
        "member_role_update", "member_update",
        "ban", "unban", "kick", "member_prune",
        "invite_create", "invite_delete",
        "webhook_create", "webhook_update", "webhook_delete",
        "emoji_create", "emoji_update", "emoji_delete",
        "sticker_create", "sticker_update", "sticker_delete",
        "integration_delete",
        "stage_instance_create", "stage_instance_update", "stage_instance_delete",
        "scheduled_event_create", "scheduled_event_update", "scheduled_event_delete",
        "thread_create", "thread_update", "thread_delete",
        "app_command_permission_update",
        "soundboard_sound_create", "soundboard_sound_update", "soundboard_sound_delete",
        "automod_rule_create", "automod_rule_update", "automod_rule_delete",
        "message_delete", "message_bulk_delete",
    }
)

# Every protected audit action must be classified. "local" means this process has
# an instrumented outbound path capable of producing the action. "external-only"
# means the current product has no legitimate local mutation path for it. Runtime
# extensions update these sets alongside their route patches.
_LOCAL_PROVENANCE_ACTIONS: set[str] = set(_PROTECTED_ACTIONS)
_EXTERNAL_ONLY_PROTECTED_ACTIONS: set[str] = set()


def _register_local_provenance_actions(actions: Iterable[str]) -> None:
    for raw in actions:
        action = str(raw or "").strip().lower()
        if not action:
            continue
        _LOCAL_PROVENANCE_ACTIONS.add(action)
        _EXTERNAL_ONLY_PROTECTED_ACTIONS.discard(action)


def _register_external_only_protected_actions(actions: Iterable[str]) -> None:
    for raw in actions:
        action = str(raw or "").strip().lower()
        if not action:
            continue
        if action not in _LOCAL_PROVENANCE_ACTIONS:
            _EXTERNAL_ONLY_PROTECTED_ACTIONS.add(action)


def _provenance_contract(action_name: str) -> str:
    action = str(action_name or "").strip().lower()
    if action in _LOCAL_PROVENANCE_ACTIONS:
        return "local"
    if action in _EXTERNAL_ONLY_PROTECTED_ACTIONS:
        return "external-only"
    return "unclassified"


@dataclass(frozen=True)
class _RequestSpec:
    actions: frozenset[str]
    guild_id: int = 0
    target_key: str = ""


@dataclass
class _Authorization:
    nonce: str
    actions: frozenset[str]
    guild_id: int
    target_key: str
    created_at: float
    completed_at: Optional[float] = None
    # Real-user detection: the user who initiated this action, when known
    # (interaction / panel / dashboard session). 0/"" means "this process,
    # initiator not recorded" — the pre-existing behavior.
    actor_id: int = 0
    source: str = ""
    job_id: str = ""
    # Spent-ledger bookkeeping: set when the authorization leaves _PENDING.
    spent_at: Optional[float] = None
    spent_reason: str = ""


# The initiating user for protected actions issued by the current task.
# Entry points that know the real user (dashboard queued handlers, the
# interaction observer) set this around the work they perform; _authorize
# stamps it onto every authorization minted inside that scope.
_ACTOR_CONTEXT: contextvars.ContextVar[Optional[tuple[int, str, str]]] = (
    contextvars.ContextVar("dank_antinuke_action_actor", default=None)
)


def set_action_actor(
    actor_id: int,
    source: str = "",
    job_id: str = "",
) -> contextvars.Token:
    """Record the initiating user for protected actions in this scope."""

    return _ACTOR_CONTEXT.set(
        (
            max(0, _safe_int(actor_id, 0)),
            str(source or "")[:80],
            str(job_id or "")[:120],
        )
    )


def reset_action_actor(token: contextvars.Token) -> None:
    try:
        _ACTOR_CONTEXT.reset(token)
    except Exception:
        pass


def current_action_actor() -> tuple[int, str, str]:
    value = _ACTOR_CONTEXT.get()
    if not value:
        return 0, "", ""
    return value


@contextmanager
def action_actor(
    actor_id: int,
    source: str = "",
    job_id: str = "",
) -> Iterator[None]:
    token = set_action_actor(actor_id, source, job_id)
    try:
        yield
    finally:
        reset_action_actor(token)


@dataclass
class _ExpectedSideEffect:
    token: str
    action: str
    guild_id: int
    related_bot_id: int
    target_key: str
    source_action: str
    created_at: float
    completed_at: Optional[float] = None


_PENDING: dict[str, _Authorization] = {}
_SPENT: dict[str, _Authorization] = {}
_EXPECTED_SIDE_EFFECTS: dict[str, _ExpectedSideEffect] = {}
_COMPROMISE_GUILDS: set[int] = set()


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _action_name(entry: Any) -> str:
    action = getattr(entry, "action", None)
    name = getattr(action, "name", None)
    if name:
        return str(name).strip().lower()
    text = str(action or "").strip().lower()
    return text.rsplit(".", 1)[-1] if "." in text else text


def _route_path(route: Any) -> str:
    try:
        raw = str(urlparse(str(getattr(route, "url", "") or "")).path or "")
    except Exception:
        raw = ""
    if raw:
        return _API_PREFIX_RE.sub("", raw)
    return str(getattr(route, "path", "") or "")


def _id_key(value: Any) -> str:
    item = _safe_int(value, 0)
    return f"id:{item}" if item > 0 else ""


def _code_key(value: Any) -> str:
    text = unquote(str(value or "")).strip()
    return f"code:{text}" if text else ""


def _guild_for_channel(bot: discord.Client, channel_id: int) -> int:
    cid = _safe_int(channel_id, 0)
    if cid <= 0:
        return 0
    getter = getattr(bot, "get_channel", None)
    if callable(getter):
        try:
            found = getter(cid)
        except Exception:
            found = None
        guild = getattr(found, "guild", None)
        gid = _safe_int(getattr(guild, "id", 0), 0)
        if gid > 0:
            return gid
    for guild in list(getattr(bot, "guilds", []) or []):
        for name in ("get_channel_or_thread", "get_channel", "get_thread"):
            resolver = getattr(guild, name, None)
            if not callable(resolver):
                continue
            try:
                if resolver(cid) is not None:
                    return _safe_int(getattr(guild, "id", 0), 0)
            except Exception:
                continue
    return 0


def _spec(actions: Iterable[str], guild_id: int = 0, target_key: str = "") -> _RequestSpec:
    return _RequestSpec(
        frozenset(str(item).strip().lower() for item in actions if str(item).strip()),
        max(0, _safe_int(guild_id, 0)),
        str(target_key or ""),
    )


def _request_spec(bot: discord.Client, route: Any, kwargs: Mapping[str, Any]) -> Optional[_RequestSpec]:
    method = str(getattr(route, "method", "") or "").strip().upper()
    path = _route_path(route)
    payload = kwargs.get("json")
    if not isinstance(payload, Mapping):
        payload = {}

    m = re.fullmatch(r"/guilds/(\d+)", path)
    if m and method == "PATCH":
        gid = int(m.group(1))
        return _spec(("guild_update",), gid, _id_key(gid))

    m = re.fullmatch(r"/guilds/(\d+)/channels", path)
    if m:
        gid = int(m.group(1))
        if method == "POST":
            return _spec(("channel_create",), gid)
        if method == "PATCH":
            return _spec(("channel_update",), gid)

    m = re.fullmatch(r"/channels/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        cid = int(m.group(1))
        gid = _guild_for_channel(bot, cid)
        actions = ("channel_update", "thread_update") if method == "PATCH" else ("channel_delete", "thread_delete")
        return _spec(actions, gid, _id_key(cid))

    m = re.fullmatch(r"/channels/(\d+)/permissions/(\d+)", path)
    if m and method in {"PUT", "DELETE"}:
        cid = int(m.group(1))
        gid = _guild_for_channel(bot, cid)
        actions = ("overwrite_delete",) if method == "DELETE" else ("overwrite_create", "overwrite_update")
        return _spec(actions, gid, _id_key(cid))

    m = re.fullmatch(r"/guilds/(\d+)/roles", path)
    if m:
        gid = int(m.group(1))
        if method == "POST":
            return _spec(("role_create",), gid)
        if method == "PATCH":
            return _spec(("role_update",), gid)

    m = re.fullmatch(r"/guilds/(\d+)/roles/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        gid, rid = int(m.group(1)), int(m.group(2))
        return _spec(("role_update" if method == "PATCH" else "role_delete",), gid, _id_key(rid))

    m = re.fullmatch(r"/guilds/(\d+)/members/(\d+)/roles/(\d+)", path)
    if m and method in {"PUT", "DELETE"}:
        return _spec(("member_role_update",), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/members/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        action = "member_update" if method == "PATCH" else "kick"
        return _spec((action,), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/bans/(\d+)", path)
    if m and method in {"PUT", "DELETE"}:
        action = "ban" if method == "PUT" else "unban"
        return _spec((action,), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/prune", path)
    if m and method == "POST":
        return _spec(("member_prune",), int(m.group(1)))

    m = re.fullmatch(r"/channels/(\d+)/invites", path)
    if m and method == "POST":
        cid = int(m.group(1))
        return _spec(("invite_create",), _guild_for_channel(bot, cid))

    m = re.fullmatch(r"/invites/([^/]+)", path)
    if m and method == "DELETE":
        return _spec(("invite_delete",), 0, _code_key(m.group(1)))

    m = re.fullmatch(r"/channels/(\d+)/webhooks", path)
    if m and method == "POST":
        cid = int(m.group(1))
        return _spec(("webhook_create",), _guild_for_channel(bot, cid))

    m = re.fullmatch(r"/guilds/(\d+)/integrations/(\d+)", path)
    if m and method == "DELETE":
        return _spec(("integration_delete",), int(m.group(1)), _id_key(m.group(2)))

    for resource, prefix in (("emojis", "emoji"), ("stickers", "sticker")):
        collection = re.fullmatch(rf"/guilds/(\d+)/{resource}", path)
        if collection and method == "POST":
            return _spec((f"{prefix}_create",), int(collection.group(1)))
        item = re.fullmatch(rf"/guilds/(\d+)/{resource}/(\d+)", path)
        if item and method in {"PATCH", "DELETE"}:
            action = f"{prefix}_update" if method == "PATCH" else f"{prefix}_delete"
            return _spec((action,), int(item.group(1)), _id_key(item.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/scheduled-events", path)
    if m and method == "POST":
        return _spec(("scheduled_event_create",), int(m.group(1)))
    m = re.fullmatch(r"/guilds/(\d+)/scheduled-events/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        action = "scheduled_event_update" if method == "PATCH" else "scheduled_event_delete"
        return _spec((action,), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/soundboard-sounds", path)
    if m and method == "POST":
        return _spec(("soundboard_sound_create",), int(m.group(1)))
    m = re.fullmatch(r"/guilds/(\d+)/soundboard-sounds/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        action = "soundboard_sound_update" if method == "PATCH" else "soundboard_sound_delete"
        return _spec((action,), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/guilds/(\d+)/auto-moderation/rules", path)
    if m and method == "POST":
        return _spec(("automod_rule_create",), int(m.group(1)))
    m = re.fullmatch(r"/guilds/(\d+)/auto-moderation/rules/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        action = "automod_rule_update" if method == "PATCH" else "automod_rule_delete"
        return _spec((action,), int(m.group(1)), _id_key(m.group(2)))

    m = re.fullmatch(r"/applications/(\d+)/guilds/(\d+)/commands/(\d+)/permissions", path)
    if m and method == "PUT":
        return _spec(("app_command_permission_update",), int(m.group(2)), _id_key(m.group(3)))

    m = re.fullmatch(r"/channels/(\d+)/messages/bulk-delete", path)
    if m and method == "POST":
        cid = int(m.group(1))
        return _spec(
            ("message_bulk_delete",),
            _guild_for_channel(bot, cid),
            _id_key(cid),
        )

    m = re.fullmatch(r"/channels/(\d+)/messages/(\d+)", path)
    if m and method == "DELETE":
        cid = int(m.group(1))
        return _spec(
            ("message_delete",),
            _guild_for_channel(bot, cid),
            _id_key(cid),
        )

    for pattern in (r"/channels/(\d+)/threads", r"/channels/(\d+)/messages/\d+/threads"):
        m = re.fullmatch(pattern, path)
        if m and method == "POST":
            cid = int(m.group(1))
            return _spec(("thread_create",), _guild_for_channel(bot, cid))

    if path == "/stage-instances" and method == "POST":
        cid = _safe_int(payload.get("channel_id"), 0)
        return _spec(("stage_instance_create",), _guild_for_channel(bot, cid), _id_key(cid))
    m = re.fullmatch(r"/stage-instances/(\d+)", path)
    if m and method in {"PATCH", "DELETE"}:
        cid = int(m.group(1))
        action = "stage_instance_update" if method == "PATCH" else "stage_instance_delete"
        return _spec((action,), _guild_for_channel(bot, cid), _id_key(cid))

    return None


def _prune_pending(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else float(now)
    for nonce, auth in list(_PENDING.items()):
        # A protected Discord mutation can sit inside discord.py's rate-limit
        # machinery longer than the normal post-request audit receipt window.
        # Never expire proof while the outbound request is still in flight.
        if auth.completed_at is None:
            continue
        if current - float(auth.completed_at) > _AUTH_TTL_SECONDS:
            _PENDING.pop(nonce, None)
            _record_spent(auth, "expired", current)
    # Do not count-evict valid provenance. Completed receipts are naturally
    # bounded by the short TTL, while in-flight receipts represent real
    # outstanding Discord requests and are removed on success/failure/cancel.


def _prune_spent(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else float(now)
    for nonce, auth in list(_SPENT.items()):
        if auth.spent_at is None:
            _SPENT.pop(nonce, None)
            continue
        if current - float(auth.spent_at) > _SPENT_TTL_SECONDS:
            _SPENT.pop(nonce, None)


def _record_spent(
    auth: _Authorization,
    spent_reason: str,
    now: Optional[float] = None,
) -> None:
    current = time.monotonic() if now is None else float(now)
    _prune_spent(current)
    auth.spent_at = current
    auth.spent_reason = str(spent_reason or "")[:40]
    _SPENT[auth.nonce] = auth
    # The spent ledger is only a fallback classifier: if it ever overflows,
    # evict the oldest entries. Eviction fails closed (a forgotten nonce is
    # treated as unknown again), never open.
    while len(_SPENT) > _SPENT_MAX_ENTRIES:
        oldest = next(iter(_SPENT))
        _SPENT.pop(oldest, None)


def _spent_scope_matches(
    auth: _Authorization,
    guild_id: int,
    action_name: str,
    target_key: str,
) -> bool:
    if action_name not in auth.actions:
        return False
    if auth.guild_id > 0 and auth.guild_id != guild_id:
        return False
    if auth.target_key and (not target_key or target_key != auth.target_key):
        return False
    return True


def _prune_expected_side_effects(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else float(now)
    for token, expected in list(_EXPECTED_SIDE_EFFECTS.items()):
        if expected.completed_at is None:
            continue
        if current - float(expected.completed_at) > _SIDE_EFFECT_TTL_SECONDS:
            _EXPECTED_SIDE_EFFECTS.pop(token, None)
    # Side-effect provenance follows the same rule: valid unexpired proof is
    # never sacrificed merely because another guild is busy.


def _expect_side_effect(
    guild_id: int,
    action_name: str,
    *,
    related_bot_id: int = 0,
    target_key: str = "",
    source_action: str = "",
    in_flight: bool = False,
) -> str:
    _prune_expected_side_effects()
    gid = _safe_int(guild_id, 0)
    action = str(action_name or "").strip().lower()
    if gid <= 0 or not action:
        return ""
    token = secrets.token_hex(12)
    created_at = time.monotonic()
    _EXPECTED_SIDE_EFFECTS[token] = _ExpectedSideEffect(
        token=token,
        action=action,
        guild_id=gid,
        related_bot_id=max(0, _safe_int(related_bot_id, 0)),
        target_key=str(target_key or "").strip().lower(),
        source_action=str(source_action or "")[:80],
        created_at=created_at,
        completed_at=None if in_flight else created_at,
    )
    return token


def _complete_expected_side_effect(
    token: str,
    now: Optional[float] = None,
) -> None:
    expected = _EXPECTED_SIDE_EFFECTS.get(str(token or "").lower())
    if expected is None:
        return
    expected.completed_at = time.monotonic() if now is None else float(now)
    _prune_expected_side_effects(expected.completed_at)


def _cancel_expected_side_effect(token: str) -> None:
    _EXPECTED_SIDE_EFFECTS.pop(str(token or "").lower(), None)


def _target_id_from_key(target_key: str) -> int:
    text = str(target_key or "").strip().lower()
    if not text.startswith("id:"):
        return 0
    return _safe_int(text[3:], 0)


def _local_removal_targets_bot(
    bot: discord.Client,
    spec: _RequestSpec,
    reason: Any,
) -> bool:
    if not ({"kick", "ban"} & set(spec.actions)):
        return False

    target_id = _target_id_from_key(spec.target_key)
    if target_id <= 0:
        return False

    if spec.guild_id > 0:
        get_guild = getattr(bot, "get_guild", None)
        guild = None
        if callable(get_guild):
            try:
                guild = get_guild(spec.guild_id)
            except Exception:
                guild = None
        if guild is None:
            for candidate in list(getattr(bot, "guilds", []) or []):
                if _safe_int(getattr(candidate, "id", 0), 0) == spec.guild_id:
                    guild = candidate
                    break
        get_member = getattr(guild, "get_member", None)
        if callable(get_member):
            try:
                member = get_member(target_id)
            except Exception:
                member = None
            if member is not None and bool(getattr(member, "bot", False)):
                return True

    get_user = getattr(bot, "get_user", None)
    if callable(get_user):
        try:
            user = get_user(target_id)
        except Exception:
            user = None
        if user is not None and bool(getattr(user, "bot", False)):
            return True

    # Cover only known AntiNuke bot-removal paths when the freshly-added bot
    # is not yet available through Discord's local member/user cache. Human AntiNuke
    # containment reasons deliberately do not qualify.
    normalized_reason = str(reason or "").strip().casefold()
    return any(
        normalized_reason.startswith(prefix)
        for prefix in _BOT_REMOVAL_REASON_PREFIXES
    )


def _integration_identity_ids(entry: Any) -> set[int]:
    target = getattr(entry, "target", None)
    application = getattr(target, "application", None)
    candidates = (
        getattr(target, "user", None),
        application,
        getattr(application, "bot", None),
    )
    found: set[int] = {
        value
        for value in (
            _safe_int(getattr(target, "application_id", 0), 0),
            _safe_int(getattr(target, "user_id", 0), 0),
        )
        if value > 0
    }
    for candidate in candidates:
        value = _safe_int(getattr(candidate, "id", 0), 0)
        if value > 0:
            found.add(value)
    return found


def _consume_expected_side_effect(
    guild: Any,
    entry: Any,
    action_name: str,
) -> bool:
    _prune_expected_side_effects()
    gid = _safe_int(getattr(guild, "id", 0), 0)
    action = str(action_name or "").strip().lower()
    if gid <= 0 or not action:
        return False

    related_ids = (
        _integration_identity_ids(entry)
        if action == "integration_delete"
        else set()
    )
    entry_target_key = _entry_target_key(entry, action)
    # Dict insertion order is creation order, so the first matching receipt
    # is already the oldest one. Avoid sorting the global short-lived ledger on
    # every protected audit event.
    for token, expected in list(_EXPECTED_SIDE_EFFECTS.items()):
        if expected.guild_id != gid or expected.action != action:
            continue
        if expected.target_key and expected.target_key != entry_target_key:
            continue
        if (
            expected.related_bot_id > 0
            and related_ids
            and expected.related_bot_id not in related_ids
        ):
            continue
        _EXPECTED_SIDE_EFFECTS.pop(token, None)
        print(
            "🧾 AntiNuke consumed expected self-action side effect "
            f"guild={gid} action={action} source={expected.source_action or 'unknown'}"
        )
        return True
    return False


def _authorize(spec: _RequestSpec, reason: Any) -> tuple[str, str]:
    _prune_pending()
    nonce = secrets.token_hex(12)
    actor_id, source, job_id = current_action_actor()
    base = _MARKER_RE.sub("", str(reason or "")).strip()
    if actor_id > 0:
        # Make the audit log itself name the real user behind the action,
        # following the Channel Builder reason precedent.
        suffix = f"actor={actor_id}"
        if suffix not in base:
            base = f"{base} {suffix}".strip()
    base = base[:_REASON_BASE_LIMIT].strip()
    marker = f"[DSA:{nonce}]"
    stamped = f"{base} {marker}".strip() if base else f"Dank Shield authorized action {marker}"
    _PENDING[nonce] = _Authorization(
        nonce,
        spec.actions,
        spec.guild_id,
        spec.target_key,
        time.monotonic(),
        actor_id=actor_id,
        source=source,
        job_id=job_id,
    )
    return nonce, stamped


def _complete(nonce: str, now: Optional[float] = None) -> None:
    auth = _PENDING.get(str(nonce or "").lower())
    if auth is None:
        return
    auth.completed_at = time.monotonic() if now is None else float(now)
    _prune_pending(auth.completed_at)


def _cancel(nonce: str) -> None:
    auth = _PENDING.pop(str(nonce or "").lower(), None)
    if auth is not None:
        # Cancellation is not proof the request never reached Discord: a
        # wait_for timeout can abort the local await after the mutation was
        # already sent and applied. Keep the nonce recognizable so the audit
        # receipt for that send is not later misread as a forged marker.
        _record_spent(auth, "cancelled")


def _entry_target_key(entry: Any, action_name: str) -> str:
    if action_name in {"message_delete", "message_bulk_delete"}:
        extra = getattr(entry, "extra", None)
        channel = getattr(extra, "channel", None)
        channel_id = _safe_int(getattr(channel, "id", 0), 0) or _safe_int(
            getattr(extra, "channel_id", 0),
            0,
        )
        if channel_id > 0:
            return _id_key(channel_id)

    target = getattr(entry, "target", None)
    target_id = _safe_int(getattr(target, "id", 0), 0)
    if target_id > 0:
        return _id_key(target_id)
    code = str(getattr(target, "code", "") or "").strip()
    if code:
        return _code_key(code)
    return ""


def _recent_authorization(
    auth: _Authorization,
    current: float,
) -> bool:
    if auth.completed_at is None:
        return True
    return current - float(auth.completed_at) <= _PROVENANCE_AMBIGUITY_SECONDS


def _recent_side_effect(
    expected: _ExpectedSideEffect,
    current: float,
) -> bool:
    if expected.completed_at is None:
        return True
    return current - float(expected.completed_at) <= _PROVENANCE_AMBIGUITY_SECONDS


def _provenance_diagnostics(
    guild: Any,
    entry: Any,
    action_name: str,
    *,
    now: Optional[float] = None,
) -> dict[str, Any]:
    current = time.monotonic() if now is None else float(now)
    _prune_pending(current)
    _prune_spent(current)
    _prune_expected_side_effects(current)

    gid = _safe_int(getattr(guild, "id", 0), 0)
    action = str(action_name or "").strip().lower()
    target_key = _entry_target_key(entry, action)
    reason = str(getattr(entry, "reason", "") or "")
    marker_match = _MARKER_RE.search(reason)
    marker_state = "missing"
    spent_actor_id = 0
    if marker_match:
        nonce = str(marker_match.group(1)).lower()
        auth = _PENDING.get(nonce)
        if auth is not None:
            marker_state = "known_unmatched"
        else:
            spent = _SPENT.get(nonce)
            if spent is None:
                marker_state = "unknown"
            else:
                spent_actor_id = int(spent.actor_id or 0)
                marker_state = (
                    "spent_matched"
                    if _spent_scope_matches(spent, gid, action, target_key)
                    else "spent_unmatched"
                )
    elif _MARKER_PREFIX_RE.search(reason):
        # Incomplete/invalid audit marker is explicit but unverifiable proof.
        # Do not reclassify it as a reasonless local-request receipt.
        marker_state = "malformed"

    recent_action_guild = 0
    recent_scope = 0
    for auth in list(_PENDING.values()):
        if not _recent_authorization(auth, current):
            continue
        if action not in auth.actions:
            continue
        if auth.guild_id > 0 and auth.guild_id != gid:
            continue
        # Some globally addressed Discord routes (for example invite delete)
        # cannot identify the guild before the request is sent. In that case a
        # globally unique target is required before the request can count as a
        # local candidate for this guild.
        if (
            auth.guild_id <= 0
            and auth.target_key
            and auth.target_key != target_key
        ):
            continue
        recent_action_guild += 1
        if auth.target_key and auth.target_key != target_key:
            continue
        recent_scope += 1

    recent_side_effect_action_guild = 0
    recent_side_effect_scope = 0
    for expected in list(_EXPECTED_SIDE_EFFECTS.values()):
        if not _recent_side_effect(expected, current):
            continue
        if expected.action != action or expected.guild_id != gid:
            continue
        recent_side_effect_action_guild += 1
        if expected.target_key and expected.target_key != target_key:
            continue
        recent_side_effect_scope += 1

    external_state, external_record = external_provenance.find_registration(
        gid,
        action,
        target_key,
    )

    return {
        "action": action,
        "guild_id": gid,
        "target_key": target_key or "none",
        "marker_state": marker_state,
        "spent_actor_id": spent_actor_id,
        "contract": _provenance_contract(action),
        "recent_action_guild_candidates": recent_action_guild,
        "recent_scope_candidates": recent_scope,
        "recent_side_effect_action_guild_candidates": recent_side_effect_action_guild,
        "recent_side_effect_scope_candidates": recent_side_effect_scope,
        "external_registration": external_state,
        "external_actor_id": (
            int(external_record["actor_id"]) if external_record else 0
        ),
        "external_source": (
            str(external_record["source"]) if external_record else ""
        ),
    }


def _consume(guild: Any, entry: Any, action_name: str) -> bool:
    _prune_pending()
    reason = str(getattr(entry, "reason", "") or "")
    match = _MARKER_RE.search(reason)
    if not match:
        return False
    nonce = str(match.group(1)).lower()
    auth = _PENDING.get(nonce)
    if auth is None:
        # The nonce may belong to an out-of-process tool that pre-registered
        # its action in the shared provenance store and stamped the reason
        # itself. The nonce is the binding: validate scope, then consume.
        return _consume_external_nonce(guild, entry, action_name, nonce)
    if action_name not in auth.actions:
        return False
    guild_id = _safe_int(getattr(guild, "id", 0), 0)
    if auth.guild_id > 0 and auth.guild_id != guild_id:
        return False
    if auth.target_key:
        target_key = _entry_target_key(entry, action_name)
        if not target_key or target_key != auth.target_key:
            return False
    _PENDING.pop(nonce, None)
    _record_spent(auth, "consumed")
    if auth.actor_id > 0:
        print(
            "🧾 AntiNuke consumed self-action authorization "
            f"guild={guild_id} action={action_name} actor={auth.actor_id} "
            f"source={auth.source or 'in-process'}"
        )
    return True


def _consume_spent(guild: Any, entry: Any, action_name: str) -> bool:
    """Trust an audit entry whose genuine marker already left _PENDING.

    Covers gateway replays of an already-consumed entry, receipts arriving
    after the pending TTL pruned the authorization, and actions whose local
    request was cancelled after Discord received them. Scope is validated
    exactly like _consume; a spent marker reused on any other action, guild,
    or target does not match here (the zero-damage gate holds those).
    """

    _prune_spent()
    reason = str(getattr(entry, "reason", "") or "")
    match = _MARKER_RE.search(reason)
    if not match:
        return False
    auth = _SPENT.get(str(match.group(1)).lower())
    if auth is None:
        return False
    guild_id = _safe_int(getattr(guild, "id", 0), 0)
    target_key = _entry_target_key(entry, action_name)
    if not _spent_scope_matches(auth, guild_id, action_name, target_key):
        return False
    print(
        "🧾 AntiNuke consumed spent self-action authorization "
        f"guild={guild_id} action={action_name} actor={auth.actor_id} "
        f"spent={auth.spent_reason or 'unknown'}"
    )
    return True


def _consume_external_nonce(
    guild: Any,
    entry: Any,
    action_name: str,
    nonce: str,
) -> bool:
    record = external_provenance.lookup_by_nonce(nonce)
    if record is None:
        return False
    guild_id = _safe_int(getattr(guild, "id", 0), 0)
    if record["guild_id"] != guild_id:
        return False
    if action_name not in record["actions"]:
        return False
    if float(record["expires_at"]) <= time.time():
        return False
    if record["target_key"]:
        target_key = _entry_target_key(entry, action_name)
        if not target_key or target_key != record["target_key"]:
            return False
    consumed = external_provenance.consume_registration(nonce)
    if consumed is None:
        return False
    print(
        "🧾 AntiNuke consumed external provenance registration "
        f"guild={guild_id} action={action_name} actor={record['actor_id']} "
        f"source={record['source'] or 'external-tool'}"
    )
    return True


def _consume_external_registration(guild: Any, entry: Any, action_name: str) -> bool:
    """Trust a reasonless entry only on an exact shared-store registration."""

    guild_id = _safe_int(getattr(guild, "id", 0), 0)
    if guild_id <= 0:
        return False
    target_key = _entry_target_key(entry, action_name)
    state, record = external_provenance.find_registration(
        guild_id,
        action_name,
        target_key,
    )
    if state != "exact" or record is None:
        return False
    consumed = external_provenance.consume_registration(record["nonce"])
    if consumed is None:
        return False
    print(
        "🧾 AntiNuke consumed external provenance registration "
        f"guild={guild_id} action={action_name} actor={record['actor_id']} "
        f"source={record['source'] or 'external-tool'}"
    )
    return True


def _bot_id(bot: discord.Client) -> int:
    return _safe_int(getattr(getattr(bot, "user", None), "id", 0), 0)


def _actor_id(entry: Any) -> int:
    actor = getattr(entry, "user", None)
    return _safe_int(getattr(actor, "id", 0), 0) or _safe_int(getattr(entry, "user_id", 0), 0)


async def _warn_owner(bot: discord.Client, guild: Any, action_name: str) -> None:
    owner_id = _safe_int(getattr(guild, "owner_id", 0), 0)
    if owner_id <= 0:
        return
    user = None
    getter = getattr(bot, "get_user", None)
    if callable(getter):
        try:
            user = getter(owner_id)
        except Exception:
            user = None
    if user is None:
        fetcher = getattr(bot, "fetch_user", None)
        if callable(fetcher):
            try:
                user = await fetcher(owner_id)
            except Exception:
                user = None
    sender = getattr(user, "send", None)
    if not callable(sender):
        return
    try:
        await sender(
            "🚨 Dank Shield detected a protected audit action attributed to its own bot identity "
            f"(`{action_name}`) that this running process did not authorize. I left the server "
            "immediately to remove that bot identity's permissions. Rotate the Discord bot "
            "credential before re-adding Dank Shield."
        )
    except Exception:
        pass


async def _unmatched_self_action(bot: discord.Client, guild: Any, entry: Any, action_name: str) -> None:
    guild_id = _safe_int(getattr(guild, "id", 0), 0)
    if guild_id <= 0:
        return
    try:
        settings = await anti_nuke.get_antinuke_settings(guild_id)
    except Exception as exc:
        print(f"🚨 AntiNuke self-action settings check failed guild={guild_id} action={action_name} error={type(exc).__name__}: {exc}")
        return
    if not bool(settings.get("antinuke_enabled")):
        return
    mode = str(settings.get("antinuke_mode") or "contain").strip().lower()
    print(f"🚨 AntiNuke unmatched self-attributed action guild={guild_id} action={action_name} mode={mode}")

    if mode != "contain":
        try:
            await anti_nuke._post_incident(  # noqa: SLF001
                guild,
                title="🚨 AntiNuke Unverified Dank Shield Action",
                actor=getattr(entry, "user", None),
                action_label=f"Unmatched self-attributed audit action: {action_name}",
                target_label=str(getattr(entry, "target", None) or "Unknown"),
                response_label="Alert-only mode: no self-ejection was performed.",
                details="The audit entry did not carry a valid one-time authorization from this running process.",
            )
        except Exception:
            pass
        return

    if guild_id in _COMPROMISE_GUILDS:
        return
    _COMPROMISE_GUILDS.add(guild_id)
    leave = getattr(guild, "leave", None)
    if not callable(leave):
        print(f"🚨 AntiNuke CRITICAL self-ejection unavailable guild={guild_id}")
        return
    try:
        await leave()
        print(f"🛡️ AntiNuke fail-closed self-ejection completed guild={guild_id} action={action_name}")
    except Exception as exc:
        print(f"🚨 AntiNuke CRITICAL self-ejection failed guild={guild_id} action={action_name} error={type(exc).__name__}: {exc}")
        return
    await _warn_owner(bot, guild, action_name)


async def _audit_guard(bot: discord.Client, entry: Any) -> None:
    guild = getattr(entry, "guild", None)
    if guild is None:
        return
    action_name = _action_name(entry)
    if action_name not in _PROTECTED_ACTIONS:
        return
    if _bot_id(bot) <= 0 or _actor_id(entry) != _bot_id(bot):
        return
    if _consume(guild, entry, action_name):
        if action_name in {"message_delete", "message_bulk_delete"}:
            # Message audit reasons can be sparse. Clear the paired fallback
            # receipt when the stronger DSA marker succeeds so it cannot mask a
            # later unrelated delete in the same channel.
            _consume_expected_side_effect(guild, entry, action_name)
        return
    if _consume_spent(guild, entry, action_name):
        # The marker was genuinely minted here but its authorization already
        # left _PENDING (replayed delivery, late receipt, or a request
        # cancelled after Discord received it). Same side-effect cleanup as
        # a first-time consume; never an unknown-actor verdict.
        if action_name in {"message_delete", "message_bulk_delete"}:
            _consume_expected_side_effect(guild, entry, action_name)
        return

    # Only truly reasonless audit entries can consume a generic receipt.
    # Valid-but-unmatched AND malformed/truncated reserved DSA markers must
    # reach the unmatched safety gate, not inherit a separate local receipt.
    reason_has_marker = bool(
        _MARKER_PREFIX_RE.search(str(getattr(entry, "reason", "") or ""))
    )
    allow_reasonless_fallback = not reason_has_marker
    if allow_reasonless_fallback:
        # An out-of-process tool may have pre-registered this exact action in
        # the shared provenance store without stamping a reason marker.
        if _consume_external_registration(guild, entry, action_name):
            return
        if _consume_expected_side_effect(guild, entry, action_name):
            return
    await _unmatched_self_action(bot, guild, entry, action_name)


def _patch_http(bot: discord.Client) -> bool:
    http = getattr(bot, "http", None)
    if http is None or bool(getattr(http, _HTTP_PATCH_FLAG, False)):
        return False
    original = getattr(http, "request", None)
    if not callable(original):
        return False

    async def guarded_request(route: Any, *args: Any, **kwargs: Any) -> Any:
        spec = _request_spec(bot, route, kwargs)
        if spec is None:
            return await original(route, *args, **kwargs)

        original_reason = kwargs.get("reason")
        nonce, reason = _authorize(spec, original_reason)
        kwargs["reason"] = reason

        side_effects: list[str] = []
        if _local_removal_targets_bot(bot, spec, original_reason):
            source_action = "bot_ban" if "ban" in spec.actions else "bot_kick"
            token = _expect_side_effect(
                spec.guild_id,
                "integration_delete",
                related_bot_id=_target_id_from_key(spec.target_key),
                source_action=source_action,
                in_flight=True,
            )
            if token:
                side_effects.append(token)

        message_delete_action = next(
            (
                action
                for action in ("message_delete", "message_bulk_delete")
                if action in spec.actions
            ),
            "",
        )
        if message_delete_action:
            token = _expect_side_effect(
                spec.guild_id,
                message_delete_action,
                target_key=spec.target_key,
                source_action=f"local_{message_delete_action}",
                in_flight=True,
            )
            if token:
                side_effects.append(token)

        try:
            result = await original(route, *args, **kwargs)
        except BaseException:
            _cancel(nonce)
            for token in side_effects:
                _cancel_expected_side_effect(token)
            raise
        _complete(nonce)
        for token in side_effects:
            _complete_expected_side_effect(token)
        return result

    setattr(http, "request", guarded_request)
    setattr(http, _HTTP_PATCH_FLAG, True)
    return True


def _patch_webhook_methods(bot: discord.Client) -> bool:
    cls = discord.Webhook
    if bool(getattr(cls, _WEBHOOK_PATCH_FLAG, False)):
        return False
    original_delete = cls.delete
    original_edit = cls.edit

    async def guarded_delete(self: Any, *args: Any, **kwargs: Any) -> Any:
        guild_id = _safe_int(getattr(self, "guild_id", 0), 0)
        spec = _spec(("webhook_delete",), guild_id, _id_key(getattr(self, "id", 0)))
        nonce, reason = _authorize(spec, kwargs.get("reason"))
        kwargs["reason"] = reason
        try:
            result = await original_delete(self, *args, **kwargs)
        except BaseException:
            _cancel(nonce)
            raise
        _complete(nonce)
        return result

    async def guarded_edit(self: Any, *args: Any, **kwargs: Any) -> Any:
        guild_id = _safe_int(getattr(self, "guild_id", 0), 0)
        spec = _spec(("webhook_update",), guild_id, _id_key(getattr(self, "id", 0)))
        nonce, reason = _authorize(spec, kwargs.get("reason"))
        kwargs["reason"] = reason
        try:
            result = await original_edit(self, *args, **kwargs)
        except BaseException:
            _cancel(nonce)
            raise
        _complete(nonce)
        return result

    cls.delete = guarded_delete
    cls.edit = guarded_edit
    setattr(cls, _WEBHOOK_PATCH_FLAG, True)
    return True


def install_anti_nuke_self_action_runtime(bot: discord.Client) -> bool:
    if bool(getattr(bot, _INSTALL_FLAG, False)):
        return False
    http_patched = _patch_http(bot)
    webhook_patched = _patch_webhook_methods(bot)

    async def audit_listener(entry: Any) -> None:
        await _audit_guard(bot, entry)

    bot.add_listener(audit_listener, "on_audit_log_entry_create")
    setattr(bot, _INSTALL_FLAG, True)
    print(
        "🧾 AntiNuke self-action proof active: protected bot-attributed audit actions require "
        f"one-time local authorization; http={'patched' if http_patched else 'unavailable'}; "
        "bot-removal integration side effects correlated; "
        f"webhook={'patched' if webhook_patched else 'already active'}"
    )
    return True


__all__ = [
    "action_actor",
    "current_action_actor",
    "install_anti_nuke_self_action_runtime",
    "reset_action_actor",
    "set_action_actor",
]
