from __future__ import annotations

"""Economy / store inside /dank economy (G8, refreshed 2027-01-01).

Panel path (depth <= 3 from /dank): /dank economy panel -> buttons
for My Balance, Claim Daily, Claim Weekly, Work, Pay a Member, the
Store, Buy an Item, Leaderboard, History, Coinflip, Slots, a Store
Manager view (server managers: add / edit / remove items), Adjust
Balance (server managers), Settings (server managers), and Turn
On / Off (server managers).

IN-PLACE RULE (the 2027-01-01 fix): every press updates THE SAME
panel message with a freshly rendered embed — balance, on/off state,
claim status, and the store list are never more than one press stale,
and actions never stack new messages under an old panel. Button and
select interactions edit their own message; modal submits edit the
panel message the modal was launched from (the view keeps the
handle), then acknowledge with one short note.

Plain words throughout, including the rules: chatting earns currency
on the very same award that earns XP (same once-a-minute limit),
Daily pays once a day, Weekly pays once every 7 days, Work pays a
random amount in a set range on a cooldown, pay has a cap and a short
cooldown, gambling is stated plainly (coinflip pays 2x, the slots
paytable is printed on the panel before anyone bets), and a store
buy that can't give its role charges nothing.
"""

import random
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.economy_runtime import buy_store_item, install_economy_runtime
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.giveaway_service import parse_role_id
from stoney_verify.economy_service import (
    SETTINGS_KEY,
    SLOT_SYMBOLS,
    EconomySettings,
    EconomyUnavailable,
    StoreItem,
    adjust_balance,
    claim_daily,
    claim_weekly,
    claim_work,
    clean_currency_name,
    clean_item_description,
    clean_item_name,
    clamp_item_price,
    coinflip,
    coinflip_won,
    create_item,
    daily_already_claimed,
    delete_item,
    get_account,
    leaderboard,
    list_audit,
    list_items,
    list_member_audit,
    parse_settings,
    parse_signed_amount,
    parse_stock,
    pay_decision,
    play_slots,
    server_day,
    settings_from_config,
    settings_payload,
    slots_paytable_text,
    transfer,
    update_item,
    weekly_next_day,
    weekly_ready,
)

_REGISTERED = False
economy_group = app_commands.Group(name="economy", description="Server money: earn while you chat, daily and weekly bonuses, work, pay members, a store, and games.")

STORE_PAGE_SIZE = 8

WORK_FLAVORS = (
    "You finished a shift at the dispensary counter and earned {amount} {name}.",
    "You trimmed the community garden and earned {amount} {name}.",
    "You ran deliveries across town and earned {amount} {name}.",
    "You helped set up the community movie night and earned {amount} {name}.",
    "You fixed a neighbour's leaky tap and earned {amount} {name}.",
    "You stocked shelves at the corner shop and earned {amount} {name}.",
    "You walked the neighbourhood dogs and earned {amount} {name}.",
    "You cleaned up after the weekend market and earned {amount} {name}.",
)

_RNG = random.SystemRandom()


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> EconomySettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: EconomySettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _with(settings: EconomySettings, **changes: Any) -> EconomySettings:
    payload = settings_payload(settings)
    payload.update(changes)
    return parse_settings(payload)


def _until_text(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds()))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return "under a minute"


def _item_line(item: StoreItem, guild: discord.Guild, settings: EconomySettings) -> str:
    role_text = ""
    if item.role_id:
        role = guild.get_role(int(item.role_id))
        role_text = f" — gives the {role.name if role else 'a deleted'} role"
    stock_text = ""
    if item.stock is not None:
        stock_text = " — **sold out**" if item.sold_out else f" — {int(item.stock)} left"
    desc_text = f"\n  {item.description}" if item.description else ""
    return f"**{item.name}** — {int(item.price)} {settings.currency_name}{role_text}{stock_text}{desc_text}"


async def _panel_embed(guild: discord.Guild, guild_id: int, user_id: int) -> discord.Embed:
    settings = await _load_settings(guild_id)
    name = settings.currency_name
    embed = discord.Embed(
        title="💰 Economy & Store",
        description=(
            f"Chatting earns **{settings.earn_amount} {name}** on the same award that earns XP — "
            "same once-a-minute limit. "
            f"Claim **{settings.daily_amount} {name}** once a day with Claim Daily and "
            f"**{settings.weekly_amount} {name}** once every 7 days with Claim Weekly. "
            f"Work pays **{settings.work_min_amount}–{settings.work_max_amount} {name}** every "
            f"{_until_text(timedelta(seconds=settings.work_cooldown_seconds))}. "
            f"Pay another member up to **{settings.pay_cap} {name}** at a time"
            + (f", then wait {settings.pay_cooldown_seconds} seconds before paying again. " if settings.pay_cooldown_seconds else ". ")
            + "Buy from the store below; if an item's role can't be given, the buy fails and charges nothing."
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(name="Economy is", value="On ✅" if settings.enabled else "Off — a server manager can turn it on below.", inline=False)
    try:
        account = await get_account(guild_id, user_id)
        now = datetime.now(timezone.utc)
        today = server_day(now)
        if daily_already_claimed(account.last_daily_day, today):
            tomorrow = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) + timedelta(days=1)
            daily_text = f"Already claimed today — next in {_until_text(tomorrow - now)}."
        else:
            daily_text = f"Ready: {settings.daily_amount} {name}"
        if weekly_ready(account.last_weekly_day, today):
            weekly_text = f"Weekly: Ready: {settings.weekly_amount} {name}"
        else:
            weekly_text = f"Weekly: already claimed — next on {weekly_next_day(account.last_weekly_day)}."
        if account.last_work_at is not None and settings.work_cooldown_seconds:
            ready_at = account.last_work_at + timedelta(seconds=settings.work_cooldown_seconds)
            work_text = "Work: Ready" if ready_at <= now else f"Work: next in {_until_text(ready_at - now)}"
        else:
            work_text = "Work: Ready"
        embed.add_field(
            name="Your balance",
            value=f"{account.balance} {name}\nDaily bonus: {daily_text}\n{weekly_text}\n{work_text}",
            inline=False,
        )
        items = await list_items(guild_id, limit=100)
    except EconomyUnavailable:
        embed.add_field(name="Storage", value="Economy storage is not ready yet, so no money can move right now.", inline=False)
        return embed
    if settings.gambling_enabled:
        embed.add_field(
            name="Games",
            value=(
                f"Coinflip: call heads or tails — a win pays **2× your bet** back. "
                f"Slots paytable, posted before you bet: {slots_paytable_text()}. "
                f"Biggest bet: **{settings.max_bet} {name}**."
            ),
            inline=False,
        )
    store_text = (
        "\n".join(_item_line(i, guild, settings) for i in items[:STORE_PAGE_SIZE])[:1024]
        if items
        else "Nothing for sale yet. A server manager can add items in Store Manager."
    )
    if len(items) > STORE_PAGE_SIZE:
        store_text += f"\n…and {len(items) - STORE_PAGE_SIZE} more — press Store to see them all, page by page."
    embed.add_field(name="Store", value=store_text, inline=False)
    return embed


async def _store_embed(guild: discord.Guild, guild_id: int, user_id: int, page: int) -> discord.Embed:
    settings = await _load_settings(guild_id)
    embed = discord.Embed(title="🛒 Store", color=discord.Color.gold())
    try:
        items = await list_items(guild_id, limit=100)
        account = await get_account(guild_id, user_id)
        balance_text = f"Your balance: **{account.balance} {settings.currency_name}**\n\n"
    except EconomyUnavailable:
        embed.description = "Economy storage is not ready yet."
        return embed
    if not items:
        embed.description = balance_text + "Nothing for sale yet."
        return embed
    pages = max(1, (len(items) + STORE_PAGE_SIZE - 1) // STORE_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * STORE_PAGE_SIZE:(page + 1) * STORE_PAGE_SIZE]
    embed.description = balance_text + "\n".join(_item_line(i, guild, settings) for i in chunk)
    embed.set_footer(text=f"Page {page + 1} of {pages} — {len(items)} item{'s' if len(items) != 1 else ''} for sale")
    return embed


async def _leaderboard_embed(guild: discord.Guild, guild_id: int, user_id: int) -> discord.Embed:
    settings = await _load_settings(guild_id)
    embed = discord.Embed(title="🏆 Richest members", color=discord.Color.gold())
    try:
        rows, rank, my_balance = await leaderboard(guild_id, user_id, limit=10)
    except EconomyUnavailable:
        embed.description = "Economy storage is not ready yet."
        return embed
    if not rows:
        embed.description = "Nobody has earned anything yet — be the first."
        return embed
    lines = []
    for place, (member_id, balance) in enumerate(rows, start=1):
        member = guild.get_member(int(member_id))
        label = member.display_name if member is not None else f"Member {member_id}"
        lines.append(f"**{place}.** {label} — {int(balance)} {settings.currency_name}")
    if rank is not None:
        lines.append(f"\nYou are **#{rank}** with {my_balance} {settings.currency_name}.")
    else:
        lines.append("\nYou have no balance yet — chat, claim Daily, or Work to get on the board.")
    embed.description = "\n".join(lines)
    return embed


def _audit_line(row: dict[str, Any], guild: discord.Guild, viewer_id: int, currency_name: str) -> str:
    def label(user_id: int) -> str:
        if int(user_id) == int(viewer_id):
            return "You"
        member = guild.get_member(int(user_id))
        return member.display_name if member is not None else f"Member {user_id}"

    kind = str(row.get("kind") or "")
    amount = int(row.get("amount") or 0)
    when = row.get("created_at")
    when_text = f" — {when:%b %d, %H:%M} UTC" if isinstance(when, datetime) else ""
    actor, target = int(row.get("actor_id") or 0), int(row.get("target_id") or 0)
    if kind == "pay":
        return f"💸 {label(actor)} paid {label(target)} {amount} {currency_name}{when_text}"
    if kind == "adjust":
        return f"🛠️ Staff adjusted {label(target)} by {amount:+d} {currency_name}{when_text}"
    if kind in ("coinflip", "slots"):
        emoji = "🪙" if kind == "coinflip" else "🎰"
        game = "coinflip" if kind == "coinflip" else "slots"
        if amount > 0:
            return f"{emoji} {label(actor)} won {amount} {currency_name} on {game}{when_text}"
        if amount < 0:
            return f"{emoji} {label(actor)} lost {abs(amount)} {currency_name} on {game}{when_text}"
        return f"{emoji} {label(actor)} broke even on {game}{when_text}"
    if kind == "buy":
        return f"🛒 {label(actor)} bought an item for {amount} {currency_name}{when_text}"
    if kind == "daily":
        return f"🎁 {label(actor)} claimed the daily bonus: +{amount} {currency_name}{when_text}"
    if kind == "weekly":
        return f"🗓️ {label(actor)} claimed the weekly bonus: +{amount} {currency_name}{when_text}"
    if kind == "work":
        return f"🧰 {label(actor)} worked a shift: +{amount} {currency_name}{when_text}"
    return f"• {label(actor)}: {kind} {amount:+d} {currency_name}{when_text}"


async def _history_embed(guild: discord.Guild, guild_id: int, user_id: int, *, server_wide: bool) -> discord.Embed:
    settings = await _load_settings(guild_id)
    title = "📜 Server money history" if server_wide else "📜 Your money history"
    embed = discord.Embed(title=title, color=discord.Color.gold())
    try:
        rows = await (list_audit(guild_id, limit=15) if server_wide else list_member_audit(guild_id, user_id, limit=15))
    except EconomyUnavailable:
        embed.description = "Economy storage is not ready yet."
        return embed
    if not rows:
        embed.description = "Nothing recorded yet."
        return embed
    embed.description = "\n".join(
        _audit_line(r, guild, user_id, settings.currency_name) for r in rows
    )[:4000]
    return embed


async def _settings_embed(guild: discord.Guild, guild_id: int) -> discord.Embed:
    s = await _load_settings(guild_id)
    embed = discord.Embed(title="⚙️ Economy settings", color=discord.Color.gold())
    embed.description = (
        f"Economy: **{'On' if s.enabled else 'Off'}** · Currency: **{s.currency_name}**\n"
        f"Daily **{s.daily_amount}** · Weekly **{s.weekly_amount}** · Chat earn **{s.earn_amount}** per XP award\n"
        f"Pay cap **{s.pay_cap}** · pay cooldown **{s.pay_cooldown_seconds}s**\n"
        f"Work pays **{s.work_min_amount}–{s.work_max_amount}** every **{_until_text(timedelta(seconds=s.work_cooldown_seconds))}**\n"
        f"Gambling: **{'On' if s.gambling_enabled else 'Off'}** · biggest bet **{s.max_bet}**"
    )
    return embed


def _prompt_embed(title: str, text: str) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=discord.Color.gold())


# ---------------------------------------------------------------------------
# Panel views — one base, in-place refresh for every mode
# ---------------------------------------------------------------------------

class _PanelView(discord.ui.View):
    """Base for every economy panel view.

    ``message`` is the panel message handle. Button presses refresh it
    through their own interaction (edit_message); modal submits, which
    have no message of their own, edit it through this handle.
    """

    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        return True

    def _button(self, label: str, emoji: str, style: discord.ButtonStyle, callback: Any, *, disabled: bool = False, row: int | None = None) -> discord.ui.Button:
        button = discord.ui.Button(label=label, emoji=emoji, style=style, disabled=disabled, row=row)
        button.callback = callback  # type: ignore[method-assign]
        return button

    async def show(
        self, interaction: discord.Interaction, *, mode: str, status: str | None = None,
        page: int = 0, server_wide: bool = False,
    ) -> None:
        """Re-render the panel IN PLACE with fresh data."""
        if interaction.guild is None:
            return await _reply(interaction, "Open this inside a server.")
        embed, view = await _build_panel(
            interaction.guild, interaction.guild.id, self.owner_id,
            mode=mode, page=page, server_wide=server_wide,
            is_manager=_manager(interaction),
        )
        view.message = self.message
        if interaction.message is not None and not interaction.response.is_done():
            await interaction.response.edit_message(content=status, embed=embed, view=view)
            view.message = interaction.message  # type: ignore[assignment]
        elif self.message is not None:
            await self.message.edit(content=status, embed=embed, view=view)
            if not interaction.response.is_done():
                await interaction.response.send_message(status or "Panel updated.", ephemeral=True)
        else:
            await _reply(interaction, status, embed=embed, view=view)


class EconomyPanelView(_PanelView):
    def __init__(self, *, owner_id: int, settings: EconomySettings | None = None) -> None:
        super().__init__(owner_id=owner_id)
        s = settings or EconomySettings()
        off = not s.enabled
        gamble_off = off or not s.gambling_enabled
        self.add_item(self._button("My Balance", "💰", discord.ButtonStyle.primary, self.balance_button, row=0))
        self.add_item(self._button("Claim Daily", "🎁", discord.ButtonStyle.success, self.daily_button, disabled=off, row=0))
        self.add_item(self._button("Claim Weekly", "🗓️", discord.ButtonStyle.success, self.weekly_button, disabled=off, row=0))
        self.add_item(self._button("Work", "🧰", discord.ButtonStyle.success, self.work_button, disabled=off, row=0))
        self.add_item(self._button("Pay a Member", "💸", discord.ButtonStyle.primary, self.pay_button, disabled=off, row=1))
        self.add_item(self._button("Store", "🛒", discord.ButtonStyle.secondary, self.store_button, row=1))
        self.add_item(self._button("Leaderboard", "🏆", discord.ButtonStyle.secondary, self.leaderboard_button, row=1))
        self.add_item(self._button("History", "📜", discord.ButtonStyle.secondary, self.history_button, row=1))
        self.add_item(self._button("Coinflip", "🪙", discord.ButtonStyle.primary, self.coinflip_button, disabled=gamble_off, row=2))
        self.add_item(self._button("Slots", "🎰", discord.ButtonStyle.primary, self.slots_button, disabled=gamble_off, row=2))
        self.add_item(self._button("Store Manager", "🧱", discord.ButtonStyle.secondary, self.manager_button, row=3))
        self.add_item(self._button("Adjust Balance", "🛠️", discord.ButtonStyle.secondary, self.adjust_button, row=3))
        self.add_item(self._button("Settings", "⚙️", discord.ButtonStyle.secondary, self.settings_button, row=3))
        self.add_item(self._button("Turn On / Off", "🔁", discord.ButtonStyle.secondary, self.toggle_button, row=3))

    async def balance_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        try:
            account = await get_account(interaction.guild.id, interaction.user.id)
        except EconomyUnavailable:
            return await self.show(interaction, mode="main", status="Economy storage is not ready yet.")
        await self.show(interaction, mode="main", status=f"💰 Your balance is **{account.balance} {settings.currency_name}**.")

    async def daily_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await self.show(interaction, mode="main", status="The economy is off for this server right now.")
        try:
            result = await claim_daily(interaction.guild.id, interaction.user.id, settings.daily_amount)
        except EconomyUnavailable:
            return await self.show(interaction, mode="main", status="Economy storage is not ready yet, so nothing was claimed.")
        if result.status != "claimed":
            return await self.show(interaction, mode="main", status=f"You already claimed today's daily bonus. Your balance is {result.balance} {settings.currency_name}.")
        await self.show(interaction, mode="main", status=f"🎁 Daily bonus claimed: **+{settings.daily_amount} {settings.currency_name}**. Your new balance is {result.balance} {settings.currency_name}.")

    async def weekly_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await self.show(interaction, mode="main", status="The economy is off for this server right now.")
        try:
            result = await claim_weekly(interaction.guild.id, interaction.user.id, settings.weekly_amount)
        except EconomyUnavailable:
            return await self.show(interaction, mode="main", status="Economy storage is not ready yet, so nothing was claimed.")
        if result.status != "claimed":
            return await self.show(interaction, mode="main", status=f"You already claimed this week's bonus — Weekly pays once every 7 days. Your balance is {result.balance} {settings.currency_name}.")
        await self.show(interaction, mode="main", status=f"🗓️ Weekly bonus claimed: **+{settings.weekly_amount} {settings.currency_name}**. Your new balance is {result.balance} {settings.currency_name}.")

    async def work_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await self.show(interaction, mode="main", status="The economy is off for this server right now.")
        amount = _RNG.randint(int(settings.work_min_amount), int(settings.work_max_amount))
        try:
            result = await claim_work(
                interaction.guild.id, interaction.user.id, amount,
                cooldown_seconds=settings.work_cooldown_seconds,
            )
        except EconomyUnavailable:
            return await self.show(interaction, mode="main", status="Economy storage is not ready yet, so no work was paid.")
        if result.status != "worked":
            wait = _until_text(result.ready_at - datetime.now(timezone.utc)) if result.ready_at else "a while"
            return await self.show(interaction, mode="main", status=f"You're still resting from your last shift — work again in {wait}. Your balance is {result.balance} {settings.currency_name}.")
        flavor = _RNG.choice(WORK_FLAVORS).format(amount=result.amount, name=settings.currency_name)
        await self.show(interaction, mode="main", status=f"🧰 {flavor} Your new balance is {result.balance} {settings.currency_name}.")

    async def pay_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="pay_pick", status="Pick the member to pay — no ID numbers to type.")

    async def store_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="store", status=None)

    async def leaderboard_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="leaderboard", status=None)

    async def history_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="history", status=None)

    async def coinflip_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled or not settings.gambling_enabled:
            return await self.show(interaction, mode="main", status="Gambling is off for this server right now.")
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        await interaction.response.send_modal(CoinflipModal(owner_id=self.owner_id, panel_view=self, settings=settings))

    async def slots_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled or not settings.gambling_enabled:
            return await self.show(interaction, mode="main", status="Gambling is off for this server right now.")
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        await interaction.response.send_modal(SlotsModal(owner_id=self.owner_id, panel_view=self, settings=settings))

    async def manager_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="main", status="Only server managers can manage store items.")
        await self.show(interaction, mode="manager", status="Store Manager: add, edit, or remove store items.")

    async def adjust_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="main", status="Only server managers can adjust balances.")
        await self.show(interaction, mode="adjust_pick", status="Pick the member whose balance to adjust.")

    async def settings_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="main", status="Only server managers can change economy settings.")
        await self.show(interaction, mode="settings", status=None)

    async def toggle_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="main", status="Only server managers can turn the economy on or off.")
        settings = await _load_settings(interaction.guild.id)
        updated = _with(settings, enabled=not settings.enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await self.show(interaction, mode="main", status="Couldn't save that change. Try again.")
        await self.show(interaction, mode="main", status=f"The economy is now **{'on' if updated.enabled else 'off'}** for this server.")


class _BackView(_PanelView):
    def __init__(self, *, owner_id: int, back_mode: str = "main") -> None:
        super().__init__(owner_id=owner_id)
        self._back_mode = back_mode
        self.add_item(self._button("Back", "⬅️", discord.ButtonStyle.secondary, self.back_button, row=4))

    async def back_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode=self._back_mode, status=None)


class StoreView(_BackView):
    def __init__(self, *, owner_id: int, page: int, pages: int) -> None:
        super().__init__(owner_id=owner_id, back_mode="main")
        self.page = page
        self.add_item(self._button("Buy an Item", "🧾", discord.ButtonStyle.success, self.buy_button, row=0))
        if page > 0:
            self.add_item(self._button("Previous Page", "◀️", discord.ButtonStyle.secondary, self.prev_button, row=0))
        if page < pages - 1:
            self.add_item(self._button("Next Page", "▶️", discord.ButtonStyle.secondary, self.next_button, row=0))

    async def buy_button(self, interaction: discord.Interaction) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await self.show(interaction, mode="store", status="The economy is off for this server right now.", page=self.page)
        await self.show(interaction, mode="buy_pick", status="Pick the item to buy.")

    async def prev_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="store", page=self.page - 1)

    async def next_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="store", page=self.page + 1)


class StoreManagerView(_BackView):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(owner_id=owner_id, back_mode="main")
        self.add_item(self._button("Add an Item", "➕", discord.ButtonStyle.success, self.add_button, row=0))
        self.add_item(self._button("Edit an Item", "✏️", discord.ButtonStyle.primary, self.edit_button, row=0))
        self.add_item(self._button("Remove an Item", "🗑️", discord.ButtonStyle.danger, self.remove_button, row=0))

    async def add_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="manager", status="Only server managers can manage store items.")
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        await interaction.response.send_modal(ItemModal(owner_id=self.owner_id, panel_view=self))

    async def edit_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="manager", status="Only server managers can manage store items.")
        try:
            items = await list_items(interaction.guild.id, limit=100)
        except EconomyUnavailable:
            return await self.show(interaction, mode="manager", status="Economy storage is not ready yet.")
        if not items:
            return await self.show(interaction, mode="manager", status="The store is empty — add an item first.")
        await self.show(interaction, mode="edit_pick", status="Pick the item to edit:")

    async def remove_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="manager", status="Only server managers can manage store items.")
        try:
            items = await list_items(interaction.guild.id, limit=100)
        except EconomyUnavailable:
            return await self.show(interaction, mode="manager", status="Economy storage is not ready yet.")
        if not items:
            return await self.show(interaction, mode="manager", status="The store is empty.")
        await self.show(interaction, mode="remove_pick", status="Pick the item to remove:")


class SettingsView(_BackView):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(owner_id=owner_id, back_mode="main")
        self.add_item(self._button("Edit Amounts", "💵", discord.ButtonStyle.primary, self.amounts_button, row=0))
        self.add_item(self._button("Edit Work & Games", "🎲", discord.ButtonStyle.primary, self.work_games_button, row=0))
        self.add_item(self._button("Gambling On / Off", "🔁", discord.ButtonStyle.secondary, self.gambling_button, row=1))

    async def amounts_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="settings", status="Only server managers can change economy settings.")
        settings = await _load_settings(interaction.guild.id)
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        await interaction.response.send_modal(SettingsAmountsModal(owner_id=self.owner_id, panel_view=self, settings=settings))

    async def work_games_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="settings", status="Only server managers can change economy settings.")
        settings = await _load_settings(interaction.guild.id)
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        await interaction.response.send_modal(SettingsWorkGamesModal(owner_id=self.owner_id, panel_view=self, settings=settings))

    async def gambling_button(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await self.show(interaction, mode="settings", status="Only server managers can change economy settings.")
        settings = await _load_settings(interaction.guild.id)
        updated = _with(settings, gambling_enabled=not settings.gambling_enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await self.show(interaction, mode="settings", status="Couldn't save that change. Try again.")
        await self.show(interaction, mode="settings", status=f"Gambling is now **{'on' if updated.gambling_enabled else 'off'}** for this server.")


class _MemberPickView(_BackView):
    def __init__(self, *, owner_id: int, action: str) -> None:
        super().__init__(owner_id=owner_id, back_mode="main")
        self.action = action
        select = discord.ui.UserSelect(placeholder="Pick a member…", min_values=1, max_values=1, row=0)
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction) -> None:
        select = next((c for c in self.children if isinstance(c, discord.ui.UserSelect)), None)
        values = getattr(select, "values", []) if select is not None else []
        if not values:
            return await self.show(interaction, mode="main", status="Nobody was picked.")
        member = values[0]
        if interaction.message is not None:
            self.message = interaction.message  # type: ignore[assignment]
        if self.action == "pay":
            await interaction.response.send_modal(PayAmountModal(owner_id=self.owner_id, panel_view=self, target=member))
        else:
            await interaction.response.send_modal(AdjustAmountModal(owner_id=self.owner_id, panel_view=self, target=member))


class _ItemPickView(_BackView):
    def __init__(self, *, owner_id: int, action: str, items: list[StoreItem], settings: EconomySettings, back_mode: str) -> None:
        super().__init__(owner_id=owner_id, back_mode=back_mode)
        self.action = action
        options = []
        for item in items[:25]:
            if action == "buy" and item.sold_out:
                continue
            options.append(discord.SelectOption(
                label=(item.name or "Item")[:100], value=str(item.item_id),
                description=f"{int(item.price)} {settings.currency_name}" + (" — sold out" if item.sold_out else ""),
                emoji="🛒",
            ))
        if not options:
            options.append(discord.SelectOption(label="Nothing to pick", value="0"))
        select = discord.ui.Select(placeholder="Pick an item…", options=options, min_values=1, max_values=1, row=0)
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction) -> None:
        select = next((c for c in self.children if isinstance(c, discord.ui.Select)), None)
        values = getattr(select, "values", []) if select is not None else []
        if not values or values[0] == "0":
            return await self.show(interaction, mode="main", status="No item was picked.")
        item_id = int(values[0])
        settings = await _load_settings(interaction.guild.id)
        try:
            current = await list_items(interaction.guild.id, limit=100)
        except EconomyUnavailable:
            return await self.show(interaction, mode="main", status="Economy storage is not ready yet.")
        item = next((i for i in current if i.item_id == item_id), None)
        if item is None:
            return await self.show(interaction, mode="main", status="That item is no longer in the store.")
        if self.action == "buy":
            if not settings.enabled:
                return await self.show(interaction, mode="store", status="The economy is off for this server right now.")
            member = interaction.guild.get_member(interaction.user.id) or interaction.user
            _status, message = await buy_store_item(interaction.guild, member, item, currency_name=settings.currency_name)
            return await self.show(interaction, mode="store", status=message)
        if not _manager(interaction):
            return await self.show(interaction, mode="manager", status="Only server managers can manage store items.")
        if self.action == "edit":
            if interaction.message is not None:
                self.message = interaction.message  # type: ignore[assignment]
            return await interaction.response.send_modal(ItemModal(owner_id=self.owner_id, panel_view=self, item=item))
        removed = await delete_item(interaction.guild.id, item.item_id)
        await self.show(interaction, mode="manager", status=f"✅ Removed **{item.name}** from the store." if removed else "That item is no longer in the store.")


class HistoryView(_BackView):
    def __init__(self, *, owner_id: int, is_manager: bool, server_wide: bool) -> None:
        super().__init__(owner_id=owner_id, back_mode="main")
        self.server_wide = server_wide
        if is_manager:
            label = "My History" if server_wide else "Server History"
            self.add_item(self._button(label, "🔀", discord.ButtonStyle.secondary, self.toggle_button, row=0))

    async def toggle_button(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, mode="history", server_wide=not self.server_wide)


async def _build_panel(
    guild: discord.Guild, guild_id: int, user_id: int, *, mode: str,
    page: int = 0, server_wide: bool = False, is_manager: bool = False,
) -> tuple[discord.Embed, _PanelView]:
    settings = await _load_settings(guild_id)
    if mode == "store":
        try:
            items = await list_items(guild_id, limit=100)
        except EconomyUnavailable:
            items = []
        pages = max(1, (len(items) + STORE_PAGE_SIZE - 1) // STORE_PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        return await _store_embed(guild, guild_id, user_id, page), StoreView(owner_id=user_id, page=page, pages=pages)
    if mode == "leaderboard":
        return await _leaderboard_embed(guild, guild_id, user_id), _BackView(owner_id=user_id)
    if mode == "history":
        embed = await _history_embed(guild, guild_id, user_id, server_wide=server_wide)
        return embed, HistoryView(owner_id=user_id, is_manager=is_manager, server_wide=server_wide)
    if mode == "manager":
        embed = _prompt_embed("🧱 Store Manager", "Add, edit, or remove store items. Changes show on the panel right away.")
        return embed, StoreManagerView(owner_id=user_id)
    if mode == "settings":
        return await _settings_embed(guild, guild_id), SettingsView(owner_id=user_id)
    if mode in ("pay_pick", "adjust_pick"):
        title = "💸 Pay a member" if mode == "pay_pick" else "🛠️ Adjust a balance"
        text = "Pick the member below — no ID numbers to type." + ("" if mode == "pay_pick" else " Managers only; every adjust is recorded.")
        return _prompt_embed(title, text), _MemberPickView(owner_id=user_id, action="pay" if mode == "pay_pick" else "adjust")
    if mode in ("buy_pick", "edit_pick", "remove_pick"):
        action = {"buy_pick": "buy", "edit_pick": "edit", "remove_pick": "remove"}[mode]
        try:
            items = await list_items(guild_id, limit=100)
        except EconomyUnavailable:
            items = []
        back = "store" if action == "buy" else "manager"
        embed = _prompt_embed("🛒 Store", "Pick the item below.")
        return embed, _ItemPickView(owner_id=user_id, action=action, items=items, settings=settings, back_mode=back)
    return await _panel_embed(guild, guild_id, user_id), EconomyPanelView(owner_id=user_id, settings=settings)


# ---------------------------------------------------------------------------
# Modals — each one edits the panel it came from when it finishes
# ---------------------------------------------------------------------------

class _PanelModal(discord.ui.Modal):
    def __init__(self, *, panel_view: _PanelView | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.panel_view = panel_view

    async def _finish(self, interaction: discord.Interaction, status: str, *, mode: str = "main") -> None:
        if self.panel_view is not None and interaction.guild is not None:
            await self.panel_view.show(interaction, mode=mode, status=status)
        else:
            await _reply(interaction, status)


def _parse_bet(raw: str, settings: EconomySettings) -> tuple[Optional[int], Optional[str]]:
    try:
        bet = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, "Enter a whole bet amount, numbers only."
    if bet < 1:
        return None, "Your bet must be at least 1."
    if bet > int(settings.max_bet):
        return None, f"The biggest bet here is {settings.max_bet} {settings.currency_name}. Lower your bet and try again."
    return bet, None


class PayAmountModal(_PanelModal, title="Pay a member"):
    amount = discord.ui.TextInput(label="Amount", max_length=7, required=True, placeholder="e.g. 50")

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, target: Any) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.target = target

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await self._finish(interaction, "The economy is off for this server right now.")
        target_id = int(self.target.id)
        try:
            value = int(str(self.amount.value).strip())
        except (TypeError, ValueError):
            return await self._finish(interaction, "Enter a whole amount, numbers only.")
        try:
            account = await get_account(interaction.guild.id, interaction.user.id)
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so no money moved.")
        now = datetime.now(timezone.utc)
        decision = pay_decision(
            amount=value, cap=settings.pay_cap, sender_id=interaction.user.id,
            target_id=target_id, target_is_bot=bool(getattr(self.target, "bot", False)),
            balance=account.balance, last_pay_at=account.last_pay_at, now=now,
            cooldown_seconds=settings.pay_cooldown_seconds, currency_name=settings.currency_name,
        )
        if not decision.allowed:
            return await self._finish(interaction, decision.message)
        try:
            result = await transfer(
                interaction.guild.id, interaction.user.id, target_id, value,
                cooldown_seconds=settings.pay_cooldown_seconds, now=now,
            )
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so no money moved.")
        if result.status == "insufficient":
            return await self._finish(interaction, f"You don't have that much. Your balance is {result.sender_balance} {settings.currency_name}.")
        if result.status == "cooldown":
            return await self._finish(interaction, "You paid someone a moment ago — wait a few seconds and try again. No money moved.")
        name = getattr(self.target, "display_name", "that member")
        await self._finish(interaction, f"✅ You paid **{name}** {value} {settings.currency_name}. Your new balance is {result.sender_balance} {settings.currency_name}.")


class AdjustAmountModal(_PanelModal, title="Adjust a member's balance"):
    amount = discord.ui.TextInput(label="Amount: +50 adds, -50 removes", max_length=8, required=True, placeholder="e.g. -50")

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, target: Any) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.target = target

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await self._finish(interaction, "Only server managers can adjust balances.")
        delta = parse_signed_amount(str(self.amount.value))
        if delta is None:
            return await self._finish(interaction, "Enter a non-zero whole amount like +50 or -50.")
        settings = await _load_settings(interaction.guild.id)
        try:
            new_balance = await adjust_balance(interaction.guild.id, interaction.user.id, int(self.target.id), delta)
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so no money moved.")
        if new_balance is None:
            return await self._finish(interaction, "That member doesn't have that much to remove — balances never go below zero. Nothing changed, and nothing was recorded.")
        name = getattr(self.target, "display_name", "That member")
        await self._finish(interaction, f"✅ Adjusted {name} by {delta:+d} {settings.currency_name}. Their balance is now {new_balance} {settings.currency_name}. This was recorded in the economy audit log.")


class ItemModal(_PanelModal, title="Store item"):
    name = discord.ui.TextInput(label="Item name", max_length=80, required=True)
    price = discord.ui.TextInput(label="Price", max_length=8, required=True)
    role_id = discord.ui.TextInput(label="Role ID to give on buy (optional)", max_length=25, required=False, placeholder="Leave blank for a plain item")
    description = discord.ui.TextInput(label="Description (optional)", max_length=300, required=False, placeholder="What the buyer gets, in plain words")
    stock = discord.ui.TextInput(label="Stock: how many can be sold (optional)", max_length=7, required=False, placeholder="Leave blank for unlimited")

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, item: StoreItem | None = None) -> None:
        super().__init__(panel_view=panel_view, title="Edit store item" if item is not None else "Add a store item")
        self.owner_id = int(owner_id)
        self.item = item
        if item is not None:
            self.name.default = item.name
            self.price.default = str(item.price)
            self.role_id.default = str(item.role_id or "")
            self.description.default = item.description or ""
            self.stock.default = "" if item.stock is None else str(item.stock)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await self._finish(interaction, "Only server managers can manage store items.", mode="manager")
        item_name = clean_item_name(str(self.name.value))
        if not item_name:
            return await self._finish(interaction, "Give the item a name first.", mode="manager")
        price = clamp_item_price(str(self.price.value))
        if price is None:
            return await self._finish(interaction, "The price must be a whole number between 1 and 1,000,000.", mode="manager")
        role = parse_role_id(str(self.role_id.value))
        if role is None:
            return await self._finish(interaction, "That role ID didn't parse. Paste the role's numbers only, or leave it blank.", mode="manager")
        if role and interaction.guild.get_role(int(role)) is None:
            return await self._finish(interaction, "That role isn't in this server. Check the ID and try again.", mode="manager")
        ok_stock, stock = parse_stock(str(self.stock.value))
        if not ok_stock:
            return await self._finish(interaction, "Stock must be a whole number of 0 or more, or blank for unlimited.", mode="manager")
        description = clean_item_description(str(self.description.value))
        settings = await _load_settings(interaction.guild.id)
        try:
            if self.item is None:
                saved = await create_item(interaction.guild.id, interaction.user.id, item_name, price, int(role or 0), description, stock)
                text = f"✅ Added **{saved.name}** to the store at {saved.price} {settings.currency_name}."
            else:
                saved = await update_item(interaction.guild.id, self.item.item_id, item_name, price, int(role or 0), description, stock)
                if saved is None:
                    return await self._finish(interaction, "That item is no longer in the store.", mode="manager")
                text = f"✅ Updated **{saved.name}**: now {saved.price} {settings.currency_name}."
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so the store didn't change.", mode="manager")
        await self._finish(interaction, text, mode="manager")


class SettingsAmountsModal(_PanelModal, title="Economy settings: amounts"):
    currency = discord.ui.TextInput(label="Currency name", max_length=24, required=True)
    daily = discord.ui.TextInput(label="Daily bonus amount", max_length=7, required=True)
    weekly = discord.ui.TextInput(label="Weekly bonus amount", max_length=7, required=True)
    earn = discord.ui.TextInput(label="Earned per chat award (with XP)", max_length=5, required=True)
    pay_cap = discord.ui.TextInput(label="Most one pay can send", max_length=7, required=True)

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, settings: EconomySettings) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.currency.default = settings.currency_name
        self.daily.default = str(settings.daily_amount)
        self.weekly.default = str(settings.weekly_amount)
        self.earn.default = str(settings.earn_amount)
        self.pay_cap.default = str(settings.pay_cap)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await self._finish(interaction, "Only server managers can change economy settings.", mode="settings")
        current = await _load_settings(interaction.guild.id)
        updated = _with(
            current,
            currency_name=clean_currency_name(str(self.currency.value)),
            daily_amount=str(self.daily.value), weekly_amount=str(self.weekly.value),
            earn_amount=str(self.earn.value), pay_cap=str(self.pay_cap.value),
        )
        if not await _save_settings(interaction.guild.id, updated):
            return await self._finish(interaction, "Couldn't save those settings. Try again.", mode="settings")
        await self._finish(interaction, f"✅ Amounts saved. Currency: **{updated.currency_name}** · daily **{updated.daily_amount}** · weekly **{updated.weekly_amount}** · earn **{updated.earn_amount}** per chat award · pay cap **{updated.pay_cap}**.", mode="settings")


class SettingsWorkGamesModal(_PanelModal, title="Economy settings: work & games"):
    pay_cooldown = discord.ui.TextInput(label="Seconds between pays (0 = none)", max_length=5, required=True)
    work_min = discord.ui.TextInput(label="Work pays at least", max_length=7, required=True)
    work_max = discord.ui.TextInput(label="Work pays at most", max_length=7, required=True)
    work_cooldown = discord.ui.TextInput(label="Seconds between work shifts", max_length=7, required=True)
    max_bet = discord.ui.TextInput(label="Biggest bet allowed", max_length=7, required=True)

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, settings: EconomySettings) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.pay_cooldown.default = str(settings.pay_cooldown_seconds)
        self.work_min.default = str(settings.work_min_amount)
        self.work_max.default = str(settings.work_max_amount)
        self.work_cooldown.default = str(settings.work_cooldown_seconds)
        self.max_bet.default = str(settings.max_bet)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await self._finish(interaction, "Only server managers can change economy settings.", mode="settings")
        current = await _load_settings(interaction.guild.id)
        updated = _with(
            current,
            pay_cooldown_seconds=str(self.pay_cooldown.value),
            work_min_amount=str(self.work_min.value), work_max_amount=str(self.work_max.value),
            work_cooldown_seconds=str(self.work_cooldown.value), max_bet=str(self.max_bet.value),
        )
        if not await _save_settings(interaction.guild.id, updated):
            return await self._finish(interaction, "Couldn't save those settings. Try again.", mode="settings")
        await self._finish(interaction, f"✅ Saved. Work pays **{updated.work_min_amount}–{updated.work_max_amount}** every **{updated.work_cooldown_seconds}s** · pay cooldown **{updated.pay_cooldown_seconds}s** · biggest bet **{updated.max_bet}**.", mode="settings")


class CoinflipModal(_PanelModal, title="Coinflip"):
    bet = discord.ui.TextInput(label="Your bet", max_length=7, required=True, placeholder="e.g. 50")
    choice = discord.ui.TextInput(label="Call it: heads or tails", max_length=5, required=True, placeholder="heads")

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, settings: EconomySettings) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.settings = settings

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled or not settings.gambling_enabled:
            return await self._finish(interaction, "Gambling is off for this server right now.")
        bet, error = _parse_bet(str(self.bet.value), settings)
        if error:
            return await self._finish(interaction, error)
        call = str(self.choice.value).strip().lower()
        if call not in ("heads", "tails"):
            return await self._finish(interaction, "Call it heads or tails.")
        flip = _RNG.choice(("heads", "tails"))
        won = coinflip_won(call, flip)
        try:
            result = await coinflip(interaction.guild.id, interaction.user.id, int(bet), won)
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so no bet was placed.")
        if result.status != "ok":
            return await self._finish(interaction, f"You don't have that much. Your balance is {result.balance} {settings.currency_name}. No bet was placed.")
        if won:
            text = f"🪙 It landed **{flip}** — you called it! You won **{bet} {settings.currency_name}** profit. Your new balance is {result.balance} {settings.currency_name}."
        else:
            text = f"🪙 It landed **{flip}** — you called **{call}**. You lost **{bet} {settings.currency_name}**. Your new balance is {result.balance} {settings.currency_name}."
        await self._finish(interaction, text)


class SlotsModal(_PanelModal, title="Slots"):
    bet = discord.ui.TextInput(label="Your bet", max_length=7, required=True, placeholder="e.g. 50")

    def __init__(self, *, owner_id: int, panel_view: _PanelView | None, settings: EconomySettings) -> None:
        super().__init__(panel_view=panel_view)
        self.owner_id = int(owner_id)
        self.settings = settings

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled or not settings.gambling_enabled:
            return await self._finish(interaction, "Gambling is off for this server right now.")
        bet, error = _parse_bet(str(self.bet.value), settings)
        if error:
            return await self._finish(interaction, error)
        symbols = [s for s, _w, _m in SLOT_SYMBOLS]
        weights = [w for _s, w, _m in SLOT_SYMBOLS]
        reels = tuple(_RNG.choices(symbols, weights=weights, k=3))
        try:
            result = await play_slots(interaction.guild.id, interaction.user.id, int(bet), reels)
        except EconomyUnavailable:
            return await self._finish(interaction, "Economy storage is not ready yet, so no bet was placed.")
        if result.status != "ok":
            return await self._finish(interaction, f"You don't have that much. Your balance is {result.balance} {settings.currency_name}. No bet was placed.")
        spin = " ".join(reels)
        if result.payout > int(bet):
            text = f"🎰 {spin} — you got back **{result.payout} {settings.currency_name}** on a {bet} bet. Your new balance is {result.balance} {settings.currency_name}."
        elif result.payout > 0:
            text = f"🎰 {spin} — a pair, so **{result.payout} {settings.currency_name}** of your bet came back. Your new balance is {result.balance} {settings.currency_name}."
        else:
            text = f"🎰 {spin} — no match. You lost **{bet} {settings.currency_name}**. Your new balance is {result.balance} {settings.currency_name}."
        await self._finish(interaction, text)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

async def open_economy_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead
    (the 2026-12-30 "/dank levels did not respond" bug, fixed for
    levels/alerts/analytics in #1019 — economy follows the same shape).
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    embed, view = await _build_panel(
        interaction.guild, interaction.guild.id, interaction.user.id,
        mode="main", is_manager=_manager(interaction),
    )
    await _reply(interaction, None, embed=embed, view=view)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass


@economy_group.command(name="panel", description="Open the economy panel: balance, daily, weekly, work, pay, the store, and games.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_economy_panel(interaction)


@economy_group.command(name="balance", description="See your economy balance.")
async def balance_command(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    try:
        account = await get_account(interaction.guild.id, interaction.user.id)
    except EconomyUnavailable:
        return await _reply(interaction, "Economy storage is not ready yet.")
    await _reply(interaction, f"💰 Your balance is **{account.balance} {settings.currency_name}**.")


def register_public_economy(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_economy_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(economy_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["economy_group", "open_economy_panel", "register_public_economy"]
