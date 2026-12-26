from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import ticket_panel_runtime as runtime
from stoney_verify.commands_ext import public_ticket_panel_clean as panel


COMMANDS = Path("stoney_verify/commands.py").read_text(encoding="utf-8")
RUNTIME = Path("stoney_verify/ticket_panel_runtime.py").read_text(encoding="utf-8")


class FakeBot:
    def __init__(self, *, fail_view: bool = False, fail_listener: bool = False) -> None:
        self.views: list[tuple[object, int | None]] = []
        self.listeners: list[tuple[object, str]] = []
        self.fail_view = fail_view
        self.fail_listener = fail_listener

    def add_view(self, view: object, *, message_id: int | None = None) -> None:
        if self.fail_view:
            raise RuntimeError("view registration failed")
        self.views.append((view, message_id))

    def add_listener(self, listener: object, name: str) -> None:
        if self.fail_listener:
            raise RuntimeError("listener registration failed")
        self.listeners.append((listener, name))


def _reset_runtime_state() -> None:
    runtime._RUNTIME_VIEW_REGISTERED = False
    runtime._RUNTIME_FALLBACK_LISTENER_REGISTERED = False
    runtime._RUNTIME_READY_RECONCILER_REGISTERED = False
    runtime._RUNTIME_READY_RECONCILE_STARTED = False
    runtime._RUNTIME_REGISTRATION_ERROR = ""
    runtime._BOUND_PANEL_MESSAGE_IDS.clear()
    panel._PANEL_VIEW_REGISTERED = False
    panel._PANEL_FALLBACK_LISTENER_REGISTERED = False
    panel._PANEL_GROUP_REGISTERED = False
    panel._MENU_SESSIONS.clear()


@pytest.fixture(autouse=True)
def _isolated_runtime_state():
    _reset_runtime_state()
    try:
        yield
    finally:
        _reset_runtime_state()


def test_public_ticket_panel_footer_is_user_facing() -> None:
    embed = panel._panel_embed(SimpleNamespace(name="Guild"))

    assert embed.footer.text == "Guild • Dank Shield ticket panel • choose a category"
    assert "category-menu" not in str(embed.footer.text or "")
    assert embed.fields == []
    assert "private support channel" in str(embed.description or "")
    assert "Panel lifetime" not in str(embed.to_dict())
    assert "Control Center" not in str(embed.to_dict())



def test_public_ticket_button_does_not_disclose_staff_setup_problems(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        details = "Confidential staff role and channel permissions"
        seen: list[tuple[str, dict[str, object]]] = []
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=333),
            user=SimpleNamespace(id=444),
        )

        async def defer(_interaction, _ephemeral) -> bool:
            return True

        async def no_open_ticket(_guild, _member):
            return None

        async def preflight(_guild):
            return None, None, [details], ["Staff-only warning"]

        async def respond(_interaction, content: str, **kwargs):
            seen.append((content, kwargs))

        monkeypatch.setattr(panel, "_defer", defer)
        monkeypatch.setattr(panel, "_member_from_interaction", lambda _i: interaction.user)
        monkeypatch.setattr(panel, "_existing_open", no_open_ticket)
        monkeypatch.setattr(panel, "_ticket_setup_preflight", preflight)
        monkeypatch.setattr(panel, "_staff_check", lambda _i: False)
        monkeypatch.setattr(panel, "_ephemeral", respond)

        await panel._handle_panel_button_core(interaction)
        assert len(seen) == 1
        assert "temporarily unavailable" in seen[0][0]
        assert details not in str(seen)
        assert "embed" not in seen[0][1]

        seen.clear()
        monkeypatch.setattr(panel, "_staff_check", lambda _i: True)
        await panel._handle_panel_button_core(interaction)
        assert len(seen) == 1
        staff_embed = seen[0][1].get("embed")
        assert isinstance(staff_embed, discord.Embed)
        assert details in str(staff_embed.to_dict())

    asyncio.run(scenario())


def test_public_ticket_category_menu_hides_staff_warnings(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        private_warning = "Staff-only category permission warning"
        seen: list[tuple[str, dict[str, object]]] = []
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=333),
            user=SimpleNamespace(id=444),
        )

        async def defer(_interaction, _ephemeral) -> bool:
            return True

        async def no_open_ticket(_guild, _member):
            return None

        async def preflight(_guild):
            return None, None, [], [private_warning]

        async def rows(_guild):
            return ([{"slug": "support", "name": "Support", "description": "Get help"}], "internal fallback state")

        async def respond(_interaction, content: str, **kwargs):
            seen.append((content, kwargs))

        monkeypatch.setattr(panel, "_defer", defer)
        monkeypatch.setattr(panel, "_member_from_interaction", lambda _i: interaction.user)
        monkeypatch.setattr(panel, "_existing_open", no_open_ticket)
        monkeypatch.setattr(panel, "_ticket_setup_preflight", preflight)
        monkeypatch.setattr(panel, "_load_rows", rows)
        monkeypatch.setattr(panel, "_new_menu_session", lambda *_a: "session")
        monkeypatch.setattr(panel, "_staff_check", lambda _i: False)
        monkeypatch.setattr(panel, "_ephemeral", respond)

        await panel._handle_panel_button_core(interaction)
        assert len(seen) == 1
        embed = seen[0][1]["embed"]
        assert isinstance(embed, discord.Embed)
        assert embed.title == "Create Ticket"
        assert not embed.fields
        assert private_warning not in str(embed.to_dict())
        assert isinstance(seen[0][1]["view"], panel.TicketSelectView)

    asyncio.run(scenario())


async def _fire_ready(fake_bot: FakeBot) -> None:
    for listener, name in list(fake_bot.listeners):
        if name == "on_ready":
            await listener()


def _stub_ready_reconcile(monkeypatch) -> None:
    async def _no_reconcile(_bot) -> None:
        return None

    monkeypatch.setattr(
        runtime, "_reconcile_ticket_panels_after_ready", _no_reconcile
    )


def test_runtime_installs_persistent_view_and_independent_fallback(monkeypatch) -> None:
    fake_bot = FakeBot()
    sentinel_view = object()
    monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: sentinel_view)
    _stub_ready_reconcile(monkeypatch)

    assert runtime.install_public_ticket_panel_runtime(fake_bot, strict=True) is True
    # The view is NOT constructed at install (import) time — a view built
    # with no running event loop is born dead and discord.py silently
    # discards every press on it. Construction is deferred to on_ready.
    assert fake_bot.views == []
    assert len(fake_bot.listeners) == 2
    assert fake_bot.listeners[0] == (
        runtime._ticket_panel_fallback_listener,
        "on_interaction",
    )
    assert fake_bot.listeners[1][1] == "on_ready"
    assert runtime.ticket_panel_runtime_status()["ready"] is True
    assert panel._PANEL_VIEW_REGISTERED is False
    assert panel._PANEL_FALLBACK_LISTENER_REGISTERED is True

    asyncio.run(_fire_ready(fake_bot))

    assert fake_bot.views == [(sentinel_view, None)]
    assert panel._PANEL_VIEW_REGISTERED is True
    assert panel._PANEL_FALLBACK_LISTENER_REGISTERED is True


def test_runtime_install_is_idempotent(monkeypatch) -> None:
    fake_bot = FakeBot()
    monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: object())
    _stub_ready_reconcile(monkeypatch)

    assert runtime.install_public_ticket_panel_runtime(fake_bot, strict=True) is True
    assert runtime.install_public_ticket_panel_runtime(fake_bot, strict=True) is True
    assert len(fake_bot.views) == 0
    assert len(fake_bot.listeners) == 2

    asyncio.run(_fire_ready(fake_bot))
    asyncio.run(_fire_ready(fake_bot))
    assert len(fake_bot.views) == 1
    assert len(fake_bot.listeners) == 2


def test_clean_registrar_reuses_runtime_without_duplicate_discord_bindings(
    monkeypatch,
) -> None:
    class FakeTree:
        def __init__(self) -> None:
            self.commands: list[object] = []

        def get_command(self, _name: str, guild=None):
            return None

        def remove_command(self, _name: str, guild=None):
            return None

        def add_command(self, command: object) -> None:
            self.commands.append(command)

    fake_bot = FakeBot()
    monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: object())
    _stub_ready_reconcile(monkeypatch)

    assert runtime.install_public_ticket_panel_runtime(fake_bot, strict=True) is True
    before_views = list(fake_bot.views)
    before_listeners = list(fake_bot.listeners)

    tree = FakeTree()
    panel.register_public_ticket_panel_clean(fake_bot, tree)

    assert fake_bot.views == before_views
    assert fake_bot.listeners == before_listeners
    assert len(tree.commands) == 1
    # The registrar mirrors the runtime's current status: the view is
    # only marked registered once the deferred on_ready registration
    # has actually run.
    assert panel._PANEL_VIEW_REGISTERED is False
    assert panel._PANEL_FALLBACK_LISTENER_REGISTERED is True

    asyncio.run(_fire_ready(fake_bot))
    assert panel._PANEL_VIEW_REGISTERED is True


def test_runtime_remains_operational_when_primary_view_registration_fails(monkeypatch) -> None:
    fake_bot = FakeBot(fail_view=True)
    monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: object())
    _stub_ready_reconcile(monkeypatch)

    assert runtime.install_public_ticket_panel_runtime(fake_bot, strict=True) is True
    assert len(fake_bot.listeners) == 2

    # The deferred registration is attempted on ready and fails there;
    # the fallback listener keeps the runtime operational meanwhile.
    asyncio.run(_fire_ready(fake_bot))

    status = runtime.ticket_panel_runtime_status()
    assert status["persistent_view_registered"] is False
    assert status["fallback_listener_registered"] is True
    assert "view registration failed" in status["error"]
    assert len(fake_bot.listeners) == 2


def test_strict_runtime_fails_closed_when_no_interaction_path_can_register(monkeypatch) -> None:
    fake_bot = FakeBot(fail_view=True, fail_listener=True)
    monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: object())

    with pytest.raises(RuntimeError, match="no registered interaction handler"):
        runtime.install_public_ticket_panel_runtime(fake_bot, strict=True)
    status = runtime.ticket_panel_runtime_status()
    assert status["ready"] is False
    assert "listener registration failed" in status["error"]


def test_saved_current_application_panel_binds_exact_message_without_rest(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        class FakeTextChannel:
            id = 444

        class FakeGuild:
            id = 333
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        fake_bot = FakeBot()
        sentinel_view = object()
        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: sentinel_view)

        result = await runtime._reconcile_saved_ticket_panel(
            fake_bot,
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
                runtime._TICKET_PANEL_APPLICATION_ID_KEY: "222",
                runtime._PUBLIC_PANEL_EMBED_VERSION_KEY: panel.PUBLIC_PANEL_EMBED_VERSION,
            },
            allow_legacy_rest=False,
        )

        assert result == "bound"
        assert fake_bot.views == [(sentinel_view, 555)]

    asyncio.run(scenario())



def test_existing_public_ticket_panel_is_sanitized_once_without_reposting(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        original = discord.Embed(
            title="🎫 Need help? Open a ticket",
            description="Existing guild-customized public guidance.",
        )
        original.add_field(name="How it works", value="Choose a category.", inline=False)
        original.add_field(
            name="Panel lifetime",
            value=(
                "Stale private controls fall back to the Control Center. "
                "Health checks setup, permissions, roles, and boot registration."
            ),
            inline=False,
        )
        edits: list[dict[str, object]] = []
        identities: list[tuple[int, int, int]] = []

        class FakeMessage:
            id = 555
            author = SimpleNamespace(id=222)
            components = [
                SimpleNamespace(custom_id=panel.PANEL_BUTTON_CUSTOM_ID, children=[])
            ]
            embeds = [original]

            async def edit(self, **kwargs) -> None:
                edits.append(kwargs)

        class FakeTextChannel:
            id = 444

        class FakeGuild:
            id = 333
            name = "Guild"
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        async def fake_fetch(_channel, message_id, **_kwargs):
            assert message_id == 555
            return FakeMessage()

        async def fake_persist(guild, channel, message):
            identities.append((guild.id, channel.id, message.id))

        async def no_reserve(*_args, **_kwargs) -> None:
            pass

        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(runtime, "fetch_message_with_api_safety", fake_fetch)
        monkeypatch.setattr(runtime, "_reserve_recovery_requests", no_reserve)
        monkeypatch.setattr(runtime, "_persist_ticket_panel_identity", fake_persist)

        bot = FakeBot()
        result = await runtime._reconcile_saved_ticket_panel(
            bot,
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
                runtime._TICKET_PANEL_APPLICATION_ID_KEY: "222",
            },
            allow_legacy_rest=True,
        )

        assert result == "migrated_current"
        assert identities == [(333, 444, 555)]
        assert len(edits) == 1
        assert set(edits[0]) == {"embed"}
        refreshed = edits[0]["embed"]
        assert isinstance(refreshed, discord.Embed)
        assert refreshed.description == original.description
        assert [field.name for field in refreshed.fields] == ["How it works"]
        assert [field.name for field in original.fields] == ["How it works", "Panel lifetime"]
        assert len(bot.views) == 1
        assert bot.views[0][1] == 555

    asyncio.run(scenario())


def test_existing_current_panel_without_leaked_details_is_not_reedited(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        edits: list[dict[str, object]] = []
        writes: list[int] = []

        class FakeTextChannel:
            id = 444

        class FakeGuild:
            id = 333
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        async def fake_fetch(_channel, _message_id, **_kwargs):
            embed = discord.Embed(title="🎫 Need help? Open a ticket")
            return SimpleNamespace(
                id=555,
                author=SimpleNamespace(id=222),
                embeds=[embed],
                components=[
                    SimpleNamespace(custom_id=panel.PANEL_BUTTON_CUSTOM_ID, children=[])
                ],
                edit=lambda **kwargs: edits.append(kwargs),
            )

        async def fake_persist(_guild, _channel, message):
            writes.append(message.id)

        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(runtime, "fetch_message_with_api_safety", fake_fetch)
        monkeypatch.setattr(runtime, "_persist_ticket_panel_identity", fake_persist)
        result = await runtime._reconcile_saved_ticket_panel(
            FakeBot(),
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
                runtime._TICKET_PANEL_APPLICATION_ID_KEY: "222",
            },
            allow_legacy_rest=True,
        )
        assert result == "migrated_current"
        assert edits == []
        assert writes == [555]

    asyncio.run(scenario())


def test_legacy_saved_current_bot_panel_persists_application_identity(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        writes: list[tuple[int, int, int]] = []

        class FakeTextChannel:
            id = 444

            async def fetch_message(self, message_id: int):
                assert message_id == 555
                return SimpleNamespace(
                    id=555,
                    author=SimpleNamespace(id=222),
                    components=[
                        SimpleNamespace(
                            custom_id=panel.PANEL_BUTTON_CUSTOM_ID,
                            children=[],
                        )
                    ],
                    embeds=[],
                )

        class FakeGuild:
            id = 333
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        async def no_reserve(*args, **kwargs) -> None:
            return None

        async def fake_persist(guild, channel, message) -> None:
            writes.append((guild.id, channel.id, message.id))

        fake_bot = FakeBot()
        sentinel_view = object()
        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(runtime, "_reserve_recovery_requests", no_reserve)
        monkeypatch.setattr(runtime, "_persist_ticket_panel_identity", fake_persist)
        monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: sentinel_view)

        result = await runtime._reconcile_saved_ticket_panel(
            fake_bot,
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
            },
            allow_legacy_rest=True,
        )

        assert result == "migrated_current"
        assert writes == [(333, 444, 555)]
        assert fake_bot.views == [(sentinel_view, 555)]

    asyncio.run(scenario())


def test_legacy_v6_current_bot_panel_is_upgraded_to_canonical_view(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        edits: list[tuple[object, object]] = []
        writes: list[tuple[int, int, int]] = []

        class FakeMessage:
            id = 555
            author = SimpleNamespace(id=222)
            components = [
                SimpleNamespace(
                    custom_id="sv:ticket:panel:create:v6",
                    children=[],
                )
            ]
            embeds = [
                SimpleNamespace(
                    title="🎫 Need help? Open a ticket",
                    footer=SimpleNamespace(
                        text="Guild • Dank Shield ticket panel • category-menu"
                    ),
                )
            ]

            async def edit(self, *, embed, view) -> None:
                edits.append((embed, view))

        class FakeTextChannel:
            id = 444

            async def fetch_message(self, message_id: int):
                assert message_id == 555
                return FakeMessage()

        class FakeGuild:
            id = 333
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        async def no_reserve(*args, **kwargs) -> None:
            return None

        async def fake_persist(guild, channel, message) -> None:
            writes.append((guild.id, channel.id, message.id))

        fake_bot = FakeBot()
        sentinel_view = object()
        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(runtime, "_reserve_recovery_requests", no_reserve)
        monkeypatch.setattr(runtime, "_persist_ticket_panel_identity", fake_persist)
        monkeypatch.setattr(panel, "PublicCreateTicketPanelView", lambda: sentinel_view)
        monkeypatch.setattr(
            panel,
            "_panel_embed",
            lambda _guild: SimpleNamespace(title="canonical"),
        )

        result = await runtime._reconcile_saved_ticket_panel(
            fake_bot,
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
            },
            allow_legacy_rest=True,
        )

        assert result == "migrated_current"
        assert len(edits) == 1
        assert edits[0][1] is sentinel_view
        assert writes == [(333, 444, 555)]
        assert fake_bot.views == [(sentinel_view, 555)]

    asyncio.run(scenario())


def test_foreign_saved_panel_is_replaced_and_rebound(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        class FakeTextChannel:
            id = 444

            async def fetch_message(self, message_id: int):
                assert message_id == 555
                return SimpleNamespace(
                    id=555,
                    author=SimpleNamespace(id=999),
                    components=[],
                    embeds=[
                        SimpleNamespace(
                            title="🎫 Need help? Open a ticket",
                            footer=SimpleNamespace(
                                text="Old Guild • Dank Shield ticket panel • category-menu"
                            ),
                        )
                    ],
                )

        class FakeGuild:
            id = 333
            me = SimpleNamespace(id=222)

            def get_channel(self, channel_id: int):
                assert channel_id == 444
                return FakeTextChannel()

        replacement = SimpleNamespace(id=777)
        calls: list[str] = []

        async def no_reserve(*args, **kwargs) -> None:
            return None

        async def fake_post(_bot, _channel):
            calls.append("post")
            return replacement

        async def fake_delete(_message):
            calls.append("delete")
            return True

        monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
        monkeypatch.setattr(runtime, "_reserve_recovery_requests", no_reserve)
        monkeypatch.setattr(runtime, "_post_current_ticket_panel", fake_post)
        monkeypatch.setattr(
            runtime,
            "_delete_stale_foreign_panel_if_safe",
            fake_delete,
        )

        result = await runtime._reconcile_saved_ticket_panel(
            FakeBot(),
            FakeGuild(),
            {
                "ticket_panel_channel_id": "444",
                "ticket_panel_message_id": "555",
                runtime._TICKET_PANEL_APPLICATION_ID_KEY: "999",
            },
            allow_legacy_rest=True,
        )

        assert result == "replaced_foreign_deleted"
        assert calls == ["post", "delete"]

    asyncio.run(scenario())


def test_fallback_only_delegates_clean_ticket_custom_id(monkeypatch) -> None:
    async def scenario() -> None:
        calls: list[object] = []

        async def no_sleep(_seconds: float) -> None:
            return None

        async def fake_handler(interaction) -> None:
            calls.append(interaction)

        class Response:
            def __init__(self, done: bool = False) -> None:
                self.done = done

            def is_done(self) -> bool:
                return self.done

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        monkeypatch.setattr(panel, "handle_public_ticket_panel_click", fake_handler)

        clean = SimpleNamespace(
            id=101,
            type=discord.InteractionType.component,
            data={"custom_id": panel.PANEL_BUTTON_CUSTOM_ID},
            response=Response(),
        )
        already_acknowledged = SimpleNamespace(
            id=102,
            type=discord.InteractionType.component,
            data={"custom_id": panel.PANEL_BUTTON_CUSTOM_ID},
            response=Response(done=True),
        )
        unrelated = SimpleNamespace(
            id=103,
            type=discord.InteractionType.component,
            data={"custom_id": "something:else"},
            response=Response(),
        )

        await runtime._ticket_panel_fallback_listener(unrelated)
        await runtime._ticket_panel_fallback_listener(already_acknowledged)
        await runtime._ticket_panel_fallback_listener(clean)
        assert calls == [clean]

    asyncio.run(scenario())


def test_fallback_recovers_all_known_public_ticket_panel_ids(monkeypatch) -> None:
    async def scenario() -> None:
        calls: list[str] = []

        async def no_sleep(_seconds: float) -> None:
            return None

        async def fake_handler(interaction) -> None:
            calls.append(str(interaction.data["custom_id"]))
            interaction.response.done = True

        class Response:
            def __init__(self) -> None:
                self.done = False

            def is_done(self) -> bool:
                return self.done

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        monkeypatch.setattr(panel, "handle_public_ticket_panel_click", fake_handler)

        for index, custom_id in enumerate(
            sorted(panel.PANEL_BUTTON_CUSTOM_IDS),
            start=1,
        ):
            interaction = SimpleNamespace(
                id=500 + index,
                type=discord.InteractionType.component,
                data={"custom_id": custom_id},
                response=Response(),
            )
            await runtime._ticket_panel_fallback_listener(interaction)

        assert set(calls) == set(panel.PANEL_BUTTON_CUSTOM_IDS)

    asyncio.run(scenario())


def test_category_select_fallback_recovers_missed_temporary_view(monkeypatch, capsys) -> None:
    async def scenario() -> None:
        captured: dict[str, object] = {}

        async def no_sleep(_seconds: float) -> None:
            return None

        class Response:
            def __init__(self) -> None:
                self.done = False
                self.defer_calls = 0

            def is_done(self) -> bool:
                return self.done

            async def defer(self) -> None:
                self.defer_calls += 1
                self.done = True

        guild = SimpleNamespace(id=555)
        user = SimpleNamespace(id=666)
        session_id = panel._new_menu_session(guild.id, user.id)
        rows = [{"slug": "support", "name": "Support"}]

        async def fake_load_rows(_guild):
            return rows, ""

        async def fake_apply_pick(interaction, loaded_rows, owner_id: int, loaded_session_id: str, slug: str) -> None:
            captured["rows"] = loaded_rows
            captured["owner_id"] = owner_id
            captured["session_id"] = loaded_session_id
            captured["interaction"] = interaction
            captured["values"] = [slug]

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        monkeypatch.setattr(panel, "_load_rows", fake_load_rows)
        monkeypatch.setattr(panel, "_apply_ticket_type_pick", fake_apply_pick)

        response = Response()
        interaction = SimpleNamespace(
            id=401,
            type=discord.InteractionType.component,
            data={
                "custom_id": "temporary-random-select-id",
                "component_type": 3,
                "values": ["support"],
            },
            response=response,
            guild=guild,
            user=user,
            message=SimpleNamespace(
                content="Choose a ticket type.",
                embeds=[SimpleNamespace(title="Create Ticket")],
            ),
        )

        await runtime._ticket_panel_fallback_listener(interaction)

        assert response.defer_calls == 1
        assert response.done is True
        assert captured["owner_id"] == user.id
        assert captured["session_id"] == session_id
        assert captured["rows"] == rows
        assert captured["values"] == ["support"]
        assert captured["interaction"] is interaction

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "stage=category_listener_received interaction=401" in output
    assert "stage=category_fallback_dispatch interaction=401" in output
    assert "stage=category_fallback_return interaction=401" in output


def test_category_select_fallback_yields_when_native_view_already_acknowledged(monkeypatch, capsys) -> None:
    async def scenario() -> None:
        async def no_sleep(_seconds: float) -> None:
            return None

        async def forbidden_load_rows(_guild):
            raise AssertionError("fallback must not reload rows after native acknowledgement")

        class Response:
            def is_done(self) -> bool:
                return True

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        monkeypatch.setattr(panel, "_load_rows", forbidden_load_rows)

        interaction = SimpleNamespace(
            id=402,
            type=discord.InteractionType.component,
            data={
                "custom_id": "temporary-random-select-id",
                "component_type": 3,
                "values": ["support"],
            },
            response=Response(),
            guild=SimpleNamespace(id=555),
            user=SimpleNamespace(id=666),
            message=SimpleNamespace(
                content="Choose a ticket type.",
                embeds=[SimpleNamespace(title="Create Ticket")],
            ),
        )
        await runtime._ticket_panel_fallback_listener(interaction)

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "stage=category_listener_received interaction=402" in output
    assert "stage=category_ack_observed_before_fallback interaction=402" in output
    assert "category_fallback_dispatch" not in output


def test_ticket_trace_distinguishes_early_ack_from_fallback(monkeypatch, capsys) -> None:
    async def scenario() -> None:
        async def no_sleep(_seconds: float) -> None:
            return None

        class Response:
            def __init__(self, done: bool = False) -> None:
                self.done = done

            def is_done(self) -> bool:
                return self.done

        async def fake_handler(interaction) -> None:
            interaction.response.done = True

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        monkeypatch.setattr(panel, "handle_public_ticket_panel_click", fake_handler)

        acknowledged = SimpleNamespace(
            id=201,
            type=discord.InteractionType.component,
            data={"custom_id": panel.PANEL_BUTTON_CUSTOM_ID},
            response=Response(done=True),
        )
        recovered = SimpleNamespace(
            id=202,
            type=discord.InteractionType.component,
            data={"custom_id": panel.PANEL_BUTTON_CUSTOM_ID},
            response=Response(done=False),
        )

        await runtime._ticket_panel_fallback_listener(acknowledged)
        await runtime._ticket_panel_fallback_listener(recovered)

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "ticket_panel_trace stage=listener_received interaction=201" in output
    assert "stage=ack_observed_before_fallback interaction=201" in output
    assert "ticket_panel_trace stage=listener_received interaction=202" in output
    assert "stage=fallback_dispatch interaction=202" in output
    assert "stage=fallback_return interaction=202" in output
    assert "response_done=True" in output


def test_ticket_trace_is_scoped_to_clean_panel_id(monkeypatch, capsys) -> None:
    async def scenario() -> None:
        async def no_sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(runtime.asyncio, "sleep", no_sleep)
        unrelated_button = SimpleNamespace(
            id=301,
            type=discord.InteractionType.component,
            data={"custom_id": "unrelated:component"},
            response=SimpleNamespace(is_done=lambda: False),
        )
        unrelated_select = SimpleNamespace(
            id=302,
            type=discord.InteractionType.component,
            data={
                "custom_id": "unrelated:select",
                "component_type": 3,
                "values": ["support"],
            },
            response=SimpleNamespace(is_done=lambda: False),
            message=SimpleNamespace(
                content="Choose something else.",
                embeds=[SimpleNamespace(title="Other Menu")],
            ),
        )
        await runtime._ticket_panel_fallback_listener(unrelated_button)
        await runtime._ticket_panel_fallback_listener(unrelated_select)

    asyncio.run(scenario())
    assert "ticket_panel_trace" not in capsys.readouterr().out


def test_commands_installs_ticket_runtime_before_general_command_registration() -> None:
    install_call = "_install_public_ticket_panel_runtime(bot, strict=True)"
    general_registration = "register_all_commands(bot, bot.tree)"

    assert install_call in COMMANDS
    assert general_registration in COMMANDS
    assert COMMANDS.index(install_call) < COMMANDS.index(general_registration)


def test_runtime_delegates_to_canonical_owner_instead_of_creating_tickets() -> None:
    assert "public_ticket_panel_clean as panel" in RUNTIME
    assert "panel.PublicCreateTicketPanelView()" in RUNTIME
    assert "panel.handle_public_ticket_panel_click(interaction)" in RUNTIME
    assert "panel._apply_ticket_type_pick(interaction, rows, user_id, session_id, slug)" in RUNTIME
    assert "create_text_channel" not in RUNTIME
    assert "_create_ticket" not in RUNTIME


def test_runtime_trace_reports_delivery_age_and_ack_state_without_business_logic() -> None:
    assert "ticket_panel_trace" in RUNTIME
    assert "age_ms=" in RUNTIME
    assert "response_done=" in RUNTIME
    assert "ack_observed_before_fallback" in RUNTIME
    assert "fallback_dispatch" in RUNTIME
    assert "fallback_return" in RUNTIME
    assert "category_listener_received" in RUNTIME
    assert "category_fallback_dispatch" in RUNTIME
    assert "category_fallback_return" in RUNTIME
