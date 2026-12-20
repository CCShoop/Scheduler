'''Each event has a thread in its text channel that its messages are sent in, instead of pinned messages in the channel.'''

from types import SimpleNamespace

import pytest
from discord import ChannelType, Embed, HTTPException

import scheduler
from fakes import FakeTextChannel, FakeThread, at, noop, run, sent_text
from test_attach import attach  # noqa: F401  (fixture)
from test_lifecycle import FakeInteraction, FakeMessage, make_created_event

# The env fixture stubs these out, keep the real ones for tests that check message sends
REAL_UPDATE_AVAILABILITY_MESSAGE = scheduler.Event.update_availability_message
REAL_UPDATE_EVENT_BUTTONS_MESSAGE = scheduler.Event.update_event_buttons_message


@pytest.fixture
def real_messages(env, monkeypatch):
    monkeypatch.setattr(env.sched.Event, "update_availability_message", REAL_UPDATE_AVAILABILITY_MESSAGE)
    monkeypatch.setattr(env.sched.Event, "update_event_buttons_message", REAL_UPDATE_EVENT_BUTTONS_MESSAGE)


def thread_of(env, event):
    return env.guild.threads[event.thread_id]


class TestStartingTheThread:
    def test_availability_message_starts_it_and_goes_in_it(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        (thread,) = env.text_channel.threads
        assert event.thread_id == thread.id
        assert thread.name == f"Event: {event.name}"
        assert thread.type == ChannelType.public_thread
        assert thread.auto_archive_duration == env.sched.THREAD_AUTO_ARCHIVE_MINUTES
        assert event.availability_message.channel is thread
        assert env.text_channel.sent == [] and len(thread.sent) == 1

    def test_messages_arent_pinned(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert not event.availability_message.pinned

    def test_event_buttons_message_starts_it_and_goes_in_it(self, env, real_messages):
        event, _ = make_created_event(env)
        event.event_buttons = None
        run(event.update_event_buttons_message())
        (thread,) = env.text_channel.threads
        assert event.event_buttons_message.channel is thread
        assert not event.event_buttons_message.pinned

    def test_one_thread_for_the_whole_event(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        # Resent every day, which sends a new message
        event.availability_message = None
        run(event.update_availability_message())
        (thread,) = env.text_channel.threads
        assert len(thread.sent) == 2

    def test_edits_dont_start_one(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        event.availability_message = FakeMessage()
        event.availability_message.flags = SimpleNamespace(components_v2=True)
        run(event.update_availability_message())
        assert env.text_channel.threads == [] and event.thread_id is None

    def test_long_names_are_cut_to_discords_limit(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        event.name = "x" * 150
        run(event.ensure_thread())
        assert thread_of(env, event).name == "Event: " + "x" * 93

    def test_without_the_permission_messages_go_in_the_channel(self, env, real_messages):
        env.text_channel.bot_can_create_threads = False
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert event.thread_id is None
        assert event.availability_message.channel is env.text_channel

    def test_failing_to_start_it_sends_the_message_in_the_channel(self, env, real_messages):
        env.text_channel.create_thread_error = RuntimeError("Discord is down")
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert event.thread_id is None
        assert len(env.text_channel.sent) == 1

    def test_a_vanished_thread_is_replaced(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        old_thread = thread_of(env, event)
        old_thread.deleted = True
        run(event.update_availability_message())
        assert event.availability_message.channel is not old_thread
        assert event.availability_message.channel in env.text_channel.threads


class TestMessagesInTheThread:
    def test_cancellation_goes_in_it(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        assert len(thread_of(env, event).sent) == 1 and env.text_channel.sent == []

    def test_occurrence_cancellation_goes_in_it(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2))
        run(event.ensure_thread())
        run(event.cancel_occurrences([scheduled_events[1]], reason="nope", canceller="a"))
        assert "## Occurrence Cancelled\n" in sent_text(thread_of(env, event).sent[0])

    @pytest.fixture
    def reminder_embed(self, env, monkeypatch):
        # Its footer uses the bot's avatar, which there isn't one of in tests
        monkeypatch.setattr(env.sched.Event, "get_reminder_message_embed", lambda self: Embed())

    def test_reminder_replies_to_the_event_buttons_message_in_it(self, env, reminder_embed):
        event, _ = make_created_event(env, participants=[env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        event.event_buttons_message = run(thread.send(content="event"))
        run(event.send_reminder_message())
        assert thread.sent[-1]["reference"] is event.event_buttons_message

    def test_reminder_doesnt_reply_to_an_event_buttons_message_sent_before_threads(self, env, reminder_embed):
        event, _ = make_created_event(env, participants=[env.make_participant("a")])
        event.event_buttons_message = run(env.text_channel.send(content="event"))
        run(event.ensure_thread())
        run(event.send_reminder_message())
        assert thread_of(env, event).sent[-1]["reference"] is None

    def test_sending_reopens_a_thread_archived_for_inactivity(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        run(event.update_availability_message())
        assert thread.edits == [{"archived": False}]
        assert event.availability_message.channel is thread

    def test_failing_to_reopen_it_is_only_logged(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        thread.edit_error = RuntimeError("Missing Permissions")
        assert run(event.get_message_channel()) is thread


def archived_thread_error():
    response = SimpleNamespace(status=400, reason="Bad Request")
    return HTTPException(response, {"code": scheduler.ARCHIVED_THREAD_ERROR_CODE, "message": "Thread is archived"})


class ArchivedMessage(FakeMessage):
    """Refuses its first edit like a message in a thread Discord archived for inactivity."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    async def edit(self, **kwargs):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return await super().edit(**kwargs)


class TestEditingInAnArchivedThread:
    def test_reopens_it_and_edits_again(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        message = ArchivedMessage(archived_thread_error())
        assert run(event.edit_message(message, content="x")) is message
        assert message.edits == [{"content": "x"}] and not thread.archived

    def test_other_errors_are_raised(self, env):
        event = env.make_event([env.make_participant("a")])
        response = SimpleNamespace(status=403, reason="Forbidden")
        message = ArchivedMessage(HTTPException(response, {"code": 50013, "message": "Missing Permissions"}))
        with pytest.raises(HTTPException):
            run(event.edit_message(message, content="x"))

    def test_without_a_thread_it_edits_again(self, env):
        event = env.make_event([env.make_participant("a")])
        message = ArchivedMessage(archived_thread_error())
        run(event.edit_message(message, content="x"))
        assert message.edits == [{"content": "x"}]


class TestArchivingTheThread:
    def test_archived_when_the_last_occurrence_ends(self, env):
        event, _ = make_created_event(env, started=True)
        run(event.ensure_thread())
        run(event.end())
        assert thread_of(env, event).archived

    def test_kept_open_between_occurrences(self, env):
        event, _ = make_created_event(env, days=(1, 2), started=True)
        run(event.ensure_thread())
        run(event.end())
        assert not thread_of(env, event).archived

    def test_archived_when_cancelled(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a"))
        assert thread_of(env, event).archived

    def test_archived_when_discarded(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.discard(reason="gone"))
        assert thread_of(env, event).archived

    def test_already_archived_thread_is_left_alone(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        run(event.archive_thread())
        assert thread.edits == []

    def test_deleted_thread_is_forgotten(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread_of(env, event).deleted = True
        run(event.archive_thread())
        assert event.thread_id is None

    def test_failing_to_archive_it_still_removes_the_event(self, env):
        event, _ = make_created_event(env, started=True)
        run(event.ensure_thread())
        thread_of(env, event).edit_error = RuntimeError("Missing Permissions")
        run(event.end())
        assert event not in env.sched.client.events

    def test_failing_to_get_it_still_removes_the_event(self, env, monkeypatch):
        event, _ = make_created_event(env, started=True)
        event.thread_id = 12345

        async def fetch_channel(channel_id):
            raise RuntimeError("Discord is down")

        monkeypatch.setattr(env.guild, "fetch_channel", fetch_channel)
        run(event.end())
        assert event not in env.sched.client.events
        # It may still exist, so it isn't forgotten
        assert event.thread_id == 12345


class TestRenaming:
    def test_rename_renames_it(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(env.sched.edit_event(event, name="Renamed"))
        assert thread_of(env, event).name == "Event: Renamed"

    def test_rename_reopens_a_thread_archived_for_inactivity(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        run(env.sched.edit_event(event, name="Renamed"))
        assert thread.name == "Event: Renamed" and not thread.archived

    def test_rename_without_a_thread(self, env):
        event, _ = make_created_event(env)
        run(env.sched.edit_event(event, name="Renamed"))
        assert event.thread_id is None

    def test_failing_to_rename_it_blocks_the_edit(self, env):
        event, (scheduled_event,) = make_created_event(env)
        old_name = event.name
        run(event.ensure_thread())
        thread_of(env, event).edit_error = RuntimeError("Missing Permissions")
        with pytest.raises(Exception, match=r"the event's thread couldn't be renamed \(Missing Permissions\)"):
            run(env.sched.edit_event(event, name="Renamed"))
        assert event.name == old_name
        assert scheduled_event.edits == []

    def test_rename_limit_blocks_the_edit_without_waiting_it_out(self, env, monkeypatch):
        event, _ = make_created_event(env)
        old_name = event.name
        run(event.ensure_thread())
        thread = thread_of(env, event)
        monkeypatch.setattr(env.sched, "THREAD_RENAME_TIMEOUT_SECONDS", 0.01)

        async def rate_limited(**kwargs):
            # Like discord.py waiting out Discord's rename limit
            await env.sched.asyncio.sleep(60)

        monkeypatch.setattr(thread, "edit", rate_limited)
        with pytest.raises(Exception, match="only allows renaming it twice every 10 minutes"):
            run(env.sched.edit_event(event, name="Renamed"))
        assert event.name == old_name

    def test_the_edit_command_reports_it(self, env):
        a = env.make_participant("a")
        event = env.make_event([a])
        run(event.ensure_thread())
        thread_of(env, event).edit_error = RuntimeError("Missing Permissions")
        interaction = FakeInteraction(a.member)
        interaction.guild, interaction.channel = env.guild, env.text_channel
        run(env.sched.edit_command.callback(interaction, name="Renamed"))
        assert interaction.followups == [{"content": "Error editing event: the event's thread couldn't be renamed (Missing Permissions)",
                                          "ephemeral": True}]

    def test_failing_to_rename_it_otherwise_is_only_logged(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.name = "Old name"
        thread.edit_error = RuntimeError("Missing Permissions")
        # Renamed when the next message is sent, such as for a thread from before names were marked
        assert run(event.get_message_channel()) is thread


class TestThreadName:
    def test_marked_as_the_events(self, env):
        assert env.sched.get_thread_name("Game Night") == "Event: Game Night"

    def test_cut_to_discords_limit(self, env):
        assert len(env.sched.get_thread_name("x" * 150)) == 100

    def test_a_thread_from_before_names_were_marked_is_renamed_once(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.name = event.name
        run(event.get_message_channel())
        run(event.get_message_channel())
        assert [edit["name"] for edit in thread.edits if "name" in edit] == [f"Event: {event.name}"]


class TestDeletedThread:
    def test_deleting_it_unlinks_it(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread_id = event.thread_id
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": thread_id})()))
        assert event.thread_id is None
        assert env.update_messages_calls == [event]

    def test_its_messages_are_forgotten_so_they_are_sent_again(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        event.availability_message = run(thread.send(content="availability"))
        event.event_buttons_message = run(thread.send(content="event"))
        event.reminder_message = run(thread.send(content="reminder"))
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": thread.id})()))
        assert (event.availability_message, event.event_buttons_message, event.reminder_message) == (None, None, None)

    def test_messages_elsewhere_are_kept(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        messages = [run(env.text_channel.send(content=content)) for content in ("availability", "event", "reminder")]
        event.availability_message, event.event_buttons_message, event.reminder_message = messages
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": event.thread_id})()))
        assert [event.availability_message, event.event_buttons_message, event.reminder_message] == messages

    def test_schedule_again_buttons_in_it_are_forgotten(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        assert after_buttons.message.channel is thread
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": thread.id})()))
        assert env.sched.client.schedule_again_events == []

    def test_schedule_again_buttons_elsewhere_are_kept(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        after_buttons.message = FakeMessage()
        after_buttons.message.channel = env.text_channel
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": event.thread_id})()))
        assert env.sched.client.schedule_again_events == [after_buttons]

    def test_other_threads_are_ignored(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread_id = event.thread_id
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": thread_id + 1})()))
        assert event.thread_id == thread_id


class TestAttachingToAnotherChannel:
    def test_moving_the_event_starts_a_new_thread(self, env, attach):
        existing = env.make_event([env.make_participant("a")])
        existing.add_user_as_participant(attach.user)
        run(existing.ensure_thread())
        old_thread = thread_of(env, existing)
        other_channel = FakeTextChannel(channel_id=7, guild=env.guild)
        other_channel.members = list(env.text_channel.members)
        env.guild.channels[other_channel.id] = other_channel
        guild_event = attach.guild_event(existing.name)
        interaction = FakeInteraction(attach.user)
        interaction.guild, interaction.channel = env.guild, other_channel
        interaction.delete_original_response = noop
        run(env.sched.attach_command.callback(interaction, str(guild_event.id)))
        assert old_thread.archived
        assert existing.thread_id is None
        assert existing.text_channel is other_channel

    def test_same_channel_keeps_the_thread(self, env, attach):
        existing = env.make_event([env.make_participant("a")])
        existing.add_user_as_participant(attach.user)
        run(existing.ensure_thread())
        thread_id = existing.thread_id
        attach.use(str(attach.guild_event(existing.name).id))
        assert existing.thread_id == thread_id
        assert not env.guild.threads[thread_id].archived


class TestPersistence:
    def load(self, env, monkeypatch, data):
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        return run(env.sched.Event.from_dict(data))

    def saved(self, env):
        event, scheduled_events = make_created_event(env)
        env.guild.created.extend(scheduled_events)
        run(event.ensure_thread())
        data = event.to_dict()
        env.sched.client.events.remove(event)
        return event, data

    def test_round_trip(self, env, monkeypatch):
        event, data = self.saved(env)
        assert self.load(env, monkeypatch, data).thread_id == event.thread_id

    @pytest.mark.parametrize("value", ["missing", "5", None])
    def test_missing_or_invalid_is_none(self, env, monkeypatch, value):
        _, data = self.saved(env)
        if value == "missing":
            del data["thread_id"]
        else:
            data["thread_id"] = value
        assert self.load(env, monkeypatch, data).thread_id is None


class TestLegacyPins:
    def test_schedule_again_message_pinned_by_an_older_version_is_unpinned(self, env):
        event, _ = make_created_event(env)
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        message = FakeMessage()
        message.pinned = True
        after_buttons.message = message
        run(after_buttons.remove())
        assert message.unpinned

    def test_unpinning_failure_is_only_logged(self, env):
        message = FakeMessage()
        message.pinned = True
        message.id = 1

        async def unpin():
            raise RuntimeError("Missing Permissions")

        message.unpin = unpin
        run(env.sched.unpin_legacy_message(message))


class TestScheduleAgainKeepsItOpen:
    def test_open_while_schedule_again_can_be_pressed(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        assert not thread_of(env, event).archived

    def test_archived_once_the_buttons_are_gone(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        run(after_buttons.remove())
        assert thread_of(env, event).archived

    def test_restored_buttons_remember_it(self, env, monkeypatch):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        data = after_buttons.to_dict()
        env.sched.client.schedule_again_events.remove(after_buttons)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        env.guild.channels[env.text_channel.id] = env.text_channel
        restored = run(env.sched.AfterButtons.from_dict(data))
        assert restored.event.thread_id == event.thread_id
        assert restored.message is after_buttons.message


class TestFetchingSavedMessages:
    def test_from_the_thread(self, env):
        thread = run(env.text_channel.create_thread(name="t"))
        message = run(thread.send(content="x"))
        assert run(env.sched.fetch_event_message(env.guild, env.text_channel, thread.id, message.id)) is message

    def test_from_the_channel_when_sent_before_threads(self, env):
        thread = run(env.text_channel.create_thread(name="t"))
        message = run(env.text_channel.send(content="x"))
        assert run(env.sched.fetch_event_message(env.guild, env.text_channel, thread.id, message.id)) is message

    def test_from_the_channel_when_the_thread_is_gone(self, env):
        thread = run(env.text_channel.create_thread(name="t"))
        thread.deleted = True
        message = run(env.text_channel.send(content="x"))
        assert run(env.sched.fetch_event_message(env.guild, env.text_channel, thread.id, message.id)) is message

    def test_from_an_archived_thread(self, env):
        thread = run(env.text_channel.create_thread(name="t"))
        message = run(thread.send(content="x"))
        thread.archived = True
        assert run(env.sched.fetch_event_message(env.guild, env.text_channel, thread.id, message.id)) is message

    @pytest.mark.parametrize("thread_id", [None, "5"])
    def test_without_a_thread(self, env, thread_id):
        message = run(env.text_channel.send(content="x"))
        assert run(env.sched.fetch_event_message(env.guild, env.text_channel, thread_id, message.id)) is message

    def test_restarting_finds_the_event_messages_in_the_thread(self, env, monkeypatch):
        event, scheduled_events = make_created_event(env)
        env.guild.created.extend(scheduled_events)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        event.event_buttons_message = run(thread.send(content="event"))
        event.reminder_message = run(thread.send(content="reminder"))
        data = event.to_dict()
        env.sched.client.events.remove(event)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        loaded = run(env.sched.Event.from_dict(data))
        assert loaded.event_buttons_message is event.event_buttons_message
        assert loaded.reminder_message is event.reminder_message


class TestCommandsInTheThread:
    def test_get_text_channel_maps_a_thread_to_its_channel(self, env):
        thread = FakeThread(env.text_channel, "t")
        assert env.sched.get_text_channel(thread) is env.text_channel
        assert env.sched.get_text_channel(env.text_channel) is env.text_channel

    def test_a_thread_without_a_known_channel_is_kept(self, env):
        thread = FakeThread(None, "t")
        assert env.sched.get_text_channel(thread) is thread

    def test_edit_in_the_events_thread_edits_it(self, env):
        a = env.make_participant("a")
        event = env.make_event([a])
        interaction = FakeInteraction(a.member)
        interaction.guild, interaction.channel = env.guild, FakeThread(env.text_channel, event.name)
        run(env.sched.edit_command.callback(interaction, duration=90))
        assert env.update_messages_calls == [event]


class TestScheduleAgainReusesIt:
    def schedule_again(self, env, monkeypatch, name=None, start_time=""):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        calls = []

        async def fake(**kwargs):
            calls.append(kwargs)
            new_event = env.make_event(list(event.participants))
            new_event.name = kwargs["event_name"]
            new_event.thread_id = kwargs["thread_id"]
            return new_event

        monkeypatch.setattr(env.sched, "schedule", fake)
        monkeypatch.setattr(env.sched, "create", fake)
        monkeypatch.setattr(env.sched, "parse_start_time", lambda text: at(2, 20))

        async def submit():
            # Modals need a running event loop
            modal = env.sched.ScheduleAgainModal(event=event, after_buttons=after_buttons, title="Schedule Event Again")
            modal.event_name._value = name or event.name
            modal.event_duration._value = "60"
            modal.event_start_time._value = start_time
            await modal.on_submit(FakeInteraction(event.participants[0].member))

        run(submit())
        return event, thread, calls

    @pytest.mark.parametrize("start_time", ["", "tomorrow 8pm"])
    def test_new_event_gets_the_thread(self, env, monkeypatch, start_time):
        event, thread, calls = self.schedule_again(env, monkeypatch, start_time=start_time)
        assert calls[0]["thread_id"] == thread.id

    def test_removing_the_buttons_leaves_it_open_for_the_new_event(self, env, monkeypatch):
        _, thread, _ = self.schedule_again(env, monkeypatch)
        assert env.sched.client.schedule_again_events == []
        assert not thread.archived

    def test_a_new_name_renames_it_on_the_next_message(self, env, monkeypatch):
        _, thread, _ = self.schedule_again(env, monkeypatch, name="Renamed")
        (new_event,) = [event for event in env.sched.client.events if event.name == "Renamed"]
        assert run(new_event.get_message_channel()) is thread
        assert thread.name == "Event: Renamed"

    def test_a_reopened_thread_with_the_same_name_isnt_renamed(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        run(event.get_message_channel())
        assert thread.edits == [{"archived": False}]


class TestAddingParticipants:
    def make(self, env, *names):
        participants = [env.make_participant(name) for name in names or ("a", "b")]
        return env.make_event(participants), participants

    def test_added_when_the_thread_is_used(self, env):
        event, participants = self.make(env)
        thread = run(event.get_message_channel())
        assert thread.added_users == [participant.member for participant in participants]
        assert event.thread_member_ids == {participant.member.id for participant in participants}

    def test_each_is_added_once_so_people_who_leave_stay_out(self, env):
        event, participants = self.make(env)
        run(event.get_message_channel())
        thread = run(event.get_message_channel())
        assert len(thread.added_users) == 2

    def test_unsubscribed_participants_are_added_only_once_they_resubscribe(self, env):
        event, (a, b) = self.make(env)
        b.subscribed = False
        thread = run(event.get_message_channel())
        assert thread.added_users == [a.member]
        assert event.thread_member_ids == {a.member.id}
        b.subscribed = True
        run(event.get_message_channel())
        assert thread.added_users == [a.member, b.member]

    def test_people_who_join_later_are_added(self, env):
        event, _ = self.make(env, "a")
        thread = run(event.get_message_channel())
        late = env.make_participant("late")
        event.participants.append(late)
        run(event.get_message_channel())
        assert thread.added_users[-1] is late.member

    def test_bots_arent_added(self, env):
        event, (a, bot) = self.make(env)
        bot.member.bot = True
        thread = run(event.get_message_channel())
        assert thread.added_users == [a.member]

    def test_failures_are_logged_and_not_retried(self, env, caplog):
        event, participants = self.make(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.add_user_error = HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        run(event.get_message_channel())
        assert "Failed to add a to its thread" in caplog.text
        thread.add_user_error = None
        run(event.get_message_channel())
        assert thread.added_users == []

    def test_a_new_thread_gets_everyone_again(self, env):
        event, participants = self.make(env, "a")
        old_thread = run(event.get_message_channel())
        old_thread.deleted = True
        new_thread = run(event.get_message_channel())
        assert new_thread is not old_thread
        assert new_thread.added_users == [participants[0].member]

    def test_no_thread_no_adding(self, env):
        event, _ = self.make(env, "a")
        env.text_channel.bot_can_create_threads = False
        assert run(event.get_message_channel()) is env.text_channel
        assert event.thread_member_ids == set()

    def test_saved(self, env, monkeypatch):
        event, data = TestPersistence().saved(env)
        run(event.get_message_channel())
        data = event.to_dict()
        assert TestPersistence().load(env, monkeypatch, data).thread_member_ids == event.thread_member_ids != set()

    @pytest.mark.parametrize("value", ["missing", "5", None, [1, "2", 3]])
    def test_missing_or_invalid_saved_ids(self, value):
        data = {} if value == "missing" else {"thread_member_ids": value}
        expected = {1, 3} if isinstance(value, list) else set()
        assert scheduler.get_saved_thread_member_ids(data) == expected

    def test_restored_schedule_again_buttons_keep_them(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")])
        run(event.get_message_channel())
        run(event.cancel(schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        restored = run(env.sched.AfterButtons.from_dict(after_buttons.to_dict()))
        assert restored.event.thread_member_ids == event.thread_member_ids != set()

    @pytest.mark.parametrize("start_time", ["", "tomorrow 8pm"])
    def test_scheduling_again_keeps_them(self, env, monkeypatch, start_time):
        test = TestScheduleAgainReusesIt()
        event, _, calls = test.schedule_again(env, monkeypatch, start_time=start_time)
        assert calls[0]["thread_member_ids"] == event.thread_member_ids
