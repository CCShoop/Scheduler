'''The availability message is laid out with Components V2, built from the embeds it used to have.'''

import pytest
from discord import Color, Embed, NotFound
from discord.ui import ActionRow, Button, Container, Section, Separator, TextDisplay, Thumbnail
from types import SimpleNamespace

import scheduler
from fakes import layout_text, run
from test_lifecycle import FakeMessage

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
        assert layout_text(view) == "## Game Night\nWaiting\n**Duration**\n2 hours\n\n**Multi Event**"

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
    def heading(self, event):
        return scheduler.get_embed_heading(event.get_availability_request_embeds()[0])

    def test_description_replaces_awaiting_availability(self, env):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        assert self.heading(event) == f"## {event.name}\nBring snacks."

    def test_without_a_description_the_status_shows(self, env):
        event = env.make_event([env.make_participant("a")])
        assert self.heading(event) == f"## {event.name}\nAwaiting availability"

    def test_other_statuses_still_show(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        monkeypatch.setattr(env.sched.Event, "scheduling_status", property(lambda self: "No common availability"))
        assert self.heading(event) == f"## {event.name}\nNo common availability"
