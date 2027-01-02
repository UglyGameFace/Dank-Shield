from __future__ import annotations

"""Economy / store: settings, balances, pay, daily, store, audit (G8).

Per-guild settings live in the canonical guild config under the single
key ``economy_settings_v1`` (currency name, daily amount, pay cap and
cooldown, earn amount) — the one source of truth for settings, exactly
like leveling / starboard. Economy defaults OFF.

Money itself lives in three new PostgreSQL tables (see
``postgres/migrations/202612300006_economy.sql``), reached through the
shared ``verification_reminder_postgres._connect`` helper exactly like
the leveling / giveaway ledgers. Sync cores are wrapped in
``asyncio.to_thread``. A missing table raises
:class:`EconomyUnavailable`; callers move no money in that case
(fail closed, never guess).

Chat earning has ONE source of truth: the leveling award. Currency
is credited only from the leveling runtime, only when that runtime's
single ``award_message_xp`` call reports ``awarded=True`` — i.e. the
same message event, the same 60-second anti-farm cooldown, and the
same opt-out as XP. :func:`credit_for_xp_award` is that credit entry
point. The other earning paths are deliberate panel claims, each with
its own atomic guard on the member's balance row: Daily (one per UTC
server day), Weekly (one per rolling 7 days), and Work (one per
manager-set cooldown, randomized pay in a manager-set range).
Gambling (coinflip / slots) settles through the same atomic debit:
the bet is debited first with ``balance >= bet``, then any payout is
credited in the same transaction, and the audit row records the net.

Money safety rules (boringly simple, stated in the panel copy):
* Balances never go negative. Every debit is one atomic
  ``UPDATE ... SET balance = balance - amount WHERE balance >= amount``
  inside a transaction; a debit that matches no row changes nothing.
* Pay: no self-pay, no paying bots, a per-transfer cap, and a
  per-sender cooldown (stored on the sender's balance row).
* Daily: one claim per member per server day. The server day is the
  UTC date — the same day definition the historical-analytics rollup
  (G5) uses for its daily aggregates. Weekly: one claim per rolling
  7 days (``last_weekly_day`` on the balance row).
* Store buys check the role grant BEFORE any money moves (see the
  runtime); the deduction itself is the same atomic debit. Limited
  stock decrements atomically in the same transaction as the debit
  and is restored when the debit or the role grant fails.
* Staff balance adjusts write an audit row (who, whom, how much,
  when) in the same transaction as the balance change. Pays, daily
  and weekly claims, work, gambles, and buys write audit rows too.

The 2027-01-01 expansion columns (``last_weekly_day``,
``last_work_at``, item ``description`` / ``stock``) live in
``postgres/migrations/202701010001_economy_expansion.sql``; until that
additive migration is applied the new selects fail and callers see
:class:`EconomyUnavailable` — fail closed, as before.
"""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from .verification_reminder_postgres import _connect

SETTINGS_KEY = "economy_settings_v1"
BALANCES_TABLE = "public.dank_economy_balances"
ITEMS_TABLE = "public.dank_economy_store_items"
AUDIT_TABLE = "public.dank_economy_audit"

DEFAULT_CURRENCY_NAME = "coins"
MAX_CURRENCY_NAME_LENGTH = 24
DEFAULT_DAILY_AMOUNT = 100
MIN_DAILY_AMOUNT = 1
MAX_DAILY_AMOUNT = 100_000
DEFAULT_EARN_AMOUNT = 10
MIN_EARN_AMOUNT = 1
MAX_EARN_AMOUNT = 1_000
DEFAULT_PAY_CAP = 500
MIN_PAY_CAP = 1
MAX_PAY_CAP = 100_000
DEFAULT_PAY_COOLDOWN_SECONDS = 60
MAX_PAY_COOLDOWN_SECONDS = 3600
DEFAULT_WEEKLY_AMOUNT = 700  # 7x the default daily
MIN_WEEKLY_AMOUNT = 1
MAX_WEEKLY_AMOUNT = 1_000_000
WEEKLY_PERIOD_DAYS = 7  # weekly = one claim per 7 days (rolling, atomic)
DEFAULT_WORK_MIN_AMOUNT = 30  # 3x the default chat earn amount
DEFAULT_WORK_MAX_AMOUNT = 100  # 10x the default chat earn amount
MIN_WORK_AMOUNT = 1
MAX_WORK_AMOUNT = 100_000
DEFAULT_WORK_COOLDOWN_SECONDS = 3600
MAX_WORK_COOLDOWN_SECONDS = 7 * 24 * 3600
DEFAULT_GAMBLING_ENABLED = True
DEFAULT_MAX_BET = 500
MIN_MAX_BET = 1
MAX_MAX_BET = 1_000_000
MAX_ITEM_NAME_LENGTH = 80
MAX_ITEM_DESCRIPTION_LENGTH = 300
MIN_ITEM_PRICE = 1
MAX_ITEM_PRICE = 1_000_000
MAX_ADJUST_AMOUNT = 1_000_000


class EconomyUnavailable(RuntimeError):
    """The economy tables are missing/unreachable; move no money."""


# ---------------------------------------------------------------------------
# Settings (pure parsing; storage is the canonical guild config key)
# ---------------------------------------------------------------------------

def clean_currency_name(value: Any) -> str:
    text = " ".join(str(value or "").split()).replace("@", "")
    if not text:
        return DEFAULT_CURRENCY_NAME
    return text[:MAX_CURRENCY_NAME_LENGTH]


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


@dataclass(frozen=True)
class EconomySettings:
    enabled: bool = False
    currency_name: str = DEFAULT_CURRENCY_NAME
    daily_amount: int = DEFAULT_DAILY_AMOUNT
    earn_amount: int = DEFAULT_EARN_AMOUNT
    pay_cap: int = DEFAULT_PAY_CAP
    pay_cooldown_seconds: int = DEFAULT_PAY_COOLDOWN_SECONDS
    weekly_amount: int = DEFAULT_WEEKLY_AMOUNT
    work_min_amount: int = DEFAULT_WORK_MIN_AMOUNT
    work_max_amount: int = DEFAULT_WORK_MAX_AMOUNT
    work_cooldown_seconds: int = DEFAULT_WORK_COOLDOWN_SECONDS
    gambling_enabled: bool = DEFAULT_GAMBLING_ENABLED
    max_bet: int = DEFAULT_MAX_BET

    def __post_init__(self) -> None:
        object.__setattr__(self, "currency_name", clean_currency_name(self.currency_name))
        object.__setattr__(self, "daily_amount", _clamp_int(self.daily_amount, DEFAULT_DAILY_AMOUNT, MIN_DAILY_AMOUNT, MAX_DAILY_AMOUNT))
        object.__setattr__(self, "earn_amount", _clamp_int(self.earn_amount, DEFAULT_EARN_AMOUNT, MIN_EARN_AMOUNT, MAX_EARN_AMOUNT))
        object.__setattr__(self, "pay_cap", _clamp_int(self.pay_cap, DEFAULT_PAY_CAP, MIN_PAY_CAP, MAX_PAY_CAP))
        object.__setattr__(self, "pay_cooldown_seconds", _clamp_int(self.pay_cooldown_seconds, DEFAULT_PAY_COOLDOWN_SECONDS, 0, MAX_PAY_COOLDOWN_SECONDS))
        object.__setattr__(self, "weekly_amount", _clamp_int(self.weekly_amount, DEFAULT_WEEKLY_AMOUNT, MIN_WEEKLY_AMOUNT, MAX_WEEKLY_AMOUNT))
        object.__setattr__(self, "work_min_amount", _clamp_int(self.work_min_amount, DEFAULT_WORK_MIN_AMOUNT, MIN_WORK_AMOUNT, MAX_WORK_AMOUNT))
        object.__setattr__(self, "work_max_amount", _clamp_int(self.work_max_amount, DEFAULT_WORK_MAX_AMOUNT, MIN_WORK_AMOUNT, MAX_WORK_AMOUNT))
        if self.work_max_amount < self.work_min_amount:
            object.__setattr__(self, "work_max_amount", self.work_min_amount)
        object.__setattr__(self, "work_cooldown_seconds", _clamp_int(self.work_cooldown_seconds, DEFAULT_WORK_COOLDOWN_SECONDS, 0, MAX_WORK_COOLDOWN_SECONDS))
        object.__setattr__(self, "gambling_enabled", bool(self.gambling_enabled))
        object.__setattr__(self, "max_bet", _clamp_int(self.max_bet, DEFAULT_MAX_BET, MIN_MAX_BET, MAX_MAX_BET))


def parse_settings(raw: Any) -> EconomySettings:
    if not isinstance(raw, Mapping):
        return EconomySettings()
    return EconomySettings(
        enabled=raw.get("enabled") is True,
        currency_name=clean_currency_name(raw.get("currency_name")),
        daily_amount=_clamp_int(raw.get("daily_amount"), DEFAULT_DAILY_AMOUNT, MIN_DAILY_AMOUNT, MAX_DAILY_AMOUNT),
        earn_amount=_clamp_int(raw.get("earn_amount"), DEFAULT_EARN_AMOUNT, MIN_EARN_AMOUNT, MAX_EARN_AMOUNT),
        pay_cap=_clamp_int(raw.get("pay_cap"), DEFAULT_PAY_CAP, MIN_PAY_CAP, MAX_PAY_CAP),
        pay_cooldown_seconds=_clamp_int(raw.get("pay_cooldown_seconds"), DEFAULT_PAY_COOLDOWN_SECONDS, 0, MAX_PAY_COOLDOWN_SECONDS),
        weekly_amount=_clamp_int(raw.get("weekly_amount"), DEFAULT_WEEKLY_AMOUNT, MIN_WEEKLY_AMOUNT, MAX_WEEKLY_AMOUNT),
        work_min_amount=_clamp_int(raw.get("work_min_amount"), DEFAULT_WORK_MIN_AMOUNT, MIN_WORK_AMOUNT, MAX_WORK_AMOUNT),
        work_max_amount=_clamp_int(raw.get("work_max_amount"), DEFAULT_WORK_MAX_AMOUNT, MIN_WORK_AMOUNT, MAX_WORK_AMOUNT),
        work_cooldown_seconds=_clamp_int(raw.get("work_cooldown_seconds"), DEFAULT_WORK_COOLDOWN_SECONDS, 0, MAX_WORK_COOLDOWN_SECONDS),
        gambling_enabled=raw.get("gambling_enabled") is not False,
        max_bet=_clamp_int(raw.get("max_bet"), DEFAULT_MAX_BET, MIN_MAX_BET, MAX_MAX_BET),
    )


def settings_payload(settings: EconomySettings) -> dict[str, Any]:
    return {
        "enabled": bool(settings.enabled),
        "currency_name": clean_currency_name(settings.currency_name),
        "daily_amount": int(settings.daily_amount),
        "earn_amount": int(settings.earn_amount),
        "pay_cap": int(settings.pay_cap),
        "pay_cooldown_seconds": int(settings.pay_cooldown_seconds),
        "weekly_amount": int(settings.weekly_amount),
        "work_min_amount": int(settings.work_min_amount),
        "work_max_amount": int(settings.work_max_amount),
        "work_cooldown_seconds": int(settings.work_cooldown_seconds),
        "gambling_enabled": bool(settings.gambling_enabled),
        "max_bet": int(settings.max_bet),
    }


def settings_from_config(config: Mapping[str, Any] | None) -> EconomySettings:
    if not isinstance(config, Mapping):
        return EconomySettings()
    return parse_settings(config.get(SETTINGS_KEY))


# ---------------------------------------------------------------------------
# Pure rules: day, pay, daily, items, adjusts
# ---------------------------------------------------------------------------

def server_day(now: Optional[datetime] = None) -> date:
    """The server day: the UTC date, as in the analytics rollup (G5)."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return moment.astimezone(timezone.utc).date()


@dataclass(frozen=True)
class PayDecision:
    allowed: bool
    reason: str  # "ok" | "self_pay" | "bot" | "bad_amount" | "over_cap" | "insufficient" | "cooldown"
    message: str


def pay_decision(
    *, amount: Any, cap: int, sender_id: int, target_id: int, target_is_bot: bool,
    balance: int, last_pay_at: Optional[datetime], now: datetime,
    cooldown_seconds: int, currency_name: str = DEFAULT_CURRENCY_NAME,
) -> PayDecision:
    """Pure guard chain for one Pay press (the atomic debit comes after)."""
    name = clean_currency_name(currency_name)
    if int(sender_id) == int(target_id):
        return PayDecision(False, "self_pay", "You can't pay yourself.")
    if target_is_bot:
        return PayDecision(False, "bot", "Bots can't be paid.")
    try:
        value = int(amount)
    except (TypeError, ValueError):
        value = 0
    if value < 1:
        return PayDecision(False, "bad_amount", "Enter a whole amount of at least 1.")
    if value > int(cap):
        return PayDecision(False, "over_cap", f"One pay can be at most {int(cap)} {name}. Lower the amount and try again.")
    if int(balance) < value:
        return PayDecision(False, "insufficient", f"You don't have that much. Your balance is {int(balance)} {name}.")
    if last_pay_at is not None and int(cooldown_seconds) > 0:
        ready_at = last_pay_at + timedelta(seconds=int(cooldown_seconds))
        if now < ready_at:
            wait = max(1, int((ready_at - now).total_seconds()))
            return PayDecision(False, "cooldown", f"Wait {wait} more second{'s' if wait != 1 else ''} before paying again.")
    return PayDecision(True, "ok", "ok")


def daily_already_claimed(last_daily_day: Optional[date], day: date) -> bool:
    return last_daily_day is not None and last_daily_day >= day


def weekly_ready(last_weekly_day: Optional[date], day: date) -> bool:
    """Weekly = one claim per rolling 7 days: ready when the last claim
    day is at least WEEKLY_PERIOD_DAYS before today (or never claimed)."""
    return last_weekly_day is None or last_weekly_day <= day - timedelta(days=WEEKLY_PERIOD_DAYS)


def weekly_next_day(last_weekly_day: Optional[date]) -> Optional[date]:
    if last_weekly_day is None:
        return None
    return last_weekly_day + timedelta(days=WEEKLY_PERIOD_DAYS)


def clean_item_description(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_ITEM_DESCRIPTION_LENGTH]


def parse_stock(value: Any) -> tuple[bool, Optional[int]]:
    """Parse a stock field: blank -> (True, None) meaning unlimited;
    a non-negative whole number -> (True, n); anything else -> (False, None)."""
    text = str(value or "").strip()
    if not text:
        return True, None
    try:
        stock = int(text)
    except (TypeError, ValueError):
        return False, None
    if stock < 0 or stock > 1_000_000:
        return False, None
    return True, stock


# --- gambling (pure rules; RNG lives in the panel, accounting in SQL) ----------

COINFLIP_SIDES = ("heads", "tails")


def coinflip_won(choice: Any, flip: Any) -> bool:
    return str(choice).strip().lower() in COINFLIP_SIDES and str(choice).strip().lower() == str(flip).strip().lower()


# Slots: (symbol, weight out of 100, three-of-a-kind total-return multiplier).
# Any exact pair returns half the bet. Expected return is COMPUTED from
# these weights by slots_expected_return() — measured, not asserted:
# three-of-a-kind contributes sum(p^3 * mult) and pairs contribute
# sum(3 * p^2 * (1-p) * 0.5) = 0.67275 + 0.279 = 0.95175, a 4.825% edge.
SLOT_SYMBOLS: tuple[tuple[str, int, int], ...] = (
    ("🍒", 35, 6),
    ("🍋", 30, 9),
    ("🍇", 20, 15),
    ("⭐", 10, 40),
    ("💎", 5, 100),
)
SLOTS_PAIR_RETURN_FRACTION = 0.5


def slots_payout(bet: int, reels: Sequence[str]) -> int:
    """Total coins credited back for a spin (0 = the bet is lost)."""
    bet = int(bet)
    if bet <= 0 or len(reels) != 3:
        return 0
    mult = {symbol: m for symbol, _w, m in SLOT_SYMBOLS}
    if reels[0] == reels[1] == reels[2]:
        return bet * mult.get(reels[0], 0)
    if reels[0] == reels[1] or reels[1] == reels[2] or reels[0] == reels[2]:
        return int(bet * SLOTS_PAIR_RETURN_FRACTION)
    return 0


def slots_expected_return() -> float:
    """Exact expected total return per coin bet, from the weights."""
    total_weight = sum(w for _s, w, _m in SLOT_SYMBOLS)
    ev = 0.0
    for _symbol, weight, mult in SLOT_SYMBOLS:
        p = weight / total_weight
        ev += (p ** 3) * mult  # three of a kind
        ev += 3 * (p ** 2) * (1 - p) * SLOTS_PAIR_RETURN_FRACTION  # exactly one pair
    return ev


def slots_paytable_text() -> str:
    parts = [f"3{symbol} pays {mult}×" for symbol, _w, mult in SLOT_SYMBOLS]
    return " · ".join(parts) + " · any pair returns half your bet"


def clean_item_name(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_ITEM_NAME_LENGTH]


def clamp_item_price(value: Any) -> Optional[int]:
    try:
        price = int(value)
    except (TypeError, ValueError):
        return None
    if not MIN_ITEM_PRICE <= price <= MAX_ITEM_PRICE:
        return None
    return price


def parse_user_id(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if text.startswith("<@") and text.endswith(">"):
        text = text[2:-1].lstrip("!")
    try:
        user_id = int(text)
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def parse_signed_amount(value: Any) -> Optional[int]:
    """A staff adjust amount: +N adds, -N removes; 0/garbage -> None."""
    try:
        amount = int(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    if amount == 0 or abs(amount) > MAX_ADJUST_AMOUNT:
        return None
    return amount


# ---------------------------------------------------------------------------
# Row shapes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StoreItem:
    item_id: int
    guild_id: int
    name: str = ""
    price: int = 0
    role_id: int = 0
    created_by: int = 0
    description: str = ""
    stock: Optional[int] = None  # None = unlimited

    @property
    def sold_out(self) -> bool:
        return self.stock is not None and int(self.stock) <= 0


@dataclass(frozen=True)
class Account:
    balance: int = 0
    last_pay_at: Optional[datetime] = None
    last_daily_day: Optional[date] = None
    last_weekly_day: Optional[date] = None
    last_work_at: Optional[datetime] = None


@dataclass(frozen=True)
class TransferResult:
    status: str  # "ok" | "insufficient" | "cooldown"
    sender_balance: int = 0
    target_balance: int = 0


@dataclass(frozen=True)
class DailyResult:
    status: str  # "claimed" | "already_claimed"
    balance: int = 0


@dataclass(frozen=True)
class BuyResult:
    status: str  # "ok" | "insufficient" | "sold_out"
    balance: int = 0


@dataclass(frozen=True)
class WorkResult:
    status: str  # "worked" | "cooldown"
    balance: int = 0
    amount: int = 0
    ready_at: Optional[datetime] = None


@dataclass(frozen=True)
class GambleResult:
    status: str  # "ok" | "insufficient"
    balance: int = 0
    payout: int = 0  # total coins credited back (0 = bet lost)


def _row_to_item(row: Any) -> StoreItem:
    return StoreItem(
        item_id=int(row[0]), guild_id=int(row[1]), name=str(row[2] or ""),
        price=int(row[3] or 0), role_id=int(row[4] or 0), created_by=int(row[5] or 0),
        description=str(row[6] or "") if len(row) > 6 else "",
        stock=(int(row[7]) if row[7] is not None else None) if len(row) > 7 else None,
    )


_ITEM_COLUMNS = "item_id, guild_id, name, price, role_id, created_by, description, stock"


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers; module-level seams so
# tests can substitute an in-memory store at the runtime layer)
# ---------------------------------------------------------------------------

def _validate_ids(guild_id: Any, user_id: Any) -> tuple[int, int]:
    if type(guild_id) is not int or type(user_id) is not int or guild_id <= 0 or user_id <= 0:
        raise ValueError("Valid guild and user ids required")
    return guild_id, user_id


def _validate_guild(guild_id: Any) -> int:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    return guild_id


def economy_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            for table, verbs in (
                (BALANCES_TABLE, ("SELECT", "INSERT", "UPDATE")),
                (ITEMS_TABLE, ("SELECT", "INSERT", "UPDATE", "DELETE")),
                (AUDIT_TABLE, ("SELECT", "INSERT")),
            ):
                for verb in verbs:
                    cur.execute(
                        "select has_table_privilege(current_user, %s, %s)",
                        (table, verb),
                    )
                    row = cur.fetchone()
                    if not (row and row[0] is True):
                        return False
            return True
    except Exception:
        return False


def _ensure_account(cur: Any, guild_id: int, user_id: int) -> None:
    cur.execute(
        f"insert into {BALANCES_TABLE} (guild_id, user_id) values (%s, %s) "
        "on conflict (guild_id, user_id) do nothing",
        (int(guild_id), int(user_id)),
    )


def _audit(cur: Any, guild_id: int, actor_id: int, target_id: int, amount: int, kind: str) -> None:
    cur.execute(
        f"insert into {AUDIT_TABLE} (guild_id, actor_id, target_id, amount, kind) "
        "values (%s, %s, %s, %s, %s)",
        (int(guild_id), int(actor_id), int(target_id), int(amount), str(kind)),
    )


def _get_account_sync(guild_id: int, user_id: int) -> Account:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select balance, last_pay_at, last_daily_day, last_weekly_day, last_work_at from {BALANCES_TABLE} "
                "where guild_id=%s and user_id=%s",
                (guild_id, user_id),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc
    if row is None:
        return Account()
    return Account(
        balance=int(row[0] or 0), last_pay_at=row[1], last_daily_day=row[2],
        last_weekly_day=row[3] if len(row) > 3 else None,
        last_work_at=row[4] if len(row) > 4 else None,
    )


def _credit_sync(guild_id: int, user_id: int, amount: int) -> int:
    """Add ``amount`` and return the new balance (upsert, one statement)."""
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(amount) <= 0:
        raise ValueError("credit amount must be positive")
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {BALANCES_TABLE} (guild_id, user_id, balance, updated_at) "
                "values (%s, %s, %s, now()) "
                "on conflict (guild_id, user_id) do update "
                f"set balance = {BALANCES_TABLE}.balance + excluded.balance, updated_at = now() "
                "returning balance",
                (guild_id, user_id, int(amount)),
            )
            row = cur.fetchone()
            return int(row[0]) if row else int(amount)
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _transfer_sync(
    guild_id: int, sender_id: int, target_id: int, amount: int,
    *, cooldown_seconds: int, now: datetime,
) -> TransferResult:
    guild_id, sender_id = _validate_ids(guild_id, sender_id)
    _validate_ids(guild_id, target_id)
    if int(amount) <= 0:
        raise ValueError("pay amount must be positive")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, sender_id)
            _ensure_account(cur, guild_id, target_id)
            # The one atomic debit: it only lands when the sender can
            # afford it AND the pay cooldown has passed. Two presses
            # at once cannot both pass — the second matches no row.
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance - %s, last_pay_at = %s, updated_at = now() "
                "where guild_id=%s and user_id=%s and balance >= %s "
                "and (last_pay_at is null or last_pay_at <= %s) returning balance",
                (int(amount), now, guild_id, sender_id, int(amount),
                 now - timedelta(seconds=max(0, int(cooldown_seconds)))),
            )
            debited = cur.fetchone()
            if debited is None:
                cur.execute(
                    f"select balance, last_pay_at from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, sender_id),
                )
                row = cur.fetchone()
                balance = int(row[0] or 0) if row else 0
                status = "insufficient" if balance < int(amount) else "cooldown"
                return TransferResult(status, sender_balance=balance)
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance + %s, updated_at = now() "
                "where guild_id=%s and user_id=%s returning balance",
                (int(amount), guild_id, target_id),
            )
            credited = cur.fetchone()
            _audit(cur, guild_id, sender_id, target_id, int(amount), "pay")
            return TransferResult(
                "ok", sender_balance=int(debited[0]),
                target_balance=int(credited[0]) if credited else 0,
            )
    except EconomyUnavailable:
        raise
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _claim_daily_sync(guild_id: int, user_id: int, amount: int, day: date) -> DailyResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(amount) <= 0:
        raise ValueError("daily amount must be positive")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, user_id)
            # One claim per server day: the UPDATE only lands when the
            # stored day is older, so a second press (or a race) on the
            # same day matches no row and changes nothing.
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance + %s, last_daily_day = %s, updated_at = now() "
                "where guild_id=%s and user_id=%s "
                "and (last_daily_day is null or last_daily_day < %s) returning balance",
                (int(amount), day, guild_id, user_id, day),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, user_id),
                )
                current = cur.fetchone()
                return DailyResult("already_claimed", balance=int(current[0] or 0) if current else 0)
            _audit(cur, guild_id, user_id, user_id, int(amount), "daily")
            return DailyResult("claimed", balance=int(row[0]))
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _buy_sync(guild_id: int, user_id: int, item: StoreItem) -> BuyResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, user_id)
            # Stock first, atomically: the decrement only lands when the
            # item is unlimited (stock is null, and null - 1 stays null)
            # or has stock left. No row back = sold out; no money moves.
            stock_taken = False
            if int(item.item_id or 0) > 0:
                cur.execute(
                    f"update {ITEMS_TABLE} set stock = stock - 1, updated_at = now() "
                    "where guild_id=%s and item_id=%s and (stock is null or stock > 0) returning item_id",
                    (guild_id, int(item.item_id)),
                )
                if cur.fetchone() is None:
                    cur.execute(
                        f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                        (guild_id, user_id),
                    )
                    current = cur.fetchone()
                    return BuyResult("sold_out", balance=int(current[0] or 0) if current else 0)
                stock_taken = True
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance - %s, updated_at = now() "
                "where guild_id=%s and user_id=%s and balance >= %s returning balance",
                (int(item.price), guild_id, user_id, int(item.price)),
            )
            row = cur.fetchone()
            if row is None:
                if stock_taken:
                    # The debit failed, so the stock goes back in the
                    # same transaction — the buy changed nothing.
                    cur.execute(
                        f"update {ITEMS_TABLE} set stock = stock + 1, updated_at = now() "
                        "where guild_id=%s and item_id=%s and stock is not null",
                        (guild_id, int(item.item_id)),
                    )
                cur.execute(
                    f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, user_id),
                )
                current = cur.fetchone()
                return BuyResult("insufficient", balance=int(current[0] or 0) if current else 0)
            _audit(cur, guild_id, user_id, user_id, int(item.price), "buy")
            return BuyResult("ok", balance=int(row[0]))
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _restock_sync(guild_id: int, item_id: int) -> bool:
    """Put one unit of stock back (a buy whose role grant failed and was
    refunded). Unlimited items (stock is null) are untouched."""
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {ITEMS_TABLE} set stock = stock + 1, updated_at = now() "
                "where guild_id=%s and item_id=%s and stock is not null",
                (guild_id, int(item_id)),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _claim_weekly_sync(guild_id: int, user_id: int, amount: int, day: date) -> DailyResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(amount) <= 0:
        raise ValueError("weekly amount must be positive")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, user_id)
            # One claim per rolling 7 days: the UPDATE only lands when
            # the stored day is at least 7 days old, so a second press
            # (or a race) inside the week matches no row.
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance + %s, last_weekly_day = %s, updated_at = now() "
                "where guild_id=%s and user_id=%s "
                "and (last_weekly_day is null or last_weekly_day <= %s) returning balance",
                (int(amount), day, guild_id, user_id, day - timedelta(days=WEEKLY_PERIOD_DAYS)),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, user_id),
                )
                current = cur.fetchone()
                return DailyResult("already_claimed", balance=int(current[0] or 0) if current else 0)
            _audit(cur, guild_id, user_id, user_id, int(amount), "weekly")
            return DailyResult("claimed", balance=int(row[0]))
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _claim_work_sync(
    guild_id: int, user_id: int, amount: int, *, now: datetime, cooldown_seconds: int,
) -> WorkResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(amount) <= 0:
        raise ValueError("work amount must be positive")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, user_id)
            # Same atomic shape as pay: the UPDATE only lands when the
            # work cooldown has passed, so two presses at once cannot
            # both get paid.
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance + %s, last_work_at = %s, updated_at = now() "
                "where guild_id=%s and user_id=%s "
                "and (last_work_at is null or last_work_at <= %s) returning balance",
                (int(amount), now, guild_id, user_id, now - timedelta(seconds=max(0, int(cooldown_seconds)))),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"select balance, last_work_at from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, user_id),
                )
                current = cur.fetchone()
                balance = int(current[0] or 0) if current else 0
                last = current[1] if current else None
                ready_at = last + timedelta(seconds=max(0, int(cooldown_seconds))) if last is not None else None
                return WorkResult("cooldown", balance=balance, ready_at=ready_at)
            _audit(cur, guild_id, user_id, user_id, int(amount), "work")
            return WorkResult("worked", balance=int(row[0]), amount=int(amount))
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _gamble_sync(
    guild_id: int, user_id: int, bet: int, payout: int, *, kind: str,
) -> GambleResult:
    """One atomic gamble: debit the bet (only when affordable), then
    credit the payout (0 on a loss). The audit row records the NET
    result, so a member's history adds up. Balance never goes negative:
    the debit is the same balance >= bet guarded UPDATE as a buy."""
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(bet) <= 0:
        raise ValueError("bet must be positive")
    if int(payout) < 0:
        raise ValueError("payout cannot be negative")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, user_id)
            cur.execute(
                f"update {BALANCES_TABLE} set balance = balance - %s, updated_at = now() "
                "where guild_id=%s and user_id=%s and balance >= %s returning balance",
                (int(bet), guild_id, user_id, int(bet)),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                    (guild_id, user_id),
                )
                current = cur.fetchone()
                return GambleResult("insufficient", balance=int(current[0] or 0) if current else 0)
            balance = int(row[0])
            if int(payout) > 0:
                cur.execute(
                    f"update {BALANCES_TABLE} set balance = balance + %s, updated_at = now() "
                    "where guild_id=%s and user_id=%s returning balance",
                    (int(payout), guild_id, user_id),
                )
                credited = cur.fetchone()
                balance = int(credited[0]) if credited else balance + int(payout)
            _audit(cur, guild_id, user_id, user_id, int(payout) - int(bet), str(kind))
            return GambleResult("ok", balance=balance, payout=int(payout))
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _leaderboard_sync(
    guild_id: int, user_id: int, limit: int = 10,
) -> tuple[list[tuple[int, int]], Optional[int], int]:
    """(top rows [(user_id, balance)], the caller's 1-based rank or
    None when they have no account row, the caller's balance)."""
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select user_id, balance from {BALANCES_TABLE} where guild_id=%s "
                "order by balance desc, user_id asc limit %s",
                (guild_id, max(1, min(25, int(limit)))),
            )
            rows = [(int(r[0]), int(r[1] or 0)) for r in cur.fetchall()]
            cur.execute(
                f"select balance from {BALANCES_TABLE} where guild_id=%s and user_id=%s",
                (guild_id, user_id),
            )
            mine = cur.fetchone()
            if mine is None:
                return rows, None, 0
            my_balance = int(mine[0] or 0)
            cur.execute(
                f"select count(*) from {BALANCES_TABLE} where guild_id=%s and balance > %s",
                (guild_id, my_balance),
            )
            ahead = cur.fetchone()
            rank = int(ahead[0] or 0) + 1 if ahead else None
            return rows, rank, my_balance
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _list_member_audit_sync(guild_id: int, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select actor_id, target_id, amount, kind, created_at from {AUDIT_TABLE} "
                "where guild_id=%s and (actor_id=%s or target_id=%s) "
                "order by audit_id desc limit %s",
                (guild_id, user_id, user_id, max(1, min(50, int(limit)))),
            )
            return [
                {"actor_id": int(r[0]), "target_id": int(r[1]), "amount": int(r[2]),
                 "kind": str(r[3]), "created_at": r[4]}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _adjust_sync(guild_id: int, actor_id: int, target_id: int, delta: int) -> Optional[int]:
    """Apply a staff adjust; returns the new balance, or None when a
    removal would take the balance below zero (nothing changes then).
    The audit row is written in the same transaction."""
    guild_id, target_id = _validate_ids(guild_id, target_id)
    _validate_ids(guild_id, actor_id)
    delta = parse_signed_amount(delta)
    if delta is None:
        raise ValueError("adjust amount must be a non-zero whole number")
    try:
        with _connect() as db, db.cursor() as cur:
            _ensure_account(cur, guild_id, target_id)
            if delta > 0:
                cur.execute(
                    f"update {BALANCES_TABLE} set balance = balance + %s, updated_at = now() "
                    "where guild_id=%s and user_id=%s returning balance",
                    (int(delta), guild_id, target_id),
                )
            else:
                cur.execute(
                    f"update {BALANCES_TABLE} set balance = balance + %s, updated_at = now() "
                    "where guild_id=%s and user_id=%s and balance >= %s returning balance",
                    (int(delta), guild_id, target_id, -int(delta)),
                )
            row = cur.fetchone()
            if row is None:
                return None
            _audit(cur, guild_id, actor_id, target_id, int(delta), "adjust")
            return int(row[0])
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _totals_sync(guild_id: int) -> dict[str, int]:
    """Guild-wide economy totals for the dashboard: how many member
    accounts exist and how much currency is in circulation."""
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select count(*), coalesce(sum(balance), 0) from {BALANCES_TABLE} where guild_id=%s",
                (guild_id,),
            )
            row = cur.fetchone()
            return {
                "accounts": int(row[0] or 0) if row else 0,
                "circulation": int(row[1] or 0) if row else 0,
            }
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _list_audit_sync(guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select actor_id, target_id, amount, kind, created_at from {AUDIT_TABLE} "
                "where guild_id=%s order by audit_id desc limit %s",
                (guild_id, max(1, min(50, int(limit)))),
            )
            return [
                {"actor_id": int(r[0]), "target_id": int(r[1]), "amount": int(r[2]),
                 "kind": str(r[3]), "created_at": r[4]}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


# --- store items -------------------------------------------------------------

def _create_item_sync(
    guild_id: int, created_by: int, name: str, price: int, role_id: int,
    description: str = "", stock: Optional[int] = None,
) -> StoreItem:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {ITEMS_TABLE} (guild_id, name, price, role_id, created_by, description, stock) "
                f"values (%s, %s, %s, %s, %s, %s, %s) returning {_ITEM_COLUMNS}",
                (guild_id, clean_item_name(name), int(price), int(role_id or 0), int(created_by or 0),
                 clean_item_description(description), stock),
            )
            return _row_to_item(cur.fetchone())
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _list_items_sync(guild_id: int, limit: int = 25) -> list[StoreItem]:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_ITEM_COLUMNS} from {ITEMS_TABLE} where guild_id=%s "
                "order by item_id asc limit %s",
                (guild_id, max(1, min(100, int(limit)))),
            )
            return [_row_to_item(row) for row in cur.fetchall()]
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _get_item_sync(guild_id: int, item_id: int) -> Optional[StoreItem]:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_ITEM_COLUMNS} from {ITEMS_TABLE} where guild_id=%s and item_id=%s",
                (guild_id, int(item_id)),
            )
            row = cur.fetchone()
            return _row_to_item(row) if row is not None else None
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _update_item_sync(
    guild_id: int, item_id: int, name: str, price: int, role_id: int,
    description: str = "", stock: Optional[int] = None,
) -> Optional[StoreItem]:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {ITEMS_TABLE} set name=%s, price=%s, role_id=%s, description=%s, stock=%s, updated_at=now() "
                f"where guild_id=%s and item_id=%s returning {_ITEM_COLUMNS}",
                (clean_item_name(name), int(price), int(role_id or 0),
                 clean_item_description(description), stock, guild_id, int(item_id)),
            )
            row = cur.fetchone()
            return _row_to_item(row) if row is not None else None
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


def _delete_item_sync(guild_id: int, item_id: int) -> bool:
    guild_id = _validate_guild(guild_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"delete from {ITEMS_TABLE} where guild_id=%s and item_id=%s",
                (guild_id, int(item_id)),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise EconomyUnavailable("economy storage not ready") from exc


# --- async wrappers ------------------------------------------------------------

async def economy_ready() -> bool:
    return await asyncio.to_thread(economy_ready_sync)


async def get_account(guild_id: int, user_id: int) -> Account:
    return await asyncio.to_thread(_get_account_sync, guild_id, user_id)


async def get_balance(guild_id: int, user_id: int) -> int:
    return (await get_account(guild_id, user_id)).balance


async def credit_balance(guild_id: int, user_id: int, amount: int) -> int:
    return await asyncio.to_thread(_credit_sync, guild_id, user_id, int(amount))


async def transfer(
    guild_id: int, sender_id: int, target_id: int, amount: int,
    *, cooldown_seconds: int = DEFAULT_PAY_COOLDOWN_SECONDS, now: Optional[datetime] = None,
) -> TransferResult:
    return await asyncio.to_thread(
        _transfer_sync, guild_id, sender_id, target_id, int(amount),
        cooldown_seconds=int(cooldown_seconds), now=now or datetime.now(timezone.utc),
    )


async def claim_daily(
    guild_id: int, user_id: int, amount: int, *, now: Optional[datetime] = None,
) -> DailyResult:
    moment = now or datetime.now(timezone.utc)
    return await asyncio.to_thread(_claim_daily_sync, guild_id, user_id, int(amount), server_day(moment))


async def claim_weekly(
    guild_id: int, user_id: int, amount: int, *, now: Optional[datetime] = None,
) -> DailyResult:
    moment = now or datetime.now(timezone.utc)
    return await asyncio.to_thread(_claim_weekly_sync, guild_id, user_id, int(amount), server_day(moment))


async def claim_work(
    guild_id: int, user_id: int, amount: int,
    *, cooldown_seconds: int = DEFAULT_WORK_COOLDOWN_SECONDS, now: Optional[datetime] = None,
) -> WorkResult:
    return await asyncio.to_thread(
        _claim_work_sync, guild_id, user_id, int(amount),
        now=now or datetime.now(timezone.utc), cooldown_seconds=int(cooldown_seconds),
    )


async def coinflip(guild_id: int, user_id: int, bet: int, won: bool) -> GambleResult:
    """Settle a coinflip whose flip the caller already made: a win
    pays out 2x the bet in total (the bet back plus the same again)."""
    return await asyncio.to_thread(
        _gamble_sync, guild_id, user_id, int(bet), 2 * int(bet) if won else 0, kind="coinflip",
    )


async def play_slots(guild_id: int, user_id: int, bet: int, reels: Sequence[str]) -> GambleResult:
    return await asyncio.to_thread(
        _gamble_sync, guild_id, user_id, int(bet), slots_payout(int(bet), tuple(reels)), kind="slots",
    )


async def leaderboard(
    guild_id: int, user_id: int, limit: int = 10,
) -> tuple[list[tuple[int, int]], Optional[int], int]:
    return await asyncio.to_thread(_leaderboard_sync, guild_id, user_id, int(limit))


async def list_member_audit(guild_id: int, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_member_audit_sync, guild_id, user_id, int(limit))


async def restock_item(guild_id: int, item_id: int) -> bool:
    return await asyncio.to_thread(_restock_sync, guild_id, int(item_id))


async def buy_item(guild_id: int, user_id: int, item: StoreItem) -> BuyResult:
    return await asyncio.to_thread(_buy_sync, guild_id, user_id, item)


async def adjust_balance(guild_id: int, actor_id: int, target_id: int, delta: int) -> Optional[int]:
    return await asyncio.to_thread(_adjust_sync, guild_id, actor_id, target_id, int(delta))


async def economy_totals(guild_id: int) -> dict[str, int]:
    return await asyncio.to_thread(_totals_sync, guild_id)


async def list_audit(guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_audit_sync, guild_id, int(limit))


async def create_item(
    guild_id: int, created_by: int, name: str, price: int, role_id: int = 0,
    description: str = "", stock: Optional[int] = None,
) -> StoreItem:
    return await asyncio.to_thread(
        _create_item_sync, guild_id, int(created_by), name, int(price), int(role_id or 0),
        description, stock,
    )


async def list_items(guild_id: int, limit: int = 25) -> list[StoreItem]:
    return await asyncio.to_thread(_list_items_sync, guild_id, int(limit))


async def get_item(guild_id: int, item_id: int) -> Optional[StoreItem]:
    return await asyncio.to_thread(_get_item_sync, guild_id, int(item_id))


async def update_item(
    guild_id: int, item_id: int, name: str, price: int, role_id: int = 0,
    description: str = "", stock: Optional[int] = None,
) -> Optional[StoreItem]:
    return await asyncio.to_thread(
        _update_item_sync, guild_id, int(item_id), name, int(price), int(role_id or 0),
        description, stock,
    )


async def delete_item(guild_id: int, item_id: int) -> bool:
    return await asyncio.to_thread(_delete_item_sync, guild_id, int(item_id))


async def credit_for_xp_award(guild_id: int, user_id: int, *, config: Any) -> int:
    """THE earning entry point: credit currency for one awarded XP event.

    Called only by the leveling runtime, only after its single
    ``award_message_xp`` call reported ``awarded=True`` — so the XP
    cooldown, opt-out, and enable switch all govern currency too.
    Returns the amount credited (0 when the economy is off for the
    guild or its storage is not ready; earning must never break XP).
    """
    settings = settings_from_config(config if isinstance(config, Mapping) else None)
    if not settings.enabled:
        return 0
    try:
        await credit_balance(int(guild_id), int(user_id), int(settings.earn_amount))
    except (EconomyUnavailable, ValueError):
        return 0
    return int(settings.earn_amount)


__all__ = [
    "AUDIT_TABLE", "BALANCES_TABLE", "ITEMS_TABLE", "SETTINGS_KEY",
    "DEFAULT_CURRENCY_NAME", "DEFAULT_DAILY_AMOUNT", "DEFAULT_EARN_AMOUNT",
    "DEFAULT_PAY_CAP", "DEFAULT_PAY_COOLDOWN_SECONDS",
    "DEFAULT_WEEKLY_AMOUNT", "DEFAULT_WORK_MIN_AMOUNT", "DEFAULT_WORK_MAX_AMOUNT",
    "DEFAULT_WORK_COOLDOWN_SECONDS", "DEFAULT_MAX_BET", "WEEKLY_PERIOD_DAYS",
    "MAX_ADJUST_AMOUNT", "MAX_ITEM_PRICE",
    "COINFLIP_SIDES", "SLOT_SYMBOLS", "SLOTS_PAIR_RETURN_FRACTION",
    "Account", "BuyResult", "DailyResult", "EconomySettings",
    "EconomyUnavailable", "GambleResult", "PayDecision", "StoreItem",
    "TransferResult", "WorkResult",
    "adjust_balance", "buy_item", "claim_daily", "claim_weekly", "claim_work",
    "clean_currency_name", "clean_item_description", "clean_item_name",
    "clamp_item_price", "coinflip", "coinflip_won", "credit_balance",
    "credit_for_xp_award", "create_item", "daily_already_claimed",
    "delete_item", "economy_ready", "economy_ready_sync", "get_account",
    "get_balance", "get_item", "leaderboard", "list_audit", "list_items",
    "list_member_audit", "parse_settings", "parse_signed_amount",
    "parse_stock", "parse_user_id", "pay_decision", "play_slots",
    "restock_item", "server_day", "settings_from_config", "settings_payload",
    "slots_expected_return", "slots_payout", "slots_paytable_text",
    "transfer", "update_item", "weekly_next_day", "weekly_ready",
]
