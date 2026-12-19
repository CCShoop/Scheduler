'''Ending an occurrence ends its guild event in Discord, so the ended message keeps showing its card.'''

from discord import EventStatus

from fakes import FakeScheduledEvent, at, noop, run
from test_attach import attach, bot_event  # noqa: F401  (fixture)
from test_lifecycle import FakeMessage, make_created_event


def started_event(env, days=(1,)):
    """A started event whose guild events are the guild's copies, with the first one active in Discord."""
    event, scheduled_events = make_created_event(env, days=days, started=True)
    env.guild.created.extend(scheduled_events)
    scheduled_events[0].status = EventStatus.active
    event.started_at = at(1, 20)
    event.event_buttons_message = FakeMessage()
    return event, scheduled_events


class TestEndingGuildEvent:
    def test_ends_the_guild_event_instead_of_deleting_it(self, env):
        event, (scheduled_event,) = started_event(env)
        message = event.event_buttons_message
        run(event.end())
        assert scheduled_event.status == EventStatus.ended and not scheduled_event.deleted
        (edit,) = message.edits
        assert edit["content"].endswith(scheduled_event.url)
        # The card shows the name, image, and location
        assert edit["embeds"][0].title is None

    def test_uses_the_guilds_copy_which_knows_it_started(self, env):
        # discord.py's copy returned on creation still says scheduled after the guild event starts
        event, (returned,) = make_created_event(env, started=True)
        guild_copy = FakeScheduledEvent(returned.start_time, status=EventStatus.active)
        guild_copy.id = returned.id
        env.guild.created.append(guild_copy)
        assert run(event.complete_guild_event(returned, reason="done"))
        assert guild_copy.status == EventStatus.ended
        assert not returned.deleted and not guild_copy.deleted

    def test_guild_event_already_ended_in_discord_is_kept(self, env):
        event, (scheduled_event,) = started_event(env)
        scheduled_event.status = EventStatus.ended
        assert run(event.complete_guild_event(scheduled_event, reason="done"))
        assert not scheduled_event.deleted

    def test_guild_event_ended_by_closing_its_stage_is_kept(self, env, monkeypatch):
        # Discord ends a stage's guild event when the stage closes, possibly before saying so
        event, (scheduled_event,) = started_event(env)

        async def end(reason=None):
            scheduled_event.status = EventStatus.ended
            raise RuntimeError("Cannot update a completed event")

        scheduled_event.end = end
        assert run(event.complete_guild_event(scheduled_event, reason="done"))
        assert not scheduled_event.deleted

    def test_deleted_when_it_cant_be_ended(self, env):
        event, (scheduled_event,) = started_event(env)
        message = event.event_buttons_message

        async def end(reason=None):
            raise RuntimeError("Discord is down")

        scheduled_event.end = end
        run(event.end())
        assert scheduled_event.deleted
        # A deleted guild event's link shows nothing, so the full embed is kept
        assert "discord.com/events" not in message.edits[0]["content"]
        assert message.edits[0]["embeds"][0].title == event.name

    def test_deleted_when_its_status_cant_be_checked_after_failing(self, env, monkeypatch):
        event, (scheduled_event,) = started_event(env)

        async def end(reason=None):
            raise RuntimeError("Discord is down")

        async def fetch_scheduled_event(scheduled_event_id):
            raise RuntimeError("Discord is down")

        scheduled_event.end = end
        monkeypatch.setattr(env.guild, "fetch_scheduled_event", fetch_scheduled_event, raising=False)
        assert not run(event.complete_guild_event(scheduled_event, reason="done"))
        assert scheduled_event.deleted

    def test_guild_event_that_never_started_in_discord_is_deleted(self, env):
        # Discord can only end an active guild event
        event, (scheduled_event,) = started_event(env)
        scheduled_event.status = EventStatus.scheduled
        assert not run(event.complete_guild_event(scheduled_event, reason="done"))
        assert scheduled_event.deleted

    def test_error_ending_it_still_ends_the_event(self, env, monkeypatch):
        event, _ = started_event(env)
        message = event.event_buttons_message

        async def complete_guild_event(self, scheduled_event, reason):
            raise RuntimeError("boom")

        monkeypatch.setattr(env.sched.Event, "complete_guild_event", complete_guild_event)
        run(event.end())
        assert event not in env.sched.client.events
        assert "discord.com/events" not in message.edits[0]["content"]

    def test_next_occurrence_starts_fresh(self, env):
        event, (first, second) = started_event(env, days=(1, 2))
        run(event.end())
        assert first.status == EventStatus.ended and not first.deleted
        assert second.status == EventStatus.scheduled
        assert event.scheduled_events == [second]
        assert not event.guild_event_completed
        assert event.guild_event_url == second.url

    def test_update_doesnt_end_it_again_while_ending(self, env, monkeypatch):
        # The bot's own ending reaches the guild's copy while end() is still running
        event, (scheduled_event,) = started_event(env)
        scheduled_event.status = EventStatus.ended
        event.ended = True
        ends = []

        async def end(self, reason=None, forget=False):
            ends.append(reason)

        monkeypatch.setattr(env.sched.Event, "end", end)
        monkeypatch.setattr(env.sched.Event, "end_if_participants_leave_vc", noop)
        run(event.update())
        assert ends == []


class TestAttachSkipsEndedGuildEvents:
    def test_autocomplete_leaves_out_ended_and_cancelled_events(self, env, attach):
        open_event = attach.guild_event("Movie")
        attach.guild_event("Movie", status=EventStatus.ended)
        attach.guild_event("Movie", status=EventStatus.cancelled)
        assert [choice.value for choice in attach.suggest()] == [str(open_event.id)]

    def test_refuses_a_typed_ended_event(self, env, attach):
        ended = attach.guild_event("Movie", status=EventStatus.ended)
        interaction = attach.use(str(ended.id))
        assert "Pick an event" in interaction.responses[0][1]["content"]
        assert env.sched.client.events == []

    def test_ended_events_arent_added_as_occurrences(self, env, attach):
        guild_event = attach.guild_event("Movie", start=at(2, 20))
        attach.guild_event("Movie", start=at(1, 20), status=EventStatus.ended)
        attach.use(str(guild_event.id))
        assert bot_event(env, "Movie").scheduled_events == [guild_event]
