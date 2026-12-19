'''Each event has a discussion thread in its text channel, linked from its messages, instead of pinned messages.'''

import pytest
from discord import ChannelType

import scheduler
from fakes import FakeTextChannel, noop, run
from test_attach import attach  # noqa: F401  (fixture)
from test_lifecycle import FakeInteraction, FakeMessage, make_created_event

# The env fixture stubs these out, keep the real ones for tests that check message sends
REAL_UPDATE_AVAILABILITY_MESSAGE = scheduler.Event.update_availability_message
REAL_UPDATE_EVENT_BUTTONS_MESSAGE = scheduler.Event.update_event_buttons_message


@pytest.fixture
def real_messages(env, monkeypatch):
    monkeypatch.setattr(env.sched.Event, "update_availability_message", REAL_UPDATE_AVAILABILITY_MESSAGE)
    monkeypatch.setattr(env.sched.Event, "update_event_buttons_message", REAL_UPDATE_EVENT_BUTTONS_MESSAGE)


def discussion_field(message_kwargs):
    fields = [field for field in message_kwargs["embeds"][0].fields if field.name == "Discussion"]
    return fields[0].value if fields else None


def thread_of(env, event):
    return env.guild.threads[event.thread_id]


class TestStartingTheThread:
    def test_availability_message_starts_and_links_it(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        (thread,) = env.text_channel.threads
        assert event.thread_id == thread.id
        assert thread.name == event.name
        assert thread.type == ChannelType.public_thread
        assert thread.auto_archive_duration == env.sched.THREAD_AUTO_ARCHIVE_MINUTES
        assert discussion_field(env.text_channel.sent[0]) == f"<#{thread.id}>"

    def test_messages_arent_pinned(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert not event.availability_message.pinned

    def test_event_buttons_message_starts_and_links_it(self, env, real_messages):
        event, _ = make_created_event(env)
        event.event_buttons = None
        run(event.update_event_buttons_message())
        (thread,) = env.text_channel.threads
        assert discussion_field(env.text_channel.sent[0]) == f"<#{thread.id}>"
        assert not event.event_buttons_message.pinned

    def test_one_thread_for_the_whole_event(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        # Resent every day, which sends a new message
        event.availability_message = None
        run(event.update_availability_message())
        assert len(env.text_channel.threads) == 1
        assert discussion_field(env.text_channel.sent[1]) == f"<#{event.thread_id}>"

    def test_edits_dont_start_one(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        event.availability_message = FakeMessage()
        run(event.update_availability_message())
        assert env.text_channel.threads == [] and event.thread_id is None

    def test_long_names_are_cut_to_discords_limit(self, env, real_messages):
        event = env.make_event([env.make_participant("a")])
        event.name = "x" * 150
        run(event.ensure_thread())
        assert thread_of(env, event).name == "x" * 100

    def test_not_started_without_the_permission(self, env, real_messages):
        env.text_channel.bot_can_create_threads = False
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert event.thread_id is None
        assert discussion_field(env.text_channel.sent[0]) is None

    def test_failing_to_start_it_still_sends_the_message(self, env, real_messages):
        env.text_channel.create_thread_error = RuntimeError("Discord is down")
        event = env.make_event([env.make_participant("a")])
        run(event.update_availability_message())
        assert event.thread_id is None
        assert len(env.text_channel.sent) == 1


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
        assert thread_of(env, event).name == "Renamed"

    def test_rename_reopens_a_thread_archived_for_inactivity(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread = thread_of(env, event)
        thread.archived = True
        run(env.sched.edit_event(event, name="Renamed"))
        assert thread.name == "Renamed" and not thread.archived

    def test_rename_without_a_thread(self, env):
        event, _ = make_created_event(env)
        run(env.sched.edit_event(event, name="Renamed"))
        assert event.thread_id is None

    def test_failing_to_rename_it_is_only_logged(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread_of(env, event).edit_error = RuntimeError("Missing Permissions")
        run(env.sched.edit_event(event, name="Renamed"))
        assert event.name == "Renamed"


class TestDeletedThread:
    def test_deleting_it_unlinks_it(self, env):
        event, _ = make_created_event(env)
        run(event.ensure_thread())
        thread_id = event.thread_id
        run(env.sched.on_raw_thread_delete(type("Payload", (), {"thread_id": thread_id})()))
        assert event.thread_id is None
        assert env.update_messages_calls == [event]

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
