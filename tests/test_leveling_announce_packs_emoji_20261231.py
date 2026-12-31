"""Emoji + accomplishment pass on the R6 packs (owner follow-up,
2026-12-31).

Owner verdict on the shipped packs: "no emojis? the leveling system
needs to make users feel accomplished." So every pack template now
carries celebratory emoji, milestone levels drawn from a pack get an
extra flourish, and the article-before-{server} bug class the same
screenshot exposed ("The The 420 Lobby") is audited shut: no template
may put an article directly before {server}, and every template must
render cleanly for server names with and without a leading "The".
"""
from __future__ import annotations

import random
import re
from collections import Counter

from stoney_verify import leveling_service as svc
from stoney_verify.leveling_announce_packs import ANNOUNCE_PACKS

EMOJI_RE = re.compile(r"[\U0001F000-\U0001FAFF☀-➿⭐⏰-⏳⌛]")
ARTICLE_BEFORE_SERVER = re.compile(r"\b(The|the|A|a|An|an)\s+\{server\}")
SERVER_NAMES = ("The 420 Lobby", "Gaming Hub", "x")


def _start_emoji(template: str):
    match = re.match(r"^([^\x00-\x7F]+(?:‍[^\x00-\x7F]+)*)️?\s", template)
    return match.group(1)[0] if match else None


# ---------------------------------------------------------------------------
# 1. Every template carries emoji, varied, never dominating
# ---------------------------------------------------------------------------

def test_every_template_has_at_least_one_emoji():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        for template in messages:
            assert EMOJI_RE.search(template), (key, template)


def test_no_single_emoji_dominates_a_pack():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        counts = Counter(
            emoji for template in messages for emoji in set(EMOJI_RE.findall(template))
        )
        worst, worst_count = counts.most_common(1)[0]
        assert worst_count <= len(messages) // 3, (key, worst, worst_count)


def test_adjacent_messages_never_open_with_the_same_emoji():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        openings = [_start_emoji(template) for template in messages]
        for first, second in zip(openings, openings[1:]):
            assert first != second or first is None, (key, first)


# ---------------------------------------------------------------------------
# 2. The article bug class: no "The {server}", clean renders for any name
# ---------------------------------------------------------------------------

def test_no_template_puts_an_article_directly_before_server():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        for template in messages:
            assert not ARTICLE_BEFORE_SERVER.search(template), (key, template)


def test_every_template_renders_cleanly_for_any_server_name_shape():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        for template in messages:
            for name in SERVER_NAMES:
                rendered = svc.render_template(
                    template, user_mention="<@42>", level=10, server_name=name,
                )
                assert "The The" not in rendered, (key, name, rendered)
                assert "the The" not in rendered, (key, name, rendered)
                assert "  " not in rendered, (key, name, rendered)
                assert not rendered.rstrip().endswith((" the", " The", " a", " A")), (
                    key, name, rendered,
                )


# ---------------------------------------------------------------------------
# 3. Milestone flair: pack draws at round levels only
# ---------------------------------------------------------------------------

def test_milestone_flair_on_pack_draws_at_round_levels():
    for level in (10, 20, 100):
        settings = svc.LevelingSettings(announce_pack="stoner_gaming")
        text, updated = svc.announce_message_for(
            settings, user_mention="<@1>", level=level,
            server_name="The 420 Lobby", rng=random.Random(5),
        )
        assert updated is not None
        assert svc.MILESTONE_FLAIR in text, (level, text)
        assert "The The" not in text


def test_no_milestone_flair_on_ordinary_pack_levels():
    for level in (7, 11):
        settings = svc.LevelingSettings(announce_pack="general")
        text, updated = svc.announce_message_for(
            settings, user_mention="<@1>", level=level,
            server_name="Srv", rng=random.Random(5),
        )
        assert updated is not None
        assert svc.MILESTONE_FLAIR not in text, (level, text)


def test_no_milestone_flair_on_custom_or_per_level_messages():
    settings = svc.LevelingSettings(
        announce_message="Custom {user} {level} {server}",
        level_announce_messages={10: "Override {user} {level} {server}"},
        announce_pack="gaming",
    )
    text, updated = svc.announce_message_for(
        settings, user_mention="<@1>", level=10, server_name="Srv", rng=random.Random(3),
    )
    assert text == "Override <@1> 10 Srv" and updated is None
    text, updated = svc.announce_message_for(
        svc.LevelingSettings(announce_message="Custom {user} {level} {server}"),
        user_mention="<@1>", level=20, server_name="Srv", rng=random.Random(3),
    )
    assert text == "Custom <@1> 20 Srv" and updated is None
