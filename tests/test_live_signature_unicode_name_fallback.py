"""Regression: styled Unicode names tofu'd on the live profile signature.

BunnieBomber's display name is mathematical fraktur plus a trailing " ♡"
(U+2661).  The heart pushed the name down the live renderer's emoji name
tile, which drew every letter with the bare DejaVu chain — a font with no
fraktur glyphs — so the whole name rendered as .notdef tofu boxes.

The repo's working mechanism for this is the Unicode font fallback engine
(``stoney_verify/unicode_font_fallback.py``, Sept 2026): per-grapheme font
selection that covers decorative/math Unicode via STIX Two Math from the
JustMyType western-core pack.  The welcome/exit cards and the bounded
signature name tile use it; the live signature's rich-text drawing did not.
These tests pin the live renderer back onto that mechanism.
"""
from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageChops

import stoney_verify.profile_signature_live_renderer as live_renderer
from stoney_verify import unicode_font_fallback as fallback

# 𝔅𝔲𝔫𝔫𝔦𝔢𝔅𝔬𝔪𝔟𝔢𝔯 ♡ — mathematical fraktur + space + U+2661.
FRAKTUR_NAME = (
    "\U0001D56D\U0001D59A\U0001D593\U0001D593\U0001D58E\U0001D58A"
    "\U0001D56D\U0001D594\U0001D592\U0001D587\U0001D58A\U0001D597 \u2661"
)
FRAKTUR_CODEPOINT = 0x1D56D

STYLE = {
    "theme": "default",
    "font": "clean",
    "color_mode": "theme",
    "background_mode": "theme",
    "layout": "classic",
    "avatar_frame": "glow",
}


def test_live_renderer_routes_fraktur_name_to_emoji_tile():
    # Documents the trigger: the trailing heart is an "emoji sequence" for
    # this renderer, so the name takes the rich-text tile path.
    assert live_renderer._emoji_sequences(FRAKTUR_NAME)


def test_fraktur_runs_resolved_for_drawing_are_fully_covered():
    font = live_renderer._font(40)
    runs = live_renderer._fallback_runs(FRAKTUR_NAME, font)
    assert runs, "live renderer must resolve fallback runs for styled names"
    assert all(fallback.source_supports(run.source, run.text) for run in runs)
    fraktur_sources = [
        run.source
        for run in runs
        if any(ord(character) == FRAKTUR_CODEPOINT for character in run.text)
    ]
    assert fraktur_sources, "fraktur letters must appear in the resolved runs"
    assert all(
        FRAKTUR_CODEPOINT in fallback.source_codepoints(source)
        for source in fraktur_sources
    )


def test_fallback_stack_covers_fraktur_with_primary_dejavu():
    # The mechanism itself: STIX Two Math (JustMyType western-core) covers
    # the fraktur block that DejaVu Sans Bold lacks.
    runs = fallback.resolve_font_runs(
        FRAKTUR_NAME,
        primary_paths=["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
        bold=True,
    )
    assert runs
    assert all(fallback.source_supports(run.source, run.text) for run in runs)


def _name_band(image_bytes: bytes) -> Image.Image:
    with Image.open(BytesIO(image_bytes)) as image:
        # Classic layout: name tile is composited at (content_x, name_y - 6).
        return image.convert("RGB").crop((278, 51, 766, 127))


def test_rendered_fraktur_name_is_not_tofu():
    # Tofu detector: in the primary font every fraktur letter is the same
    # .notdef box, so swapping one letter for another fraktur letter would
    # leave the rendered name band pixel-identical.  Real glyphs differ.
    swapped_name = "\U0001D570" + FRAKTUR_NAME[1:]
    font = live_renderer._font(40)
    swapped_runs = live_renderer._fallback_runs(swapped_name, font)
    assert swapped_runs
    assert all(
        fallback.source_supports(run.source, run.text) for run in swapped_runs
    )
    rendered = live_renderer.render_profile_signature(
        avatar_bytes=b"",
        display_name=FRAKTUR_NAME,
        server_name="The 420 Lobby",
        style=STYLE,
        emoji_assets={},
    )
    swapped = live_renderer.render_profile_signature(
        avatar_bytes=b"",
        display_name=swapped_name,
        server_name="The 420 Lobby",
        style=STYLE,
        emoji_assets={},
    )
    diff = ImageChops.difference(_name_band(rendered), _name_band(swapped))
    assert diff.getbbox() is not None, (
        "swapping one fraktur letter changed nothing on the card: "
        "the name is rendering as identical .notdef tofu boxes"
    )
