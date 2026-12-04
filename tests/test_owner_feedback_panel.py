import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "stoney_verify/commands_ext/public_owner_feedback.py").read_text(encoding="utf-8")
REGISTRY = (ROOT / "stoney_verify/commands_ext/__init__.py").read_text(encoding="utf-8")


def test_panel_registered_in_public_command_profile():
    assert '("public_owner_feedback", "register_public_owner_feedback_commands",' in REGISTRY
    assert '"public_owner_feedback",' in REGISTRY


def test_button_custom_id_and_label_are_stable():
    from stoney_verify.commands_ext import public_owner_feedback as fb

    assert fb.BUTTON_CUSTOM_ID == "dank_shield:owner_feedback:talk_to_owner:v1"
    assert fb.BUTTON_LABEL == "Talk to the Owner Privately"
    view = fb.OwnerFeedbackView()
    assert view.timeout is None  # persistent
    buttons = [c for c in view.children if getattr(c, "custom_id", None)]
    assert len(buttons) == 1
    assert buttons[0].custom_id == fb.BUTTON_CUSTOM_ID
    assert buttons[0].label == "Talk to the Owner Privately"


def test_no_staff_or_ticket_destination_in_module():
    # The message may only ever be DM'd to the guild owner.
    assert "owner.send(" in MODULE
    for forbidden in (
        "create_text_channel",
        "create_ticket",
        "modlog",
        "staff_channel",
        "log_channel",
        "channel.send(",
    ):
        assert forbidden not in MODULE
    # Owner is resolved live from the guild, never hardcoded.
    assert "guild.owner_id" in MODULE or '"owner_id"' in MODULE or "getattr(guild, \"owner_id\"" in MODULE
    assert "629459300854661120" not in MODULE


def _fake_interaction(owner_send=None, owner_id=4242):
    owner = SimpleNamespace(id=owner_id, send=owner_send or AsyncMock())
    guild = SimpleNamespace(
        id=781001,
        name="Test Guild",
        owner_id=owner_id,
        get_member=lambda uid: owner if uid == owner_id else None,
        fetch_member=AsyncMock(side_effect=AssertionError("cache hit expected")),
    )
    sender = SimpleNamespace(id=9001, mention="<@9001>", bot=False)
    sender.__str__ = lambda self: "memberone"
    interaction = SimpleNamespace(
        guild=guild,
        user=sender,
        client=SimpleNamespace(fetch_user=AsyncMock()),
        response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock()),
    )
    return interaction, owner


def test_modal_submit_dms_owner_only_and_confirms_ephemerally():
    from stoney_verify.commands_ext import public_owner_feedback as fb

    interaction, owner = _fake_interaction()
    modal = fb.OwnerFeedbackModal()
    modal.message._value = "A staff member made me uncomfortable."
    asyncio.run(modal.on_submit(interaction))

    owner.send.assert_awaited_once()
    sent_text = owner.send.await_args.args[0]
    assert "A staff member made me uncomfortable." in sent_text
    assert "9001" in sent_text  # sender identified to the owner only
    interaction.response.send_message.assert_awaited_once()
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs.get("ephemeral") is True
    assert "owner only" in interaction.response.send_message.await_args.args[0]


def test_dm_closed_failure_is_ephemeral_error_with_no_fallback():
    from stoney_verify.commands_ext import public_owner_feedback as fb

    failing_send = AsyncMock(side_effect=RuntimeError("DMs closed"))
    interaction, owner = _fake_interaction(owner_send=failing_send)
    modal = fb.OwnerFeedbackModal()
    modal.message._value = "hello"
    asyncio.run(modal.on_submit(interaction))

    failing_send.assert_awaited_once()
    interaction.response.send_message.assert_awaited_once()
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs.get("ephemeral") is True
    assert "couldn't deliver" in interaction.response.send_message.await_args.args[0]


def test_button_press_opens_modal():
    from stoney_verify.commands_ext import public_owner_feedback as fb

    interaction, _owner = _fake_interaction()
    view = fb.OwnerFeedbackView()
    button = view.children[0]
    asyncio.run(button.callback(interaction))
    interaction.response.send_modal.assert_awaited_once()
    modal_arg = interaction.response.send_modal.await_args.args[0]
    assert isinstance(modal_arg, fb.OwnerFeedbackModal)


def test_view_dispatches_after_ready_registration():
    """Registration-proof: the view added via the on_ready listener must
    have a live stopped-future and actually dispatch a press (a view built
    at import time is silently discarded by discord.py's ViewStore)."""
    import contextlib

    import discord
    from discord.ui.view import ViewStore
    from stoney_verify.commands_ext import public_owner_feedback as fb

    class FakeReadyBot:
        def __init__(self):
            self.store = ViewStore(SimpleNamespace())
            self.views = []
            self.listeners = {}

        def add_view(self, view, message_id=None):
            self.views.append(view)
            self.store.add_view(view, message_id=message_id)

        def add_listener(self, coro_fn, name):
            self.listeners.setdefault(name, []).append(coro_fn)

    async def main():
        bot = FakeReadyBot()
        fb._registered = False
        try:
            fb.register_public_owner_feedback_commands(bot, None)
            assert bot.views == []  # nothing constructed at registration time
            for listener in list(bot.listeners.get("on_ready", [])):
                await listener()
            for listener in list(bot.listeners.get("on_ready", [])):
                await listener()  # reconnect refire: still exactly one view
            assert len(bot.views) == 1
            view = bot.views[0]
            stopped = view._BaseView__stopped
            assert stopped is not None and not stopped.done()
            key = (discord.ComponentType.button.value, fb.BUTTON_CUSTOM_ID)
            item = bot.store._views[None][key]
            task = view._dispatch_item(item, SimpleNamespace(data=None))
            assert task is not None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        finally:
            fb._registered = False

    asyncio.run(main())


def test_view_registration_is_deferred_to_on_ready():
    from stoney_verify.commands_ext import public_owner_feedback as fb

    listeners = {}
    bot = SimpleNamespace(
        add_view=MagicMock(),
        add_listener=lambda coro_fn, name: listeners.setdefault(name, coro_fn),
    )
    fb._registered = False
    try:
        fb.register_public_owner_feedback_commands(bot, None)
        # Not constructed/added at import-registration time.
        bot.add_view.assert_not_called()
        assert "on_ready" in listeners
        asyncio.run(listeners["on_ready"]())
        bot.add_view.assert_called_once()
        registered_view = bot.add_view.call_args.args[0]
        assert isinstance(registered_view, fb.OwnerFeedbackView)
        assert bot._owner_feedback_view_registered is True
    finally:
        fb._registered = False
