from __future__ import annotations

"""Button-first configuration surface for the canonical Exit Card runtime."""

from typing import Any, Awaitable, Callable, Mapping, Optional

import discord

from .ui.current_channel import current_text_channel
from .ui.picker import DankPickerView, chunk_choices, make_choice

from .commands_ext.public_setup_group import _require_setup_permission, _upsert_config
from .exit_card_runtime import build_exit_card_embed, resolve_exit_card_channel
from .exit_card_service import (
    configured_exit_color_mode,
    configured_exit_custom_colors,
    configured_exit_font_style_key,
    configured_exit_shuffle_mode,
    configured_exit_theme_key,
    decode_exit_custom_background,
    exit_card_file,
    exit_cards_enabled,
)
from .guild_config import get_guild_config, invalidate_guild_config
from .welcome_card_service import configured_custom_font
from .welcome_card_typography_engine import (
    BUILTIN_THEMES,
    COLOR_MODES,
    COLOR_PRESETS,
    CUSTOM_FONT_STYLE_KEY,
    DEFAULT_FONT_STYLE_KEY,
    DEFAULT_THEME_KEY,
    FONT_STYLES,
    normalize_color_mode,
    normalize_font_style_key,
    normalize_hex_color,
    normalize_theme_key,
)

SHUFFLE_LABELS = {
    "off": "Off",
    "fonts": "Shuffle Fonts",
    "themes": "Shuffle Themes",
    "fonts_themes": "Shuffle Fonts + Themes",
    "everything": "Shuffle Everything",
}


def _value(cfg: Any, key: str, default: Any = None) -> Any:
    try:
        if isinstance(cfg, Mapping):
            if key in cfg:
                return cfg.get(key)
            for bucket in ("settings", "config", "metadata", "meta"):
                nested = cfg.get(bucket)
                if isinstance(nested, Mapping) and key in nested:
                    return nested.get(key)
        value = getattr(cfg, key, None)
        return default if value is None else value
    except Exception:
        return default


async def _private(
    interaction: discord.Interaction,
    *,
    content: str = "",
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
    file: Optional[discord.File] = None,
) -> None:
    payload: dict[str, Any] = {
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if content:
        payload["content"] = content
    if embed is not None:
        payload["embed"] = embed
    if view is not None:
        payload["view"] = view
    if file is not None:
        payload["file"] = file
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


async def _defer(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)


async def _fresh_cfg(guild_id: int) -> Any:
    invalidate_guild_config(int(guild_id))
    return await get_guild_config(int(guild_id), refresh=True)


async def _save(interaction: discord.Interaction, updates: Mapping[str, Any]) -> Any:
    if interaction.guild is None:
        raise RuntimeError("This must be used inside a server.")
    await _upsert_config(int(interaction.guild.id), dict(updates))
    return await _fresh_cfg(int(interaction.guild.id))


def _font_label(cfg: Any) -> str:
    key = configured_exit_font_style_key(cfg)
    if key == CUSTOM_FONT_STYLE_KEY:
        custom, name = configured_custom_font(cfg)
        if custom:
            return name or "Uploaded Font"
    style = FONT_STYLES.get(key)
    return style.label if style is not None else key.replace("_", " ").title()


def _background_label(cfg: Any) -> str:
    if str(_value(cfg, "exit_card_background_b64", "") or "").strip():
        return "Custom Exit artwork"
    mode = str(_value(cfg, "exit_card_background_mode", "") or "").strip().lower()
    if mode == "builtin":
        return "Built-in theme"
    if decode_exit_custom_background(cfg):
        return "Inherited Welcome artwork"
    return "Built-in theme"


def _template_text(cfg: Any) -> tuple[str, str]:
    title = str(
        _value(cfg, "exit_card_title", None)
        or _value(cfg, "welcome_leave_title", None)
        or "{display_name} left"
    ).strip()
    body = str(
        _value(cfg, "exit_card_body", None)
        or _value(cfg, "welcome_leave_body", None)
        or "Thanks for being part of {server_name}. Members now: {member_count}."
    ).strip()
    return title, body


_EXIT_SECTIONS = {
    "delivery": ("Use This Channel", "Enable / Disable", "Edit Text", "Preview"),
    "style": ("Theme", "Font", "Colors", "Shuffle", "Preview"),
    "artwork": ("Clear Artwork", "Reset Design", "Uploads", "Preview"),
}
_EXIT_SECTION_LABELS = {
    "delivery": "Delivery & Message",
    "style": "Design",
    "artwork": "Artwork & Reset",
}


def _studio_embed(
    guild: discord.Guild, cfg: Any, *, section: str = "delivery",
) -> discord.Embed:
    section = section if section in _EXIT_SECTIONS else "delivery"
    enabled = exit_cards_enabled(cfg)
    embed = discord.Embed(
        title=f"🚪 Exit Card Studio • {_EXIT_SECTION_LABELS[section]}",
        description="Set up the live leave card, or switch sections to manage its design and artwork.",
        color=discord.Color.orange() if enabled else discord.Color.blurple(),
    )
    if section == "delivery":
        channel, reason = resolve_exit_card_channel(guild, cfg)
        title, body = _template_text(cfg)
        embed.add_field(
            name="Live delivery",
            value=(
                f"Status: **{'On' if enabled else 'Off'}**\n"
                f"Channel: {channel.mention if isinstance(channel, discord.TextChannel) else 'Not set'}\n"
                f"Route: **{reason}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Message",
            value=f"Title: **{title[:120]}**\n{body[:220]}",
            inline=False,
        )
    elif section == "style":
        theme_key = configured_exit_theme_key(cfg)
        theme = BUILTIN_THEMES.get(theme_key)
        color_mode = configured_exit_color_mode(cfg)
        embed.add_field(
            name="Current design",
            value=(
                f"Theme: **{getattr(theme, 'label', theme_key)}** • "
                f"Font: **{_font_label(cfg)}**\n"
                f"Colors: **{color_mode.replace('_', ' ').title()}** • "
                f"Shuffle: **{SHUFFLE_LABELS.get(configured_exit_shuffle_mode(cfg), 'Off')}**"
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="Artwork status",
            value=f"Background: **{_background_label(cfg)}**\n"
                  "Clear Artwork or Reset Design changes the saved design. Channel, enabled status and message text are preserved.",
            inline=False,
        )
    embed.set_footer(text="Changes affect this server • Preview before relying on the card")
    return embed


class _ExitSectionPickerView(DankPickerView):
    """House picker for switching Exit Card Studio sections in place."""

    def __init__(self, *, owner_id: int, section: str) -> None:
        self.owner_id = int(owner_id)
        self.section = section

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            await _refresh(interaction, section=value)

        async def on_home(interaction: discord.Interaction) -> None:
            await _refresh(interaction, section=section)

        super().__init__(
            author_id=int(owner_id),
            choices=[
                make_choice(label, key, default=key == section)
                for key, label in _EXIT_SECTION_LABELS.items()
            ],
            on_pick=on_pick,
            custom_id="dank:exit:studio:section:v2",
            placeholder="Choose Exit Card settings",
            title="Exit Card Studio",
            timeout=900,
            on_home=on_home,
            home_label="Back",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.owner_id:
            await _private(interaction, content="Open your own Exit Card Studio.")
            return False
        return await _require_setup_permission(interaction)


class _ExitSectionOpenButton(discord.ui.Button):
    def __init__(self, owner_id: int, section: str) -> None:
        super().__init__(
            label="Switch Section", emoji="🧭",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:exit:studio:section:open:v1", row=0,
        )
        self.owner_id = int(owner_id)
        self.section = section

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ExitCardStudioView) or not await view.interaction_check(interaction):
            return
        await interaction.response.edit_message(
            content="Choose Exit Card settings", embed=None,
            view=_ExitSectionPickerView(owner_id=self.owner_id, section=self.section),
        )


async def send_exit_studio_preview(interaction: discord.Interaction) -> None:
    if not await _require_setup_permission(interaction):
        return
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await _private(interaction, content="❌ Use this inside a server.")
    await _defer(interaction)
    cfg = await get_guild_config(int(interaction.guild.id), refresh=True)
    try:
        card = await exit_card_file(interaction.user, cfg)
        embed = build_exit_card_embed(interaction.user, cfg)
        embed.set_image(url=f"attachment://{card.filename}")
        embed.set_footer(text="Preview only • nothing was published")
        await _private(
            interaction,
            content="Preview only — nothing was posted publicly.",
            embed=embed,
            file=card,
        )
    except Exception as exc:
        embed = build_exit_card_embed(interaction.user, cfg)
        embed.set_footer(text="Preview fallback • image renderer needs attention")
        await _private(
            interaction,
            content=f"⚠️ Image preview failed: `{type(exc).__name__}: {exc}`. Text fallback preview is below.",
            embed=embed,
        )


async def _refresh(interaction: discord.Interaction, *, notice: str = "", section: str = "delivery") -> None:
    guild = interaction.guild
    if guild is None:
        return await _private(interaction, content="❌ Use this inside a server.")
    cfg = await get_guild_config(int(guild.id), refresh=True)
    embed = _studio_embed(guild, cfg, section=section)
    if notice:
        embed.add_field(name="Last action", value=notice[:1024], inline=False)
    view = ExitCardStudioView(owner_id=int(interaction.user.id), cfg=cfg, section=section)
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(content=None, embed=embed, view=view)
        else:
            await interaction.response.edit_message(content=None, embed=embed, view=view)
    except Exception:
        await _private(interaction, embed=embed, view=view)


class _OwnedView(discord.ui.View):
    def __init__(self, *, owner_id: int, timeout: float = 300) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.owner_id:
            await _private(interaction, content="❌ Open your own Exit Card Studio to use this control.")
            return False
        return await _require_setup_permission(interaction)


class _ChoiceView(DankPickerView):
    """House picker for the Exit Card Studio's fixed option lists.

    Keeps the old _ChoiceView contract (owner + setup-permission gate,
    SelectOption inputs, one string value out) on DankPickerView.
    """

    def __init__(
        self,
        *,
        owner_id: int,
        placeholder: str,
        options: list[discord.SelectOption],
        on_pick: Callable[[discord.Interaction, str], Awaitable[None]],
        custom_id: str,
    ) -> None:
        self.owner_id = int(owner_id)
        choices = [
            make_choice(
                option.label, str(option.value),
                description=option.description or "",
                emoji=str(option.emoji) if option.emoji is not None else None,
                default=bool(option.default),
            )
            for option in options[:25]
        ]
        super().__init__(
            author_id=int(owner_id),
            choices=choices,
            on_pick=on_pick,
            custom_id=custom_id,
            placeholder=placeholder,
            title="Exit Card Studio",
            timeout=300,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.owner_id:
            await _private(interaction, content="❌ Open your own Exit Card Studio to use this control.")
            return False
        return await _require_setup_permission(interaction)


async def _save_exit_card_channel(
    interaction: discord.Interaction, channel: discord.TextChannel,
) -> None:
    guild = interaction.guild
    if guild is None or not isinstance(guild.get_channel(int(channel.id)), discord.TextChannel):
        return await _private(interaction, content="❌ Open the editor in a server text channel.")
    me = guild.me
    if me is None:
        return await _private(interaction, content="❌ Dank Shield cannot confirm its channel permissions.")
    perms = channel.permissions_for(me)
    missing = [
        name
        for name, allowed in {
            "View Channel": perms.view_channel,
            "Send Messages": perms.send_messages,
            "Embed Links": perms.embed_links,
            "Read Message History": perms.read_message_history,
        }.items()
        if not allowed
    ]
    if missing:
        return await _private(
            interaction,
            content=f"❌ I cannot use {channel.mention}. Missing: {', '.join(missing)}.",
        )
    await _defer(interaction)
    await _save(
        interaction,
        {
            "exit_card_channel_id": str(channel.id),
            "exit_card_enabled": True,
            "goodbye_channel_id": str(channel.id),
            "leave_channel_id": str(channel.id),
            "welcome_leave_enabled": True,
            "goodbye_enabled": True,
            "leave_message_enabled": True,
        },
    )
    await _refresh(interaction, notice=f"✅ Exit cards are ON in {channel.mention}.")


class ExitChannelPickerView(DankPickerView):
    """Paged house picker for the live exit-card channel.

    Every text channel stays reachable: choices are chunked into pages of
    25 in server order, with the category shown under each channel name.
    """

    def __init__(self, *, owner_id: int, guild: discord.Guild, page: int = 0) -> None:
        self.owner_id = int(owner_id)
        self.guild = guild
        all_choices = [
            make_choice(
                f"#{channel.name}", str(channel.id),
                description=channel.category.name if channel.category is not None else "No category",
            )
            for channel in guild.text_channels
        ]
        pages = chunk_choices(all_choices) or [[]]
        page = max(0, min(int(page), len(pages) - 1))
        self.page = page
        self.pages = len(pages)
        self._all_choices = all_choices

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            active_guild = interaction.guild
            try:
                channel = active_guild.get_channel(int(value)) if active_guild else None
            except (TypeError, ValueError):
                channel = None
            if not isinstance(channel, discord.TextChannel):
                return await _private(interaction, content="❌ Choose a text channel from this server.")
            await _save_exit_card_channel(interaction, channel)

        async def on_home(interaction: discord.Interaction) -> None:
            await _refresh(interaction, section="delivery")

        super().__init__(
            author_id=int(owner_id),
            choices=pages[page],
            on_pick=on_pick,
            custom_id=(
                f"dank:exit:studio:channel:v1:{page}" if len(pages) > 1
                else "dank:exit:studio:channel:v1"
            ),
            placeholder=(
                f"Choose the exact live exit-card channel… • Page {page + 1}/{len(pages)}"
                if len(pages) > 1 else "Choose the exact live exit-card channel…"
            ),
            title="Exit Card Studio",
            timeout=900,
            on_home=on_home,
            home_label="Back",
        )
        if len(pages) > 1:
            self.add_item(_ExitChannelPageButton(delta=-1, disabled=page <= 0))
            self.add_item(_ExitChannelPageButton(delta=1, disabled=page >= len(pages) - 1))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.owner_id:
            await _private(interaction, content="❌ Open your own Exit Card Studio to use this control.")
            return False
        return await _require_setup_permission(interaction)

    def _for_page(self, page: int) -> "ExitChannelPickerView":
        return ExitChannelPickerView(owner_id=self.owner_id, guild=self.guild, page=page)


class _ExitChannelPageButton(discord.ui.Button):
    def __init__(self, *, delta: int, disabled: bool) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            emoji="◀️" if delta < 0 else "▶️",
            style=discord.ButtonStyle.secondary,
            custom_id=(
                "dank:exit:studio:channel:prev" if delta < 0
                else "dank:exit:studio:channel:next"
            ),
            row=2, disabled=bool(disabled),
        )
        self.delta = int(delta)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ExitChannelPickerView) or not await view.interaction_check(interaction):
            return
        page = max(0, min(view.page + self.delta, view.pages - 1))
        await interaction.response.edit_message(view=view._for_page(page))


class _ExitChannelOpenButton(discord.ui.Button):
    def __init__(self, owner_id: int) -> None:
        super().__init__(
            label="Choose Channel", emoji="💬",
            style=discord.ButtonStyle.primary,
            custom_id="dank:exit:studio:channel:open:v1", row=1,
        )
        self.owner_id = int(owner_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ExitCardStudioView) or not await view.interaction_check(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return await _private(interaction, content="❌ Use this inside a server.")
        await interaction.response.edit_message(
            content="Choose the exact live exit-card channel.", embed=None,
            view=ExitChannelPickerView(owner_id=self.owner_id, guild=guild),
        )


class ExitTextModal(discord.ui.Modal):
    def __init__(self, *, owner_id: int, cfg: Any) -> None:
        super().__init__(title="Edit Exit Card Message", timeout=900)
        self.owner_id = int(owner_id)
        title, body = _template_text(cfg)
        self.title_input = discord.ui.TextInput(
            label="Exit title",
            default=title[:256],
            placeholder="{display_name} left",
            max_length=256,
            required=True,
        )
        self.body_input = discord.ui.TextInput(
            label="Exit body",
            default=body[:1800],
            placeholder="Thanks for being part of {server_name}. Members now: {member_count}.",
            max_length=1800,
            required=True,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.title_input)
        self.add_item(self.body_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if int(interaction.user.id) != self.owner_id:
            return await _private(interaction, content="❌ Only the manager who opened this editor can submit it.")
        if not await _require_setup_permission(interaction):
            return
        await _defer(interaction)
        title = str(self.title_input.value or "").strip()[:256]
        body = str(self.body_input.value or "").strip()[:1800]
        await _save(
            interaction,
            {
                "exit_card_title": title,
                "exit_card_body": body,
                "welcome_leave_title": title,
                "welcome_leave_body": body,
            },
        )
        await _refresh(interaction, notice="✅ Exit-card message text saved.")


class ExitAdvancedColorsModal(discord.ui.Modal):
    def __init__(self, *, owner_id: int, cfg: Any) -> None:
        super().__init__(title="Advanced Exit Colors", timeout=900)
        self.owner_id = int(owner_id)
        primary, secondary = configured_exit_custom_colors(cfg)
        self.primary = discord.ui.TextInput(
            label="Primary hex",
            default=primary or "#22DCFF",
            max_length=7,
        )
        self.secondary = discord.ui.TextInput(
            label="Secondary hex",
            default=secondary or "#BC42FF",
            max_length=7,
        )
        self.add_item(self.primary)
        self.add_item(self.secondary)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if int(interaction.user.id) != self.owner_id:
            return await _private(interaction, content="❌ Only the manager who opened this editor can submit it.")
        if not await _require_setup_permission(interaction):
            return
        try:
            primary = normalize_hex_color(str(self.primary.value))
            secondary = normalize_hex_color(str(self.secondary.value))
        except ValueError as exc:
            return await _private(interaction, content=f"❌ {exc}")
        await _defer(interaction)
        await _save(
            interaction,
            {
                "exit_card_color_mode": "custom",
                "exit_card_custom_primary": primary,
                "exit_card_custom_secondary": secondary,
            },
        )
        await _private(interaction, content=f"✅ Exit colors saved: `{primary}` → `{secondary}`.")


class ExitCardStudioView(_OwnedView):
    def __init__(self, *, owner_id: int, cfg: Any, section: str = "delivery") -> None:
        super().__init__(owner_id=owner_id, timeout=900)
        self.cfg = cfg
        self.section = section if section in _EXIT_SECTIONS else "delivery"
        original = {str(getattr(item, "label", "")): item for item in self.children}
        self.clear_items()
        self.add_item(_ExitSectionOpenButton(self.owner_id, self.section))
        if self.section == "delivery":
            self.add_item(_ExitChannelOpenButton(self.owner_id))
        actions = (*_EXIT_SECTIONS[self.section], "Refresh", "Welcome & Join", "Close")
        for index, name in enumerate(actions):
            item = original[name]
            item.row = (2 if self.section == "delivery" else 1) + index // 4
            self.add_item(item)

    @discord.ui.button(label="Use This Channel", emoji="📍", style=discord.ButtonStyle.success, row=0)
    async def use_this_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        channel = current_text_channel(interaction, require_bot_embed=True)
        if channel is None:
            return await _private(interaction, content=(
                "❌ Open Exit Card Studio in the text channel you want, "
                "or use the picker for another channel."
            ))
        await _save_exit_card_channel(interaction, channel)

    @discord.ui.button(label="Enable / Disable", emoji="🔌", style=discord.ButtonStyle.success, row=1)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        current_cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        enabled = not exit_cards_enabled(current_cfg)
        await _save(
            interaction,
            {
                "exit_card_enabled": enabled,
                "welcome_leave_enabled": enabled,
                "goodbye_enabled": enabled,
                "leave_message_enabled": enabled,
            },
        )
        await _refresh(interaction, notice=f"✅ Exit cards {'enabled' if enabled else 'disabled'}.", section=self.section)

    @discord.ui.button(label="Edit Text", emoji="✏️", style=discord.ButtonStyle.primary, row=1)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        await interaction.response.send_modal(ExitTextModal(owner_id=self.owner_id, cfg=cfg))

    @discord.ui.button(label="Theme", emoji="🖼️", style=discord.ButtonStyle.primary, row=1)
    async def theme(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        current = configured_exit_theme_key(cfg)
        options = [
            discord.SelectOption(
                label=theme.label[:100],
                value=theme.key,
                description=f"{theme.motif.replace('_', ' ').title()} card theme"[:100],
                default=theme.key == current,
            )
            for theme in BUILTIN_THEMES.values()
        ]

        async def pick(target: discord.Interaction, value: str) -> None:
            key = normalize_theme_key(value)
            await _defer(target)
            await _save(
                target,
                {
                    "exit_card_theme": key,
                    "exit_card_background_mode": "builtin",
                    "exit_card_background_b64": "",
                    "exit_card_background_type": "",
                    "exit_card_background_name": "",
                },
            )
            await _private(target, content=f"✅ Exit theme set to **{BUILTIN_THEMES[key].label}**.")

        await _private(
            interaction,
            content="Choose the live Exit Card theme.",
            view=_ChoiceView(owner_id=self.owner_id, placeholder="Choose Exit Card theme…", options=options, on_pick=pick, custom_id="dank:exit:studio:theme:v1"),
        )

    @discord.ui.button(label="Font", emoji="🔤", style=discord.ButtonStyle.secondary, row=1)
    async def font(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        current = configured_exit_font_style_key(cfg)
        custom, custom_name = configured_custom_font(cfg)
        options = [
            discord.SelectOption(
                label=style.label[:100],
                value=style.key,
                description=style.description[:100],
                default=style.key == current,
            )
            for style in FONT_STYLES.values()
        ]
        if custom:
            options.append(
                discord.SelectOption(
                    label=f"Uploaded: {custom_name or 'Custom Font'}"[:100],
                    value=CUSTOM_FONT_STYLE_KEY,
                    description="Use the licensed font already uploaded for lifecycle cards.",
                    default=current == CUSTOM_FONT_STYLE_KEY,
                )
            )

        async def pick(target: discord.Interaction, value: str) -> None:
            key = normalize_font_style_key(value)
            await _defer(target)
            await _save(target, {"exit_card_font_style": key})
            label = "Uploaded Font" if key == CUSTOM_FONT_STYLE_KEY else FONT_STYLES[key].label
            await _private(target, content=f"✅ Exit-card font set to **{label}**.")

        await _private(
            interaction,
            content="Choose the Exit Card font. Uploaded fonts are shared safely with Welcome Studio.",
            view=_ChoiceView(owner_id=self.owner_id, placeholder="Choose Exit Card font…", options=options, on_pick=pick, custom_id="dank:exit:studio:font:v1"),
        )

    @discord.ui.button(label="Colors", emoji="🎨", style=discord.ButtonStyle.secondary, row=2)
    async def colors(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        current = configured_exit_color_mode(cfg)
        options = [
            discord.SelectOption(
                label=label,
                value=f"mode:{key}",
                default=key == current,
            )
            for key, label in COLOR_MODES.items()
            if key != "custom"
        ]
        options.extend(
            discord.SelectOption(
                label=preset.label[:100],
                value=f"preset:{preset.key}",
                description=preset.description[:100],
                emoji=preset.emoji,
            )
            for preset in COLOR_PRESETS.values()
        )
        options.append(
            discord.SelectOption(
                label="Advanced Hex Colors",
                value="advanced",
                description="Enter two exact #RRGGBB colors.",
            )
        )

        async def pick(target: discord.Interaction, value: str) -> None:
            if value == "advanced":
                live_cfg = await get_guild_config(int(target.guild.id), refresh=True) if target.guild else {}
                return await target.response.send_modal(ExitAdvancedColorsModal(owner_id=self.owner_id, cfg=live_cfg))
            await _defer(target)
            if value.startswith("mode:"):
                mode = normalize_color_mode(value.split(":", 1)[1])
                await _save(
                    target,
                    {
                        "exit_card_color_mode": mode,
                        "exit_card_custom_primary": "",
                        "exit_card_custom_secondary": "",
                    },
                )
                return await _private(target, content=f"✅ Exit colors set to **{COLOR_MODES[mode]}**.")
            preset = COLOR_PRESETS.get(value.split(":", 1)[1] if value.startswith("preset:") else "")
            if preset is None:
                return await _private(target, content="❌ That palette is no longer available.")
            await _save(
                target,
                {
                    "exit_card_color_mode": "custom",
                    "exit_card_custom_primary": preset.primary,
                    "exit_card_custom_secondary": preset.secondary,
                },
            )
            await _private(target, content=f"✅ Exit palette set to **{preset.label}**.")

        await _private(
            interaction,
            content="Choose how Exit Card colors are resolved.",
            view=_ChoiceView(owner_id=self.owner_id, placeholder="Choose Exit Card colors…", options=options, on_pick=pick, custom_id="dank:exit:studio:colors:v1"),
        )

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary, row=2)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        cfg = await get_guild_config(int(interaction.guild.id), refresh=True) if interaction.guild else {}
        current = configured_exit_shuffle_mode(cfg)
        options = [
            discord.SelectOption(label=label, value=key, default=key == current)
            for key, label in SHUFFLE_LABELS.items()
        ]

        async def pick(target: discord.Interaction, value: str) -> None:
            mode = value if value in SHUFFLE_LABELS else "off"
            await _defer(target)
            await _save(target, {"exit_card_shuffle_mode": mode})
            await _private(target, content=f"✅ Exit-card shuffle set to **{SHUFFLE_LABELS[mode]}**.")

        await _private(
            interaction,
            content="Choose deterministic Exit Card shuffle behavior.",
            view=_ChoiceView(owner_id=self.owner_id, placeholder="Choose Exit Card shuffle mode…", options=options, on_pick=pick, custom_id="dank:exit:studio:shuffle:v1"),
        )

    @discord.ui.button(label="Preview", emoji="👁️", style=discord.ButtonStyle.primary, row=2)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await send_exit_studio_preview(interaction)

    @discord.ui.button(label="Clear Artwork", emoji="🧹", style=discord.ButtonStyle.secondary, row=2)
    async def clear_art(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        await _save(
            interaction,
            {
                "exit_card_background_mode": "builtin",
                "exit_card_background_b64": "",
                "exit_card_background_type": "",
                "exit_card_background_name": "",
            },
        )
        await _refresh(interaction, notice="✅ Custom Exit artwork cleared. Built-in theme background is active.", section=self.section)

    @discord.ui.button(label="Reset Design", emoji="♻️", style=discord.ButtonStyle.secondary, row=2)
    async def reset_design(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        await _save(
            interaction,
            {
                "exit_card_theme": DEFAULT_THEME_KEY,
                "exit_card_font_style": DEFAULT_FONT_STYLE_KEY,
                "exit_card_color_mode": "auto",
                "exit_card_custom_primary": "",
                "exit_card_custom_secondary": "",
                "exit_card_shuffle_mode": "off",
                "exit_card_background_mode": "builtin",
                "exit_card_background_b64": "",
                "exit_card_background_type": "",
                "exit_card_background_name": "",
            },
        )
        await _refresh(interaction, notice="✅ Exit design reset. Channel, enabled state, and message text were preserved.", section=self.section)

    @discord.ui.button(label="Uploads", emoji="📎", style=discord.ButtonStyle.secondary, row=3)
    async def uploads(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        embed = discord.Embed(
            title="📎 Exit Card Uploads",
            description="Discord buttons cannot open an attachment picker, so uploads use the compact slash commands.",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Exit background",
            value="Use `/dank welcome exit-card-upload` with a PNG, JPG, or WEBP image.",
            inline=False,
        )
        embed.add_field(
            name="Shared custom font",
            value="Use `/dank welcome card-font-upload`, then choose **Uploaded Font** inside Exit Card Studio.",
            inline=False,
        )
        await _private(interaction, embed=embed)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=3)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _defer(interaction)
        await _refresh(interaction, notice="🔄 Refreshed.", section=self.section)

    @discord.ui.button(label="Welcome & Join", emoji="↩️", style=discord.ButtonStyle.secondary, row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from .welcome_setup_ui import open_welcome_setup

        await open_welcome_setup(interaction)

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.danger, row=3)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.edit_message(content="Exit Card Studio closed.", embed=None, view=None)


async def open_exit_card_studio(interaction: discord.Interaction) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        return await _private(interaction, content="❌ Use this inside a server.")
    await _defer(interaction)
    try:
        cfg = await get_guild_config(int(guild.id), refresh=True)
        await _private(
            interaction,
            embed=_studio_embed(guild, cfg),
            view=ExitCardStudioView(owner_id=int(interaction.user.id), cfg=cfg),
        )
    except Exception as exc:
        await _private(
            interaction,
            content=f"❌ Could not open Exit Card Studio: `{type(exc).__name__}: {exc}`",
        )


__all__ = [
    "ExitCardStudioView",
    "open_exit_card_studio",
    "send_exit_studio_preview",
]
