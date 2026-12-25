from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from stoney_verify import verify_ui
from stoney_verify.verification_new import staff_appeal as sa
from stoney_verify.verification_new import service as verification_service

ROOT = Path(__file__).resolve().parents[1]

GUILD_ID = 1514374173517152418
CHANNEL_ID = 424242
OWNER_ID = 111111111111111111
STAFF_ID = 222222222222222222


# ----------------------------------------------------------------------
# Pure helpers: custom ids + privacy record shape
# ----------------------------------------------------------------------

def test_custom_id_roundtrip() -> None:
    for action in (sa.VERIFY_ACTION, sa.DENY_ACTION):
        cid = sa.appeal_decision_custom_id(action, OWNER_ID)
        assert cid.startswith("sv:verify:")
        assert sa.parse_appeal_decision_custom_id(cid) == (action, OWNER_ID)


def test_custom_id_parse_rejects_garbage() -> None:
    assert sa.parse_appeal_decision_custom_id("") is None
    assert sa.parse_appeal_decision_custom_id("sv:verify:appeal") is None
    assert sa.parse_appeal_decision_custom_id("sv:verify:appealverify:0") is None
    assert sa.parse_appeal_decision_custom_id("sv:verify:appealverify:abc") is None
    assert sa.parse_appeal_decision_custom_id("other:verify:appealverify:5") is None


def test_decision_record_shape_is_privacy_allowlist() -> None:
    record = sa.build_staff_appeal_decision_record(
        result="approved",
        staff_id=STAFF_ID,
        user_id=OWNER_ID,
        channel_id=CHANNEL_ID,
    )
    assert set(record.keys()) == {
        "result",
        "method",
        "decided_by",
        "decided_at",
        "user_id",
        "channel_id",
    }
    assert record["method"] == "staff_appeal"
    assert record["result"] == "approved"
    assert record["decided_by"] == STAFF_ID
    # No field can carry ID content.
    for forbidden in ("name", "date_of_birth", "dob", "document", "image", "address", "id_number"):
        assert forbidden not in record


def test_decision_record_result_is_constrained() -> None:
    record = sa.build_staff_appeal_decision_record(
        result="whatever",
        staff_id=STAFF_ID,
        user_id=OWNER_ID,
        channel_id=CHANNEL_ID,
    )
    assert record["result"] == "other"


def test_service_records_staff_appeal_as_method() -> None:
    assert (
        verification_service._verification_source_from_decision("APPROVED (STAFF APPEAL)")
        == "staff_appeal"
    )
    assert (
        verification_service._verification_source_from_decision("DENIED (STAFF APPEAL)")
        == "staff_appeal"
    )
    # Existing mappings are untouched.
    assert (
        verification_service._verification_source_from_decision("APPROVED")
        == "ticket_staff_approval"
    )


# ----------------------------------------------------------------------
# View shape + registration class
# ----------------------------------------------------------------------

def test_view_is_persistent_with_verify_and_deny_buttons() -> None:
    view = sa.StaffAppealDecisionView(owner_id=OWNER_ID)
    assert view.timeout is None
    buttons = list(view.children)
    assert len(buttons) == 2
    labels = {b.label for b in buttons}
    assert labels == {"Verify", "Deny"}
    ids = {b.custom_id for b in buttons}
    assert ids == {
        sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID),
        sa.appeal_decision_custom_id(sa.DENY_ACTION, OWNER_ID),
    }
    assert all(not b.disabled for b in buttons)


def test_decided_view_has_both_buttons_disabled() -> None:
    view = sa.StaffAppealDecisionView(owner_id=OWNER_ID, decided=True)
    assert all(b.disabled for b in view.children)


def test_dispatch_is_via_raw_interaction_router() -> None:
    # The whole sv:verify:* family is dispatched by the raw on_interaction
    # router, not bot.add_view — the healthy registration class in this
    # codebase. The router must reach verify_ui before the persistent-view
    # early return, and verify_ui must handle the new actions.
    handlers_src = (ROOT / "stoney_verify" / "interaction_handlers.py").read_text()
    router = handlers_src[handlers_src.index("async def handle_component_interaction"):]
    assert router.index("maybe_handle_verify_ui_interaction") < router.index(
        "_is_persistent_view_managed_custom_id"
    )
    verify_ui_src = (ROOT / "stoney_verify" / "verify_ui.py").read_text()
    assert '"appealverify", "appealdeny"' in verify_ui_src
    assert "post_staff_appeal_panel" in verify_ui_src
    transcripts_src = (ROOT / "stoney_verify" / "transcripts.py").read_text()
    assert "post_staff_appeal_panel" in transcripts_src


def test_panel_and_result_embeds() -> None:
    panel = sa.build_staff_appeal_panel_embed(member_id=OWNER_ID)
    assert panel.footer.text == sa.STAFF_APPEAL_PANEL_MARKER

    record = sa.build_staff_appeal_decision_record(
        result="approved", staff_id=STAFF_ID, user_id=OWNER_ID, channel_id=CHANNEL_ID
    )
    ok_embed = sa.build_staff_appeal_result_embed(record)
    assert "Verified" in ok_embed.title
    assert "Unverified" in ok_embed.description

    record_d = sa.build_staff_appeal_decision_record(
        result="declined", staff_id=STAFF_ID, user_id=OWNER_ID, channel_id=CHANNEL_ID
    )
    deny_embed = sa.build_staff_appeal_result_embed(record_d)
    assert "Denied" in deny_embed.title
    assert "Didit" in deny_embed.description and "Shufti" in deny_embed.description
    assert "Ask Staff" in deny_embed.description  # re-appeal path is named


# ----------------------------------------------------------------------
# Panel posting: dedupe + re-post after a decision
# ----------------------------------------------------------------------

class FakeMessage:
    def __init__(self, *, embeds=None, view=None):
        self.view = view
        self.embeds = list(embeds or [])
        self.author = SimpleNamespace(id=999)
        self.components = []
        self.edits: list[dict] = []
        if view is not None:
            self._set_components(view)

    def _set_components(self, view):
        self.components = [
            SimpleNamespace(
                children=[SimpleNamespace(disabled=bool(b.disabled)) for b in view.children]
            )
        ]

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if kwargs.get("view") is not None:
            self._set_components(kwargs["view"])


_SENT_BY_CHANNEL: dict[int, list] = {}


def sent_of(channel) -> list:
    return _SENT_BY_CHANNEL.setdefault(int(channel.id), [])


class FakeTextChannel(discord.TextChannel):
    """A real TextChannel (isinstance checks pass) with faked IO."""

    async def send(self, *args, **kwargs):
        msg = FakeMessage(
            embeds=[kwargs["embed"]] if kwargs.get("embed") else [],
            view=kwargs.get("view"),
        )
        sent_of(self).append(msg)
        return msg

    async def history(self, limit=80):
        for msg in reversed(sent_of(self)[-limit:]):
            yield msg


def make_channel():
    channel = object.__new__(FakeTextChannel)
    channel.id = CHANNEL_ID
    channel.name = "ticket-0049"
    sent_of(channel).clear()
    return channel


def test_post_panel_dedupes_and_reposts_after_decision() -> None:
    sa.clear_appeal_decided(CHANNEL_ID)
    channel = make_channel()

    async def run():
        first = await sa.post_staff_appeal_panel(channel, owner_id=OWNER_ID)
        second = await sa.post_staff_appeal_panel(channel, owner_id=OWNER_ID)
        sa.mark_appeal_decided(CHANNEL_ID, "declined")
        # Simulate the handler disabling the decided panel's buttons.
        await sa.disable_staff_appeal_panel(sent_of(channel)[0], owner_id=OWNER_ID)
        third = await sa.post_staff_appeal_panel(channel, owner_id=OWNER_ID)
        return first, second, third

    first, second, third = asyncio.run(run())
    assert first == "posted"
    assert second == "existing"
    assert third == "posted"  # a fresh appeal after a denial gets a live panel
    assert len(sent_of(channel)) == 2
    sa.clear_appeal_decided(CHANNEL_ID)


# ----------------------------------------------------------------------
# Handler behavior: staff gate, verify, deny, double decision
# ----------------------------------------------------------------------

def make_member(user_id: int):
    member = object.__new__(discord.Member)
    member._user = SimpleNamespace(id=user_id)
    return member


class FakeResponse:
    def __init__(self):
        self._done = False

    def is_done(self):
        return self._done

    async def defer(self, **kwargs):
        self._done = True

    async def send_message(self, *args, **kwargs):
        self._done = True


class FakeFollowup:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def make_interaction(*, user, channel, guild, panel_message):
    interaction = SimpleNamespace()
    interaction.data = {"custom_id": panel_message.custom_id}
    interaction.user = user
    interaction.guild = guild
    interaction.channel = channel
    interaction.message = panel_message
    interaction.response = FakeResponse()
    interaction.followup = FakeFollowup()
    return interaction


class FakePanelMessage:
    def __init__(self, custom_id: str, owner_id: int):
        embed = discord.Embed(title="panel")
        embed.add_field(name="👤 User", value=f"<@{owner_id}>\n`{owner_id}`")
        self.embeds = [embed]
        self.custom_id = custom_id
        self.edits: list[dict] = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


@pytest.fixture()
def harness(monkeypatch):
    sa.clear_appeal_decided(CHANNEL_ID)
    channel = make_channel()
    owner = make_member(OWNER_ID)
    staff = make_member(STAFF_ID)
    guild = SimpleNamespace(
        id=GUILD_ID,
        get_member=lambda uid: {OWNER_ID: owner, STAFF_ID: staff}.get(int(uid)),
        fetch_member=None,
    )

    async def _fetch_member(uid):
        member = guild.get_member(uid)
        if member is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="NF"), {"code": 10007, "message": "Unknown Member"})
        return member

    guild.fetch_member = _fetch_member
    channel.guild = guild

    monkeypatch.setattr(verify_ui, "_is_staff_member", lambda m: int(getattr(m, "id", 0)) == STAFF_ID)

    async def _find_owner(chan, tries=2, delay=0.25):
        return owner

    monkeypatch.setattr(verify_ui, "find_ticket_owner_retry", _find_owner)

    calls: dict[str, Any] = {"approve": [], "deny": []}

    async def _approve(**kwargs):
        calls["approve"].append(kwargs)
        return {"ok": True, "message": "Approved."}

    async def _deny(**kwargs):
        calls["deny"].append(kwargs)
        return {"ok": True, "message": "Denied and saved."}

    monkeypatch.setattr(verification_service, "approve_verification", _approve)
    monkeypatch.setattr(verification_service, "deny_verification", _deny)

    yield SimpleNamespace(channel=channel, owner=owner, staff=staff, guild=guild, calls=calls)
    sa.clear_appeal_decided(CHANNEL_ID)


def run_handler(interaction):
    return asyncio.run(
        verify_ui.maybe_handle_verify_ui_interaction(interaction, site_url="https://example.invalid")
    )


def test_non_staff_press_is_refused(harness) -> None:
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID), OWNER_ID)
    interaction = make_interaction(user=harness.owner, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(interaction) is True
    assert harness.calls["approve"] == [] and harness.calls["deny"] == []
    texts = [str(a) for a, _ in interaction.followup.sent]
    assert any("Staff only" in t for t in texts)


def test_staff_verify_calls_service_and_locks_panel(harness) -> None:
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID), OWNER_ID)
    interaction = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(interaction) is True

    assert len(harness.calls["approve"]) == 1
    call = harness.calls["approve"][0]
    assert call["token"] == ""
    assert call["decision_text"] == "APPROVED (STAFF APPEAL)"
    assert call["close_after"] is False
    assert call["staff_member"] is harness.staff
    assert call["owner"] is harness.owner

    # Panel buttons were disabled on the message itself.
    assert panel.edits, "panel message was not edited"
    view = panel.edits[-1]["view"]
    assert all(b.disabled for b in view.children)

    # A result embed was posted in the ticket.
    posted = [m for m in sent_of(harness.channel) if m.embeds]
    assert any("Verified by Staff Appeal" in (m.embeds[0].title or "") for m in posted)
    assert sa.appeal_decision_for(CHANNEL_ID) == "approved"


def test_staff_deny_keeps_ticket_open_and_marks_decided(harness) -> None:
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.DENY_ACTION, OWNER_ID), OWNER_ID)
    interaction = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(interaction) is True

    assert len(harness.calls["deny"]) == 1
    call = harness.calls["deny"][0]
    assert call["decision_text"] == "DENIED (STAFF APPEAL)"
    assert call["close_after"] is False  # member stays, can use Didit/Shufti or re-appeal
    assert harness.calls["approve"] == []

    posted = [m for m in sent_of(harness.channel) if m.embeds]
    assert any("Denied" in (m.embeds[0].title or "") for m in posted)
    assert sa.appeal_decision_for(CHANNEL_ID) == "declined"


def test_second_decision_is_blocked(harness) -> None:
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID), OWNER_ID)
    first = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(first) is True

    panel2 = FakePanelMessage(sa.appeal_decision_custom_id(sa.DENY_ACTION, OWNER_ID), OWNER_ID)
    second = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel2)
    assert run_handler(second) is True
    assert len(harness.calls["approve"]) == 1
    assert harness.calls["deny"] == []
    texts = [str(a) for a, _ in second.followup.sent]
    assert any("already been decided" in t for t in texts)


def test_service_failure_leaves_panel_live(harness, monkeypatch) -> None:
    async def _approve_fail(**kwargs):
        return {"ok": False, "message": "Roles unavailable."}

    monkeypatch.setattr(verification_service, "approve_verification", _approve_fail)
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID), OWNER_ID)
    interaction = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(interaction) is True
    assert panel.edits == []  # not disabled — staff can retry
    assert sa.appeal_decision_for(CHANNEL_ID) is None


# ----------------------------------------------------------------------
# Staff gates: the real _is_staff_member helpers in verify_ui + service
#
# Regression for the ticket-0054 incident: globals.is_staff only passes
# the guild owner, an Administrator, or the STAFF_ROLE_ID role — and
# STAFF_ROLE_ID is unset in production, so a Moderator/Admin holding
# Manage Channels + Manage Messages (no Administrator) was refused as
# "Staff only". Both gates must treat those moderation permissions as
# staff even when is_staff says no.
# ----------------------------------------------------------------------

GATE_GUILD_OWNER_ID = 333333333333333333


def _gate_member(user_id: int, perms: discord.Permissions, monkeypatch) -> discord.Member:
    """A real discord.Member shell whose guild_permissions are pinned.

    Roles resolve to [] (fake guild has no roles), so the STAFF_ROLE_ID
    role branch can never match — exactly the production setup.
    """
    monkeypatch.setattr(
        discord.Member,
        "guild_permissions",
        property(lambda self: self._permissions),
    )
    guild = SimpleNamespace(
        id=GUILD_ID,
        owner_id=GATE_GUILD_OWNER_ID,
        get_role=lambda role_id: None,
        default_role=None,
    )
    member = object.__new__(discord.Member)
    member._user = SimpleNamespace(id=user_id)
    member.guild = guild
    member._roles = []
    member.timed_out_until = None
    member._permissions = perms
    return member


def test_staff_gate_permission_holder_passes_both_gates(monkeypatch) -> None:
    perms = discord.Permissions(manage_channels=True, manage_messages=True)
    member = _gate_member(STAFF_ID, perms, monkeypatch)
    # The narrow checker alone refuses this member (no Administrator, no
    # configured staff role) — the permission OR-branch is what saves it.
    from stoney_verify.globals import is_staff as narrow_is_staff

    assert narrow_is_staff(member) is False
    assert verify_ui._is_staff_member(member) is True
    assert verification_service._is_staff_member(member) is True


def test_staff_gate_plain_member_fails_both_gates(monkeypatch) -> None:
    member = _gate_member(OWNER_ID, discord.Permissions.none(), monkeypatch)
    assert verify_ui._is_staff_member(member) is False
    assert verification_service._is_staff_member(member) is False


def test_staff_gate_guild_owner_passes_both_gates(monkeypatch) -> None:
    member = _gate_member(GATE_GUILD_OWNER_ID, discord.Permissions.none(), monkeypatch)
    assert verify_ui._is_staff_member(member) is True
    assert verification_service._is_staff_member(member) is True


def test_staff_gate_non_member_fails_closed() -> None:
    assert verify_ui._is_staff_member(None) is False
    assert verification_service._is_staff_member(None) is False
    assert verify_ui._is_staff_member(SimpleNamespace(id=STAFF_ID)) is False
    assert verification_service._is_staff_member(SimpleNamespace(id=STAFF_ID)) is False


# ----------------------------------------------------------------------
# Choose-your-roles on a staff approval: in-ticket button + durable
# roles-channel link (ticket may be closed right after verification)
# ----------------------------------------------------------------------

ROLES_CHANNEL_ID = 777777777777777777
PANEL_MESSAGE_ID = 888888888888888888


def test_approved_result_embed_links_roles_channel_when_known() -> None:
    record = sa.build_staff_appeal_decision_record(
        result="approved", staff_id=STAFF_ID, user_id=OWNER_ID, channel_id=CHANNEL_ID
    )
    embed = sa.build_staff_appeal_result_embed(record, roles_channel_id=ROLES_CHANNEL_ID)
    assert f"<#{ROLES_CHANNEL_ID}>" in embed.description
    assert "after this ticket closes" in embed.description

    # No configured channel -> no dangling mention, button is the fallback.
    embed_none = sa.build_staff_appeal_result_embed(record)
    assert "<#" not in embed_none.description

    # Denied members get no roles-channel pointer.
    record_d = sa.build_staff_appeal_decision_record(
        result="declined", staff_id=STAFF_ID, user_id=OWNER_ID, channel_id=CHANNEL_ID
    )
    embed_d = sa.build_staff_appeal_result_embed(record_d, roles_channel_id=ROLES_CHANNEL_ID)
    assert f"<#{ROLES_CHANNEL_ID}>" not in embed_d.description


def test_roles_channel_url_shapes() -> None:
    base = f"https://discord.com/channels/{GUILD_ID}/{ROLES_CHANNEL_ID}"
    assert sa.roles_channel_url(GUILD_ID, ROLES_CHANNEL_ID) == base
    assert sa.roles_channel_url(GUILD_ID, ROLES_CHANNEL_ID, PANEL_MESSAGE_ID) == f"{base}/{PANEL_MESSAGE_ID}"
    assert sa.roles_channel_url(GUILD_ID, 0) == ""
    assert sa.roles_channel_url(0, ROLES_CHANNEL_ID) == ""


def test_approved_view_has_choose_roles_and_link_buttons() -> None:
    url = sa.roles_channel_url(GUILD_ID, ROLES_CHANNEL_ID, PANEL_MESSAGE_ID)
    view = sa.build_staff_appeal_approved_view(roles_url=url)
    ids = {b.custom_id for b in view.children if getattr(b, "custom_id", None)}
    assert "sv:verify:provider:choose_roles" in ids
    urls = {b.url for b in view.children if getattr(b, "url", None)}
    assert url in urls
    for b in view.children:
        label = b.label or ""
        # Phone-width guard: a button sharing a view stays short.
        assert len(label) + 2 <= 28

    # Without a known channel the in-ticket button still ships alone.
    view2 = sa.build_staff_appeal_approved_view()
    ids2 = {b.custom_id for b in view2.children if getattr(b, "custom_id", None)}
    assert ids2 == {"sv:verify:provider:choose_roles"}


def test_resolve_roles_channel_prefers_member_setup_state(monkeypatch) -> None:
    async def _fake_state(guild_id, *, refresh=False):
        return {"setup_channel_id": str(ROLES_CHANNEL_ID), "panel_message_id": str(PANEL_MESSAGE_ID)}

    from stoney_verify import member_setup_service
    monkeypatch.setattr(member_setup_service, "load_guild_setup_state", _fake_state)
    channel_obj = SimpleNamespace(id=ROLES_CHANNEL_ID)
    guild = SimpleNamespace(id=GUILD_ID, get_channel=lambda cid: channel_obj if int(cid) == ROLES_CHANNEL_ID else None)
    cid, mid, url = asyncio.run(sa.resolve_roles_channel_target(guild))
    assert (cid, mid) == (ROLES_CHANNEL_ID, PANEL_MESSAGE_ID)
    assert url.endswith(f"/{ROLES_CHANNEL_ID}/{PANEL_MESSAGE_ID}")


def test_resolve_roles_channel_fails_safe_to_zero(monkeypatch) -> None:
    async def _fake_state(guild_id, *, refresh=False):
        return {"setup_channel_id": "", "panel_message_id": ""}

    from stoney_verify import member_setup_service
    monkeypatch.setattr(member_setup_service, "load_guild_setup_state", _fake_state)
    guild = SimpleNamespace(id=GUILD_ID, get_channel=lambda cid: None)
    cid, mid, url = asyncio.run(sa.resolve_roles_channel_target(guild))
    assert (cid, mid, url) == (0, 0, "")


def test_staff_verify_result_message_carries_approved_view(harness, monkeypatch) -> None:
    async def _fake_target(guild):
        return (ROLES_CHANNEL_ID, PANEL_MESSAGE_ID, sa.roles_channel_url(GUILD_ID, ROLES_CHANNEL_ID, PANEL_MESSAGE_ID))

    monkeypatch.setattr(sa, "resolve_roles_channel_target", _fake_target)
    # verify_ui imports the helpers lazily from the module, so the patched
    # attribute is what the handler will call.
    panel = FakePanelMessage(sa.appeal_decision_custom_id(sa.VERIFY_ACTION, OWNER_ID), OWNER_ID)
    interaction = make_interaction(user=harness.staff, channel=harness.channel, guild=harness.guild, panel_message=panel)
    assert run_handler(interaction) is True
    posted = [m for m in sent_of(harness.channel) if m.embeds and "Verified by Staff Appeal" in (m.embeds[0].title or "")]
    assert posted, "approval result was not posted"
    msg = posted[-1]
    assert f"<#{ROLES_CHANNEL_ID}>" in msg.embeds[0].description
    sent_view = getattr(msg, "view", None)
    assert sent_view is not None
    ids = {b.custom_id for b in sent_view.children if getattr(b, "custom_id", None)}
    assert "sv:verify:provider:choose_roles" in ids
    urls = {b.url for b in sent_view.children if getattr(b, "url", None)}
    assert any(str(u).endswith(f"/{ROLES_CHANNEL_ID}/{PANEL_MESSAGE_ID}") for u in urls)
