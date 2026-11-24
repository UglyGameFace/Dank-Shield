from pathlib import Path


def test_profile_channel_fallback_requires_image_attachment_permission():
    source = Path("stoney_verify/commands_ext/public_profile_cards_core.py").read_text(encoding="utf-8")
    assert 'missing.append("Attach Files")' in source


def test_live_runtime_does_not_send_explicit_null_view():
    source = Path("stoney_verify/profile_card_runtime.py").read_text(encoding="utf-8")
    send_payload = source.split("def _live_card_send_payload", 1)[1].split("\n\n\n", 1)[0]
    assert 'if rendered.view is not None:' in send_payload
    assert 'payload["view"] = rendered.view' in send_payload
    assert '"view": rendered.view' not in send_payload


def test_live_runtime_edit_payload_always_sets_view():
    # Edits are the opposite of sends: the view must be passed explicitly
    # (None included) so a stale platform-button view is cleared when the
    # new render has none, and the image replaces the old attachment.
    source = Path("stoney_verify/profile_card_runtime.py").read_text(encoding="utf-8")
    edit_payload = source.split("def _live_card_edit_payload", 1)[1].split("\n\n\n", 1)[0]
    assert '"view": rendered.view' in edit_payload
    assert 'payload["attachments"] = [rendered.file]' in edit_payload


def test_live_runtime_logs_send_failures_instead_of_swallowing_them():
    source = Path("stoney_verify/profile_card_runtime.py").read_text(encoding="utf-8")
    assert "live_profile_card send failed" in source
    assert "live_profile_card state write failed" in source
