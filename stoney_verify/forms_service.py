from __future__ import annotations

"""Standalone forms (second-wave Slice 5).

Boringly simple, on purpose. A form is a title and up to five
questions; members fill it in from the Forms panel, and staff work
the submissions queue (reviewed / approved / denied). Two templates
ship built in — Staff Application and Ban Appeal — because those
are the two uses Dyno and ProBot's form builders are actually bought
for; everything else is a custom form built from the same shape.

What already existed and is NOT rebuilt here (Slice 5 audit):

* ticket intake questions (``tickets_new/intake_service``) — custom
  questions asked in a modal when a ticket opens. Bound to ticket
  categories; this module borrows its question shape and limits
  discipline, but a standalone form is not a ticket category.
* the staff appeal panel (``verification_new/staff_appeal``) —
  Verify/Deny for ID-verification appeals inside a verification
  ticket. One appeal kind, no builder, no questions of its own.
* the member browser's unban — the guard/record machinery
  (``unban_blockers`` / ``action_lock`` / ``record_member_action``)
  a ban-appeal approval acts through. Imported by the panel, never
  re-implemented here.

Discord's modal limits shape the design, honestly:

* a modal holds at most 5 text inputs and its labels cap at 45
  characters, so a form caps at 5 questions and 45-char labels;
* a modal has NO select component, so ``choice`` questions are
  answered on a select-menu step before the modal opens (the panel
  runs that flow; when all five questions are choices, the last
  answer submits the form, because there is no row left for a
  Continue button).

Storage is the canonical guild config under the single key
``forms_v1`` — the same pattern custom commands / automations use,
so there is no new table and no migration::

    {"enabled": true,
     "forms": [{"id": "staff-application", "title": "Staff Application",
                "kind": "staff_application", "description": "...",
                "enabled": true,
                "questions": [{"key": "q1", "label": "...",
                               "style": "paragraph", "required": true,
                               "placeholder": "", "options": [],
                               "max_length": 1000}],
                "staff_channel_id": 0, "open_ticket": false,
                "ticket_category": "general",
                "cooldown_seconds": 3600}],
     "submissions": [{"id": "s-…", "form_id": "staff-application",
                      "form_title": "Staff Application",
                      "user_id": "123", "user_name": "name",
                      "answers": [{"key": "q1", "label": "...",
                                   "value": "..."}],
                      "status": "pending",
                      "created_at": "2027-01-02T…",
                      "decided_by": "", "decided_at": "",
                      "decision_note": "", "ticket_channel_id": 0,
                      "action_result": ""}]}

Submission storage in the guild config is capped (see
``MAX_SUBMISSIONS_STORED``): oldest decided submissions are pruned
first, and a queue still full of pending submissions refuses new
ones with a plain reason instead of silently dropping one. A
high-volume server will eventually want a real submissions table;
that is the honest limit of this storage and the snapshot says so.
"""

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

SETTINGS_KEY = "forms_v1"
MAX_FORMS_PER_GUILD = 10
MAX_QUESTIONS_PER_FORM = 5
MAX_SUBMISSIONS_STORED = 200
MAX_TITLE_LENGTH = 80
MAX_DESCRIPTION_LENGTH = 300
MAX_LABEL_LENGTH = 45  # Discord modal TextInput label limit
MAX_PLACEHOLDER_LENGTH = 100  # Discord modal placeholder limit
MAX_OPTIONS_PER_QUESTION = 10
MIN_OPTIONS_PER_QUESTION = 2
MAX_OPTION_LENGTH = 100  # Discord select option label limit
MAX_SHORT_LENGTH = 300
MAX_PARAGRAPH_LENGTH = 2000
DEFAULT_COOLDOWN_SECONDS = 3600
MAX_COOLDOWN_SECONDS = 7 * 24 * 3600

QUESTION_STYLES = ("short", "paragraph", "choice")
FORM_KINDS = ("custom", "staff_application", "ban_appeal")
SUBMISSION_STATUSES = ("pending", "reviewed", "approved", "denied")
FINAL_STATUSES = ("approved", "denied")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return int(default)


def _safe_id(value: Any) -> int:
    number = _safe_int(value, 0)
    return number if number > 0 else 0


def clean_title(value: Any) -> str:
    return str(value or "").strip()[:MAX_TITLE_LENGTH]


def make_form_id(title: str, existing: Sequence[str]) -> str:
    """Slug id from the form title, made unique with a -2, -3 suffix."""
    base = re.sub(r"[^a-z0-9_-]+", "-", str(title or "").strip().lower()).strip("-_")
    if not base:
        base = "form"
    if len(base) < 2:
        base = base + "-form"
    base = base[:40]
    taken = {str(item) for item in existing}
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base[:37]}-{suffix}"
        suffix += 1
    return candidate


def make_submission_id() -> str:
    return "s-" + secrets.token_hex(5)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FormQuestion:
    key: str = ""
    label: str = ""
    style: str = "paragraph"
    required: bool = True
    placeholder: str = ""
    options: tuple[str, ...] = ()
    max_length: int = 1000


@dataclass(frozen=True)
class Form:
    id: str = ""
    title: str = ""
    kind: str = "custom"
    description: str = ""
    enabled: bool = True
    questions: tuple[FormQuestion, ...] = ()
    staff_channel_id: int = 0
    open_ticket: bool = False
    ticket_category: str = "general"
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS


@dataclass(frozen=True)
class Submission:
    id: str = ""
    form_id: str = ""
    form_title: str = ""
    user_id: str = ""
    user_name: str = ""
    answers: tuple[dict[str, str], ...] = ()
    status: str = "pending"
    created_at: str = ""
    decided_by: str = ""
    decided_at: str = ""
    decision_note: str = ""
    ticket_channel_id: int = 0
    action_result: str = ""


@dataclass(frozen=True)
class FormsSettings:
    enabled: bool = True
    forms: tuple[Form, ...] = ()
    submissions: tuple[Submission, ...] = ()


# ---------------------------------------------------------------------------
# Parsing (bad rows are dropped, never fatal — same rule as G10/Slice 4)
# ---------------------------------------------------------------------------


def _parse_question(raw: Any, index: int) -> Optional[FormQuestion]:
    if not isinstance(raw, Mapping):
        return None
    label = str(raw.get("label") or "").strip()[:MAX_LABEL_LENGTH]
    if not label:
        return None
    style = str(raw.get("style") or "paragraph").strip().lower()
    if style not in QUESTION_STYLES:
        style = "paragraph"
    key = re.sub(r"[^a-z0-9_-]+", "-", str(raw.get("key") or f"q{index + 1}").strip().lower()).strip("-_") or f"q{index + 1}"
    options: tuple[str, ...] = ()
    if style == "choice":
        raw_options = raw.get("options")
        cleaned: list[str] = []
        if isinstance(raw_options, Sequence) and not isinstance(raw_options, (str, bytes)):
            for item in raw_options:
                text = str(item or "").strip()[:MAX_OPTION_LENGTH]
                if text and text not in cleaned:
                    cleaned.append(text)
                if len(cleaned) >= MAX_OPTIONS_PER_QUESTION:
                    break
        if len(cleaned) < MIN_OPTIONS_PER_QUESTION:
            return None
        options = tuple(cleaned)
    max_length = _safe_int(raw.get("max_length"), 0)
    if style == "short":
        max_length = max(1, min(max_length or MAX_SHORT_LENGTH, MAX_SHORT_LENGTH))
    elif style == "paragraph":
        max_length = max(1, min(max_length or 1000, MAX_PARAGRAPH_LENGTH))
    else:
        max_length = MAX_OPTION_LENGTH
    return FormQuestion(
        key=key,
        label=label,
        style=style,
        required=bool(raw.get("required", True)),
        placeholder=str(raw.get("placeholder") or "").strip()[:MAX_PLACEHOLDER_LENGTH],
        options=options,
        max_length=max_length,
    )


def _parse_form(raw: Any) -> Optional[Form]:
    if not isinstance(raw, Mapping):
        return None
    form_id = str(raw.get("id") or "").strip().lower()
    title = clean_title(raw.get("title"))
    if not form_id or not _ID_RE.match(form_id) or not title:
        return None
    kind = str(raw.get("kind") or "custom").strip().lower()
    if kind not in FORM_KINDS:
        kind = "custom"
    questions: list[FormQuestion] = []
    rows = raw.get("questions")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for index, row in enumerate(rows):
            question = _parse_question(row, index)
            if question is not None:
                questions.append(question)
            if len(questions) >= MAX_QUESTIONS_PER_FORM:
                break
    if not questions:
        return None
    cooldown = _safe_int(raw.get("cooldown_seconds"), DEFAULT_COOLDOWN_SECONDS)
    cooldown = max(0, min(cooldown, MAX_COOLDOWN_SECONDS))
    return Form(
        id=form_id,
        title=title,
        kind=kind,
        description=str(raw.get("description") or "").strip()[:MAX_DESCRIPTION_LENGTH],
        enabled=bool(raw.get("enabled", True)),
        questions=tuple(questions),
        staff_channel_id=_safe_id(raw.get("staff_channel_id")),
        open_ticket=bool(raw.get("open_ticket", False)),
        ticket_category=str(raw.get("ticket_category") or "general").strip()[:40] or "general",
        cooldown_seconds=cooldown,
    )


def _parse_submission(raw: Any) -> Optional[Submission]:
    if not isinstance(raw, Mapping):
        return None
    sub_id = str(raw.get("id") or "").strip()
    form_id = str(raw.get("form_id") or "").strip().lower()
    user_id = str(raw.get("user_id") or "").strip()
    if not sub_id or not form_id or not user_id:
        return None
    status = str(raw.get("status") or "pending").strip().lower()
    if status not in SUBMISSION_STATUSES:
        status = "pending"
    answers: list[dict[str, str]] = []
    rows = raw.get("answers")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            if isinstance(row, Mapping):
                answers.append(
                    {
                        "key": str(row.get("key") or "")[:40],
                        "label": str(row.get("label") or "")[:MAX_LABEL_LENGTH],
                        "value": str(row.get("value") or "")[:MAX_PARAGRAPH_LENGTH],
                    }
                )
            if len(answers) >= MAX_QUESTIONS_PER_FORM:
                break
    return Submission(
        id=sub_id,
        form_id=form_id,
        form_title=str(raw.get("form_title") or "")[:MAX_TITLE_LENGTH],
        user_id=user_id,
        user_name=str(raw.get("user_name") or "")[:120],
        answers=tuple(answers),
        status=status,
        created_at=str(raw.get("created_at") or "")[:40],
        decided_by=str(raw.get("decided_by") or "")[:40],
        decided_at=str(raw.get("decided_at") or "")[:40],
        decision_note=str(raw.get("decision_note") or "")[:500],
        ticket_channel_id=_safe_id(raw.get("ticket_channel_id")),
        action_result=str(raw.get("action_result") or "")[:500],
    )


def parse_settings(raw: Any) -> FormsSettings:
    payload = raw if isinstance(raw, Mapping) else {}
    forms: list[Form] = []
    seen: set[str] = set()
    rows = payload.get("forms")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            form = _parse_form(row)
            if form is None or form.id in seen:
                continue
            seen.add(form.id)
            forms.append(form)
            if len(forms) >= MAX_FORMS_PER_GUILD:
                break
    submissions: list[Submission] = []
    sub_rows = payload.get("submissions")
    if isinstance(sub_rows, Sequence) and not isinstance(sub_rows, (str, bytes)):
        for row in sub_rows:
            sub = _parse_submission(row)
            if sub is not None:
                submissions.append(sub)
    submissions = submissions[-MAX_SUBMISSIONS_STORED:]
    return FormsSettings(
        enabled=bool(payload.get("enabled", True)),
        forms=tuple(forms),
        submissions=tuple(submissions),
    )


def settings_from_config(config: Mapping[str, Any] | None) -> FormsSettings:
    if not isinstance(config, Mapping):
        return FormsSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def question_payload(question: FormQuestion) -> dict[str, Any]:
    return {
        "key": question.key,
        "label": question.label,
        "style": question.style,
        "required": bool(question.required),
        "placeholder": question.placeholder,
        "options": list(question.options),
        "max_length": int(question.max_length),
    }


def form_payload(form: Form) -> dict[str, Any]:
    return {
        "id": form.id,
        "title": form.title,
        "kind": form.kind,
        "description": form.description,
        "enabled": bool(form.enabled),
        "questions": [question_payload(q) for q in form.questions],
        "staff_channel_id": int(form.staff_channel_id),
        "open_ticket": bool(form.open_ticket),
        "ticket_category": form.ticket_category,
        "cooldown_seconds": int(form.cooldown_seconds),
    }


def submission_payload(sub: Submission) -> dict[str, Any]:
    return {
        "id": sub.id,
        "form_id": sub.form_id,
        "form_title": sub.form_title,
        "user_id": sub.user_id,
        "user_name": sub.user_name,
        "answers": [dict(a) for a in sub.answers],
        "status": sub.status,
        "created_at": sub.created_at,
        "decided_by": sub.decided_by,
        "decided_at": sub.decided_at,
        "decision_note": sub.decision_note,
        "ticket_channel_id": int(sub.ticket_channel_id),
        "action_result": sub.action_result,
    }


def settings_payload(settings: FormsSettings) -> dict[str, Any]:
    return {
        "enabled": bool(settings.enabled),
        "forms": [form_payload(form) for form in settings.forms],
        "submissions": [submission_payload(sub) for sub in settings.submissions],
    }


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def _q(key: str, label: str, style: str, *, required: bool = True, placeholder: str = "", options: Sequence[str] = (), max_length: int = 1000) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "style": style,
        "required": required,
        "placeholder": placeholder,
        "options": list(options),
        "max_length": max_length,
    }


def template_form_payload(kind: str) -> Optional[dict[str, Any]]:
    """The built-in form for a template kind, as a create payload.
    Routing fields are left for the caller (staff channel / ticket),
    because only the server knows where its staff work."""
    kind = str(kind or "").strip().lower()
    if kind == "staff_application":
        return {
            "title": "Staff Application",
            "kind": "staff_application",
            "description": "Apply to join this server's staff team. Staff read every application; one open application per member.",
            "questions": [
                _q("time_in_server", "How long have you been in this server?", "short", placeholder="e.g. 6 months", max_length=120),
                _q("why_staff", "Why do you want to join the staff team?", "paragraph", max_length=1200),
                _q("hours_per_week", "How many hours a week can you be active?", "choice", options=("Under 5", "5 to 10", "10 to 20", "20 or more")),
                _q("experience", "Have you moderated a community before?", "paragraph", placeholder="Say where, or write None if this would be your first.", max_length=800),
                _q("scenario", "What if a member argues with staff?", "paragraph", placeholder="Walk through what you would do, step by step.", max_length=800),
            ],
        }
    if kind == "ban_appeal":
        return {
            "title": "Ban Appeal",
            "kind": "ban_appeal",
            "description": "Ask staff to review a ban. Approving an appeal in Discord lifts the ban through the normal unban checks; nothing is automatic.",
            "questions": [
                _q("ban_reason", "What were you banned for, as far as you know?", "paragraph", max_length=800),
                _q("why_lift", "Why should the ban be lifted?", "paragraph", max_length=1200),
                _q("understands_rule", "Do you understand the rule you broke?", "choice", options=("Yes", "Partly", "No — I need it explained")),
                _q("anything_else", "Anything else staff should know?", "paragraph", required=False, max_length=800),
            ],
        }
    return None


# ---------------------------------------------------------------------------
# Validation for new forms (plain reasons, save-time)
# ---------------------------------------------------------------------------


def form_from_payload(raw: Any, existing_ids: Sequence[str]) -> tuple[Optional[Form], str]:
    """Build a form from an untrusted payload. Returns (form, error):
    the form and "" on success, or None and a plain reason."""
    if not isinstance(raw, Mapping):
        return None, "That form didn't arrive in a usable shape."
    title = clean_title(raw.get("title"))
    if len(title) < 2:
        return None, "Give the form a title first (at least 2 characters)."
    kind = str(raw.get("kind") or "custom").strip().lower()
    if kind not in FORM_KINDS:
        return None, "Pick a kind: custom, staff application, or ban appeal."
    rows = raw.get("questions")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or not rows:
        return None, "Give the form at least one question."
    if len(rows) > MAX_QUESTIONS_PER_FORM:
        return None, (
            f"A form can hold at most {MAX_QUESTIONS_PER_FORM} questions — that's all a "
            "Discord form window fits. Split longer forms into two forms."
        )
    questions: list[FormQuestion] = []
    seen_keys: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            return None, f"Question {index + 1} didn't arrive in a usable shape."
        label = str(row.get("label") or "").strip()
        if not label:
            return None, f"Question {index + 1} needs a label."
        if len(label) > MAX_LABEL_LENGTH:
            return None, (
                f"Question {index + 1}'s label is too long — Discord form labels cap at "
                f"{MAX_LABEL_LENGTH} characters. Shorten it and put the detail in the placeholder."
            )
        style = str(row.get("style") or "paragraph").strip().lower()
        if style not in QUESTION_STYLES:
            return None, f"Question {index + 1}: pick a style — short, paragraph, or choice."
        question = _parse_question(row, index)
        if question is None:
            if style == "choice":
                return None, (
                    f"Question {index + 1} is a choice question — give it between "
                    f"{MIN_OPTIONS_PER_QUESTION} and {MAX_OPTIONS_PER_QUESTION} different answers to pick from."
                )
            return None, f"Question {index + 1} couldn't be saved in that shape."
        if question.key in seen_keys:
            question = FormQuestion(
                key=f"q{index + 1}", label=question.label, style=question.style,
                required=question.required, placeholder=question.placeholder,
                options=question.options, max_length=question.max_length,
            )
        seen_keys.add(question.key)
        questions.append(question)
    staff_channel_id = _safe_id(raw.get("staff_channel_id"))
    open_ticket = bool(raw.get("open_ticket", False))
    if not staff_channel_id and not open_ticket:
        return None, (
            "Tell the form where submissions go: a staff channel, opening a ticket, or both. "
            "A form that routes nowhere would lose every answer."
        )
    cooldown = _safe_int(raw.get("cooldown_seconds"), DEFAULT_COOLDOWN_SECONDS)
    if not (0 <= cooldown <= MAX_COOLDOWN_SECONDS):
        return None, f"The wait between submissions must be between 0 and {MAX_COOLDOWN_SECONDS} seconds (7 days)."
    form = Form(
        id=make_form_id(title, existing_ids),
        title=title,
        kind=kind,
        description=str(raw.get("description") or "").strip()[:MAX_DESCRIPTION_LENGTH],
        enabled=bool(raw.get("enabled", True)),
        questions=tuple(questions),
        staff_channel_id=staff_channel_id,
        open_ticket=open_ticket,
        ticket_category=str(raw.get("ticket_category") or "general").strip()[:40] or "general",
        cooldown_seconds=cooldown,
    )
    return form, ""


def parse_question_lines(text: Any) -> tuple[list[dict[str, Any]], str]:
    """Parse the panel's one-question-per-line format:

    ``Label | short`` · ``Label | paragraph`` ·
    ``Label | choice | Option A, Option B, Option C``

    Append ``| optional`` to make a question not required.
    Returns (question payloads, error) — error "" on success."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return [], "Add at least one question, one per line."
    if len(lines) > MAX_QUESTIONS_PER_FORM:
        return [], f"A form can hold at most {MAX_QUESTIONS_PER_FORM} questions — that's all a Discord form window fits."
    out: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        parts = [part.strip() for part in line.split("|")]
        label = parts[0] if parts else ""
        if not label:
            return [], f"Line {index + 1} needs a question label before the first |."
        if len(label) > MAX_LABEL_LENGTH:
            return [], f"Line {index + 1}'s label is too long — Discord form labels cap at {MAX_LABEL_LENGTH} characters."
        style = parts[1].lower() if len(parts) > 1 and parts[1] else "paragraph"
        if style not in QUESTION_STYLES:
            return [], f"Line {index + 1}: the style must be short, paragraph, or choice."
        required = True
        options: list[str] = []
        extras = [part for part in parts[2:] if part]
        for extra in extras:
            if extra.lower() == "optional":
                required = False
            elif style == "choice":
                options.extend(item.strip() for item in extra.split(",") if item.strip())
            else:
                return [], f"Line {index + 1}: only choice questions take a list of answers."
        out.append(
            {
                "key": f"q{index + 1}",
                "label": label,
                "style": style,
                "required": required,
                "options": options,
                "max_length": MAX_SHORT_LENGTH if style == "short" else 1000,
            }
        )
    return out, ""


def add_form(settings: FormsSettings, new: Form) -> tuple[FormsSettings, str]:
    """Add a form. Returns (settings, error): "" or "cap"."""
    if len(settings.forms) >= MAX_FORMS_PER_GUILD:
        return settings, "cap"
    return FormsSettings(enabled=settings.enabled, forms=settings.forms + (new,), submissions=settings.submissions), ""


def remove_form(settings: FormsSettings, form_id: str) -> tuple[FormsSettings, bool]:
    target = str(form_id or "").strip().lower()
    out = tuple(form for form in settings.forms if form.id != target)
    return FormsSettings(enabled=settings.enabled, forms=out, submissions=settings.submissions), len(out) != len(settings.forms)


def with_master_switch(settings: FormsSettings, enabled: bool) -> FormsSettings:
    return FormsSettings(enabled=bool(enabled), forms=settings.forms, submissions=settings.submissions)


def get_form(settings: FormsSettings, form_id: str) -> Optional[Form]:
    target = str(form_id or "").strip().lower()
    for form in settings.forms:
        if form.id == target:
            return form
    return None


# ---------------------------------------------------------------------------
# Submissions: guards, add, decide (pure decisions; Discord work is elsewhere)
# ---------------------------------------------------------------------------


def _parse_time(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def submission_blocker(
    settings: FormsSettings, form: Form, user_id: Any, now: datetime
) -> str:
    """Why this member can't submit this form right now, or "".
    One open submission per member per form, plus the form's
    cooldown since their last submission (any status)."""
    uid = str(user_id or "")
    last: Optional[datetime] = None
    for sub in settings.submissions:
        if sub.form_id != form.id or sub.user_id != uid:
            continue
        if sub.status == "pending":
            return "You already have an open submission for this form. Staff need to decide it before you can send another."
        stamp = _parse_time(sub.created_at)
        if stamp is not None and (last is None or stamp > last):
            last = stamp
    if form.cooldown_seconds and last is not None:
        elapsed = (now - last).total_seconds()
        if elapsed < form.cooldown_seconds:
            remaining = int(form.cooldown_seconds - elapsed)
            hours, rem = divmod(remaining, 3600)
            minutes = rem // 60
            wait = f"{hours}h {minutes}m" if hours else (f"{minutes}m" if minutes else "under a minute")
            return f"You sent this form recently — try again in about {wait}."
    return ""


def normalize_answers(form: Form, raw_answers: Any) -> tuple[list[dict[str, str]], str]:
    """Validate submitted answers against the form's questions.
    Returns (answers, error) — error "" on success. Choice answers
    must be one of the question's options; required text answers
    must be present; stored values are length-capped per question."""
    provided: dict[str, Any] = {}
    if isinstance(raw_answers, Mapping):
        provided = {str(k): v for k, v in raw_answers.items()}
    elif isinstance(raw_answers, Sequence) and not isinstance(raw_answers, (str, bytes)):
        for row in raw_answers:
            if isinstance(row, Mapping) and row.get("key"):
                provided[str(row["key"])] = row.get("value")
    answers: list[dict[str, str]] = []
    for question in form.questions:
        value = str(provided.get(question.key) or "").strip()
        if question.style == "choice":
            if value and value not in question.options:
                return [], f"“{question.label}” needs one of its listed answers."
            value = value[:MAX_OPTION_LENGTH]
        else:
            value = value[: question.max_length]
        if question.required and not value:
            return [], f"“{question.label}” needs an answer."
        answers.append({"key": question.key, "label": question.label, "value": value})
    return answers, ""


def add_submission(
    settings: FormsSettings, submission: Submission
) -> tuple[FormsSettings, str]:
    """Store a submission, pruning oldest DECIDED submissions past
    the cap. Returns (settings, error): "" or "full" when the store
    is full of pending submissions (refuse honestly, drop nothing)."""
    subs = list(settings.submissions) + [submission]
    while len(subs) > MAX_SUBMISSIONS_STORED:
        decided_index = next(
            (i for i, sub in enumerate(subs) if sub.status in FINAL_STATUSES),
            None,
        )
        if decided_index is None:
            return settings, "full"
        subs.pop(decided_index)
    return FormsSettings(enabled=settings.enabled, forms=settings.forms, submissions=tuple(subs)), ""


def decide_submission(
    settings: FormsSettings,
    submission_id: str,
    decision: str,
    *,
    decided_by: Any = "",
    note: str = "",
    now: Optional[datetime] = None,
    action_result: str = "",
) -> tuple[FormsSettings, Optional[Submission], str]:
    """Record a staff decision. Returns (settings, updated, error).
    Only pending/reviewed submissions can be decided; approved and
    denied are final. ``reviewed`` marks the submission seen without
    closing it."""
    decision = str(decision or "").strip().lower()
    if decision not in ("reviewed",) + FINAL_STATUSES:
        return settings, None, "Pick a decision: reviewed, approved, or denied."
    target = str(submission_id or "").strip()
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    out: list[Submission] = []
    updated: Optional[Submission] = None
    for sub in settings.submissions:
        if sub.id == target:
            if sub.status in FINAL_STATUSES:
                return settings, None, "That submission is already decided — the decision is final."
            updated = Submission(
                id=sub.id, form_id=sub.form_id, form_title=sub.form_title,
                user_id=sub.user_id, user_name=sub.user_name, answers=sub.answers,
                status=decision,
                created_at=sub.created_at,
                decided_by=str(decided_by or "")[:40] if decision in FINAL_STATUSES else sub.decided_by,
                decided_at=stamp if decision in FINAL_STATUSES else sub.decided_at,
                decision_note=str(note or "")[:500] if decision in FINAL_STATUSES else sub.decision_note,
                ticket_channel_id=sub.ticket_channel_id,
                action_result=str(action_result or "")[:500] if decision in FINAL_STATUSES else sub.action_result,
            )
            out.append(updated)
        else:
            out.append(sub)
    if updated is None:
        return settings, None, "That submission isn't here anymore."
    return FormsSettings(enabled=settings.enabled, forms=settings.forms, submissions=tuple(out)), updated, ""


def with_submission_action_result(
    settings: FormsSettings, submission_id: str, action_result: str
) -> FormsSettings:
    """Stamp the outcome of a decision's action (e.g. a ban-appeal
    unban attempt) onto an already-decided submission."""
    target = str(submission_id or "").strip()
    out = []
    for sub in settings.submissions:
        if sub.id == target:
            sub = Submission(
                id=sub.id, form_id=sub.form_id, form_title=sub.form_title,
                user_id=sub.user_id, user_name=sub.user_name, answers=sub.answers,
                status=sub.status, created_at=sub.created_at,
                decided_by=sub.decided_by, decided_at=sub.decided_at,
                decision_note=sub.decision_note,
                ticket_channel_id=sub.ticket_channel_id,
                action_result=str(action_result or "")[:500],
            )
        out.append(sub)
    return FormsSettings(enabled=settings.enabled, forms=settings.forms, submissions=tuple(out))


def with_submission_ticket(
    settings: FormsSettings, submission_id: str, channel_id: int
) -> FormsSettings:
    target = str(submission_id or "").strip()
    out = []
    for sub in settings.submissions:
        if sub.id == target:
            sub = Submission(
                id=sub.id, form_id=sub.form_id, form_title=sub.form_title,
                user_id=sub.user_id, user_name=sub.user_name, answers=sub.answers,
                status=sub.status, created_at=sub.created_at,
                decided_by=sub.decided_by, decided_at=sub.decided_at,
                decision_note=sub.decision_note,
                ticket_channel_id=int(channel_id or 0),
                action_result=sub.action_result,
            )
        out.append(sub)
    return FormsSettings(enabled=settings.enabled, forms=settings.forms, submissions=tuple(out))


def pending_submissions(settings: FormsSettings, form_id: str = "") -> tuple[Submission, ...]:
    target = str(form_id or "").strip().lower()
    return tuple(
        sub for sub in settings.submissions
        if sub.status == "pending" and (not target or sub.form_id == target)
    )


def describe_form(form: Form) -> str:
    """One plain line naming kind, questions and routing — used by
    the panel, the snapshot, and the help guide wording."""
    kind = {"staff_application": "staff application", "ban_appeal": "ban appeal"}.get(form.kind, "custom form")
    routes = []
    if form.staff_channel_id:
        routes.append("posts to a staff channel")
    if form.open_ticket:
        routes.append("opens a ticket")
    return (
        f"{kind}, {len(form.questions)} question(s), "
        + (" and ".join(routes) if routes else "no destination")
        + ("" if form.enabled else ", OFF")
    )


def format_answers_lines(sub: Submission) -> list[str]:
    lines = []
    for answer in sub.answers:
        value = str(answer.get("value") or "").strip() or "—"
        lines.append(f"**{answer.get('label') or answer.get('key') or 'Answer'}:** {value}")
    return lines


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "FORM_KINDS",
    "MAX_COOLDOWN_SECONDS",
    "MAX_FORMS_PER_GUILD",
    "MAX_LABEL_LENGTH",
    "MAX_OPTIONS_PER_QUESTION",
    "MAX_QUESTIONS_PER_FORM",
    "MAX_SUBMISSIONS_STORED",
    "MIN_OPTIONS_PER_QUESTION",
    "QUESTION_STYLES",
    "SETTINGS_KEY",
    "Form",
    "FormQuestion",
    "FormsSettings",
    "Submission",
    "add_form",
    "add_submission",
    "clean_title",
    "decide_submission",
    "describe_form",
    "form_from_payload",
    "form_payload",
    "format_answers_lines",
    "get_form",
    "make_form_id",
    "make_submission_id",
    "normalize_answers",
    "parse_question_lines",
    "parse_settings",
    "pending_submissions",
    "question_payload",
    "remove_form",
    "settings_from_config",
    "settings_payload",
    "submission_blocker",
    "submission_payload",
    "template_form_payload",
    "with_master_switch",
    "with_submission_action_result",
    "with_submission_ticket",
]
