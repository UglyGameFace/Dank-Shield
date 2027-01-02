from __future__ import annotations

"""Forms snapshot + management for the dashboard queue
(second-wave Slice 5).

Forms and their submissions live in the canonical guild config
under ``forms_v1`` (see :mod:`stoney_verify.forms_service`), which
the dashboard cannot read or write directly, so — exactly like the
leveling, economy and automations slices — it queues bot commands
and this module does the work:

- ``build_forms_snapshot`` returns the parsed forms (serialized
  through the service's own payload builder, so every clamp and
  default matches what the bot runs), one plain-language line per
  form, pending counts, the service's caps, and recent submissions.
- ``create_form`` accepts either a full form payload or a template
  name (``staff_application`` / ``ban_appeal``) plus routing, and
  validates through the service's own ``form_from_payload`` — the
  bot's validation is the only validation.
- ``decide_submission`` records a staff decision. A dashboard
  decision NEVER unbans anyone: the unban guards
  (``unban_blockers``) check a Discord member, and the queue actor
  is not one. Approving a ban appeal here records the approval and
  says plainly that the unban runs from the Discord Forms panel.
- Every mutation writes through the one guild-config write path,
  then RE-READS the config and confirms the change is really there
  before the dashboard may say "saved".
"""

from typing import Any, Mapping

from .forms_service import (
    MAX_FORMS_PER_GUILD,
    MAX_QUESTIONS_PER_FORM,
    MAX_SUBMISSIONS_STORED,
    SETTINGS_KEY,
    add_form,
    decide_submission as _decide,
    describe_form,
    form_from_payload,
    form_payload,
    get_form,
    pending_submissions,
    remove_form,
    settings_from_config,
    settings_payload,
    submission_payload,
    template_form_payload,
)
from .guild_config import get_guild_config, upsert_guild_config


async def _load(guild_id: int):
    config = await get_guild_config(int(guild_id))
    return settings_from_config(config)


async def _save(guild_id: int, settings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def _snapshot_dict(guild_id: int, settings, *, submission_limit: int = 50) -> dict[str, Any]:
    pending = pending_submissions(settings)
    return {
        "status": "ok",
        "guild_id": str(int(guild_id)),
        "enabled": bool(settings.enabled),
        "forms": [
            {
                **form_payload(form),
                "summary": describe_form(form),
                "pending_count": sum(1 for sub in pending if sub.form_id == form.id),
            }
            for form in settings.forms
        ],
        "pending_count": len(pending),
        "submissions": [submission_payload(sub) for sub in list(settings.submissions)[-submission_limit:]],
        "limits": {
            "max_forms_per_guild": MAX_FORMS_PER_GUILD,
            "max_questions_per_form": MAX_QUESTIONS_PER_FORM,
            "max_submissions_stored": MAX_SUBMISSIONS_STORED,
            "storage_note": (
                "Forms and submissions live in the server's bot config; "
                f"at most {MAX_SUBMISSIONS_STORED} submissions are kept per server "
                "(oldest decided ones are cleared first)."
            ),
        },
    }


async def build_forms_snapshot(guild: Any) -> dict[str, Any]:
    settings = await _load(int(guild.id))
    return _snapshot_dict(int(guild.id), settings)


async def create_form(guild: Any, raw: Mapping[str, Any]) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    payload: dict[str, Any] = {}
    template = str((raw or {}).get("template") or "").strip().lower()
    if template:
        base = template_form_payload(template)
        if base is None:
            return {"status": "error", "error": "Pick a template: staff application or ban appeal — or send a full custom form."}
        payload.update(base)
        for key in ("staff_channel_id", "open_ticket", "ticket_category", "cooldown_seconds", "title", "description"):
            if key in raw:
                payload[key] = raw[key]
    else:
        inner = (raw or {}).get("form")
        payload.update(inner if isinstance(inner, Mapping) else (raw or {}))
    form, error = form_from_payload(payload, [existing.id for existing in settings.forms])
    if form is None:
        return {"status": "error", "error": error}
    updated, add_error = add_form(settings, form)
    if add_error == "cap":
        return {
            "status": "error",
            "error": f"This server already has the most forms it can hold ({MAX_FORMS_PER_GUILD}). Remove one first.",
        }
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    if get_form(verified, form.id) is None:
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return {**_snapshot_dict(guild_id, verified), "created_form_id": form.id}


async def delete_form(guild: Any, form_id: str) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    updated, removed = remove_form(settings, str(form_id or ""))
    if not removed:
        return {"status": "error", "error": "That form isn't on this server anymore."}
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    if get_form(verified, str(form_id).strip().lower()) is not None:
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return _snapshot_dict(guild_id, verified)


async def fetch_submissions(
    guild: Any,
    *,
    limit: Any = 50,
    status: Any = None,
    form_id: Any = None,
) -> dict[str, Any]:
    settings = await _load(int(guild.id))
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = 50
    limit_n = max(1, min(limit_n, MAX_SUBMISSIONS_STORED))
    status_wanted = str(status).strip().lower() if status else ""
    form_wanted = str(form_id).strip().lower() if form_id else ""
    rows = [
        sub
        for sub in settings.submissions
        if (not status_wanted or sub.status == status_wanted)
        and (not form_wanted or sub.form_id == form_wanted)
    ]
    return {
        "status": "ok",
        "guild_id": str(int(guild.id)),
        "submissions": [submission_payload(sub) for sub in rows[-limit_n:]],
        "count": len(rows),
    }


async def decide_submission(
    guild: Any,
    submission_id: str,
    decision: str,
    *,
    decided_by: Any = "",
    note: str = "",
) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    target = next((sub for sub in settings.submissions if sub.id == str(submission_id or "").strip()), None)
    if target is None:
        return {"status": "error", "error": "That submission isn't here anymore."}
    action_result = ""
    form = get_form(settings, target.form_id)
    if str(decision or "").strip().lower() == "approved" and form is not None and form.kind == "ban_appeal":
        action_result = (
            "Approved from the dashboard — the unban itself runs from the Discord Forms panel, "
            "where the normal unban checks can verify the staff member pressing it."
        )
    updated, decided, error = _decide(
        settings,
        str(submission_id or ""),
        str(decision or ""),
        decided_by=decided_by,
        note=note,
        action_result=action_result,
    )
    if decided is None:
        return {"status": "error", "error": error}
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    check = next((sub for sub in verified.submissions if sub.id == decided.id), None)
    if check is None or check.status != decided.status:
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return {
        "status": "ok",
        "guild_id": str(guild_id),
        "submission": submission_payload(check),
    }


__all__ = [
    "build_forms_snapshot",
    "create_form",
    "decide_submission",
    "delete_form",
    "fetch_submissions",
]
