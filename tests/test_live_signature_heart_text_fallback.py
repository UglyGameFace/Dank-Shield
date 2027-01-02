"""Regression: emoji-tokenised symbols with no Twemoji asset became a dot.

BunnieBomber's display name ends in " ♡" (U+2661).  The live signature
renderer's emoji tokenizer claims ♡ as an emoji token, but Twemoji ships no
U+2661 asset (every CDN URL 404s), so the emoji-routed path in ``_draw_rich``
gave up and painted a small placeholder dot — erasing the character even
though DejaVu covers ♡ as an ordinary text glyph and the repo's Unicode font
fallback engine draws it correctly (the bounded name tile proves it).

The fix: an emoji token with no usable asset is drawn as *text* through the
same fallback engine instead of the dot.  Tokens that do have a Twemoji
asset keep drawing as images, exactly as before.
"""
from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageChops, ImageDraw

import stoney_verify.profile_signature_live_renderer as live_renderer

HEART = "\u2661"  # ♡ — emoji-tokenised by the renderer, no Twemoji asset.
SPADE = "\u2660"  # ♠ — also emoji-tokenised; drawn from the same empty asset map.
GRINNING = "\U0001F600"  # 😀 — has a real Twemoji asset.

# 𝔅𝔲𝔫𝔫𝔦𝔢𝔅𝔬𝔪𝔟𝔢𝔯 ♡ — mathematical fraktur + space + U+2661.
FRAKTUR_NAME = (
    "\U0001D56D\U0001D59A\U0001D593\U0001D593\U0001D58E\U0001D58A"
    "\U0001D56D\U0001D594\U0001D592\U0001D587\U0001D58A\U0001D597 \u2661"
)

STYLE = {
    "theme": "default",
    "font": "clean",
    "color_mode": "theme",
    "background_mode": "theme",
    "layout": "classic",
    "avatar_frame": "glow",
}

FILL = (255, 255, 255, 255)


def _png_payload(color: tuple[int, int, int, int], size: int = 72) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", (size, size), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _draw_tile(text: str, *, font, assets, emoji_size: int = 40) -> Image.Image:
    image = Image.new("RGBA", (240, 90), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image, "RGBA")
    live_renderer._draw_rich(
        image, draw, (0, 0), text,
        font=font, fill=FILL, assets=assets, emoji_size=emoji_size,
    )
    return image


def test_heart_is_claimed_as_emoji_token():
    # Documents the trigger: ♡ tokenises as an emoji for this renderer even
    # though no Twemoji asset exists for it.
    assert live_renderer._emoji_sequences(HEART) == [HEART]
    assert live_renderer._twemoji_code(HEART) == "2661"


def test_heart_without_asset_draws_as_text_glyph():
    font = live_renderer._font(40)
    rendered = _draw_tile(HEART, font=font, assets={})

    # Reference: the heart drawn directly with the fallback engine's
    # covering face — the renderer's output must match it pixel for pixel.
    runs = live_renderer._fallback_runs(HEART, font)
    assert runs, "fallback engine must resolve a covering face for U+2661"
    reference = Image.new("RGBA", rendered.size, (0, 0, 0, 0))
    reference_draw = ImageDraw.Draw(reference, "RGBA")
    x = 0
    for run in runs:
        run_font = live_renderer._load_fallback_font(run.source, 40)
        reference_draw.text((x, 0), run.text, font=run_font, fill=FILL)
        box = reference_draw.textbbox((0, 0), run.text, font=run_font)
        x += box[2] - box[0]
    assert ImageChops.difference(rendered, reference).getbbox() is None, (
        "asset-less ♡ must be drawn as the fallback engine's text glyph"
    )

    # And it must not be the old placeholder dot.
    dot = Image.new("RGBA", rendered.size, (0, 0, 0, 0))
    dot_draw = ImageDraw.Draw(dot, "RGBA")
    radius = max(3, 40 // 5)
    cy = 40 // 2
    dot_draw.ellipse((2, cy - radius, 2 + radius * 2, cy + radius), fill=FILL)
    assert ImageChops.difference(rendered, dot).getbbox() is not None, (
        "asset-less ♡ regressed to the placeholder dot"
    )


def test_emoji_with_asset_still_draws_image():
    font = live_renderer._font(40)
    payload = _png_payload((255, 0, 0, 255))
    image = Image.new("RGBA", (240, 90), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image, "RGBA")
    end_x = live_renderer._draw_rich(
        image, draw, (0, 0), GRINNING,
        font=font, fill=FILL, assets={GRINNING: payload}, emoji_size=40,
    )
    # Image path: the slot advances by the full emoji size and the asset's
    # own pixels land on the tile (a text fallback could never be pure red).
    assert end_x == 40
    assert image.getpixel((20, 20)) == (255, 0, 0, 255)


def test_assetless_emoji_measures_as_text_not_emoji_slot():
    font = live_renderer._font(40)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    with_asset = live_renderer._rich_width_fallback(
        probe, HEART, font, {HEART: _png_payload((1, 2, 3, 255))}, 34
    )
    without_asset = live_renderer._rich_width_fallback(
        probe, HEART, font, {}, 34
    )
    assert with_asset == 34, "emoji with an asset keeps its emoji slot width"
    assert 0 < without_asset != 34, (
        "emoji without an asset must measure at its text-glyph width"
    )


def _name_band(image_bytes: bytes) -> Image.Image:
    with Image.open(BytesIO(image_bytes)) as image:
        # Classic layout: name tile is composited at (content_x, name_y - 6).
        return image.convert("RGB").crop((278, 51, 766, 127))


def test_rendered_card_heart_is_real_glyph_not_dot():
    # Dot detector: under the old code both ♡ and ♠ collapsed to the same
    # placeholder dot at the same slot, so swapping one for the other left
    # the rendered name band pixel-identical.  Real text glyphs differ.
    rendered = live_renderer.render_profile_signature(
        avatar_bytes=b"",
        display_name=FRAKTUR_NAME,
        server_name="The 420 Lobby",
        style=STYLE,
        emoji_assets={},
    )
    swapped = live_renderer.render_profile_signature(
        avatar_bytes=b"",
        display_name=FRAKTUR_NAME[: -len(HEART)] + SPADE,
        server_name="The 420 Lobby",
        style=STYLE,
        emoji_assets={},
    )
    diff = ImageChops.difference(_name_band(rendered), _name_band(swapped))
    assert diff.getbbox() is not None, (
        "swapping ♡ for ♠ changed nothing on the card: asset-less emoji "
        "tokens are rendering as identical placeholder dots again"
    )
