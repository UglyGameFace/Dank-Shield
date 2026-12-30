from __future__ import annotations

import asyncio
from pathlib import Path

from stoney_verify.verification_new import provider_result as pr
from stoney_verify.verification_new import service as verification_service
from stoney_verify import transcripts


ROOT = Path(__file__).resolve().parents[1]

# Invented fixture personal data — must never survive sanitizing, metadata,
# or panel rendering.
PII = {
    "document_number": "XFAKE12345",
    "full_name": "Fake Person",
    "date_of_birth": "1990-01-01",
    "address": "123 Invented Street, Faketown",
    "front_image": "https://signed.example.invalid/front.jpg?sig=fake",
}


def _payload(**overrides):
    base = {
        "ticket_id": "ticket-1",
        "channel_id": "222",
        "user_id": "333",
        "provider": "didit",
        "session_ref": "sess_test_123",
        "result": "approved",
        "over_21": True,
        "decline_category": None,
        "decided_at": "2026-11-28T00:00:00Z",
        "source": "provider_webhook",
    }
    base.update(overrides)
    return base


# (a) A provider pass unlocks — the unlock predicate and the service sibling.

def test_pass_unlocks_predicate() -> None:
    clean = pr.sanitize_provider_result_payload(_payload())
    assert pr.provider_result_should_unlock(clean) is True


def test_service_sibling_exists_and_does_not_require_staff() -> None:
    fn = verification_service.approve_verification_from_provider
    assert callable(fn)
    import inspect

    params = inspect.signature(fn).parameters
    assert "staff_member" not in params
    assert "provider" in params and "session_ref" in params

    actor = verification_service._ProviderVerificationActor("didit")
    assert str(actor) == "system:provider:didit"
    assert actor.id == 0


# (b) A decline does not unlock.

def test_decline_does_not_unlock() -> None:
    clean = pr.sanitize_provider_result_payload(
        _payload(result="declined", over_21=False, decline_category="under_21")
    )
    assert pr.provider_result_should_unlock(clean) is False
    assert clean["decline_category"] == "under_21"


def test_approved_but_not_over_21_does_not_unlock() -> None:
    clean = pr.sanitize_provider_result_payload(_payload(result="approved", over_21=False))
    assert pr.provider_result_should_unlock(clean) is False
    clean_none = pr.sanitize_provider_result_payload(_payload(result="approved", over_21=None))
    assert pr.provider_result_should_unlock(clean_none) is False
    other = pr.sanitize_provider_result_payload(_payload(result="in_review", over_21=True))
    assert pr.provider_result_should_unlock(other) is False


# (c) Duplicate results are idempotent.

def test_duplicate_detection() -> None:
    assert pr.is_duplicate_result({"already_finalized": True}) is True
    assert pr.is_duplicate_result({"already_verified": True}) is True
    assert pr.is_duplicate_result({"ok": True}) is False
    assert pr.is_duplicate_result({}) is False
    assert pr.is_duplicate_result(None) is False


def test_worker_branch_handles_duplicates_before_panel() -> None:
    src = (ROOT / "stoney_verify" / "workers" / "bot_command_worker.py").read_text()
    branch = src.split('action == "record_provider_verification_result"', 1)[1]
    branch = branch.split('action == "repost_verify_ui"', 1)[0]
    assert "is_duplicate_result(service_result)" in branch
    dup_at = branch.index("is_duplicate_result(service_result)")
    panel_at = branch.index("post_provider_verification_result_panel(")
    assert dup_at < panel_at  # duplicate returns before any panel is posted


# (d) Extra PII in the payload is stripped — nothing extra persisted or posted.

def test_sanitize_strips_pii_fields() -> None:
    dirty = _payload(**PII)
    clean = pr.sanitize_provider_result_payload(dirty)
    assert set(clean.keys()) == set(pr.PROVIDER_RESULT_PAYLOAD_KEYS)
    blob = repr(clean)
    for value in PII.values():
        assert value not in blob


def test_event_metadata_is_allowlist_only() -> None:
    clean = pr.sanitize_provider_result_payload(_payload(**PII))
    meta = pr.build_provider_result_event_metadata(clean)
    blob = repr(meta)
    for value in PII.values():
        assert value not in blob
    assert meta["provider"] == "didit"
    assert meta["session_ref"] == "sess_test_123"
    assert meta["result"] == "approved"
    assert meta["over_21"] is True


def test_panel_embed_contains_no_pii() -> None:
    clean = pr.sanitize_provider_result_payload(
        _payload(result="declined", over_21=False, decline_category="document_unreadable", **PII)
    )
    embed = transcripts.build_provider_result_embed(
        member_mention="<@333>",
        provider=clean["provider"],
        result=clean["result"],
        over_21=clean["over_21"],
        decline_category=clean["decline_category"],
        decided_at=clean["decided_at"],
        session_ref=clean["session_ref"],
    )
    blob = repr(embed.to_dict())
    for value in PII.values():
        assert value not in blob
    assert "document_unreadable" in blob


def test_approved_embed_states_no_id_sent_to_staff() -> None:
    embed = transcripts.build_provider_result_embed(
        member_mention="<@333>",
        provider="didit",
        result="approved",
        over_21=True,
        decided_at="2026-11-28T00:00:00Z",
        session_ref="sess_test_123",
    )
    blob = repr(embed.to_dict())
    assert "Didit" in blob
    assert "over 21" in blob
    assert "No ID was sent to staff" in blob


# Wiring: worker branch, allowlist-first, sibling call, view registration.

def test_worker_branch_wiring() -> None:
    src = (ROOT / "stoney_verify" / "workers" / "bot_command_worker.py").read_text()
    assert 'action == "record_provider_verification_result"' in src
    branch = src.split('action == "record_provider_verification_result"', 1)[1]
    branch = branch.split('action == "repost_verify_ui"', 1)[0]
    # sanitize happens before any payload field is used
    assert branch.index("sanitize_provider_result_payload(payload)") < branch.index('clean["ticket_id"]')
    assert "approve_verification_from_provider(" in branch
    assert "provider_result_should_unlock(clean)" in branch
    assert "post_provider_verification_result_panel(" in branch
    assert 'event_type="provider_verification_result"' in branch


def test_provider_view_registered_and_appeal_is_member_only() -> None:
    src = (ROOT / "stoney_verify" / "transcripts.py").read_text()
    assert '("provider_result", ProviderVerificationResultView)' in src
    assert 'custom_id="sv:verify:provider:retry"' in src
    assert 'custom_id="sv:verify:provider:appeal"' in src
    assert "APPEAL_DISCLOSURE_TEXT" in src
    appeal_section = src.split('custom_id="sv:verify:provider:appeal"', 1)[1]
    assert "Only the member can start their own appeal" in appeal_section


def test_appeal_disclosure_carries_redact_rules() -> None:
    text = pr.APPEAL_DISCLOSURE_TEXT
    assert "Cover:" in text and "ID number" in text and "barcode" in text
    assert "Leave visible:" in text and "date of birth" in text
    assert "only" in text.lower()


def test_appeal_buttons_use_member_facing_label() -> None:
    # The appeal is the member's own option, so both appeal buttons must
    # say what the member is asking for — not read as staff-only actions.
    transcripts_src = (ROOT / "stoney_verify" / "transcripts.py").read_text()
    assert 'label="Ask Staff Instead"' in transcripts_src
    assert 'label="Appeal to staff"' not in transcripts_src
    view = transcripts.ProviderVerificationResultView()
    labels = {child.label for child in view.children}
    assert "Ask Staff Instead" in labels
    custom_ids = {child.custom_id for child in view.children}
    assert "sv:verify:provider:appeal" in custom_ids

    verify_ui_src = (ROOT / "stoney_verify" / "verify_ui.py").read_text()
    assert 'label="Ask Staff Instead"' in verify_ui_src
    assert 'label="Staff Appeal"' not in verify_ui_src
    assert 'custom_id="sv:verify:appeal"' in verify_ui_src


def test_verify_panel_has_dedicated_appeal_field() -> None:
    from stoney_verify.verify_ui import build_verify_embed

    embed = build_verify_embed(
        member=None,
        member_id=333,
        site_url="https://verify.example.invalid/",
        ttl_minutes=20,
        reason="",
    )
    fields = {field.name: field.value for field in embed.fields}
    how = fields["🧾 How it works"]
    assert how.endswith("staff never see your ID.")
    assert "redacted" not in how
    appeal = fields["🙋 Don't want to use an automated check?"]
    assert "This option is for you." in appeal
    assert "**Ask Staff to Verify Me Instead**" in appeal
    assert "redacted ID" in appeal
    assert "confirm you are 21+" in appeal
    assert "before a provider check or after one" in appeal


def test_declined_embed_names_the_appeal_button() -> None:
    embed = transcripts.build_provider_result_embed(
        member_mention="<@333>",
        provider="didit",
        result="declined",
        over_21=False,
        decided_at="2026-11-28T00:00:00Z",
        session_ref="sess_test_123",
    )
    blob = repr(embed.to_dict())
    assert "**Ask Staff to Verify Me Instead**" in blob


def test_sibling_reuses_approval_core() -> None:
    src = (ROOT / "stoney_verify" / "verification_new" / "service.py").read_text()
    assert "async def _approve_verification_core(" in src
    assert "enforce_staff: bool = True" in src
    sibling = src.split("async def approve_verification_from_provider(", 1)[1]
    sibling = sibling.split("async def deny_verification(", 1)[0]
    assert "_approve_verification_core(" in sibling
    assert "enforce_staff=False" in sibling
    staff = src.split("async def approve_verification(", 1)[1]
    staff = staff.split("class _ProviderVerificationActor", 1)[0]
    assert "enforce_staff=True" in staff


# Regression (2026-12-29, ticket-0097): provider-result ticket note used
# staff_id=None against a NOT NULL column (Postgres 23502), and declines
# whose provider sent no reason must stay distinct from unmapped reasons.

def test_provider_no_reason_category_survives_sanitize() -> None:
    clean = pr.sanitize_provider_result_payload(
        _payload(result="declined", over_21=False, decline_category="provider_no_reason")
    )
    assert clean["decline_category"] == "provider_no_reason"
    # A garbage category still falls back to unknown.
    bad = pr.sanitize_provider_result_payload(
        _payload(result="declined", over_21=False, decline_category="not_a_category")
    )
    assert bad["decline_category"] == "unknown"


def test_provider_no_reason_embed_says_provider_gave_no_reason() -> None:
    embed = transcripts.build_provider_result_embed(
        member_mention="<@333>",
        provider="didit",
        result="declined",
        over_21=False,
        decline_category="provider_no_reason",
        decided_at="2026-12-29T00:00:00Z",
        session_ref="sess_test_123",
    )
    blob = repr(embed.to_dict())
    assert "the provider gave no reason" in blob
    assert "provider_no_reason" not in blob


def test_worker_provider_branch_note_uses_system_actor_id() -> None:
    src = (ROOT / "stoney_verify" / "workers" / "bot_command_worker.py").read_text()
    branch = src.split('action == "record_provider_verification_result"', 1)[1]
    branch = branch.split('action == "repost_verify_ui"', 1)[0]
    note_at = branch.index("insert_ticket_note(")
    note_call = branch[note_at:note_at + 1200]
    assert "staff_id=None" not in note_call.split("content=")[0]
    # System provider actor convention: id 0 (see _ProviderVerificationActor).
    assert 'staff_id="0"' in note_call


def test_insert_ticket_note_with_system_actor_id_keeps_staff_id() -> None:
    from stoney_verify.workers import bot_command_worker as worker

    captured: dict = {}

    class _FakeTable:
        def insert(self, payload):
            captured.update(payload)
            return self

        def execute(self):
            return None

    class _FakeSB:
        def table(self, name):
            assert name == "ticket_notes"
            return _FakeTable()

    async def _fake_run_db_op(_label, fn):
        return fn()

    orig_sb, orig_op = worker.get_supabase, worker._run_db_op
    worker.get_supabase = lambda: _FakeSB()
    worker._run_db_op = _fake_run_db_op
    try:
        asyncio.run(
            worker.insert_ticket_note(
                ticket_id="ticket-1",
                staff_id="0",
                staff_name="system:provider:didit",
                content="Provider verification result received.",
            )
        )
    finally:
        worker.get_supabase, worker._run_db_op = orig_sb, orig_op
    assert captured["staff_id"] == "0"
    assert captured["staff_name"] == "system:provider:didit"
