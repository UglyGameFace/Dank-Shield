from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import economy_service as svc
from stoney_verify import economy_runtime as runtime
from stoney_verify import leveling_runtime

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 30)


# --- settings / pure parsing -----------------------------------------------------

def test_settings_defaults_plain_coins_and_off():
    s = svc.parse_settings(None)
    assert s.enabled is False and s.currency_name == "coins"
    assert s.daily_amount == 100 and s.pay_cap == 500 and s.pay_cooldown_seconds == 60


def test_settings_round_trip_and_clamps():
    s = svc.parse_settings({"enabled": True, "currency_name": " Dank Bucks ", "daily_amount": 99999999, "pay_cap": 0, "pay_cooldown_seconds": -5})
    assert s.currency_name == "Dank Bucks"
    assert s.daily_amount == svc.MAX_DAILY_AMOUNT and s.pay_cap == svc.MIN_PAY_CAP
    assert svc.parse_settings(svc.settings_payload(s)) == s


def test_currency_name_sanitises_mentions():
    assert "@" not in svc.clean_currency_name("@everyone coins")
    assert svc.clean_currency_name("") == "coins"
    assert svc.clean_currency_name("   ") == "coins"


def test_server_day_is_utc_like_analytics():
    assert svc.server_day(datetime(2026, 12, 30, 23, 59, tzinfo=timezone.utc)) == DAY
    assert svc.server_day(datetime(2026, 12, 31, 0, 1, tzinfo=timezone.utc)) == date(2026, 12, 31)
    # 20:00 in New York on Dec 30 is already Dec 31 in UTC.
    from zoneinfo import ZoneInfo
    assert svc.server_day(datetime(2026, 12, 30, 20, 0, tzinfo=ZoneInfo("America/New_York"))) == date(2026, 12, 31)


def test_parse_helpers():
    assert svc.parse_user_id("12345") == 12345
    assert svc.parse_user_id("<@12345>") == 12345
    assert svc.parse_user_id("abc") is None
    assert svc.parse_signed_amount("+50") == 50
    assert svc.parse_signed_amount("-50") == -50
    assert svc.parse_signed_amount("0") is None
    assert svc.parse_signed_amount("nope") is None
    assert svc.clamp_item_price("25") == 25
    assert svc.clamp_item_price("0") is None
    assert svc.clamp_item_price("99999999") is None
    assert svc.clean_item_name("  Cool   Hat ") == "Cool Hat"


# --- pay decision (pure) -----------------------------------------------------------

def _pay(**kw):
    base = dict(amount=50, cap=500, sender_id=1, target_id=2, target_is_bot=False,
                balance=100, last_pay_at=None, now=NOW, cooldown_seconds=60)
    base.update(kw)
    return svc.pay_decision(**base)


def test_pay_decision_ok():
    assert _pay().allowed


def test_pay_decision_self_pay_and_bot_excluded():
    assert _pay(target_id=1).reason == "self_pay"
    assert _pay(target_is_bot=True).reason == "bot"


def test_pay_decision_cap_and_bad_amount():
    assert _pay(amount=501).reason == "over_cap"
    assert _pay(amount=0).reason == "bad_amount"
    assert _pay(amount="x").reason == "bad_amount"


def test_pay_decision_insufficient_and_cooldown():
    assert _pay(balance=49).reason == "insufficient"
    assert _pay(last_pay_at=NOW - timedelta(seconds=30)).reason == "cooldown"
    assert _pay(last_pay_at=NOW - timedelta(seconds=61)).allowed


def test_daily_already_claimed_rule():
    assert svc.daily_already_claimed(DAY, DAY) is True
    assert svc.daily_already_claimed(DAY - timedelta(days=1), DAY) is False
    assert svc.daily_already_claimed(None, DAY) is False


# --- fake Postgres: executes the service's own SQL patterns ------------------------

class FakeCursor:
    def __init__(self, state):
        self.state = state
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all

    def _row(self, guild, user):
        return self.state["balances"].setdefault((guild, user), {"balance": 0, "last_pay_at": None, "last_daily_day": None, "last_weekly_day": None, "last_work_at": None})

    def execute(self, sql, params=()):
        q = " ".join(str(sql).lower().split())
        self._one, self._all, self.rowcount = None, [], 0
        if "has_table_privilege" in q:
            self._one = (True,)
        elif q.startswith("insert into public.dank_economy_audit"):
            guild, actor, target, amount, kind = params
            self.state["audit"].append({"guild_id": guild, "actor_id": actor, "target_id": target, "amount": amount, "kind": kind})
            self.rowcount = 1
        elif q.startswith("insert into public.dank_economy_balances") and "do nothing" in q:
            self._row(params[0], params[1])
            self.rowcount = 1
        elif q.startswith("insert into public.dank_economy_balances") and "do update" in q:
            row = self._row(params[0], params[1])
            row["balance"] += params[2]
            self._one = (row["balance"],)
        elif q.startswith("insert into public.dank_economy_store_items"):
            guild, name, price, role_id, created_by, description, stock = params
            item_id = self.state["next_item_id"]
            self.state["next_item_id"] += 1
            row = (item_id, guild, name, price, role_id, created_by, description, stock)
            self.state["items"][item_id] = row
            self._one = row
        elif "stock = stock - 1" in q:
            guild, item_id = params
            old = self.state["items"].get(item_id)
            if old and old[1] == guild and (old[7] is None or old[7] > 0):
                new_stock = None if old[7] is None else old[7] - 1
                self.state["items"][item_id] = (*old[:7], new_stock)
                self._one = (item_id,)
                self.rowcount = 1
        elif "stock = stock + 1" in q:
            guild, item_id = params
            old = self.state["items"].get(item_id)
            if old and old[1] == guild and old[7] is not None:
                self.state["items"][item_id] = (*old[:7], old[7] + 1)
                self.rowcount = 1
        elif q.startswith("update public.dank_economy_store_items"):
            name, price, role_id, description, stock, guild, item_id = params
            old = self.state["items"].get(item_id)
            if old and old[1] == guild:
                self.state["items"][item_id] = (item_id, guild, name, price, role_id, old[5], description, stock)
                self._one = self.state["items"][item_id]
        elif q.startswith("delete from public.dank_economy_store_items"):
            guild, item_id = params
            if item_id in self.state["items"]:
                del self.state["items"][item_id]
                self.rowcount = 1
        elif q.startswith("select") and "from public.dank_economy_store_items" in q:
            if "item_id=%s" in q:
                row = self.state["items"].get(params[1])
                self._one = row if row and row[1] == params[0] else None
            else:
                self._all = [r for r in self.state["items"].values() if r[1] == params[0]]
        elif q.startswith("update public.dank_economy_balances") and "last_pay_at = %s" in q:
            amount, when, guild, user, _need, cutoff = params
            row = self._row(guild, user)
            if row["balance"] >= amount and (row["last_pay_at"] is None or row["last_pay_at"] <= cutoff):
                row["balance"] -= amount
                row["last_pay_at"] = when
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "last_daily_day = %s" in q:
            amount, day, guild, user, day2 = params
            row = self._row(guild, user)
            if row["last_daily_day"] is None or row["last_daily_day"] < day2:
                row["balance"] += amount
                row["last_daily_day"] = day
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "last_weekly_day = %s" in q:
            amount, day, guild, user, cutoff = params
            row = self._row(guild, user)
            if row["last_weekly_day"] is None or row["last_weekly_day"] <= cutoff:
                row["balance"] += amount
                row["last_weekly_day"] = day
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "last_work_at = %s" in q:
            amount, when, guild, user, cutoff = params
            row = self._row(guild, user)
            if row["last_work_at"] is None or row["last_work_at"] <= cutoff:
                row["balance"] += amount
                row["last_work_at"] = when
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "balance >= %s" in q and "balance + %s" in q:
            delta, guild, user, need = params
            row = self._row(guild, user)
            if row["balance"] >= need:
                row["balance"] += delta
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "balance >= %s" in q:
            price, guild, user, _need = params
            row = self._row(guild, user)
            if row["balance"] >= price:
                row["balance"] -= price
                self._one = (row["balance"],)
        elif q.startswith("update public.dank_economy_balances") and "balance + %s" in q:
            amount, guild, user = params
            row = self._row(guild, user)
            row["balance"] += amount
            self._one = (row["balance"],)
        elif q.startswith("select balance, last_pay_at, last_daily_day"):
            row = self.state["balances"].get((params[0], params[1]))
            self._one = (row["balance"], row["last_pay_at"], row["last_daily_day"], row["last_weekly_day"], row["last_work_at"]) if row else None
        elif q.startswith("select balance, last_pay_at"):
            row = self.state["balances"].get((params[0], params[1]))
            self._one = (row["balance"], row["last_pay_at"]) if row else None
        elif q.startswith("select balance, last_work_at"):
            row = self.state["balances"].get((params[0], params[1]))
            self._one = (row["balance"], row["last_work_at"]) if row else None
        elif q.startswith("select balance from"):
            row = self.state["balances"].get((params[0], params[1]))
            self._one = (row["balance"],) if row else None
        elif q.startswith("select user_id, balance from"):
            rows = [(u, r["balance"]) for (g, u), r in self.state["balances"].items() if g == params[0]]
            rows.sort(key=lambda t: (-t[1], t[0]))
            self._all = rows[:params[1]]
        elif q.startswith("select count(*)"):
            self._one = (sum(1 for (g, _u), r in self.state["balances"].items() if g == params[0] and r["balance"] > params[1]),)
        elif q.startswith("select actor_id") and "actor_id=%s" in q:
            guild, user = params[0], params[1]
            self._all = [(a["actor_id"], a["target_id"], a["amount"], a["kind"], NOW) for a in self.state["audit"] if a["actor_id"] == user or a["target_id"] == user]
        elif q.startswith("select actor_id"):
            self._all = [(a["actor_id"], a["target_id"], a["amount"], a["kind"], NOW) for a in self.state["audit"]]
        else:  # pragma: no cover - a new SQL shape must extend the fake on purpose
            raise AssertionError(f"unhandled SQL in fake: {q}")


class FakeConn:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return FakeCursor(self.state)


@pytest.fixture()
def db(monkeypatch):
    state = {"balances": {}, "items": {}, "audit": [], "next_item_id": 1}
    monkeypatch.setattr(svc, "_connect", lambda: FakeConn(state))
    return state


def _seed(db, guild, user, balance):
    db["balances"][(guild, user)] = {"balance": balance, "last_pay_at": None, "last_daily_day": None, "last_weekly_day": None, "last_work_at": None}


# --- balances / atomicity ---------------------------------------------------------

def test_transfer_moves_money_and_writes_audit(db):
    _seed(db, 111, 1, 100)
    result = svc._transfer_sync(111, 1, 2, 40, cooldown_seconds=60, now=NOW)
    assert result.status == "ok" and result.sender_balance == 60 and result.target_balance == 40
    assert db["audit"] == [{"guild_id": 111, "actor_id": 1, "target_id": 2, "amount": 40, "kind": "pay"}]


def test_transfer_insufficient_changes_nothing(db):
    _seed(db, 111, 1, 30)
    result = svc._transfer_sync(111, 1, 2, 40, cooldown_seconds=60, now=NOW)
    assert result.status == "insufficient"
    assert db["balances"][(111, 1)]["balance"] == 30
    assert db["balances"][(111, 2)]["balance"] == 0
    assert db["audit"] == []


def test_transfer_no_double_spend_second_press_fails(db):
    # Two presses for the full balance: the first lands, the second
    # matches no debit row (balance < amount) — no negative balance.
    _seed(db, 111, 1, 50)
    first = svc._transfer_sync(111, 1, 2, 50, cooldown_seconds=0, now=NOW)
    second = svc._transfer_sync(111, 1, 2, 50, cooldown_seconds=0, now=NOW + timedelta(seconds=1))
    assert first.status == "ok" and second.status == "insufficient"
    assert db["balances"][(111, 1)]["balance"] == 0
    assert db["balances"][(111, 2)]["balance"] == 50


def test_transfer_cooldown_blocks_second_pay(db):
    _seed(db, 111, 1, 500)
    assert svc._transfer_sync(111, 1, 2, 10, cooldown_seconds=60, now=NOW).status == "ok"
    blocked = svc._transfer_sync(111, 1, 2, 10, cooldown_seconds=60, now=NOW + timedelta(seconds=30))
    assert blocked.status == "cooldown"
    assert db["balances"][(111, 2)]["balance"] == 10
    assert svc._transfer_sync(111, 1, 2, 10, cooldown_seconds=60, now=NOW + timedelta(seconds=61)).status == "ok"


def test_daily_once_per_day_then_next_day(db):
    first = svc._claim_daily_sync(111, 7, 100, DAY)
    second = svc._claim_daily_sync(111, 7, 100, DAY)
    third = svc._claim_daily_sync(111, 7, 100, DAY + timedelta(days=1))
    assert first.status == "claimed" and first.balance == 100
    assert second.status == "already_claimed" and second.balance == 100
    assert third.status == "claimed" and third.balance == 200
    assert [a["kind"] for a in db["audit"]] == ["daily", "daily"]


def test_adjust_add_remove_and_audit_entry(db):
    _seed(db, 111, 9, 20)
    assert svc._adjust_sync(111, 42, 9, 50) == 70
    assert svc._adjust_sync(111, 42, 9, -30) == 40
    # A removal past the balance is refused whole: no change, no audit.
    assert svc._adjust_sync(111, 42, 9, -41) is None
    assert db["balances"][(111, 9)]["balance"] == 40
    assert db["audit"] == [
        {"guild_id": 111, "actor_id": 42, "target_id": 9, "amount": 50, "kind": "adjust"},
        {"guild_id": 111, "actor_id": 42, "target_id": 9, "amount": -30, "kind": "adjust"},
    ]


def test_buy_sync_insufficient_and_success(db):
    _seed(db, 111, 5, 30)
    item = svc._create_item_sync(111, 42, "Hat", 50, 0)  # a real store row (unlimited stock)
    poor = svc._buy_sync(111, 5, item)
    assert poor.status == "insufficient" and db["balances"][(111, 5)]["balance"] == 30
    svc._adjust_sync(111, 42, 5, 50)
    bought = svc._buy_sync(111, 5, item)
    assert bought.status == "ok" and bought.balance == 30
    assert db["audit"][-1]["kind"] == "buy"


def test_store_item_crud(db):
    item = svc._create_item_sync(111, 42, "Cool Hat", 25, 77)
    assert item.item_id == 1 and item.role_id == 77
    assert [i.name for i in svc._list_items_sync(111)] == ["Cool Hat"]
    updated = svc._update_item_sync(111, 1, "Warm Hat", 30, 0)
    assert updated.name == "Warm Hat" and updated.price == 30 and updated.role_id == 0
    assert svc._delete_item_sync(111, 1) is True
    assert svc._list_items_sync(111) == []


def test_credit_upsert_adds(db):
    assert svc._credit_sync(111, 3, 10) == 10
    assert svc._credit_sync(111, 3, 15) == 25


# --- earning: ONE path, alongside XP -------------------------------------------------

def test_credit_for_xp_award_respects_enabled(db):
    async def fake_credit(guild, user, amount):
        return svc._credit_sync(guild, user, amount)

    orig = svc.credit_balance
    svc.credit_balance = fake_credit
    try:
        on = {"economy_settings_v1": {"enabled": True, "earn_amount": 10}}
        off = {"economy_settings_v1": {"enabled": False, "earn_amount": 10}}
        assert asyncio.run(svc.credit_for_xp_award(111, 8, config=on)) == 10
        assert asyncio.run(svc.credit_for_xp_award(111, 8, config=off)) == 0
    finally:
        svc.credit_balance = orig
    assert db["balances"][(111, 8)]["balance"] == 10  # credited once, only when on


class _FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kw):
        self.sent.append(text)


def test_leveling_award_is_the_only_earning_trigger(monkeypatch):
    from stoney_verify.leveling_service import AwardResult

    credits = []

    async def fake_config(guild_id):
        return {"leveling_settings_v1": {"enabled": True}, "economy_settings_v1": {"enabled": True}}

    async def fake_credit(guild_id, user_id, *, config):
        credits.append((guild_id, user_id))
        return 10

    monkeypatch.setattr(leveling_runtime, "get_guild_config", fake_config)
    monkeypatch.setattr("stoney_verify.economy_service.credit_for_xp_award", fake_credit)

    guild = SimpleNamespace(id=111)
    author = SimpleNamespace(id=8, bot=False)
    message = SimpleNamespace(guild=guild, author=author, content="hello", channel=_FakeChannel())

    async def awarded(guild_id, user_id, **kw):
        return AwardResult(True, 100, 1, 1)

    async def not_awarded(guild_id, user_id, **kw):
        return AwardResult(False, 100, 1, 1)

    monkeypatch.setattr(leveling_runtime, "award_message_xp", awarded)
    asyncio.run(leveling_runtime.on_message(message))
    assert credits == [(111, 8)]  # exactly one credit per awarded XP event

    monkeypatch.setattr(leveling_runtime, "award_message_xp", not_awarded)
    asyncio.run(leveling_runtime.on_message(message))
    assert credits == [(111, 8)]  # cooldown-blocked XP award earns no currency either


# --- buy flow (runtime): role gate before money moves --------------------------------

class FakeRole:
    def __init__(self, role_id, *, position=1, managed=False, name="Prize"):
        self.id = role_id
        self.position = position
        self.managed = managed
        self.name = name

    def __gt__(self, other):
        return self.position > other.position


class FakeMember:
    def __init__(self, user_id, *, fail_grant=False):
        self.id = user_id
        self.roles = []
        self.fail_grant = fail_grant

    async def add_roles(self, role, reason=None):
        if self.fail_grant:
            import discord
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
        self.roles.append(role)


@pytest.fixture()
def buy_store(monkeypatch):
    balances = {}

    async def fake_buy(guild_id, user_id, item):
        balance = balances.get(user_id, 0)
        if balance < item.price:
            return svc.BuyResult("insufficient", balance)
        balances[user_id] = balance - item.price
        return svc.BuyResult("ok", balances[user_id])

    async def fake_credit(guild_id, user_id, amount):
        balances[user_id] = balances.get(user_id, 0) + amount
        return balances[user_id]

    monkeypatch.setattr(runtime, "buy_item", fake_buy)
    monkeypatch.setattr(runtime, "credit_balance", fake_credit)
    return balances


def _guild_with_roles(bot_top_position, item_role):
    bot_member = SimpleNamespace(top_role=FakeRole(999, position=bot_top_position))
    roles = {item_role.id: item_role} if item_role else {}
    return SimpleNamespace(id=111, me=bot_member, get_role=lambda rid: roles.get(rid))


def test_buy_plain_item_success(buy_store):
    buy_store[5] = 100
    guild = _guild_with_roles(10, None)
    member = FakeMember(5)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40)
    status, message = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "bought" and buy_store[5] == 60


def test_buy_role_item_grants_role(buy_store):
    buy_store[5] = 100
    role = FakeRole(77, position=2)
    guild = _guild_with_roles(10, role)
    member = FakeMember(5)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40, role_id=77)
    status, _msg = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "bought" and member.roles == [role] and buy_store[5] == 60


def test_buy_ungrantable_role_no_deduction(buy_store):
    buy_store[5] = 100
    role = FakeRole(77, position=20)  # above the bot's top role (10)
    guild = _guild_with_roles(10, role)
    member = FakeMember(5)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40, role_id=77)
    status, message = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "role_blocked"
    assert "Nothing was charged" in message
    assert buy_store[5] == 100 and member.roles == []


def test_buy_managed_role_no_deduction(buy_store):
    buy_store[5] = 100
    role = FakeRole(77, position=2, managed=True)
    guild = _guild_with_roles(10, role)
    member = FakeMember(5)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40, role_id=77)
    status, _msg = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "role_blocked" and buy_store[5] == 100


def test_buy_insufficient_funds(buy_store):
    buy_store[5] = 10
    guild = _guild_with_roles(10, None)
    member = FakeMember(5)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40)
    status, _msg = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "insufficient" and buy_store[5] == 10


def test_buy_grant_failure_refunds(buy_store):
    buy_store[5] = 100
    role = FakeRole(77, position=2)
    guild = _guild_with_roles(10, role)
    member = FakeMember(5, fail_grant=True)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40, role_id=77)
    status, message = asyncio.run(runtime.buy_store_item(guild, member, item))
    assert status == "grant_failed_refunded"
    assert buy_store[5] == 100  # fully refunded


# --- panel ----------------------------------------------------------------------------

def test_panel_views_within_mobile_button_limit():
    from stoney_verify.commands_ext.public_economy import EconomyPanelView, StoreManagerView
    main = EconomyPanelView(owner_id=1)
    assert 0 < len(main.children) <= 25  # Discord's hard per-message component limit
    rows = {}
    for child in main.children:
        rows.setdefault(child.row, 0)
        rows[child.row] += 1
    assert all(count <= 5 for count in rows.values())  # Discord's per-row limit
    manager = StoreManagerView(owner_id=1)
    assert 0 < len(manager.children) <= 25


def test_panel_embed_states_rules_and_balance(monkeypatch):
    import stoney_verify.commands_ext.public_economy as panel

    async def fake_config(guild_id):
        return {"economy_settings_v1": {"enabled": True, "currency_name": "coins", "daily_amount": 100, "earn_amount": 10, "pay_cap": 500}}

    async def fake_account(guild_id, user_id):
        return svc.Account(balance=42)

    async def fake_items(guild_id, limit=25):
        return [svc.StoreItem(item_id=1, guild_id=guild_id, name="Hat", price=40)]

    monkeypatch.setattr(panel, "get_guild_config", fake_config)
    monkeypatch.setattr(panel, "get_account", fake_account)
    monkeypatch.setattr(panel, "list_items", fake_items)
    guild = SimpleNamespace(id=111, name="G", get_role=lambda rid: None)
    embed = asyncio.run(panel._panel_embed(guild, 111, 8))
    assert "same award that earns XP" in embed.description
    fields = {f.name: f.value for f in embed.fields}
    assert "42 coins" in fields["Your balance"]
    assert "Hat" in fields["Store"]


# --- discoverability (the #1018 registry treatment) --------------------------------------

def test_economy_is_registered_with_guide_and_route():
    from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
    from stoney_verify.commands_ext import public_command_surface_v2 as surface
    from stoney_verify.help_guides import HELP_GUIDES
    from stoney_verify.navigation_registry import feature_by_key

    assert feature_by_key("economy") is not None
    assert "economy" in surface._FEATURE_ROUTE_KEYS
    assert "economy" in HELP_GUIDES
    assert "economy" in PUBLIC_DANK_CHILDREN
    assert len(PUBLIC_DANK_CHILDREN) == 24
    assert len(PUBLIC_DANK_CHILDREN) <= 25  # Discord subcommand limit for /dank


def test_economy_is_searchable_from_home():
    from stoney_verify.navigation_registry import search_features
    for query in ("economy", "store", "coins", "balance"):
        keys = [item.key for item in search_features(query, limit=20)]
        assert "economy" in keys, (query, keys)


def test_economy_home_route_and_shortcut_open_the_real_panel():
    from unittest.mock import AsyncMock, patch
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def run():
        interaction = SimpleNamespace()
        with patch("stoney_verify.commands_ext.public_economy.open_economy_panel", new_callable=AsyncMock) as owner:
            await surface._route_feature(interaction, "economy")
            owner.assert_awaited_once_with(interaction)
        with patch.object(surface, "_route_feature", new_callable=AsyncMock) as route:
            await surface._shortcut_callback("economy")(interaction)
            route.assert_awaited_once_with(interaction, "economy")

    asyncio.run(run())
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    assert "economy" in shortcut_names


def test_economy_opener_is_a_plain_coroutine_and_route_really_opens():
    # The #1019 regression shape: do NOT patch the opener — invoke the
    # real route -> real opener chain, stubbing only the data layer,
    # and assert an initial response is produced.
    import inspect
    from unittest.mock import AsyncMock
    from discord import app_commands
    import stoney_verify.commands_ext.public_economy as panel
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    assert isinstance(panel.panel_command, app_commands.Command)
    assert inspect.iscoroutinefunction(panel.open_economy_panel)
    assert inspect.iscoroutinefunction(panel.panel_command.callback)

    async def fake_config(guild_id):
        return {"economy_settings_v1": {"enabled": True}}

    async def fake_account(guild_id, user_id):
        return svc.Account(balance=7)

    async def fake_items(guild_id, limit=25):
        return []

    orig = (panel.get_guild_config, panel.get_account, panel.list_items)
    panel.get_guild_config, panel.get_account, panel.list_items = fake_config, fake_account, fake_items
    try:
        response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=111, name="G", get_role=lambda rid: None),
            user=SimpleNamespace(id=8),
            response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        )
        asyncio.run(surface._route_feature(interaction, "economy"))
    finally:
        panel.get_guild_config, panel.get_account, panel.list_items = orig
    response.send_message.assert_awaited_once()
    embed = response.send_message.await_args.kwargs["embed"]
    assert "42 coins" not in str(embed.to_dict())
    assert "7 coins" in str(embed.to_dict())


# --- migration / SQL shape --------------------------------------------------------------

def test_migration_is_additive_and_idempotent():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "postgres/migrations/202612300006_economy.sql").read_text("utf-8")
    assert "create table if not exists public.dank_economy_balances" in sql
    assert "create table if not exists public.dank_economy_store_items" in sql
    assert "create table if not exists public.dank_economy_audit" in sql
    assert "check (balance >= 0)" in sql
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "drop table" not in body and "delete from" not in body


def test_debits_use_atomic_balance_guards():
    import inspect
    transfer_src = inspect.getsource(svc._transfer_sync)
    buy_src = inspect.getsource(svc._buy_sync)
    daily_src = inspect.getsource(svc._claim_daily_sync)
    adjust_src = inspect.getsource(svc._adjust_sync)
    assert "balance >= %s" in transfer_src and "last_pay_at is null or last_pay_at <= %s" in transfer_src
    assert "balance >= %s" in buy_src
    assert "last_daily_day is null or last_daily_day < %s" in daily_src
    assert '_audit(cur, guild_id, actor_id, target_id' in adjust_src and '"adjust"' in adjust_src


# --- expansion: settings, weekly, work, gambling, stock, leaderboard, history ------

def test_settings_expansion_defaults_and_round_trip():
    s = svc.parse_settings(None)
    assert s.weekly_amount == 700 and s.work_min_amount == 30 and s.work_max_amount == 100
    assert s.work_cooldown_seconds == 3600 and s.gambling_enabled is True and s.max_bet == 500
    assert svc.parse_settings(svc.settings_payload(s)) == s
    off = svc.parse_settings({"gambling_enabled": False})
    assert off.gambling_enabled is False
    assert svc.parse_settings(svc.settings_payload(off)) == off
    # Old payloads (pre-expansion keys only) still parse to the defaults.
    old = svc.parse_settings({"enabled": True, "daily_amount": 100})
    assert old.weekly_amount == 700 and old.max_bet == 500


def test_weekly_once_per_seven_days(db):
    first = svc._claim_weekly_sync(111, 7, 700, DAY)
    second = svc._claim_weekly_sync(111, 7, 700, DAY + timedelta(days=6))
    third = svc._claim_weekly_sync(111, 7, 700, DAY + timedelta(days=7))
    assert first.status == "claimed" and first.balance == 700
    assert second.status == "already_claimed" and second.balance == 700
    assert third.status == "claimed" and third.balance == 1400
    assert [a["kind"] for a in db["audit"]] == ["weekly", "weekly"]
    assert svc.weekly_ready(DAY, DAY + timedelta(days=6)) is False
    assert svc.weekly_ready(DAY, DAY + timedelta(days=7)) is True
    assert svc.weekly_next_day(DAY) == DAY + timedelta(days=7)


def test_work_cooldown_blocks_double_claim(db):
    first = svc._claim_work_sync(111, 7, 50, now=NOW, cooldown_seconds=3600)
    second = svc._claim_work_sync(111, 7, 50, now=NOW + timedelta(minutes=30), cooldown_seconds=3600)
    third = svc._claim_work_sync(111, 7, 50, now=NOW + timedelta(hours=1, seconds=1), cooldown_seconds=3600)
    assert first.status == "worked" and first.balance == 50 and first.amount == 50
    assert second.status == "cooldown" and second.balance == 50
    assert second.ready_at == NOW + timedelta(hours=1)
    assert third.status == "worked" and third.balance == 100
    assert [a["kind"] for a in db["audit"]] == ["work", "work"]


def test_coinflip_win_and_loss_accounting(db):
    _seed(db, 111, 5, 100)
    win = asyncio.run(svc.coinflip(111, 5, 40, True))
    assert win.status == "ok" and win.payout == 80 and win.balance == 140
    loss = asyncio.run(svc.coinflip(111, 5, 40, False))
    assert loss.status == "ok" and loss.payout == 0 and loss.balance == 100
    assert db["audit"][-2]["kind"] == "coinflip" and db["audit"][-2]["amount"] == 40  # net
    assert db["audit"][-1]["kind"] == "coinflip" and db["audit"][-1]["amount"] == -40
    assert svc.coinflip_won("heads", "heads") is True
    assert svc.coinflip_won("tails", "heads") is False


def test_gamble_bet_over_balance_rejected_and_never_negative(db):
    _seed(db, 111, 5, 30)
    result = asyncio.run(svc.coinflip(111, 5, 40, True))
    assert result.status == "insufficient" and result.balance == 30
    assert db["balances"][(111, 5)]["balance"] == 30
    assert db["audit"] == []


def test_slots_payout_table_and_house_edge():
    assert svc.slots_payout(100, ("🍒", "🍒", "🍒")) == 600
    assert svc.slots_payout(100, ("💎", "💎", "💎")) == 10_000
    assert svc.slots_payout(100, ("🍋", "🍋", "🍒")) == 50  # pair returns half
    assert svc.slots_payout(100, ("🍋", "🍒", "🍋")) == 50
    assert svc.slots_payout(100, ("🍒", "🍋", "🍇")) == 0
    ev = svc.slots_expected_return()
    # Computed from the weights: 0.67275 (three-of-a-kind) + 0.279 (pairs).
    assert abs(ev - 0.95175) < 1e-9
    assert 0.90 < ev < 1.0  # a real house edge, and not a rip-off


def test_slots_settlement_through_service(db):
    _seed(db, 111, 5, 100)
    win = asyncio.run(svc.play_slots(111, 5, 10, ("⭐", "⭐", "⭐")))
    assert win.status == "ok" and win.payout == 400 and win.balance == 490
    pair = asyncio.run(svc.play_slots(111, 5, 10, ("🍇", "🍇", "🍒")))
    assert pair.payout == 5 and pair.balance == 485
    loss = asyncio.run(svc.play_slots(111, 5, 10, ("🍒", "🍋", "🍇")))
    assert loss.payout == 0 and loss.balance == 475
    assert db["balances"][(111, 5)]["balance"] == 475  # never negative, adds up


def test_parse_bet_enforces_max_bet():
    import stoney_verify.commands_ext.public_economy as panel
    settings = svc.EconomySettings(max_bet=500)
    assert panel._parse_bet("500", settings) == (500, None)
    bet, error = panel._parse_bet("501", settings)
    assert bet is None and "biggest bet" in error
    assert panel._parse_bet("x", settings)[0] is None
    assert panel._parse_bet("0", settings)[0] is None


def test_gambling_buttons_disabled_when_gambling_off():
    from stoney_verify.commands_ext.public_economy import EconomyPanelView
    view = EconomyPanelView(owner_id=1, settings=svc.EconomySettings(enabled=True, gambling_enabled=False))
    by_label = {c.label: c for c in view.children}
    assert by_label["Coinflip"].disabled is True and by_label["Slots"].disabled is True
    assert by_label["Claim Daily"].disabled is False
    off_view = EconomyPanelView(owner_id=1, settings=svc.EconomySettings(enabled=False))
    by_label = {c.label: c for c in off_view.children}
    assert by_label["Claim Daily"].disabled is True and by_label["Pay a Member"].disabled is True
    assert by_label["Leaderboard"].disabled is False  # reading is fine while off


def test_store_stock_decrements_and_sells_out(db):
    _seed(db, 111, 5, 1000)
    item = svc._create_item_sync(111, 42, "Rare Hat", 50, 0, "A very rare hat", 2)
    assert item.description == "A very rare hat" and item.stock == 2 and item.sold_out is False
    first = svc._buy_sync(111, 5, item)
    assert first.status == "ok"
    after_one = svc._get_item_sync(111, item.item_id)
    assert after_one.stock == 1
    second = svc._buy_sync(111, 5, after_one)
    assert second.status == "ok"
    after_two = svc._get_item_sync(111, item.item_id)
    assert after_two.stock == 0 and after_two.sold_out is True
    third = svc._buy_sync(111, 5, after_two)
    assert third.status == "sold_out"
    assert db["balances"][(111, 5)]["balance"] == 900  # only two buys charged


def test_buy_insufficient_restores_stock(db):
    _seed(db, 111, 5, 30)
    item = svc._create_item_sync(111, 42, "Pricey Hat", 50, 0, "", 3)
    result = svc._buy_sync(111, 5, item)
    assert result.status == "insufficient"
    assert svc._get_item_sync(111, item.item_id).stock == 3  # stock went back
    assert db["balances"][(111, 5)]["balance"] == 30


def test_restock_puts_one_back(db):
    item = svc._create_item_sync(111, 42, "Hat", 50, 0, "", 1)
    _seed(db, 111, 5, 100)
    assert svc._buy_sync(111, 5, item).status == "ok"
    assert svc._get_item_sync(111, item.item_id).stock == 0
    assert asyncio.run(svc.restock_item(111, item.item_id)) is True
    assert svc._get_item_sync(111, item.item_id).stock == 1


def test_parse_stock_rules():
    assert svc.parse_stock("") == (True, None)
    assert svc.parse_stock("5") == (True, 5)
    assert svc.parse_stock("0") == (True, 0)
    assert svc.parse_stock("-1") == (False, None)
    assert svc.parse_stock("many") == (False, None)
    assert svc.clean_item_description("  hello   world ") == "hello world"


def test_leaderboard_ordering_and_rank(db):
    _seed(db, 111, 1, 50)
    _seed(db, 111, 2, 500)
    _seed(db, 111, 3, 200)
    _seed(db, 222, 9, 9999)  # another guild never leaks in
    rows, rank, mine = svc._leaderboard_sync(111, 3)
    assert rows == [(2, 500), (3, 200), (1, 50)]
    assert rank == 2 and mine == 200
    rows, rank, mine = svc._leaderboard_sync(111, 77)
    assert rank is None and mine == 0


def test_member_audit_filters_to_the_member(db):
    _seed(db, 111, 1, 100)
    svc._transfer_sync(111, 1, 2, 40, cooldown_seconds=0, now=NOW)
    svc._claim_daily_sync(111, 3, 100, DAY)
    mine = svc._list_member_audit_sync(111, 2)
    assert len(mine) == 1 and mine[0]["kind"] == "pay" and mine[0]["target_id"] == 2
    other = svc._list_member_audit_sync(111, 3)
    assert len(other) == 1 and other[0]["kind"] == "daily"
    everyone = svc._list_audit_sync(111)
    assert len(everyone) == 2


def test_expansion_migration_is_additive_and_idempotent():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "postgres/migrations/202701010001_economy_expansion.sql").read_text("utf-8")
    assert "add column if not exists last_weekly_day" in sql
    assert "add column if not exists last_work_at" in sql
    assert "add column if not exists description" in sql
    assert "add column if not exists stock" in sql
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "drop table" not in body and "delete from" not in body


# --- panel: in-place refresh (the 2027-01-01 defect) --------------------------------

class _FakeResponse:
    def __init__(self):
        from unittest.mock import AsyncMock
        self.edit_message = AsyncMock()
        self.send_message = AsyncMock()
        self.send_modal = AsyncMock()
        self._done = False

    def is_done(self):
        return self._done


class _FakePanelMessage:
    def __init__(self):
        from unittest.mock import AsyncMock
        self.edit = AsyncMock()


def _panel_interaction(*, user_id=8, manager=True):
    from unittest.mock import AsyncMock
    guild = SimpleNamespace(
        id=111, name="G",
        get_role=lambda rid: None,
        get_member=lambda uid: SimpleNamespace(id=uid, display_name=f"Member {uid}", bot=False),
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=user_id),
        message=_FakePanelMessage(),
        response=_FakeResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _patch_panel_data(monkeypatch, *, enabled=True, balance=0, claimed_today=False, gambling=True):
    import stoney_verify.commands_ext.public_economy as panel
    store = {"config": {"economy_settings_v1": {
        "enabled": enabled, "currency_name": "coins", "daily_amount": 100,
        "weekly_amount": 700, "gambling_enabled": gambling,
    }}}

    async def fake_get_config(guild_id):
        return store["config"]

    async def fake_upsert(guild_id, payload):
        store["config"].update(payload)

    state = {"balance": balance}

    async def fake_account(guild_id, user_id):
        return svc.Account(
            balance=state["balance"],
            last_daily_day=date.today() if claimed_today else None,
        )

    async def fake_items(guild_id, limit=100):
        return []

    monkeypatch.setattr(panel, "get_guild_config", fake_get_config)
    monkeypatch.setattr(panel, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(panel, "get_account", fake_account)
    monkeypatch.setattr(panel, "list_items", fake_items)
    monkeypatch.setattr(panel, "interaction_has_manage_guild_authority", lambda interaction: manager_flag["value"])
    manager_flag = {"value": True}
    return panel, store, state


manager_flag = {"value": True}


def test_toggle_edits_the_same_panel_message(monkeypatch):
    panel, store, _state = _patch_panel_data(monkeypatch, enabled=False)
    view = panel.EconomyPanelView(owner_id=8, settings=svc.EconomySettings(enabled=False))
    interaction = _panel_interaction()
    asyncio.run(view.toggle_button(interaction))
    # Edited in place — and NO new panel message was sent.
    interaction.response.edit_message.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    interaction.followup.send.assert_not_awaited()
    kwargs = interaction.response.edit_message.await_args.kwargs
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert fields["Economy is"] == "On ✅"
    assert "now **on**" in kwargs["content"]
    assert store["config"]["economy_settings_v1"]["enabled"] is True


def test_daily_claim_refreshes_balance_in_place(monkeypatch):
    panel, _store, state = _patch_panel_data(monkeypatch, enabled=True, balance=0)
    state["claimed"] = False

    async def fake_claim(guild_id, user_id, amount):
        state["balance"] += amount
        state["claimed"] = True
        return svc.DailyResult("claimed", state["balance"])

    async def fake_account(guild_id, user_id):
        from datetime import datetime as _dt, timezone as _tz
        return svc.Account(
            balance=state["balance"],
            last_daily_day=svc.server_day(_dt.now(_tz.utc)) if state["claimed"] else None,
        )

    monkeypatch.setattr(panel, "claim_daily", fake_claim)
    monkeypatch.setattr(panel, "get_account", fake_account)
    view = panel.EconomyPanelView(owner_id=8, settings=svc.EconomySettings(enabled=True))
    interaction = _panel_interaction()
    asyncio.run(view.daily_button(interaction))
    interaction.response.edit_message.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    kwargs = interaction.response.edit_message.await_args.kwargs
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert "100 coins" in fields["Your balance"]  # the NEW balance, on the same panel
    assert "Already claimed today" in fields["Your balance"]
    assert "+100" in kwargs["content"]


def test_buy_pick_buys_and_refreshes_store_in_place(monkeypatch):
    panel, _store, _state = _patch_panel_data(monkeypatch, enabled=True, balance=500)
    item = svc.StoreItem(item_id=1, guild_id=111, name="Hat", price=40)

    async def fake_items(guild_id, limit=100):
        return [item]

    async def fake_buy(guild, member, bought, currency_name="coins"):
        return "bought", "✅ You bought **Hat** for 40 coins. Your new balance is 460 coins."

    monkeypatch.setattr(panel, "list_items", fake_items)
    monkeypatch.setattr(panel, "buy_store_item", fake_buy)
    view = panel._ItemPickView(
        owner_id=8, action="buy", items=[item],
        settings=svc.EconomySettings(enabled=True), back_mode="store",
    )
    select = next(c for c in view.children if type(c).__name__ == "Select")
    select._values = ["1"]
    interaction = _panel_interaction()
    asyncio.run(view._picked(interaction))
    interaction.response.edit_message.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert kwargs["embed"].title == "🛒 Store"  # landed back on the store, in place
    assert "You bought" in kwargs["content"]


def test_modal_submit_edits_the_panel_message_it_came_from(monkeypatch):
    panel, _store, _state = _patch_panel_data(monkeypatch, enabled=True, balance=100)

    async def fake_transfer(guild_id, sender_id, target_id, amount, *, cooldown_seconds=60, now=None):
        return svc.TransferResult("ok", sender_balance=50, target_balance=amount)

    monkeypatch.setattr(panel, "transfer", fake_transfer)
    view = panel.EconomyPanelView(owner_id=8, settings=svc.EconomySettings(enabled=True))
    panel_message = _FakePanelMessage()
    view.message = panel_message
    target = SimpleNamespace(id=2, display_name="Buddy", bot=False)
    modal = panel.PayAmountModal(owner_id=8, panel_view=view, target=target)
    modal.amount._value = "50"
    interaction = _panel_interaction()
    interaction.message = None  # modal submits carry no message of their own
    asyncio.run(modal.on_submit(interaction))
    # The ORIGINAL panel message was edited with the fresh panel…
    panel_message.edit.assert_awaited_once()
    kwargs = panel_message.edit.await_args.kwargs
    assert kwargs["embed"].title == "💰 Economy & Store"
    assert "You paid" in kwargs["content"]
    # …and the modal itself only got a one-line acknowledgement.
    interaction.response.send_message.assert_awaited_once()
