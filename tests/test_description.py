"""Event descriptions, and the guild event links that Discord shows as a card."""

from types import SimpleNamespace

import pytest

from fakes import FakeScheduledEvent, at, run
from test_attach import attach  # noqa: F401  (fixture)
from test_lifecycle import FakeInteraction, make_created_event
from test_packets import packet_env  # noqa: F401  (fixture)


def field_names(embed):
    return [field.name for field in embed.fields]


def load(env, monkeypatch, event):
    data = event.to_dict()
    env.sched.client.events.remove(event)
    monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
    return run(env.sched.Event.from_dict(data))


class TestGuildEventLink:
    def test_buttons_message_links_the_next_occurrence(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2))
        content = event.get_event_buttons_message_content()
        assert content.endswith(f"\n{scheduled_events[0].url}")
        assert scheduled_events[1].url not in content

    def test_started_event_says_so_above_the_link(self, env):
        event, scheduled_events = make_created_event(env)
        event.started = True
        assert event.get_event_buttons_message_content() == f"Started {event}\n{scheduled_events[0].url}"

    def test_no_link_before_creation(self, env):
        event = env.make_event([env.make_participant("a")])
        assert event.guild_event_url is None
        assert "discord.com/events" not in event.get_event_buttons_message_content()

    def test_no_link_once_ended_if_its_guild_event_was_deleted(self, env):
        event, _ = make_created_event(env)
        event.ended = True
        assert event.guild_event_url is None
        assert "discord.com/events" not in event.get_event_buttons_message_content(end_time=at(1, 22))

    def test_link_once_ended_if_its_guild_event_was_ended(self, env):
        event, (scheduled_event,) = make_created_event(env)
        event.ended = True
        event.guild_event_completed = True
        assert event.guild_event_url == scheduled_event.url
        assert event.get_event_buttons_message_content(end_time=at(1, 22)).endswith(scheduled_event.url)

    def test_no_link_once_cancelled(self, env):
        event, _ = make_created_event(env)
        event.cancelled = True
        assert event.guild_event_url is None

    def test_link_follows_a_recreated_guild_event(self, env):
        event, _ = make_created_event(env)
        replacement = FakeScheduledEvent(at(1, 21))
        event.scheduled_events = [replacement]
        assert event.get_event_buttons_message_content().endswith(replacement.url)

    def test_reminder_links_the_guild_event(self, env):
        event, scheduled_events = make_created_event(env)
        assert event.get_reminder_message_content().endswith(f"\n{scheduled_events[0].url}")

    def test_reminder_leaves_the_image_to_the_card(self, env, monkeypatch):
        bot_user = SimpleNamespace(avatar=SimpleNamespace(url="https://example.invalid/avatar.png"))
        monkeypatch.setattr(type(env.sched.client), "user", property(lambda self: bot_user))
        event, _ = make_created_event(env, image_url="https://x/a.png")
        assert event.get_reminder_message_embed().thumbnail.url is None


class TestSlimEmbed:
    def test_leaves_out_what_the_card_shows(self, env):
        event, _ = make_created_event(env, image_url="https://x/a.png")
        # With someone else, so it doesn't get the hint for joining an event of one person
        event.participants.append(env.make_participant("b"))
        (embed,) = event.get_event_buttons_message_embeds()
        assert embed.title is None
        assert embed.thumbnail.url is None
        assert field_names(embed) == ["Duration"]

    def test_lists_occurrences_of_a_multi_event(self, env):
        event, _ = make_created_event(env, days=(1, 2))
        event.participants.append(env.make_participant("b"))
        (embed,) = event.get_event_buttons_message_embeds()
        assert field_names(embed) == ["Duration", "Multi Event", "Occurrences"]

    def test_ended_event_has_the_full_embed_if_its_guild_event_was_deleted(self, env):
        event, _ = make_created_event(env, image_url="https://x/a.png")
        event.started = True
        event.started_at = at(1, 20)
        event.ended = True
        (embed,) = event.get_event_buttons_message_embeds(end_time=at(1, 22))
        assert embed.title == event.name
        assert embed.thumbnail.url == "https://x/a.png"
        assert "Location" in field_names(embed)

    def test_ended_event_leaves_out_what_the_card_shows(self, env):
        event, _ = make_created_event(env, image_url="https://x/a.png")
        event.started = True
        event.started_at = at(1, 20)
        event.ended = True
        event.guild_event_completed = True
        (embed,) = event.get_event_buttons_message_embeds(end_time=at(1, 22))
        assert embed.title is None and embed.thumbnail.url is None
        assert "Location" not in field_names(embed)
        assert "Ended" in field_names(embed)

    def test_uncreated_event_has_the_full_embed(self, env):
        event = env.make_event([env.make_participant("a")])
        (embed,) = event.get_event_buttons_message_embeds()
        assert embed.title == event.name
        assert "Location" in field_names(embed)


class TestCreatingGuildEvents:
    def create(self, env, **kwargs):
        env.make_participant("a")
        return run(env.sched.create(event_name="Game Night", guild=env.guild, text_channel=env.text_channel,
                                    voice_channel=env.voice_channel, start_time=at(1, 20), **kwargs))

    def test_description_is_given_to_the_guild_event(self, env):
        event = self.create(env, description="  Bring snacks.  ")
        assert event.description == "Bring snacks."
        assert env.guild.created[-1].kwargs["description"] == "Bring snacks."

    @pytest.mark.parametrize("description", [None, "", "   "])
    def test_blank_description_is_left_out(self, env, description):
        event = self.create(env, description=description)
        assert event.description is None
        assert "description" not in env.guild.created[-1].kwargs

    def test_too_long_description_is_rejected(self, env):
        with pytest.raises(Exception, match="Description must be 1000 characters or fewer"):
            self.create(env, description="x" * 1001)
        assert env.sched.client.events == []

    def test_schedule_keeps_the_description(self, env):
        env.make_participant("a")
        event = run(env.sched.schedule(event_name="Game Night", guild=env.guild, text_channel=env.text_channel,
                                       voice_channel=env.voice_channel, description="Bring snacks."))
        assert event.description == "Bring snacks."


class TestEditDescription:
    def test_sets_every_guild_event(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2))
        embed = run(env.sched.edit_event(event, description="Bring snacks."))
        assert event.description == "Bring snacks."
        assert [scheduled_event.edits for scheduled_event in scheduled_events] == \
            [[{"description": "Bring snacks."}], [{"description": "Bring snacks."}]]
        assert [(field.name, field.value) for field in embed.fields] == [("Description", "Bring snacks.")]

    @pytest.mark.parametrize("clear", ["none", " None ", "NONE"])
    def test_clear_word_removes_it(self, env, clear):
        event, scheduled_events = make_created_event(env, description="Bring snacks.")
        embed = run(env.sched.edit_event(event, description=clear))
        assert event.description is None
        assert scheduled_events[0].edits == [{"description": None}]
        assert [(field.name, field.value) for field in embed.fields] == [("Description", "Removed")]

    def test_unchanged(self, env):
        event, scheduled_events = make_created_event(env, description="Bring snacks.")
        embed = run(env.sched.edit_event(event, description="Bring snacks."))
        assert field_names(embed) == ["Description (Unchanged)"]
        assert scheduled_events[0].edits == []

    def test_clearing_nothing_is_unchanged(self, env):
        event, _ = make_created_event(env)
        embed = run(env.sched.edit_event(event, description="none"))
        assert [(field.name, field.value) for field in embed.fields] == \
            [("Description (Unchanged)", "The event has no description")]

    def test_uncreated_event_uses_it_once_created(self, env):
        event = env.make_event([env.make_participant("a")])
        run(env.sched.edit_event(event, description="Bring snacks."))
        assert event.description == "Bring snacks."


class TestPersistence:
    def test_round_trip(self, env, monkeypatch):
        event, _ = make_created_event(env, description="Bring snacks.")
        env.guild.created = list(event.scheduled_events)
        assert load(env, monkeypatch, event).description == "Bring snacks."

    def test_saved_blank_when_left_out(self, env):
        event, _ = make_created_event(env)
        assert event.to_dict()["description"] == ""

    def test_data_saved_before_descriptions_loads(self, env, monkeypatch):
        event, _ = make_created_event(env)
        env.guild.created = list(event.scheduled_events)
        data = event.to_dict()
        del data["description"]
        env.sched.client.events.remove(event)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        assert run(env.sched.Event.from_dict(data)).description is None

    def test_placeholder_description_is_removed_on_load(self, env, monkeypatch):
        legacy = FakeScheduledEvent(at(1, 20), description="Bot-generated event")
        event = env.make_event([env.make_participant("a")], created=True, start_times=[at(1, 20)],
                               scheduled_events=[legacy])
        env.guild.created = [legacy]
        load(env, monkeypatch, event)
        assert legacy.edits == [{"description": None}]

    def test_own_description_is_kept_on_load(self, env, monkeypatch):
        guild_event = FakeScheduledEvent(at(1, 20), description="Bring snacks.")
        event = env.make_event([env.make_participant("a")], created=True, start_times=[at(1, 20)],
                               scheduled_events=[guild_event], description="Bring snacks.")
        env.guild.created = [guild_event]
        load(env, monkeypatch, event)
        assert guild_event.edits == []

    def test_schedule_again_keeps_it(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        run(event.cancel(schedule_again=True))
        (saved,) = env.sched.client.event_data["schedule_again_events"]
        env.sched.client.schedule_again_events.clear()
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        restored = run(env.sched.AfterButtons.from_dict(saved))
        assert restored.event.description == "Bring snacks."


class TestScheduleAgainModal:
    def submit(self, env, monkeypatch, description, start_time=""):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        calls = []

        async def fake(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(env.sched, "schedule", fake)
        monkeypatch.setattr(env.sched, "create", fake)

        async def go():
            modal = env.sched.ScheduleAgainModal(event=event, title="Schedule Again")
            assert modal.event_description.default == "Bring snacks."
            modal.event_description._value = description
            modal.event_start_time._value = start_time
            await modal.on_submit(FakeInteraction(SimpleNamespace(id=1, name="a", nick=None)))

        run(go())
        return calls

    def test_schedule_passes_the_description(self, env, monkeypatch):
        (call,) = self.submit(env, monkeypatch, "New plans.")
        assert call["description"] == "New plans."

    def test_create_passes_the_description(self, env, monkeypatch):
        (call,) = self.submit(env, monkeypatch, "", start_time="2200")
        assert call["description"] == ""


class TestPackets:
    def test_description(self, packet_env):
        event = packet_env.send(packet_env.packet(description="Bring snacks."))
        assert event.description == "Bring snacks."

    def test_left_out(self, packet_env):
        event = packet_env.send(packet_env.packet())
        assert event.description is None

    @pytest.mark.parametrize("description, match", [(5, "must be a string or null"),
                                                     ("x" * 1001, "1000 characters or fewer")])
    def test_rejected(self, packet_env, description, match):
        with pytest.raises(Exception, match=match):
            run(packet_env.env.sched.parse_packet(packet_env.env.sched.client.get_guild,
                                                  packet_env.packet(description=description), "schedule"))


class TestAttach:
    def test_takes_the_guild_event_description(self, env, attach):
        guild_event = attach.guild_event("Movie", description="Popcorn provided.")
        attach.use(str(guild_event.id))
        (event,) = [event for event in env.sched.client.events if event.name == "Movie"]
        assert event.description == "Popcorn provided."
        assert guild_event.edits == []


class TestJoinHint:
    def hint(self, embed):
        return [field.value for field in embed.fields if field.name == "Join"]

    def test_shown_while_its_just_one_person(self, env):
        event, _ = make_created_event(env)
        (embed,) = event.get_event_buttons_message_embeds()
        assert self.hint(embed) == ["Anyone in this channel can join by clicking **Interested** on the event."]

    def test_gone_once_someone_joins(self, env):
        event, _ = make_created_event(env)
        event.participants.append(env.make_participant("b"))
        assert self.hint(event.get_event_buttons_message_embeds()[0]) == []

    def test_bots_dont_count(self, env):
        event, _ = make_created_event(env)
        bot = env.make_participant("bot")
        bot.member.bot = True
        event.participants.append(bot)
        assert len(self.hint(event.get_event_buttons_message_embeds()[0])) == 1

    def test_not_on_an_ended_event(self, env):
        event, _ = make_created_event(env, started=True)
        event.guild_event_completed = True
        event.ended = True
        assert self.hint(event.get_event_buttons_message_embeds(end_time=at(1, 22))[0]) == []

    def test_not_without_the_card(self, env, monkeypatch):
        event, _ = make_created_event(env)
        monkeypatch.setattr(env.sched.Event, "guild_event_url", property(lambda self: None))
        assert self.hint(event.get_event_buttons_message_embeds()[0]) == []
