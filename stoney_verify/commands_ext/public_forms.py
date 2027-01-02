from __future__ import annotations

"""Forms panel (second-wave Slice 5) — reached from /dank home /
search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_forms_panel` (the same shape custom
commands and automations used).

What a form is, in plain words: a title and up to five questions
(short answer, long answer, or pick-from-a-list). Members fill one
in; the answers go where the form says — a staff channel, a new
ticket, or both — and staff work the queue here: reviewed,
approved, denied. Two templates ship ready-made (Staff Application,
Ban Appeal); approving a ban appeal in this panel lifts the ban
through the normal unban checks, never around them.

Discord's form window shapes the flow, honestly: a window holds at
most five text boxes and has no pick-from-a-list control, so
pick-from-a-list questions are answered on a dropdown step first,
then the text questions open in the form window. When every
question is a dropdown, the last answer sends the form (there is
no room left for a Continue button). Labels cap at 45 characters
because Discord caps them there.

One honest limit: a member banned from a server cannot open a
panel inside it — that is Discord, not a setting. Ban appeals for
this server are filled in wherever the member can reach the bot
(for example an appeal server running Dank Shield), or staff can
unban from the member panel as before.

Settings live in the canonical guild config under ``forms_v1`` —
one source of truth. Only server managers can add or remove forms,
switch forms off, or decide submissions.
"""

from datetime import datetime, timezone
from typing import Any

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.forms_runtime import attempt_ban_appeal_unban, submit_submission
from stoney_verify.forms_service import (
    MAX_FORMS_PER_GUILD,
    SETTINGS_KEY,
    FormsSettings,
    add_form,
    decide_submission,
    describe_form,
    form_from_payload,
    format_answers_lines,
    get_form,
    parse_question_lines,
    pending_submissions,
    remove_form,
    settings_from_config,
    settings_payload,
    submission_blocker,
    template_form_payload,
    with_master_switch,
    with_submission_action_result,
)
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.ui.picker import DankPickerView, make_choice

_REGISTERED = False

_KIND_CODES = {
    "custom": "custom",
    "staff": "staff_application",
    "staff application": "staff_application",
    "staff_application": "staff_application",
    "ban": "ban_appeal",
    "ban appeal": "ban_appeal",
    "ban_appeal": "ban_appeal",
}


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> FormsSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: FormsSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _panel_embed(guild: discord.Guild, settings: FormsSettings) -> discord.Embed:
    state = "ON" if settings.enabled else "OFF — no form can be filled in"
    pending = pending_submissions(settings)
    embed = discord.Embed(
        title="📋 Forms",
        description=(
            "Standalone forms members fill in: a title and up to five questions "
            "(short answer, long answer, or pick from a list). Answers go to a "
            "staff channel, a new ticket, or both, and staff decide each "
            "submission here: reviewed, approved, or denied. Approving a ban "
            "appeal lifts the ban through the normal unban checks.\n\n"
            f"**Forms are {state}.** {len(pending)} submission(s) are waiting "
            "for a decision. To change a form, remove it and add it again."
        ),
        color=discord.Color.blurple(),
    )
    if not settings.forms:
        value = "None yet. A server manager can add one below — the Staff Application and Ban Appeal templates are ready-made."
    else:
        value = "\n".join(
            f"**{form.title}** — {describe_form(form)} ({sum(1 for sub in pending if sub.form_id == form.id)} waiting)"
            for form in settings.forms
        )
    embed.add_field(
        name=f"Forms in this server ({len(settings.forms)} of {MAX_FORMS_PER_GUILD} max)",
        value=value[:1024],
        inline=False,
    )
    embed.set_footer(text="Pick-from-a-list questions are answered on a dropdown step before the form window opens — a Discord form window has no dropdown control. A member banned from this server cannot open this panel here; ban appeals are filled in wherever they can reach the bot.")
    return embed


# ---------------------------------------------------------------------------
# Fill-in flow: dropdown step (choice questions) -> modal (text questions)
# ---------------------------------------------------------------------------


class FormTextModal(discord.ui.Modal):
    """Dynamically built modal for a form's text questions (≤5,
    because the form itself caps at 5 questions total)."""

    def __init__(self, *, form: Any, prior_answers: dict[str, str]) -> None:
        super().__init__(title=str(form.title)[:45])
        self.form = form
        self.prior_answers = dict(prior_answers)
        self.inputs: list[tuple[str, discord.ui.TextInput]] = []
        for question in form.questions:
            if question.style == "choice":
                continue
            item = discord.ui.TextInput(
                label=question.label[:45],
                style=discord.TextStyle.paragraph if question.style == "paragraph" else discord.TextStyle.short,
                required=bool(question.required),
                max_length=int(question.max_length),
                placeholder=(question.placeholder or "")[:100] or None,
            )
            self.inputs.append((question.key, item))
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return await _reply(interaction, "Open this inside a server.")
        answers = dict(self.prior_answers)
        for key, item in self.inputs:
            answers[key] = str(item.value or "")
        result = await submit_submission(interaction.guild, interaction.user, self.form.id, answers)
        if result.get("status") != "ok":
            return await _reply(interaction, f"❌ {result.get('error') or 'That submission could not be sent.'}")
        routed = result.get("routed") or {}
        where = []
        if routed.get("staff_channel"):
            where.append("posted to the staff channel")
        if routed.get("ticket_channel_id"):
            where.append("opened as a ticket")
        tail = (" It was " + " and ".join(where) + ".") if where else ""
        await _reply(interaction, f"✅ **{self.form.title}** sent. Staff will review it.{tail}")


class _ChoiceSelect(discord.ui.Select):
    def __init__(self, view: "ChoiceStepView", question: Any, row: int) -> None:
        self._step_view = view
        self._question = question
        super().__init__(
            placeholder=f"{question.label}"[:150],
            custom_id=f"dank:forms:choice:{question.key}",
            min_values=1,
            max_values=1,
            options=[discord.SelectOption(label=option[:100], value=option[:100]) for option in question.options],
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self._step_view.answers[self._question.key] = str((self.values or [""])[0])
        await self._step_view._after_answer(interaction)


class ChoiceStepView(discord.ui.View):
    """Dropdown step for a form's choice questions. With fewer than
    five dropdowns a Continue button opens the text modal (or sends
    the form when it has no text questions). With five dropdowns
    there is no row for the button, so the last answer sends the
    form — its questions are all dropdowns by construction (a form
    holds at most five questions total)."""

    def __init__(self, *, owner_id: int, form: Any) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.form = form
        self.answers: dict[str, str] = {}
        self.choice_questions = [q for q in form.questions if q.style == "choice"]
        self.text_questions = [q for q in form.questions if q.style != "choice"]
        for row, question in enumerate(self.choice_questions):
            self.add_item(_ChoiceSelect(self, question, row))
        if len(self.choice_questions) < 5:
            button = discord.ui.Button(
                label="Continue", style=discord.ButtonStyle.primary, row=len(self.choice_questions)
            )
            button.callback = self._continue  # type: ignore[method-assign]
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member filling in this form can use it.")
            return False
        return True

    def _missing_required(self) -> list[str]:
        return [q.label for q in self.choice_questions if q.required and not self.answers.get(q.key)]

    async def _after_answer(self, interaction: discord.Interaction) -> None:
        if len(self.choice_questions) >= 5 and not self._missing_required():
            return await self._finish(interaction)
        try:
            await interaction.response.defer()
        except Exception:
            pass

    async def _continue(self, interaction: discord.Interaction) -> None:
        missing = self._missing_required()
        if missing:
            return await _reply(interaction, "Pick an answer first for: " + ", ".join(missing) + ".")
        if self.text_questions:
            return await interaction.response.send_modal(
                FormTextModal(form=self.form, prior_answers=self.answers)
            )
        await self._finish(interaction)

    async def _finish(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return await _reply(interaction, "Open this inside a server.")
        result = await submit_submission(interaction.guild, interaction.user, self.form.id, self.answers)
        if result.get("status") != "ok":
            return await _reply(interaction, f"❌ {result.get('error') or 'That submission could not be sent.'}")
        await _reply(interaction, f"✅ **{self.form.title}** sent. Staff will review it.")


async def _start_fill(interaction: discord.Interaction, form_id: str) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    if not settings.enabled:
        return await _reply(interaction, "Forms are turned off in this server.")
    form = get_form(settings, form_id)
    if form is None or not form.enabled:
        return await _reply(interaction, "That form isn't available anymore.")
    blocker = submission_blocker(settings, form, interaction.user.id, datetime.now(timezone.utc))
    if blocker:
        return await _reply(interaction, blocker)
    if any(q.style == "choice" for q in form.questions):
        view = ChoiceStepView(owner_id=interaction.user.id, form=form)
        return await _reply(
            interaction,
            f"**{form.title}** — pick your answers, then press Continue.",
            view=view,
        )
    await interaction.response.send_modal(FormTextModal(form=form, prior_answers={}))


# ---------------------------------------------------------------------------
# Manager pieces: add / remove forms, decide submissions
# ---------------------------------------------------------------------------


class AddFormModal(discord.ui.Modal, title="Add a form"):
    title_input = discord.ui.TextInput(label="Form title", max_length=80, required=True, placeholder="e.g. Staff Application")
    kind = discord.ui.TextInput(
        label="Kind: custom / staff / ban (templates for staff & ban)",
        max_length=20,
        required=True,
        placeholder="custom",
    )
    staff_channel = discord.ui.TextInput(
        label="Staff channel ID for answers (blank if tickets only)",
        max_length=20,
        required=False,
    )
    open_ticket_input = discord.ui.TextInput(
        label="Open a ticket per submission? yes / no",
        max_length=3,
        required=False,
        placeholder="no",
    )
    questions = discord.ui.TextInput(
        label="Custom questions, one per line (blank for templates)",
        style=discord.TextStyle.paragraph,
        max_length=2000,
        required=False,
        placeholder="Label | short\nLabel | paragraph\nLabel | choice | A, B, C\nAdd | optional at the end to make a question optional",
    )

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add forms.")
        kind = _KIND_CODES.get(str(self.kind.value or "").strip().lower())
        if kind is None:
            return await _reply(interaction, "That kind won't work. Use one word: custom, staff, or ban.")
        channel_raw = str(self.staff_channel.value or "").strip()
        staff_channel_id = 0
        if channel_raw:
            try:
                staff_channel_id = int(channel_raw)
            except (TypeError, ValueError):
                return await _reply(interaction, "That channel ID won't work — paste the channel's number ID, or leave it blank and open tickets instead.")
        open_ticket = str(self.open_ticket_input.value or "").strip().lower() in {"y", "yes"}
        payload: dict[str, Any] = {
            "title": str(self.title_input.value or ""),
            "kind": kind,
            "staff_channel_id": staff_channel_id,
            "open_ticket": open_ticket,
        }
        if kind in ("staff_application", "ban_appeal"):
            template = template_form_payload(kind)
            if template is not None:
                payload["questions"] = template["questions"]
                payload["description"] = template["description"]
                if payload["title"].strip().lower() in {"form", ""}:
                    payload["title"] = template["title"]
        else:
            questions, problem = parse_question_lines(str(self.questions.value or ""))
            if problem:
                return await _reply(interaction, problem)
            payload["questions"] = questions
        settings = await _load_settings(interaction.guild.id)
        form, problem = form_from_payload(payload, [existing.id for existing in settings.forms])
        if form is None:
            return await _reply(interaction, problem)
        updated, error = add_form(settings, form)
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_FORMS_PER_GUILD} forms. Remove one before adding another.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that form. Try again.")
        await _reply(
            interaction,
            f"✅ Form saved: **{form.title}** — {describe_form(form)}.",
            embed=_panel_embed(interaction.guild, updated),
        )


def _remove_form_view(*, owner_id: int, guild: discord.Guild, settings: FormsSettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove forms.")
        current = await _load_settings(interaction.guild.id)
        updated, removed = remove_form(current, value)
        if not removed:
            return await _reply(interaction, "That form is already gone.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't remove that form. Try again.")
        await _reply(interaction, "✅ Form removed.", embed=_panel_embed(interaction.guild, updated))

    choices = [
        make_choice(form.title[:100], form.id, description=describe_form(form)[:100], emoji=None)
        for form in settings.forms[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:forms:pick:remove_form",
        placeholder="Pick a form to remove…",
        title="Forms",
        timeout=300,
    )


def _submission_embed(guild: discord.Guild, settings: FormsSettings, sub: Any) -> discord.Embed:
    embed = discord.Embed(
        title=f"📋 {sub.form_title} — submission",
        description=(
            f"From **{sub.user_name}** (<@{sub.user_id}>), status: **{sub.status}**\n"
            + "\n".join(format_answers_lines(sub))
        )[:4000],
        color=discord.Color.blurple(),
    )
    if sub.ticket_channel_id:
        embed.add_field(name="Ticket", value=f"<#{sub.ticket_channel_id}>", inline=False)
    if sub.action_result:
        embed.add_field(name="Action", value=sub.action_result[:1024], inline=False)
    embed.set_footer(text=f"Submission {sub.id}. Approving a ban appeal lifts the ban through the normal unban checks.")
    return embed


class SubmissionDecisionView(discord.ui.View):
    def __init__(self, *, submission_id: str) -> None:
        super().__init__(timeout=300)
        self.submission_id = submission_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not _manager(interaction):
            await _reply(interaction, "Only server managers can decide submissions.")
            return False
        return True

    async def _decide(self, interaction: discord.Interaction, decision: str) -> None:
        if interaction.guild is None:
            return await _reply(interaction, "Open this inside a server.")
        settings = await _load_settings(interaction.guild.id)
        target = next((sub for sub in settings.submissions if sub.id == self.submission_id), None)
        if target is None:
            return await _reply(interaction, "That submission isn't here anymore.")
        form = get_form(settings, target.form_id)
        updated, decided, error = decide_submission(
            settings,
            self.submission_id,
            decision,
            decided_by=interaction.user.id,
            now=datetime.now(timezone.utc),
        )
        if decided is None:
            return await _reply(interaction, error)
        action_result = ""
        if decision == "approved" and form is not None and form.kind == "ban_appeal":
            action_result = await attempt_ban_appeal_unban(interaction.guild, interaction.user, decided)
            if action_result:
                # The decision is already final; stamp the action
                # outcome onto it rather than re-deciding.
                updated = with_submission_action_result(updated, self.submission_id, action_result)
                decided = next(sub for sub in updated.submissions if sub.id == self.submission_id)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that decision. Try again.")
        for child in self.children:
            child.disabled = True
        await _reply(
            interaction,
            f"✅ Submission marked **{decision}**." + (f"\n{action_result}" if action_result else ""),
            embed=_submission_embed(interaction.guild, updated, decided),
        )

    @discord.ui.button(label="Mark Reviewed", emoji="👀", style=discord.ButtonStyle.secondary, row=0)
    async def reviewed_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._decide(interaction, "reviewed")

    @discord.ui.button(label="Approve", emoji="✅", style=discord.ButtonStyle.success, row=0)
    async def approve_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._decide(interaction, "approved")

    @discord.ui.button(label="Deny", emoji="✖️", style=discord.ButtonStyle.danger, row=0)
    async def deny_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._decide(interaction, "denied")


def _submissions_view(*, owner_id: int, guild: discord.Guild, settings: FormsSettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can decide submissions.")
        current = await _load_settings(interaction.guild.id)
        target = next((sub for sub in current.submissions if sub.id == value), None)
        if target is None:
            return await _reply(interaction, "That submission isn't here anymore.")
        await _reply(
            interaction,
            None,
            embed=_submission_embed(interaction.guild, current, target),
            view=SubmissionDecisionView(submission_id=target.id),
        )

    pending = pending_submissions(settings)
    choices = [
        make_choice(
            f"{sub.form_title} — {sub.user_name}"[:100],
            sub.id,
            description=(sub.created_at or "")[:100],
            emoji=None,
        )
        for sub in pending[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:forms:pick:submission",
        placeholder="Pick a submission to review…",
        title="Forms",
        timeout=300,
    )


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------


class FormsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Fill Out a Form", emoji="📝", style=discord.ButtonStyle.primary, row=0)
    async def fill_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        if not settings.enabled:
            return await _reply(interaction, "Forms are turned off in this server.")
        available = [form for form in settings.forms if form.enabled]
        if not available:
            return await _reply(interaction, "There are no forms to fill in yet.")

        async def _picked(pick_interaction: discord.Interaction, value: str) -> None:
            await _start_fill(pick_interaction, value)

        view = DankPickerView(
            author_id=self.owner_id,
            choices=[
                make_choice(form.title[:100], form.id, description=describe_form(form)[:100], emoji=None)
                for form in available[:25]
            ],
            on_pick=_picked,
            custom_id="dank:forms:pick:fill",
            placeholder="Pick a form to fill in…",
            title="Forms",
            timeout=300,
        )
        await _reply(interaction, "Pick the form you want to fill in:", view=view)

    @discord.ui.button(label="Submissions", emoji="📥", style=discord.ButtonStyle.secondary, row=0)
    async def submissions_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can review submissions.")
        settings = await _load_settings(interaction.guild.id)
        if not pending_submissions(settings):
            return await _reply(interaction, "No submissions are waiting for a decision.")
        await _reply(
            interaction,
            "Pick a submission to review:",
            view=_submissions_view(owner_id=self.owner_id, guild=interaction.guild, settings=settings),
        )

    @discord.ui.button(label="Add a Form", emoji="➕", style=discord.ButtonStyle.primary, row=1)
    async def add_form_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add forms.")
        await interaction.response.send_modal(AddFormModal(owner_id=self.owner_id))

    @discord.ui.button(label="Remove a Form", emoji="➖", style=discord.ButtonStyle.secondary, row=1)
    async def remove_form_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove forms.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.forms:
            return await _reply(interaction, "There are no forms to remove yet.")
        await _reply(
            interaction,
            "Pick the form to remove:",
            view=_remove_form_view(owner_id=self.owner_id, guild=interaction.guild, settings=settings),
        )

    @discord.ui.button(label="Turn On/Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can switch forms.")
        settings = await _load_settings(interaction.guild.id)
        updated = with_master_switch(settings, not settings.enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't switch forms. Try again.")
        await _reply(
            interaction,
            f"✅ Forms are now {'ON' if updated.enabled else 'OFF'}.",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=2)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


async def open_forms_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(
        interaction,
        None,
        embed=_panel_embed(interaction.guild, settings),
        view=FormsPanelView(owner_id=interaction.user.id),
    )


def register_public_forms(bot: Any, tree: Any) -> None:
    """No runtime or slash group to install: submissions are driven
    by panel interactions, and the panel is reached through the
    navigation registry route only, keeping the /dank contract at
    24 of 25 children."""
    global _REGISTERED
    _REGISTERED = True


__all__ = ["open_forms_panel", "register_public_forms"]
