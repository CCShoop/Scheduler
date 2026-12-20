'''A running event's name is shown as its voice channel's status.'''

from discord import EventStatus

import pytest

from fakes import FakeVoiceChannel, run
from test_lifecycle import fake_event_buttons, make_created_event
from test_stage_channels import add_stage_channel, make_stage_event


def started(env, days=(1,), **kwargs):
    event, scheduled_events = make_created_event(env, days=days, **kwargs)
    env.guild.created.extend(scheduled_events)
    run(event.start())
    assert event.started
    return event, scheduled_events


def add_voice_channel(env, channel_id=3, name="Other"):
    channel = FakeVoiceChannel(channel_id, name)
    env.guild.channels[channel.id] = channel
    env.guild.voice_channels.append(channel)
    return channel


class TestSettingTheStatus:
    def test_start_sets_the_status_to_the_event_name(self, env):
        event, _ = started(env)
        assert env.voice_channel.status == event.name
        assert event.voice_status_channel_id == env.voice_channel.id

    def test_not_set_without_the_permission(self, env):
        env.voice_channel.bot_can_set_status = False
        event, _ = started(env)
        assert env.voice_channel.status_edits == []
        assert event.voice_status_channel_id is None

    def test_failing_to_set_it_doesnt_stop_the_start(self, env):
        env.voice_channel.edit_error = RuntimeError("Missing Permissions")
        event, _ = started(env)
        assert event.voice_status_channel_id is None

    def test_not_set_for_stages(self, env):
        # Stages show the event as their topic
        stage_channel = add_stage_channel(env)
        event, _ = make_stage_event(env, stage_channel)
        run(event.start())
        assert event.started and event.voice_status_channel_id is None

    def test_not_set_for_typed_locations(self, env):
        event, _ = started(env, voice_channel=None, location="The Park")
        assert env.voice_channel.status_edits == []
        assert event.voice_status_channel_id is None


class TestClearingTheStatus:
    def test_end_clears_it(self, env):
        event, _ = started(env)
        run(event.end())
        assert env.voice_channel.status_edits == [event.name, None]
        assert event.voice_status_channel_id is None

    def test_next_occurrence_sets_it_again(self, env):
        event, (first, second) = started(env, days=(1, 2))
        run(event.end())
        event.event_buttons = fake_event_buttons()
        run(event.start())
        assert env.voice_channel.status_edits == [event.name, None, event.name]

    def test_cancel_while_running_clears_it(self, env):
        event, _ = started(env)
        run(event.cancel(reason="nope", canceller="a"))
        assert env.voice_channel.status is None
        assert event.voice_status_channel_id is None

    def test_discard_clears_it(self, env):
        event, _ = started(env)
        run(event.discard(reason="gone"))
        assert env.voice_channel.status is None

    def test_status_it_didnt_set_is_left_alone(self, env):
        env.voice_channel.bot_can_set_status = False
        event, _ = started(env)
        env.voice_channel.bot_can_set_status = True
        run(event.end())
        assert env.voice_channel.status_edits == []

    def test_deleted_channel_is_skipped(self, env):
        event, _ = started(env)
        del env.guild.channels[env.voice_channel.id]
        run(event.clear_voice_channel_status("done"))
        assert env.voice_channel.status_edits == [event.name]
        assert event.voice_status_channel_id is None

    def test_failing_to_clear_it_is_only_logged(self, env):
        event, _ = started(env)
        env.voice_channel.edit_error = RuntimeError("Discord is down")
        run(event.end())
        assert event.voice_status_channel_id is None
        assert event not in env.sched.client.events


class TestEditingARunningEvent:
    def test_rename_updates_it(self, env):
        event, _ = started(env)
        run(env.sched.edit_event(event, name="Renamed"))
        assert env.voice_channel.status == "Renamed"

    def test_rename_before_it_starts_doesnt_set_it(self, env):
        event, _ = make_created_event(env)
        run(env.sched.edit_event(event, name="Renamed"))
        assert env.voice_channel.status_edits == []

    def test_move_to_another_voice_channel_moves_it(self, env):
        event, _ = started(env)
        other = add_voice_channel(env)
        run(env.sched.edit_event(event, voice_channel=other))
        assert env.voice_channel.status is None
        assert other.status == event.name
        assert event.voice_status_channel_id == other.id

    def test_move_to_a_typed_location_clears_it(self, env):
        event, _ = started(env)
        run(env.sched.edit_event(event, location="The Park"))
        assert env.voice_channel.status is None
        assert event.voice_status_channel_id is None


class TestPersistence:
    def load(self, env, monkeypatch, event):
        data = event.to_dict()
        env.sched.client.events.remove(event)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        return run(env.sched.Event.from_dict(data)), data

    def test_saved_and_cleared_after_a_restart(self, env, monkeypatch):
        event, (scheduled_event,) = started(env)
        scheduled_event.status = EventStatus.active
        loaded, data = self.load(env, monkeypatch, event)
        assert data["voice_status_channel_id"] == env.voice_channel.id
        assert loaded.voice_status_channel_id == env.voice_channel.id
        run(loaded.clear_voice_channel_status("done"))
        assert env.voice_channel.status is None

    @pytest.mark.parametrize("value", ["missing", "2", None])
    def test_missing_or_invalid_is_none(self, env, monkeypatch, value):
        event, scheduled_events = make_created_event(env)
        env.guild.created.extend(scheduled_events)
        data = event.to_dict()
        env.sched.client.events.remove(event)
        if value == "missing":
            del data["voice_status_channel_id"]
        else:
            data["voice_status_channel_id"] = value
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        assert run(env.sched.Event.from_dict(data)).voice_status_channel_id is None
