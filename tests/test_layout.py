'''The availability and cancellation messages are laid out with Components V2, built from the embeds they used to have.'''

import pytest
from discord import Color, Embed, NotFound
from discord.ui import ActionRow, Button, Container, Section, Separator, TextDisplay, Thumbnail
from types import SimpleNamespace

import scheduler
from fakes import has_buttons, layout_text, run
from test_lifecycle import FakeMessage, make_created_event

REAL_UPDATE_AVAILABILITY_MESSAGE = scheduler.Event.update_availability_message


@pytest.fixture
def real_messages(env, monkeypatch):
    monkeypatch.setattr(env.sched.Event, "update_availability_message", REAL_UPDATE_AVAILABILITY_MESSAGE)


def top_level(view):
    return list(view.children)


def container_of(view):
    (container,) = [item for item in view.children if isinstance(item, Container)]
    return container


class TestLayOutMessage:
    def lay_out(self, sched, content="", embeds=(), rows=()):
        view = sched.LayoutView(timeout=None)
        sched.lay_out_message(view, content, list(embeds), [list(row) for row in rows])
        return view

    def test_content_stays_above_the_container(self, sched):
        view = self.lay_out(sched, content="\n\n<@1> <@2>", embeds=[Embed(title="T")])
        first, second = top_level(view)
        assert isinstance(first, TextDisplay) and first.content == "<@1> <@2>"
        assert isinstance(second, Container)

    def test_blank_content_is_left_out(self, sched):
        view = self.lay_out(sched, content="  ", embeds=[Embed(title="T")])
        assert [type(item) for item in top_level(view)] == [Container]

    def test_container_takes_the_first_embeds_color(self, sched):
        view = self.lay_out(sched, embeds=[Embed(title="T", color=Color.green()), Embed(title="U", color=Color.blue())])
        assert container_of(view).accent_color == Color.green()

    def test_heading_and_fields(self, sched):
        embed = Embed(title="Game Night", description="Waiting")
        embed.add_field(name="Duration", value="2 hours")
        embed.add_field(name="Multi Event", value="")
        view = self.lay_out(sched, embeds=[embed])
        assert layout_text(view) == "## Game Night\nWaiting\n**Duration**\n2 hours\n**Multi Event**"

    def test_thumbnail_sits_beside_the_heading(self, sched):
        embed = Embed(title="Game Night")
        embed.set_thumbnail(url="https://x/a.png")
        (section,) = [item for item in container_of(self.lay_out(sched, embeds=[embed])).children if isinstance(item, Section)]
        assert isinstance(section.accessory, Thumbnail) and section.accessory.media.url == "https://x/a.png"

    def test_embeds_are_separated_and_footers_go_last(self, sched):
        first = Embed(title="A")
        first.set_footer(text="Scheduled by a")
        second = Embed(title="B")
        button = Button(label="Go")
        children = container_of(self.lay_out(sched, embeds=[first, second], rows=[[button]])).children
        assert [type(item) for item in children] == [TextDisplay, Separator, TextDisplay, Separator, ActionRow, TextDisplay]
        assert children[-1].content == "-# Scheduled by a"
        assert children[4].children == [button]

    def test_embed_without_text_adds_nothing(self, sched):
        children = container_of(self.lay_out(sched, embeds=[Embed()])).children
        assert children == []

    def test_text_is_cut_to_discords_total_limit(self, sched):
        embed = Embed(title="T")
        for i in range(25):
            embed.add_field(name=f"person {i}", value="x" * 900)
        view = self.lay_out(sched, content="<@1>", embeds=[embed])
        text = layout_text(view)
        assert sum(len(item.content) for item in view.walk_children() if isinstance(item, TextDisplay)) <= sched.MAX_LAYOUT_TEXT_LENGTH
        assert "<@1>" in text and "..." in text


class TestFitLayoutTexts:
    def test_fitting_texts_are_kept(self, sched):
        assert sched.fit_layout_texts(["a", "bb"], limit=3) == ["a", "bb"]

    def test_longest_is_cut_first(self, sched):
        assert sched.fit_layout_texts(["short", "x" * 20], limit=15) == ["short", "x" * 7 + "..."]

    def test_several_are_cut_when_needed(self, sched):
        texts = sched.fit_layout_texts(["a" * 10, "b" * 10], limit=8)
        assert sum(len(text) for text in texts) <= 8


class TestAvailabilityMessage:
    def test_sent_with_only_the_layout(self, env, real_messages):
        event = env.make_event([env.make_participant("a"), env.make_participant("b")])
        run(event.update_availability_message())
        (sent,) = env.text_channel.event_sent
        assert set(sent) == {"view"} and sent["view"].has_components_v2()
        assert env.text_channel.event_messages[event.availability_message.id].flags.components_v2

    def test_mentions_whoever_hasnt_answered_first(self, env, real_messages):
        a, b = env.make_participant("a"), env.make_participant("b")
        event = env.make_event([a, b])
        run(event.update_availability_message())
        first = top_level(env.text_channel.event_sent[0]["view"])[0]
        assert isinstance(first, TextDisplay) and a.member.mention in first.content and b.member.mention in first.content

    def test_shows_the_event_and_availabilities(self, env, real_messages):
        event = env.make_event([env.make_participant("a")], image_url="https://x/a.png")
        run(event.update_availability_message())
        view = env.text_channel.event_sent[0]["view"]
        text = layout_text(view)
        assert f"## {event.name}" in text and "## Availabilities" in text and "**Location**" in text
        assert any(isinstance(item, Thumbnail) for item in view.walk_children())

    def test_buttons_are_in_the_container(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        buttons = event.availability_buttons
        rows = [item for item in container_of(buttons).children if isinstance(item, ActionRow)]
        assert [row.children for row in rows] == [[buttons.respond_button, buttons.full_button, buttons.reuse_button],
                                                  [buttons.unsub_button, buttons.cancel_button]]

    def test_updates_edit_the_message_and_keep_button_state(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        event.availability_buttons.cancel_button.disabled = True
        event.name = "Renamed"
        run(event.update_availability_message())
        assert len(env.text_channel.event_sent) == 1
        (edit,) = event.availability_message.edits
        assert set(edit) == {"view"} and "## Renamed" in layout_text(edit["view"])
        assert event.availability_buttons.cancel_button.disabled

    def test_message_from_an_older_version_is_replaced(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        old = FakeMessage()
        event.availability_message = old
        run(event.update_availability_message())
        assert old.deleted and old.edits == []
        assert event.availability_message is not old and event.availability_message.flags.components_v2

    def test_failing_to_delete_the_old_message_is_only_logged(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        old = FakeMessage()

        async def delete(delay=None):
            raise RuntimeError("Missing Permissions")

        old.delete = delete
        event.availability_message = old
        run(event.update_availability_message())
        assert len(env.text_channel.event_sent) == 1

    def test_deleted_message_is_sent_again(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        sent = event.availability_message

        async def edit(**kwargs):
            raise NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

        sent.edit = edit
        run(event.update_availability_message())
        assert len(env.text_channel.event_sent) == 2 and event.availability_message is not sent

    def test_failing_to_edit_it_is_only_logged(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        sent = event.availability_message

        async def edit(**kwargs):
            raise RuntimeError("Discord is down")

        sent.edit = edit
        run(event.update_availability_message())
        assert event.availability_message is sent and len(env.text_channel.event_sent) == 1


def test_is_layout_message():
    assert not scheduler.is_layout_message(SimpleNamespace())
    assert not scheduler.is_layout_message(SimpleNamespace(flags=SimpleNamespace(components_v2=False)))
    assert scheduler.is_layout_message(SimpleNamespace(flags=SimpleNamespace(components_v2=True)))


class TestAvailabilityDescription:
    def embed(self, event):
        return event.get_availability_request_embeds()[0]

    def status(self, event):
        return [field.value for field in self.embed(event).fields if field.name == "Status"]

    def test_description_shows_under_the_name(self, env):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        assert scheduler.get_embed_heading(self.embed(event)) == f"## {event.name}\nBring snacks."
        assert self.status(event) == ["Awaiting availability"]

    def test_without_a_description_only_the_name_and_status_show(self, env):
        event = env.make_event([env.make_participant("a")])
        assert scheduler.get_embed_heading(self.embed(event)) == f"## {event.name}"
        assert self.status(event) == ["Awaiting availability"]

    def test_other_statuses_show_alongside_the_description(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        monkeypatch.setattr(env.sched.Event, "scheduling_status", property(lambda self: "No common availability"))
        assert scheduler.get_embed_heading(self.embed(event)) == f"## {event.name}\nBring snacks."
        assert self.status(event) == ["No common availability"]



def buttons_of(view):
    return [item for item in view.walk_children() if isinstance(item, Button)]


class TestCancellationMessage:
    def test_laid_out_with_the_mentions_above(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain.", canceller="a"))
        (kwargs,) = env.text_channel.event_sent
        assert set(kwargs) == {"view"}
        view = kwargs["view"]
        assert view.has_components_v2()
        mentions, container = top_level(view)
        assert isinstance(mentions, TextDisplay) and "<@" in mentions.content
        assert container.accent_color == Color(0xFF0000)
        text = layout_text(view)
        assert f"## Event Cancelled\n{event} has been cancelled." in text
        assert "**Reason for Cancellation**\nRain." in text

    def test_without_schedule_again_it_has_no_buttons(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain."))
        assert not has_buttons(env.text_channel.event_sent[0])

    def test_occurrences_cancelled(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3))
        run(event.cancel_occurrences(scheduled_events[1:], reason="Rain.", canceller="a"))
        view = env.text_channel.event_sent[-1]["view"]
        assert view.has_components_v2()
        assert "## Occurrences Cancelled\n" in layout_text(view)


class TestLaidOutScheduleAgain:
    def cancel(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain.", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        return event, after_buttons

    def test_buttons_are_laid_out_under_the_message(self, env):
        event, after_buttons = self.cancel(env)
        assert isinstance(after_buttons, env.sched.LayoutAfterButtons)
        assert env.text_channel.event_sent[0] == {"view": after_buttons}
        (row,) = [item for item in after_buttons.walk_children() if isinstance(item, ActionRow)]
        assert [button.label for button in row.children] == ["Schedule Again", "Forget"]
        assert "**Reason for Cancellation**\nRain." in layout_text(after_buttons)

    def test_removing_them_keeps_the_message(self, env):
        event, after_buttons = self.cancel(env)
        # Buttons aren't text, so the text stays the same
        text = layout_text(after_buttons)
        run(after_buttons.remove())
        (edit,) = after_buttons.message.edits
        assert edit["view"].has_components_v2() and not buttons_of(edit["view"])
        assert layout_text(edit["view"]) == text

    def test_disabling_them_keeps_them_laid_out(self, env):
        event, after_buttons = self.cancel(env)
        run(after_buttons.disable())
        assert after_buttons.message.edits[-1]["view"] is after_buttons
        assert all(button.disabled for button in buttons_of(after_buttons))

    def test_replaces_classic_buttons_from_an_ending(self, env):
        event = env.make_event([env.make_participant("a")])
        classic = event.get_after_buttons()
        run(event.cancel(reason="Rain.", schedule_again=True))
        assert env.sched.client.schedule_again_events == [event.after_buttons]
        assert event.after_buttons is not classic

    def test_ended_message_keeps_classic_buttons(self, env):
        event, _ = make_created_event(env, started=True)
        message = event.event_buttons_message = run(env.text_channel.send(content="event"))
        run(event.end())
        assert type(event.after_buttons) is env.sched.AfterButtons
        assert not message.edits[-1]["view"].has_components_v2()

    def test_removing_classic_ones_leaves_the_ended_message_without_buttons(self, env):
        event, _ = make_created_event(env, started=True)
        message = event.event_buttons_message = run(env.text_channel.send(content="event"))
        run(event.end())
        run(event.after_buttons.remove())
        assert message.edits[-1]["view"] is None


class TestRestoringLaidOutScheduleAgain:
    def restore(self, env, monkeypatch, data):
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        env.guild.channels[env.text_channel.id] = env.text_channel
        return run(env.sched.AfterButtons.from_dict(data))

    def saved(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain.", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        data = after_buttons.to_dict()
        env.sched.client.schedule_again_events.clear()
        return after_buttons, data

    def test_saves_what_the_message_says(self, env):
        after_buttons, data = self.saved(env)
        assert data["cancel_message"] == {"content": after_buttons.content, "reason": "Rain.", "canceller": "a"}

    def test_restored_laid_out_again(self, env, monkeypatch):
        original, data = self.saved(env)
        restored = self.restore(env, monkeypatch, data)
        assert isinstance(restored, env.sched.LayoutAfterButtons)
        assert restored.message.edits[-1]["view"] is restored
        assert layout_text(restored) == layout_text(original)

    def test_classic_ones_are_restored_classic(self, env, monkeypatch):
        _, data = self.saved(env)
        del data["cancel_message"]
        assert type(self.restore(env, monkeypatch, data)) is env.sched.AfterButtons

    def test_invalid_saved_message_is_restored_classic(self, env, monkeypatch):
        _, data = self.saved(env)
        data["cancel_message"] = "garbage"
        assert type(self.restore(env, monkeypatch, data)) is env.sched.AfterButtons

    def test_missing_parts_are_blank(self, env, monkeypatch):
        _, data = self.saved(env)
        data["cancel_message"] = {}
        restored = self.restore(env, monkeypatch, data)
        assert (restored.content, restored.reason, restored.canceller) == ("", "", "")



class TestFieldValuesAreTrimmed:
    def test_trailing_newlines_dont_leave_a_gap(self):
        embed = Embed().add_field(name="A", value="one\n\n").add_field(name="B", value="two")
        assert scheduler.get_embed_fields_text(embed) == "**A**\none\n**B**\ntwo"

    def test_blank_value_leaves_just_the_name(self):
        embed = Embed().add_field(name="A", value="  \n").add_field(name="B", value="two")
        assert scheduler.get_embed_fields_text(embed) == "**A**\n**B**\ntwo"



class TestSpacedFields:
    def lay_out(self, embeds, **kwargs):
        async def go():
            return scheduler.laid_out("", embeds, **kwargs)
        return run(go())

    def texts(self, view):
        return [item.content for item in view.walk_children() if isinstance(item, TextDisplay)]

    def test_each_field_is_its_own_text_display(self):
        embed = Embed(title="Game Night").add_field(name="Status", value="Soon").add_field(name="Duration", value="2 hours")
        assert self.texts(self.lay_out([embed])) == ["## Game Night", "**Status**\nSoon", "**Duration**\n2 hours"]

    def test_unspaced_fields_run_together(self):
        embed = Embed(title="Game Night").add_field(name="Status", value="Soon").add_field(name="Duration", value="2 hours")
        assert self.texts(self.lay_out([embed], spaced=False)) == ["## Game Night", "**Status**\nSoon\n**Duration**\n2 hours"]

    def test_too_many_fields_to_space_run_together_instead(self):
        first = Embed(title="Availability")
        for i in range(25):
            first.add_field(name=f"Person {i}", value="Free")
        second = Embed(title="More")
        for i in range(25):
            second.add_field(name=f"Other {i}", value="Busy")
        view = self.lay_out([first, second])
        assert len(tuple(view.walk_children())) <= 40
        assert "**Person 0**\nFree\n**Person 1**\nFree" in "\n".join(self.texts(view))

    def test_long_fields_are_fitted_to_the_text_limit(self):
        embed = Embed(title="Game Night")
        for i in range(5):
            embed.add_field(name=f"Field {i}", value="x" * 1000)
        view = self.lay_out([embed])
        assert sum(len(text) for text in self.texts(view)) <= scheduler.MAX_LAYOUT_TEXT_LENGTH
        assert len(self.texts(view)) == 6

    def test_dividers_between_single_messages_embeds_stay_small(self):
        from discord import SeparatorSpacing
        view = self.lay_out([Embed(title="A"), Embed(title="B"), Embed(title="C")])
        separators = [item for item in view.walk_children() if isinstance(item, Separator)]
        assert [separator.spacing for separator in separators] == [SeparatorSpacing.small] * 2


class TestBesideTheThumbnail:
    def embed(self, fields=4):
        embed = Embed(title="Game Night")
        embed.set_thumbnail(url="https://x/a.png")
        for i in range(fields):
            embed.add_field(name=f"Field {i}", value=f"value {i}")
        return embed

    def lay_out(self, embeds, **kwargs):
        async def go():
            return scheduler.laid_out("", embeds, **kwargs)
        return run(go())

    def section_and_rest(self, view):
        (container,) = [item for item in view.children if isinstance(item, Container)]
        (section,) = [item for item in container.children if isinstance(item, Section)]
        rest = [item.content for item in container.children if isinstance(item, TextDisplay)]
        return [item.content for item in section.children], rest

    def test_first_two_fields_go_beside_it(self):
        beside, rest = self.section_and_rest(self.lay_out([self.embed()]))
        assert beside == ["## Game Night", "**Field 0**\nvalue 0", "**Field 1**\nvalue 1"]
        assert rest == ["**Field 2**\nvalue 2", "**Field 3**\nvalue 3"]

    def test_one_field_goes_beside_it(self):
        beside, rest = self.section_and_rest(self.lay_out([self.embed(fields=1)]))
        assert beside == ["## Game Night", "**Field 0**\nvalue 0"] and rest == []

    def test_no_fields_leaves_just_the_heading(self):
        beside, rest = self.section_and_rest(self.lay_out([self.embed(fields=0)]))
        assert beside == ["## Game Night"] and rest == []

    def test_unspaced_fields_beside_it_run_together(self):
        beside, rest = self.section_and_rest(self.lay_out([self.embed()], spaced=False))
        assert beside == ["## Game Night", "**Field 0**\nvalue 0\n**Field 1**\nvalue 1"]
        assert rest == ["**Field 2**\nvalue 2\n**Field 3**\nvalue 3"]

    def test_text_stays_in_order(self):
        assert layout_text(self.lay_out([self.embed()])) == "\n".join(
            ["## Game Night"] + [f"**Field {i}**\nvalue {i}" for i in range(4)])


class TestNoCommonAvailabilityOnce:
    def make(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")])
        monkeypatch.setattr(env.sched.Event, "scheduling_status", property(lambda self: "No common availability"))
        return event

    def test_the_scheduling_message_says_it_only_in_the_status(self, env, monkeypatch):
        general, availability = self.make(env, monkeypatch).get_availability_request_embeds()
        assert [field.value for field in general.fields if field.name == "Status"] == ["No common availability"]
        assert availability.description is None

    def test_the_availabilities_alone_still_say_it(self, env, monkeypatch):
        assert self.make(env, monkeypatch).get_availability_embed().description == "No common availability"
