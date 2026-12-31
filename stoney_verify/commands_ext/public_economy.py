from __future__ import annotations

"""Economy / store inside /dank economy (G8).

Panel path (depth <= 3 from /dank): /dank economy panel -> buttons
for My Balance, Claim Daily, Pay a Member, the Store list, Buy an
Item, a Store Manager view (server managers: add / edit / remove
items), Adjust Balance (server managers), Settings (server
managers), and Turn On / Off (server managers).

Plain words throughout, including the rules: chatting earns currency
on the very same award that earns XP (same once-a-minute limit —
there is no other way to earn), pay has a cap and a short cooldown,
daily pays once a day, and a store buy that can't give its role
charges nothing.
"""

from datetime import datetime, timezone
from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.ui.picker import DankPickerView, make_choice
from stoney_verify.economy_runtime import buy_store_item, install_economy_runtime
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.giveaway_service import parse_role_id
from stoney_verify.economy_service import (
    SETTINGS_KEY,
    EconomySettings,
    EconomyUnavailable,
    StoreItem,
    adjust_balance,
    claim_daily,
    clean_currency_name,
    clean_item_name,
    clamp_item_price,
    create_item,
    delete_item,
    get_account,
    list_audit,
    list_items,
    parse_settings,
    parse_signed_amount,
    parse_user_id,
    pay_decision,
    server_day,
    settings_from_config,
    settings_payload,
    transfer,
    update_item,
    daily_already_claimed,
)

_REGISTERED = False
economy_group = app_commands.Group(name="economy", description="Server money: earn while you chat, a daily bonus, pay members, and a store.")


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


def _item_line(item: StoreItem, guild: discord.Guild, settings: EconomySettings) -> str:
    role_text = ""
    if item.role_id:
        role = guild.get_role(int(item.role_id))
        role_text = f" — gives the {role.name if role else 'a deleted'} role"
    return f"**{item.name}** — {int(item.price)} {settings.currency_name}{role_text}"


async def _panel_embed(guild: discord.Guild, guild_id: int, user_id: int) -> discord.Embed:
    settings = await _load_settings(guild_id)
    name = settings.currency_name
    embed = discord.Embed(
        title="💰 Economy & Store",
        description=(
            f"Chatting earns **{settings.earn_amount} {name}** on the same award that earns XP — "
            "same once-a-minute limit, and no other way to earn. "
            f"Claim **{settings.daily_amount} {name}** once a day with Claim Daily. "
            f"Pay another member up to **{settings.pay_cap} {name}** at a time"
            + (f", then wait {settings.pay_cooldown_seconds} seconds before paying again. " if settings.pay_cooldown_seconds else ". ")
            + "Buy from the store below; if an item's role can't be given, the buy fails and charges nothing."
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(name="Economy is", value="On ✅" if settings.enabled else "Off — a server manager can turn it on below.", inline=False)
    try:
        account = await get_account(guild_id, user_id)
        claimed = daily_already_claimed(account.last_daily_day, server_day())
        daily_text = "Already claimed today — come back tomorrow." if claimed else f"Ready: {settings.daily_amount} {name}"
        embed.add_field(name="Your balance", value=f"{account.balance} {name}\nDaily bonus: {daily_text}", inline=False)
        items = await list_items(guild_id, limit=10)
    except EconomyUnavailable:
        embed.add_field(name="Storage", value="Economy storage is not ready yet, so no money can move right now.", inline=False)
        return embed
    store_text = (
        "\n".join(_item_line(i, guild, settings) for i in items)[:1024]
        if items
        else "Nothing for sale yet. A server manager can add items in Store Manager."
    )
    embed.add_field(name="Store", value=store_text, inline=False)
    return embed


async def _store_embed(guild: discord.Guild, guild_id: int) -> discord.Embed:
    settings = await _load_settings(guild_id)
    embed = discord.Embed(title="🛒 Store", color=discord.Color.gold())
    try:
        items = await list_items(guild_id, limit=25)
    except EconomyUnavailable:
        embed.description = "Economy storage is not ready yet."
        return embed
    embed.description = "\n".join(_item_line(i, guild, settings) for i in items) if items else "Nothing for sale yet."
    return embed


# ---------------------------------------------------------------------------
# Modals
# ---------------------------------------------------------------------------

class PayModal(discord.ui.Modal, title="Pay a member"):
    target = discord.ui.TextInput(label="Member's user ID (or @mention)", max_length=25, required=True, placeholder="e.g. 123456789012345678")
    amount = discord.ui.TextInput(label="Amount", max_length=7, required=True, placeholder="e.g. 50")

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await _reply(interaction, "The economy is off for this server right now.")
        target_id = parse_user_id(str(self.target.value))
        if target_id is None:
            return await _reply(interaction, "That member didn't parse. Paste the member's user ID numbers only.")
        member = interaction.guild.get_member(int(target_id))
        if member is None:
            return await _reply(interaction, "That member isn't in this server.")
        try:
            value = int(str(self.amount.value).strip())
        except (TypeError, ValueError):
            return await _reply(interaction, "Enter a whole amount, numbers only.")
        try:
            account = await get_account(interaction.guild.id, interaction.user.id)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet, so no money moved.")
        now = datetime.now(timezone.utc)
        decision = pay_decision(
            amount=value, cap=settings.pay_cap, sender_id=interaction.user.id,
            target_id=int(target_id), target_is_bot=bool(getattr(member, "bot", False)),
            balance=account.balance, last_pay_at=account.last_pay_at, now=now,
            cooldown_seconds=settings.pay_cooldown_seconds, currency_name=settings.currency_name,
        )
        if not decision.allowed:
            return await _reply(interaction, decision.message)
        try:
            result = await transfer(
                interaction.guild.id, interaction.user.id, int(target_id), value,
                cooldown_seconds=settings.pay_cooldown_seconds, now=now,
            )
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet, so no money moved.")
        if result.status == "insufficient":
            return await _reply(interaction, f"You don't have that much. Your balance is {result.sender_balance} {settings.currency_name}.")
        if result.status == "cooldown":
            return await _reply(interaction, "You paid someone a moment ago — wait a few seconds and try again. No money moved.")
        await _reply(interaction, f"✅ You paid **{member.display_name}** {value} {settings.currency_name}. Your new balance is {result.sender_balance} {settings.currency_name}.")


class AdjustModal(discord.ui.Modal, title="Adjust a member's balance"):
    target = discord.ui.TextInput(label="Member's user ID (or @mention)", max_length=25, required=True)
    amount = discord.ui.TextInput(label="Amount: +50 adds, -50 removes", max_length=8, required=True, placeholder="e.g. -50")

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can adjust balances.")
        target_id = parse_user_id(str(self.target.value))
        if target_id is None:
            return await _reply(interaction, "That member didn't parse. Paste the member's user ID numbers only.")
        delta = parse_signed_amount(str(self.amount.value))
        if delta is None:
            return await _reply(interaction, "Enter a non-zero whole amount like +50 or -50.")
        settings = await _load_settings(interaction.guild.id)
        try:
            new_balance = await adjust_balance(interaction.guild.id, interaction.user.id, int(target_id), delta)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet, so no money moved.")
        if new_balance is None:
            return await _reply(interaction, "That member doesn't have that much to remove — balances never go below zero. Nothing changed, and nothing was recorded.")
        await _reply(interaction, f"✅ Adjusted by {delta:+d} {settings.currency_name}. That member's balance is now {new_balance} {settings.currency_name}. This was recorded in the economy audit log.")


class ItemModal(discord.ui.Modal, title="Store item"):
    name = discord.ui.TextInput(label="Item name", max_length=80, required=True)
    price = discord.ui.TextInput(label="Price", max_length=8, required=True)
    role_id = discord.ui.TextInput(label="Role ID to give on buy (optional)", max_length=25, required=False, placeholder="Leave blank for a plain item")

    def __init__(self, *, owner_id: int, item: StoreItem | None = None) -> None:
        super().__init__(title="Edit store item" if item is not None else "Add a store item")
        self.owner_id = int(owner_id)
        self.item = item
        if item is not None:
            self.name.default = item.name
            self.price.default = str(item.price)
            self.role_id.default = str(item.role_id or "")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        item_name = clean_item_name(str(self.name.value))
        if not item_name:
            return await _reply(interaction, "Give the item a name first.")
        price = clamp_item_price(str(self.price.value))
        if price is None:
            return await _reply(interaction, "The price must be a whole number between 1 and 1,000,000.")
        role = parse_role_id(str(self.role_id.value))
        if role is None:
            return await _reply(interaction, "That role ID didn't parse. Paste the role's numbers only, or leave it blank.")
        if role and interaction.guild.get_role(int(role)) is None:
            return await _reply(interaction, "That role isn't in this server. Check the ID and try again.")
        settings = await _load_settings(interaction.guild.id)
        try:
            if self.item is None:
                saved = await create_item(interaction.guild.id, interaction.user.id, item_name, price, int(role or 0))
                text = f"✅ Added **{saved.name}** to the store at {saved.price} {settings.currency_name}."
            else:
                saved = await update_item(interaction.guild.id, self.item.item_id, item_name, price, int(role or 0))
                if saved is None:
                    return await _reply(interaction, "That item is no longer in the store.")
                text = f"✅ Updated **{saved.name}**: now {saved.price} {settings.currency_name}."
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet, so the store didn't change.")
        await _reply(interaction, text)


class SettingsModal(discord.ui.Modal, title="Economy settings"):
    currency = discord.ui.TextInput(label="Currency name", max_length=24, required=True)
    daily = discord.ui.TextInput(label="Daily bonus amount", max_length=7, required=True)
    earn = discord.ui.TextInput(label="Earned per chat award (with XP)", max_length=5, required=True)
    pay_cap = discord.ui.TextInput(label="Most one pay can send", max_length=7, required=True)
    pay_cooldown = discord.ui.TextInput(label="Seconds between pays (0 = none)", max_length=5, required=True)

    def __init__(self, *, owner_id: int, settings: EconomySettings) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.currency.default = settings.currency_name
        self.daily.default = str(settings.daily_amount)
        self.earn.default = str(settings.earn_amount)
        self.pay_cap.default = str(settings.pay_cap)
        self.pay_cooldown.default = str(settings.pay_cooldown_seconds)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change economy settings.")
        current = await _load_settings(interaction.guild.id)
        updated = parse_settings({
            "enabled": current.enabled,
            "currency_name": clean_currency_name(str(self.currency.value)),
            "daily_amount": str(self.daily.value),
            "earn_amount": str(self.earn.value),
            "pay_cap": str(self.pay_cap.value),
            "pay_cooldown_seconds": str(self.pay_cooldown.value),
        })
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save those settings. Try again.")
        await _reply(interaction, f"✅ Settings saved. Currency: **{updated.currency_name}** · daily **{updated.daily_amount}** · earn **{updated.earn_amount}** per chat award · pay cap **{updated.pay_cap}** · pay cooldown **{updated.pay_cooldown_seconds}s**.")


# ---------------------------------------------------------------------------
# Pickers (buy / edit / remove)
# ---------------------------------------------------------------------------

def _item_pick_view(*, owner_id: int, action: str, items: list[StoreItem], settings: EconomySettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        item_id = int(value)
        try:
            current = await list_items(interaction.guild.id, limit=100)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet.")
        item = next((i for i in current if i.item_id == item_id), None)
        if item is None:
            return await _reply(interaction, "That item is no longer in the store.")
        if action == "buy":
            if not settings.enabled:
                return await _reply(interaction, "The economy is off for this server right now.")
            status, message = await buy_store_item(interaction.guild, interaction.user, item, currency_name=settings.currency_name)
            return await _reply(interaction, message)
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        if action == "edit":
            return await interaction.response.send_modal(ItemModal(owner_id=owner_id, item=item))
        removed = await delete_item(interaction.guild.id, item.item_id)
        await _reply(interaction, f"✅ Removed **{item.name}** from the store." if removed else "That item is no longer in the store.")

    choices = [
        make_choice(i.name or "Item", str(i.item_id), description=f"{int(i.price)} {settings.currency_name}", emoji="🛒")
        for i in items[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id), choices=choices, on_pick=_picked,
        custom_id=f"dank:economy:pick:{action}", placeholder="Pick an item…",
        title="Store", timeout=300,
    )


# ---------------------------------------------------------------------------
# Panel views
# ---------------------------------------------------------------------------

class StoreManagerView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Add an Item", emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        await interaction.response.send_modal(ItemModal(owner_id=self.owner_id))

    @discord.ui.button(label="Edit an Item", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        settings = await _load_settings(interaction.guild.id)
        try:
            items = await list_items(interaction.guild.id, limit=25)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet.")
        if not items:
            return await _reply(interaction, "The store is empty — add an item first.")
        await _reply(interaction, "Pick the item to edit:", view=_item_pick_view(owner_id=self.owner_id, action="edit", items=items, settings=settings))

    @discord.ui.button(label="Remove an Item", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        settings = await _load_settings(interaction.guild.id)
        try:
            items = await list_items(interaction.guild.id, limit=25)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet.")
        if not items:
            return await _reply(interaction, "The store is empty.")
        await _reply(interaction, "Pick the item to remove:", view=_item_pick_view(owner_id=self.owner_id, action="remove", items=items, settings=settings))

    @discord.ui.button(label="Back to Economy Panel", emoji="⬅️", style=discord.ButtonStyle.secondary, row=1)
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, None, embed=await _panel_embed(interaction.guild, interaction.guild.id, interaction.user.id), view=EconomyPanelView(owner_id=self.owner_id))


class EconomyPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="My Balance", emoji="💰", style=discord.ButtonStyle.primary, row=0)
    async def balance_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        try:
            account = await get_account(interaction.guild.id, interaction.user.id)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet.")
        await _reply(interaction, f"💰 Your balance is **{account.balance} {settings.currency_name}**.")

    @discord.ui.button(label="Claim Daily", emoji="🎁", style=discord.ButtonStyle.success, row=0)
    async def daily_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await _reply(interaction, "The economy is off for this server right now.")
        try:
            result = await claim_daily(interaction.guild.id, interaction.user.id, settings.daily_amount)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet, so nothing was claimed.")
        if result.status != "claimed":
            return await _reply(interaction, f"You already claimed today's daily bonus. Come back tomorrow. Your balance is {result.balance} {settings.currency_name}.")
        await _reply(interaction, f"🎁 Daily bonus claimed: **+{settings.daily_amount} {settings.currency_name}**. Your new balance is {result.balance} {settings.currency_name}.")

    @discord.ui.button(label="Pay a Member", emoji="💸", style=discord.ButtonStyle.primary, row=0)
    async def pay_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(PayModal(owner_id=self.owner_id))

    @discord.ui.button(label="Store", emoji="🛒", style=discord.ButtonStyle.secondary, row=1)
    async def store_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, None, embed=await _store_embed(interaction.guild, interaction.guild.id))

    @discord.ui.button(label="Buy an Item", emoji="🧾", style=discord.ButtonStyle.success, row=1)
    async def buy_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await _reply(interaction, "The economy is off for this server right now.")
        try:
            items = await list_items(interaction.guild.id, limit=25)
        except EconomyUnavailable:
            return await _reply(interaction, "Economy storage is not ready yet.")
        if not items:
            return await _reply(interaction, "The store is empty right now.")
        await _reply(interaction, "Pick the item to buy:", view=_item_pick_view(owner_id=self.owner_id, action="buy", items=items, settings=settings))

    @discord.ui.button(label="Store Manager", emoji="🧰", style=discord.ButtonStyle.secondary, row=1)
    async def manager_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage store items.")
        await _reply(interaction, "Store Manager: add, edit, or remove store items.", view=StoreManagerView(owner_id=self.owner_id))

    @discord.ui.button(label="Adjust Balance", emoji="🛠️", style=discord.ButtonStyle.secondary, row=2)
    async def adjust_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can adjust balances.")
        await interaction.response.send_modal(AdjustModal(owner_id=self.owner_id))

    @discord.ui.button(label="Settings", emoji="⚙️", style=discord.ButtonStyle.secondary, row=2)
    async def settings_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change economy settings.")
        settings = await _load_settings(interaction.guild.id)
        await interaction.response.send_modal(SettingsModal(owner_id=self.owner_id, settings=settings))

    @discord.ui.button(label="Turn On / Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can turn the economy on or off.")
        settings = await _load_settings(interaction.guild.id)
        updated = EconomySettings(
            enabled=not settings.enabled, currency_name=settings.currency_name,
            daily_amount=settings.daily_amount, earn_amount=settings.earn_amount,
            pay_cap=settings.pay_cap, pay_cooldown_seconds=settings.pay_cooldown_seconds,
        )
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _reply(interaction, f"The economy is now **{'on' if updated.enabled else 'off'}** for this server.", embed=await _panel_embed(interaction.guild, interaction.guild.id, interaction.user.id))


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
    await _reply(interaction, None, embed=await _panel_embed(interaction.guild, interaction.guild.id, interaction.user.id), view=EconomyPanelView(owner_id=interaction.user.id))


@economy_group.command(name="panel", description="Open the economy panel: balance, daily, pay, and the store.")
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
