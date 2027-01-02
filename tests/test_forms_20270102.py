# tests/test_forms_20270102.py
"""Second-wave Slice 5 — standalone forms.

Covers: form parsing (bad rows dropped, caps), template payloads,
save-time validation with plain reasons (question cap, modal label
cap, choice options, routing required), the panel's question-line
parser, submission guards (one open per member per form, cooldown),
answer validation, the submission store's prune/refuse behaviour,
decisions (reviewed non-final, approved/denied final), the runtime's
routing (staff channel post, ticket via the ticket service), the
ban-appeal unban through the member browser's own guard/record
helpers (faked at that module's boundary), the dashboard queue
handlers (write → re-read → verify), worker dispatch, the audit
log's mutating classification, and the fill-in flow's shape (modal
holds text questions only; a five-choice form has no Continue row).
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import forms_dashboard as dash
from stoney_verify import forms_runtime as rt
from stoney_verify import forms_service as svc
from stoney_verify import dashboard_activity as da
from stoney_verify.commands_ext import member_role_browser_common as mod_common
from stoney_verify.tickets_new import service as ticket_service
from stoney_verify.workers import bot_command_worker as worker

GID = 123456789012345678
UID = 555000111222333
CHAN = 777000111222333
NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _form_payload(**overrides):
    payload = {
        "title": "Staff Application",
        "kind": "custom",
        "questions": [
            {"key": "q1", "label": "Why do you want to help?", "style": "paragraph", "max_length": 800},
            {"key": "q2", "label": "Hours per week?", "style": "choice", "options": ["Under 5", "5 to 10", "10 or more"]},
        ],
        "staff_channel_id": CHAN,
        "open_ticket": False,
        "cooldown_seconds": 3600,
    }
    payload.update(overrides)
    return payload


def _settings_with(payload=None):
    form, error = svc.form_from_payload(payload or _form_payload(), [])
    assert error == "" and form is not None
    return svc.FormsSettings(enabled=True, forms=(form,)), form


def _submission(form, **overrides):
    base = dict(
        id=svc.make_submission_id(),
        form_id=form.id,
        form_title=form.title,
        user_id=str(UID),
        user_name="Tester",
        answers=({"key": "q1", "label": "Why?", "value": "Because"},),
        status="pending",
        created_at=NOW.isoformat(),
    )
    base.update(overrides)
    return svc.Submission(**base)


# ---------------------------------------------------------------------------
# Service: templates, parsing, validation
# ---------------------------------------------------------------------------


def test_templates_are_valid_forms():
    for kind in ("staff_application", "ban_appeal"):
        template = svc.template_form_payload(kind)
        assert template is not None
        payload = {**template, "staff_channel_id": CHAN}
        form, error = svc.form_from_payload(payload, [])
        assert error == "" and form is not None
        assert form.kind == kind
        assert 1 <= len(form.questions) <= svc.MAX_QUESTIONS_PER_FORM
        assert all(len(q.label) <= 45 for q in form.questions)
    assert svc.template_form_payload("nope") is None


def test_parse_drops_bad_rows_and_keeps_good():
    settings = svc.parse_settings(
        {
            "enabled": True,
            "forms": [
                {**_form_payload(), "id": "good-form"},
                {"id": "broken", "title": "Broken", "questions": []},
                {"id": "bad-choice", "title": "Bad choice", "questions": [{"label": "Pick", "style": "choice", "options": ["only"]}], "staff_channel_id": CHAN},
            ],
            "submissions": [{"id": "s-1", "form_id": "good-form", "user_id": "1"}, {"nope": True}],
        }
    )
    assert [form.id for form in settings.forms] == ["good-form"]
    assert len(settings.submissions) == 1


def test_validation_plain_reasons():
    _, error = svc.form_from_payload(_form_payload(questions=[]), [])
    assert "at least one question" in error
    six = [{"label": f"Q{i}", "style": "short"} for i in range(6)]
    _, error = svc.form_from_payload(_form_payload(questions=six), [])
    assert "at most 5 questions" in error
    _, error = svc.form_from_payload(
        _form_payload(questions=[{"label": "x" * 46, "style": "short"}]), []
    )
    assert "45" in error
    _, error = svc.form_from_payload(
        _form_payload(questions=[{"label": "Pick", "style": "choice", "options": ["one"]}]), []
    )
    assert "choice" in error
    _, error = svc.form_from_payload(_form_payload(staff_channel_id=0, open_ticket=False), [])
    assert "where submissions go" in error
    _, error = svc.form_from_payload(_form_payload(kind="weird"), [])
    assert "kind" in error


def test_question_line_parser():
    questions, error = svc.parse_question_lines(
        "Your age? | short\n"
        "Why us? | paragraph\n"
        "Shift? | choice | Days, Nights, Both\n"
        "Extra? | paragraph | optional"
    )
    assert error == ""
    assert [q["style"] for q in questions] == ["short", "paragraph", "choice", "paragraph"]
    assert questions[2]["options"] == ["Days", "Nights", "Both"]
    assert questions[3]["required"] is False
    _, error = svc.parse_question_lines("Nope | banana")
    assert "short, paragraph, or choice" in error
    _, error = svc.parse_question_lines("\n".join(f"Q{i} | short" for i in range(6)))
    assert "at most 5" in error


def test_add_form_cap_and_remove():
    settings, form = _settings_with()
    for index in range(svc.MAX_FORMS_PER_GUILD - 1):
        extra, error = svc.form_from_payload(_form_payload(title=f"Form {index}"), [f.id for f in settings.forms])
        assert error == ""
        settings, add_error = svc.add_form(settings, extra)
        assert add_error == ""
    extra, _ = svc.form_from_payload(_form_payload(title="One Too Many"), [])
    _, add_error = svc.add_form(settings, extra)
    assert add_error == "cap"
    settings, removed = svc.remove_form(settings, form.id)
    assert removed and len(settings.forms) == svc.MAX_FORMS_PER_GUILD - 1


# ---------------------------------------------------------------------------
# Submissions: guards, answers, store, decisions
# ---------------------------------------------------------------------------


def test_submission_blocker_open_and_cooldown():
    settings, form = _settings_with()
    assert svc.submission_blocker(settings, form, UID, NOW) == ""
    settings = svc.FormsSettings(True, settings.forms, (_submission(form),))
    blocker = svc.submission_blocker(settings, form, UID, NOW + timedelta(minutes=5))
    assert "already have an open submission" in blocker
    decided = _submission(form, status="approved", created_at=NOW.isoformat())
    settings = svc.FormsSettings(True, settings.forms, (decided,))
    blocker = svc.submission_blocker(settings, form, UID, NOW + timedelta(minutes=5))
    assert "try again in about" in blocker
    assert svc.submission_blocker(settings, form, UID, NOW + timedelta(hours=2)) == ""
    assert svc.submission_blocker(settings, form, 999, NOW) == ""


def test_normalize_answers():
    _, form = _settings_with()
    answers, error = svc.normalize_answers(form, {"q1": "I love helping", "q2": "5 to 10"})
    assert error == "" and answers[0]["value"] == "I love helping"
    _, error = svc.normalize_answers(form, {"q2": "5 to 10"})
    assert "needs an answer" in error
    _, error = svc.normalize_answers(form, {"q1": "x", "q2": "banana"})
    assert "listed answers" in error


def test_add_submission_prunes_decided_then_refuses_when_full_of_pending():
    settings, form = _settings_with()
    subs = tuple(
        _submission(form, id=f"s-old-{i}", status="approved", user_id=str(1000 + i))
        for i in range(svc.MAX_SUBMISSIONS_STORED)
    )
    settings = svc.FormsSettings(True, settings.forms, subs)
    updated, error = svc.add_submission(settings, _submission(form, id="s-new"))
    assert error == "" and len(updated.submissions) == svc.MAX_SUBMISSIONS_STORED
    assert updated.submissions[-1].id == "s-new"
    pending = tuple(
        _submission(form, id=f"s-p-{i}", user_id=str(2000 + i))
        for i in range(svc.MAX_SUBMISSIONS_STORED)
    )
    settings = svc.FormsSettings(True, settings.forms, pending)
    _, error = svc.add_submission(settings, _submission(form, id="s-overflow"))
    assert error == "full"


def test_decide_submission_transitions():
    settings, form = _settings_with()
    sub = _submission(form)
    settings = svc.FormsSettings(True, settings.forms, (sub,))
    updated, decided, error = svc.decide_submission(settings, sub.id, "reviewed", decided_by=42, now=NOW)
    assert error == "" and decided.status == "reviewed" and decided.decided_by == ""
    updated, decided, error = svc.decide_submission(updated, sub.id, "approved", decided_by=42, note="welcome", now=NOW)
    assert error == "" and decided.status == "approved" and decided.decided_by == "42"
    _, decided, error = svc.decide_submission(updated, sub.id, "denied", decided_by=42, now=NOW)
    assert decided is None and "already decided" in error
    _, decided, error = svc.decide_submission(updated, "s-missing", "approved", now=NOW)
    assert decided is None and "isn't here" in error


# ---------------------------------------------------------------------------
# Runtime: routing + the ban-appeal unban path
# ---------------------------------------------------------------------------


class FakeChannel:
    def __init__(self, channel_id=CHAN):
        self.id = channel_id
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return SimpleNamespace(id=1)


class FakeGuild:
    def __init__(self, channel=None):
        self.id = GID
        self._channel = channel or FakeChannel()

    def get_channel(self, channel_id):
        return self._channel if int(channel_id) == int(self._channel.id) else None


def _install_runtime_config(monkeypatch, settings):
    store = {"config": {svc.SETTINGS_KEY: svc.settings_payload(settings)}}

    async def fake_get(guild_id, **kwargs):
        return store["config"]

    async def fake_upsert(guild_id, patch):
        store["config"].update(patch)
        return store["config"]

    for module in (rt, dash):
        monkeypatch.setattr(module, "get_guild_config", fake_get)
        monkeypatch.setattr(module, "upsert_guild_config", fake_upsert)
    return store


def test_submit_routes_to_staff_channel(monkeypatch):
    settings, form = _settings_with()
    store = _install_runtime_config(monkeypatch, settings)
    guild = FakeGuild()
    member = SimpleNamespace(id=UID, display_name="Tester", name="tester")
    result = run(rt.submit_submission(guild, member, form.id, {"q1": "Helping is fun", "q2": "Under 5"}, now=NOW))
    assert result["status"] == "ok" and result["routed"]["staff_channel"] is True
    assert len(guild._channel.sent) == 1
    saved = svc.settings_from_config(store["config"])
    assert len(saved.submissions) == 1 and saved.submissions[0].status == "pending"
    again = run(rt.submit_submission(guild, member, form.id, {"q1": "x", "q2": "Under 5"}, now=NOW))
    assert again["status"] == "error" and "already have an open submission" in again["error"]


def test_submit_opens_ticket_through_ticket_service(monkeypatch):
    payload = _form_payload(staff_channel_id=0, open_ticket=True, ticket_category="general")
    settings, form = _settings_with(payload)
    _install_runtime_config(monkeypatch, settings)
    seen = {}

    async def fake_create_ticket_channel(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(id=424242)

    monkeypatch.setattr(ticket_service, "create_ticket_channel", fake_create_ticket_channel)
    guild = FakeGuild()
    member = SimpleNamespace(id=UID, display_name="Tester", name="tester")
    result = run(rt.submit_submission(guild, member, form.id, {"q1": "Helping", "q2": "Under 5"}, now=NOW))
    assert result["status"] == "ok" and result["routed"]["ticket_channel_id"] == 424242
    assert seen["category"] == "general" and "Helping" in seen["opening_message"]


def test_ban_appeal_unban_uses_existing_path(monkeypatch):
    recorded = {}

    async def fake_record(**kwargs):
        recorded.update(kwargs)

    @asynccontextmanager
    async def fake_lock(guild_id, target_id, action):
        recorded["lock"] = (guild_id, target_id, action)
        yield

    monkeypatch.setattr(mod_common, "unban_blockers", lambda guild, actor, target_id: [])
    monkeypatch.setattr(mod_common, "action_lock", fake_lock)
    monkeypatch.setattr(mod_common, "record_member_action", fake_record)

    unbanned = {}

    class GuildWithBan:
        id = GID

        async def fetch_ban(self, obj):
            return SimpleNamespace(user=SimpleNamespace(id=int(obj.id), name="Banned"))

        async def unban(self, user, reason=None):
            unbanned["user"] = user
            unbanned["reason"] = reason

    _, form = _settings_with()
    sub = _submission(form)
    actor = SimpleNamespace(id=42)
    result = run(rt.attempt_ban_appeal_unban(GuildWithBan(), actor, sub))
    assert "Ban lifted" in result
    assert int(unbanned["user"].id) == UID and "Ban appeal" in unbanned["reason"]
    assert recorded["action"] == "unban" and recorded["metadata"]["source"] == "form_ban_appeal"
    assert recorded["lock"] == (GID, UID, "unban")


def test_ban_appeal_unban_respects_blockers(monkeypatch):
    monkeypatch.setattr(
        mod_common, "unban_blockers", lambda guild, actor, target_id: ["You do not have the Discord permission required for unban."]
    )
    _, form = _settings_with()
    result = run(rt.attempt_ban_appeal_unban(FakeGuild(), SimpleNamespace(id=42), _submission(form)))
    assert result.startswith("Unban blocked:")


# ---------------------------------------------------------------------------
# Dashboard queue handlers + worker dispatch + audit classification
# ---------------------------------------------------------------------------


def test_dashboard_create_snapshot_decide_delete(monkeypatch):
    _install_runtime_config(monkeypatch, svc.FormsSettings())
    guild = FakeGuild()
    created = run(dash.create_form(guild, {"template": "staff_application", "staff_channel_id": CHAN}))
    assert created["status"] == "ok" and created["created_form_id"] == "staff-application"
    snapshot = run(dash.build_forms_snapshot(guild))
    assert snapshot["forms"][0]["summary"].startswith("staff application")
    assert snapshot["limits"]["max_submissions_stored"] == svc.MAX_SUBMISSIONS_STORED

    form, error = svc.form_from_payload(
        {**svc.template_form_payload("ban_appeal"), "staff_channel_id": CHAN}, []
    )
    assert error == "" and form is not None and form.id == "ban-appeal"
    settings = svc.FormsSettings(True, (form,), (_submission(form),))
    _install_runtime_config(monkeypatch, settings)
    sub_id = settings.submissions[0].id
    decided = run(dash.decide_submission(guild, sub_id, "approved", decided_by="777"))
    assert decided["status"] == "ok" and decided["submission"]["status"] == "approved"
    # A dashboard approval of a ban appeal records the decision and
    # says the unban itself runs from Discord — it never unbans.
    assert "Discord Forms panel" in decided["submission"]["action_result"]
    fetched = run(dash.fetch_submissions(guild, status="approved"))
    assert fetched["count"] == 1
    deleted = run(dash.delete_form(guild, "ban-appeal"))
    assert deleted["status"] == "ok" and deleted["forms"] == []


def test_worker_dispatch_reaches_snapshot(monkeypatch):
    guild = SimpleNamespace(id=GID)
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    seen = {}

    async def fake_build(g):
        seen["guild"] = g.id
        return {"status": "ok", "forms": []}

    monkeypatch.setattr(dash, "build_forms_snapshot", fake_build)
    cmd = {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": "forms_snapshot",
        "payload": {},
        "requested_by": "424242",
    }
    result = run(worker.execute_command(cmd))
    assert result["status"] == "ok" and seen["guild"] == GID


def test_audit_log_classifies_form_mutations():
    for action in ("forms_create_form", "forms_delete_form", "forms_decide_submission"):
        assert da.is_mutating_action(action)
    assert not da.is_mutating_action("forms_snapshot")
    assert not da.is_mutating_action("forms_submissions")


# ---------------------------------------------------------------------------
# Fill-in flow shape: modal holds text only; five choices => no Continue row
# ---------------------------------------------------------------------------


def test_fill_flow_shapes():
    from stoney_verify.commands_ext.public_forms import ChoiceStepView, FormTextModal

    _, form = _settings_with()
    modal = FormTextModal(form=form, prior_answers={"q2": "Under 5"})
    assert [key for key, _ in modal.inputs] == ["q1"]  # choice question is NOT in the modal
    view = ChoiceStepView(owner_id=UID, form=form)
    assert len(view.children) == 2  # one select + Continue

    five_choices = {
        "title": "Pick Everything",
        "kind": "custom",
        "staff_channel_id": CHAN,
        "questions": [
            {"label": f"Pick {i}", "style": "choice", "options": ["A", "B"]} for i in range(5)
        ],
    }
    form5, error = svc.form_from_payload(five_choices, [])
    assert error == "" and form5 is not None
    view5 = ChoiceStepView(owner_id=UID, form=form5)
    assert len(view5.children) == 5  # five selects, no room for Continue


def test_panel_and_routes_registered():
    from stoney_verify import help_guides, navigation_registry
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    assert "forms" in {feature.key for feature in navigation_registry.FEATURES}
    assert "forms" in {feature.key for feature in navigation_registry.features_for_category("utilities")}
    assert "forms" in help_guides.HELP_GUIDES
    assert "forms" in surface._FEATURE_ROUTE_KEYS
