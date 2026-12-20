import json
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from discord import ButtonStyle, DiscordServerError, EntityType, EventStatus

from libs.participant import Participant, TimeBlock
from fakes import FakeScheduledEvent, at, noop, read_json, run, write_json, sent_text, has_buttons
import scheduler

# The env fixture stubs these out, keep the real ones for tests that check message sends
REAL_UPDATE_AVAILABILITY_MESSAGE = scheduler.Event.update_availability_message
REAL_UPDATE_MESSAGES = scheduler.Event.update_messages
REAL_DELETE_AVAILABILITY_MESSAGE = scheduler.Event.delete_availability_message


class FakeMessage:
    def __init__(self):
        self.deleted = False
        self.edits = []
        # Pinned by an older version of the bot
        self.pinned = False
        self.unpinned = False

    async def delete(self, delay=None):
        self.deleted = True

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self

    async def unpin(self):
        self.unpinned = True


class FakeInteraction:
    """Stands in for discord.Interaction, recording responses and followups."""

    def __init__(self, member):
        self.user = member
        self.responses = []
        self.followups = []
        self.response = SimpleNamespace(defer=self._defer, send_message=self._send_message, send_modal=self._send_modal,
                                        edit_message=self._edit_message)
        self.followup = SimpleNamespace(send=self._followup_send)

    async def _defer(self, **kwargs):
        self.responses.append(("defer", kwargs))

    async def _send_message(self, **kwargs):
        self.responses.append(("send_message", kwargs))

    async def _send_modal(self, modal):
        self.responses.append(("send_modal", modal))

    async def _edit_message(self, **kwargs):
        self.responses.append(("edit_message", kwargs))

    async def _followup_send(self, **kwargs):
        self.followups.append(kwargs)
        return FakeMessage()


def fake_event_buttons():
    buttons = SimpleNamespace(start_end_button=SimpleNamespace(disabled=False), converted=False)
    buttons.convert = lambda: setattr(buttons, "converted", True)
    return buttons


def make_created_event(env, days=(1,), participants=None, **kwargs):
    if participants is None:
        participants = [env.make_participant("a", [TimeBlock(at(1, 18), at(max(days) + 1, 23))])]
    start_times = [at(day, 20) for day in days]
    scheduled_events = [FakeScheduledEvent(start_time) for start_time in start_times]
    event = env.make_event(participants, multi_event=len(days) > 1, created=True,
                           start_times=list(start_times), scheduled_events=list(scheduled_events), **kwargs)
    event.event_buttons = fake_event_buttons()
    return event, scheduled_events


class TestStart:
    def test_starts_first_occurrence(self, env):
        event, (scheduled_event,) = make_created_event(env)
        reminder = FakeMessage()
        event.reminder_message = reminder
        run(event.start(reason="test"))
        assert event.started
        assert scheduled_event.status == EventStatus.active
        assert abs(event.started_at - env.sched.now()) <= timedelta(minutes=1)
        assert event.event_buttons.converted
        assert reminder.deleted and event.reminder_message is None

    def test_keeps_scheduled_start_time(self, env):
        event, (scheduled_event,) = make_created_event(env)
        run(event.start(reason="test"))
        assert event.start_times == [scheduled_event.start_time]
        assert event.current_start_time == event.started_at

    def test_failure_to_start_guild_event_leaves_event_unstarted(self, env):
        event, (scheduled_event,) = make_created_event(env)

        async def fail(reason=None):
            raise RuntimeError("discord said no")

        scheduled_event.start = fail
        run(event.start())
        assert not event.started
        assert event.start_times == [at(1, 20)]

    def test_pushes_back_overlapping_events_in_the_same_voice_channel(self, env):
        event, _ = make_created_event(env)
        now = env.sched.now()
        # Scheduled to start before this event would end
        soon = env.make_event([env.make_participant("b")], created=True,
                              start_times=[now + timedelta(minutes=30)], duration=timedelta(hours=1))
        later = env.make_event([env.make_participant("c")], created=True,
                               start_times=[now + timedelta(days=2)], duration=timedelta(hours=1))
        soon.event_buttons = fake_event_buttons()
        later.event_buttons = fake_event_buttons()
        run(event.start())
        expected_end = event.started_at + event.duration + timedelta(minutes=env.sched.EVENT_BUFFER_MINUTES)
        assert soon.start_times[0] == expected_end
        assert later.start_times[0] == now + timedelta(days=2)
        assert soon.event_buttons.start_end_button.disabled
        assert later.event_buttons.start_end_button.disabled

    def test_pushing_back_moves_the_guild_event(self, env):
        event, _ = make_created_event(env)
        now = env.sched.now()
        soon_start = now + timedelta(minutes=30)
        soon_guild_event = FakeScheduledEvent(soon_start)
        soon = env.make_event([env.make_participant("b")], created=True, start_times=[soon_start],
                              scheduled_events=[soon_guild_event], duration=timedelta(hours=1))
        soon.event_buttons = fake_event_buttons()
        run(event.start())
        new_start = soon.start_times[0]
        assert soon_guild_event.edits == [{"start_time": new_start, "end_time": new_start + timedelta(hours=1)}]
        assert new_start > soon_start

    def test_pushing_back_updates_the_reminder_message(self, env, monkeypatch):
        # Reminder embeds use the bot's avatar in the footer
        bot_user = SimpleNamespace(avatar=SimpleNamespace(url="https://example.invalid/avatar.png"))
        monkeypatch.setattr(type(env.sched.client), "user", property(lambda self: bot_user))
        event, _ = make_created_event(env)
        soon_start = env.sched.now() + timedelta(minutes=5)
        soon = env.make_event([env.make_participant("b")], created=True, start_times=[soon_start],
                              scheduled_events=[FakeScheduledEvent(soon_start)], reminder_flag=True)
        soon.event_buttons = fake_event_buttons()
        reminder = FakeMessage()
        soon.reminder_message = reminder
        run(event.start())
        assert soon.start_times[0] > soon_start
        (edit,) = reminder.edits
        assert f"<t:{int(soon.start_times[0].timestamp())}:R>" in edit["embed"].description
        assert edit["embed"].timestamp == soon.start_times[0]

    def test_pushing_back_an_external_event_moves_its_end_time(self, env):
        event, _ = make_created_event(env, location="The Park")
        now = env.sched.now()
        soon_start = now + timedelta(minutes=30)
        soon_guild_event = FakeScheduledEvent(soon_start)
        # Shares a participant, since events at the same external location can overlap
        soon = env.make_event([Participant(member=event.participants[0].member)], created=True, start_times=[soon_start],
                              scheduled_events=[soon_guild_event], duration=timedelta(hours=1),
                              voice_channel=None, location="the park")
        soon.event_buttons = fake_event_buttons()
        run(event.start())
        new_start = soon.start_times[0]
        assert soon_guild_event.edits == [{"start_time": new_start, "end_time": new_start + timedelta(hours=1)}]

    def test_does_not_push_back_events_that_are_not_overlapping(self, env):
        event, _ = make_created_event(env)
        later_guild_event = FakeScheduledEvent(at(5, 20))
        later = env.make_event([env.make_participant("b")], created=True, start_times=[at(5, 20)],
                               scheduled_events=[later_guild_event])
        later.event_buttons = fake_event_buttons()
        run(event.start())
        assert later.start_times == [at(5, 20)]
        assert later_guild_event.edits == []

    def test_does_not_push_back_a_running_event_that_shares_a_participant(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(2, 23))])
        running_start = env.sched.now() - timedelta(minutes=10)
        running_guild_event = FakeScheduledEvent(running_start, status=EventStatus.active)
        running = env.make_event([Participant(member=a.member, answered=True)], created=True, started=True,
                                 start_times=[running_start], scheduled_events=[running_guild_event],
                                 voice_channel=None, location="Elsewhere")
        running.event_buttons = fake_event_buttons()
        event, _ = make_created_event(env, participants=[a])
        run(event.start())
        assert running.start_times == [running_start]
        assert running_guild_event.edits == []

    def test_does_not_disable_end_button_of_active_event_in_the_same_voice_channel(self, env):
        active, _ = make_created_event(env, started=True)
        event, _ = make_created_event(env)
        run(event.start())
        assert not active.event_buttons.start_end_button.disabled

    def test_pushes_back_events_sharing_participants_in_other_channels(self, env):
        a = env.make_participant("a", [TimeBlock(at(0, 0), at(3, 23))])
        event, _ = make_created_event(env, participants=[a])
        other_voice_channel = SimpleNamespace(id=99, members=[], mention="<#99>")
        now = env.sched.now()
        shared = env.make_event([Participant(member=a.member)], created=True,
                                start_times=[now + timedelta(minutes=30)])
        shared.voice_channel = other_voice_channel
        shared.event_buttons = fake_event_buttons()
        run(event.start())
        assert shared.start_times[0] == event.started_at + event.duration
        # Different channel, so its start button stays enabled
        assert not shared.event_buttons.start_end_button.disabled

    def test_ignores_events_that_are_not_created(self, env):
        event, _ = make_created_event(env)
        now = env.sched.now()
        scheduling = env.make_event([env.make_participant("b")], start_times=[now + timedelta(minutes=30)])
        run(event.start())
        assert scheduling.start_times == [now + timedelta(minutes=30)]


class TestEnd:
    def test_ending_last_occurrence_removes_event(self, env):
        event, (scheduled_event,) = make_created_event(env, started=True)
        run(event.end(reason="done"))
        assert scheduled_event.deleted
        assert event.ended
        assert event not in env.sched.client.events

    def test_ending_multi_event_moves_to_next_occurrence(self, env):
        event, (first, second, third) = make_created_event(env, days=(1, 2, 3), started=True)
        run(event.end())
        assert first.deleted and not second.deleted
        assert event.scheduled_events == [second, third]
        assert event.start_times == [second.start_time, third.start_time]
        assert not event.started and not event.ended
        assert event in env.sched.client.events

    def test_unpins_event_buttons_message_pinned_by_an_older_version(self, env):
        event, _ = make_created_event(env, started=True)
        message = FakeMessage()
        message.pinned = True
        event.event_buttons_message = message
        run(event.end())
        assert message.unpinned

    def test_edits_event_buttons_message(self, env):
        event, _ = make_created_event(env, days=(1, 2), started=True)
        message = FakeMessage()
        event.event_buttons_message = message
        event.start_times[0] = env.sched.now() - timedelta(minutes=45)
        run(event.end())
        assert not message.unpinned
        # More occurrences remain, so no Schedule Again buttons
        assert message.edits[0]["view"] is None
        assert message.edits[0]["embeds"]
        # Released so a fresh message is sent for the next occurrence
        assert event.event_buttons_message is None

    def test_reenables_start_buttons_in_the_same_voice_channel(self, env):
        event, _ = make_created_event(env, started=True)
        waiting = env.make_event([env.make_participant("b")], created=True,
                                 start_times=[env.sched.now() + env.sched.START_BUTTON_LEAD])
        waiting.event_buttons = fake_event_buttons()
        waiting.event_buttons.start_end_button.disabled = True
        run(event.end())
        assert not waiting.event_buttons.start_end_button.disabled

    def test_keeps_start_buttons_disabled_while_another_event_is_active(self, env):
        event, _ = make_created_event(env, started=True)
        other_active, _ = make_created_event(env, started=True)
        # Ends now, with a gap before the waiting event
        other_active.start_times[0] = env.sched.now() - other_active.duration
        waiting = env.make_event([env.make_participant("b")], created=True,
                                 start_times=[env.sched.now() + timedelta(minutes=20)])
        waiting.event_buttons = fake_event_buttons()
        waiting.event_buttons.start_end_button.disabled = True
        run(event.end())
        assert waiting.event_buttons.start_end_button.disabled

    def test_keeps_start_buttons_disabled_before_start_button_lead(self, env):
        event, _ = make_created_event(env, started=True)
        waiting = env.make_event([env.make_participant("b")], created=True, start_times=[at(2, 20)])
        waiting.event_buttons = fake_event_buttons()
        waiting.event_buttons.start_end_button.disabled = True
        run(event.end())
        assert waiting.event_buttons.start_end_button.disabled

    def test_restores_shared_participant_availability_for_last_occurrence(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        event, _ = make_created_event(env, participants=[a], started=True)
        b_view_of_a = Participant(member=a.member, availability=[TimeBlock(at(1, 18), at(1, 23))])
        other = env.make_event([b_view_of_a])
        env.sched.remove_times_from_availabilities_for_events()
        assert b_view_of_a.removed_times
        run(event.end())
        assert b_view_of_a.removed_times == []
        assert [(tb.start_time, tb.end_time) for tb in b_view_of_a.availability] == [(at(1, 18), at(1, 23))]
        assert other in env.update_availability_message_calls

    def test_keeps_shared_participant_blocked_for_remaining_occurrences(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(2, 23))])
        event, _ = make_created_event(env, days=(1, 2), participants=[a], started=True)
        b_view_of_a = Participant(member=a.member, availability=[TimeBlock(at(2, 18), at(2, 23))])
        env.make_event([b_view_of_a])
        env.sched.remove_times_from_availabilities_for_events()
        run(event.end())
        # Day 2 is still scheduled, so it should stay out of the other event's availability
        assert not b_view_of_a.is_available_at(at(2, 20), event.duration)


class TestEndWhenAttendeesLeave:
    def make_running_event(self, env, count):
        participants = [env.make_participant(f"p{i}") for i in range(count)]
        event, _ = make_created_event(env, participants=participants, started=True)
        members = [participant.member for participant in participants]
        env.voice_channel.members[:] = members
        run(event.end_if_participants_leave_vc())
        return event, members

    def leave(self, env, *members):
        for member in members:
            env.voice_channel.members.remove(member)

    def expire_grace(self, env, event):
        event.attendees_left_at -= env.sched.ATTENDEES_LEFT_GRACE + timedelta(seconds=1)

    def test_ends_after_half_of_four_attendees_are_gone_past_grace(self, env):
        event, members = self.make_running_event(env, 4)
        self.leave(env, *members[:2])
        run(event.end_if_participants_leave_vc())
        assert not event.ended
        assert event.attendees_left_at is not None
        self.expire_grace(env, event)
        run(event.end_if_participants_leave_vc())
        assert event.ended

    def test_stays_running_within_grace(self, env):
        event, members = self.make_running_event(env, 4)
        self.leave(env, *members[:2])
        run(event.end_if_participants_leave_vc())
        event.attendees_left_at -= env.sched.ATTENDEES_LEFT_GRACE - timedelta(seconds=1)
        run(event.end_if_participants_leave_vc())
        assert not event.ended

    def test_returning_resets_grace(self, env):
        event, members = self.make_running_event(env, 4)
        self.leave(env, *members[:2])
        run(event.end_if_participants_leave_vc())
        env.voice_channel.members.append(members[0])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None

    def test_less_than_half_leaving_keeps_running(self, env):
        event, members = self.make_running_event(env, 5)
        self.leave(env, *members[:2])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None

    def test_large_group_counts_once_five_remain(self, env):
        event, members = self.make_running_event(env, 16)
        # 10 of 16 gone is over half, but 6 remain
        self.leave(env, *members[:10])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None
        self.leave(env, members[10])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is not None
        self.expire_grace(env, event)
        run(event.end_if_participants_leave_vc())
        assert event.ended

    def test_ten_attendees_still_use_half(self, env):
        event, members = self.make_running_event(env, 10)
        self.leave(env, *members[:5])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is not None

    def test_eleven_attendees_need_five_remaining(self, env):
        event, members = self.make_running_event(env, 11)
        # 5 of 11 gone leaves 6, one more leaves 5
        self.leave(env, *members[:5])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None
        self.leave(env, members[5])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is not None

    def test_grace_survives_restart_downtime(self, env):
        event, members = self.make_running_event(env, 4)
        self.leave(env, *members[:2])
        # Restored from saved data, the attendees left before the bot went down
        event.attendees_left_at = datetime.now().astimezone() - timedelta(minutes=10)
        run(event.end_if_participants_leave_vc())
        assert event.ended

    def test_groups_under_four_only_end_when_everyone_leaves(self, env):
        event, members = self.make_running_event(env, 3)
        self.leave(env, *members[:2])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None
        assert not event.ended

    def test_participants_who_never_joined_are_not_counted(self, env):
        event, members = self.make_running_event(env, 6)
        # Two participants never showed up, and one of the four attendees left
        env.voice_channel.members[:] = members[:4]
        event.attendee_ids = {member.id for member in members[:4]}
        self.leave(env, members[0])
        run(event.end_if_participants_leave_vc())
        assert event.attendees_left_at is None

    def test_everyone_leaving_ends_immediately(self, env):
        event, members = self.make_running_event(env, 4)
        self.leave(env, *members)
        run(event.end_if_participants_leave_vc())
        assert event.ended

    def test_starting_resets_attendees(self, env):
        event, _ = make_created_event(env)
        event.attendee_ids = {1, 2, 3, 4}
        event.attendees_left_at = env.sched.now()
        run(event.start())
        assert event.attendee_ids == set()
        assert event.attendees_left_at is None


class TestCancel:
    def test_cancelling_current_occurrence_keeps_remaining_occurrences_blocked(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(2, 23))])
        event, (first, second) = make_created_event(env, days=(1, 2), participants=[a])
        b_view_of_a = Participant(member=a.member, availability=[TimeBlock(at(1, 18), at(2, 23))])
        env.make_event([b_view_of_a])
        env.sched.remove_times_from_availabilities_for_events()
        run(event.cancel(reason="sick"))
        assert first.deleted and not second.deleted
        # Day 1 is free again, day 2 is still taken
        assert b_view_of_a.is_available_at(at(1, 20), event.duration)
        assert not b_view_of_a.is_available_at(at(2, 20), event.duration)

    def test_cancelling_last_occurrence_frees_everything(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        event, _ = make_created_event(env, participants=[a])
        b_view_of_a = Participant(member=a.member, availability=[TimeBlock(at(1, 18), at(1, 23))])
        env.make_event([b_view_of_a])
        env.sched.remove_times_from_availabilities_for_events()
        run(event.cancel())
        assert event not in env.sched.client.events
        assert b_view_of_a.removed_times == []
        assert b_view_of_a.is_available_at(at(1, 20), event.duration)


class TestPrepNextScheduledEvent:
    def test_shifts_lists_and_clears_occurrence_state(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2), started=True)
        buttons_message = FakeMessage()
        reminder = FakeMessage()
        event.event_buttons_message = buttons_message
        event.reminder_message = reminder
        event.ended = True
        event.started_at = env.sched.now()
        run(event.prep_next_scheduled_event())
        assert event.started_at is None
        assert event.scheduled_events == [second]
        assert event.start_times == [second.start_time]
        assert buttons_message.edits == [{"view": None}]
        assert reminder.deleted
        assert event.event_buttons is None
        assert not event.started and not event.ended

    @pytest.mark.parametrize("minutes_away, expected", [(5, True), (60 * 24, False)])
    def test_reminder_flag_matches_next_start(self, env, minutes_away, expected):
        event, _ = make_created_event(env, days=(1, 2))
        event.start_times[1] = env.sched.now() + timedelta(minutes=minutes_away)
        run(event.prep_next_scheduled_event())
        assert event.reminder_flag is expected

    def test_last_occurrence_removes_event(self, env):
        event, _ = make_created_event(env)
        run(event.prep_next_scheduled_event())
        assert event not in env.sched.client.events


class TestActualStart:
    """start_times keeps the scheduled starts, while the times a running event takes up follow its actual start."""

    def test_timeblocks_follow_actual_start(self, env):
        event, _ = make_created_event(env, days=(1, 2), started=True, started_at=at(1, 21))
        assert event.start_times == [at(1, 20), at(2, 20)]
        assert event.current_start_times == [at(1, 21), at(2, 20)]
        assert [timeblock.start_time for timeblock in event.timeblocks] == [at(1, 21), at(2, 20)]
        assert (event.timeblock.start_time, event.timeblock.end_time) == (at(1, 21), at(1, 21) + event.duration)

    def test_unstarted_event_uses_scheduled_start(self, env):
        event, _ = make_created_event(env, days=(1, 2), started_at=at(1, 21))
        assert event.current_start_time == at(1, 20)
        assert event.current_start_times == [at(1, 20), at(2, 20)]

    def test_external_event_runs_its_duration_from_actual_start(self, env):
        event, _ = make_created_event(env, location="The Park", started=True)
        now = env.sched.now()
        event.start_times[0] = now - timedelta(hours=3)
        event.started_at = now - timedelta(hours=1)
        run(event.end_if_participants_leave_vc())
        assert not event.ended
        event.started_at = now - event.duration
        run(event.end_if_participants_leave_vc())
        assert event.ended

    def test_follows_active_event_by_its_actual_start(self, env):
        active, _ = make_created_event(env, started=True, started_at=at(1, 21))
        later = env.make_event([env.make_participant("b")], created=True, start_times=[at(1, 22, 30)])
        # Scheduled to end at 22:00, but running until 23:00 since it started late
        assert later.follows(active)

    def test_starting_without_a_start_time_uses_actual_start(self, env):
        event, _ = make_created_event(env)
        event.start_times.clear()
        run(event.start(reason="test"))
        assert event.start_times == [event.started_at]


class TestTimeout:
    def test_cancels_once_deadline_passes(self, env):
        event = env.make_event([env.make_participant("a")])
        assert run(event.update_timeout()) is False
        assert event in env.sched.client.events
        event.timeout_at = env.sched.now() - timedelta(minutes=1)
        assert run(event.update_timeout()) is True
        assert event not in env.sched.client.events
        assert "## Event Cancelled\n" in sent_text(env.text_channel.event_sent[-1])
        assert f"Scheduling for **{event}** has expired" in sent_text(env.text_channel.event_sent[-1])

    def test_scheduling_embed_says_when_it_expires(self, env):
        event = env.make_event([env.make_participant("a")])
        expires = [field.value for field in event.get_general_embed().fields if field.name == "Expires"]
        assert expires == [f"<t:{int(event.timeout_at.timestamp())}:R>"]

    def test_timed_out_event_gets_schedule_again_buttons(self, env):
        event = env.make_event([env.make_participant("a")])
        event.timeout_at = env.sched.now() - timedelta(minutes=1)
        run(event.update_timeout())
        assert env.text_channel.event_sent[-1]["view"] is event.after_buttons
        assert event.after_buttons in env.sched.client.schedule_again_events

    def test_resends_availability_message_after_interval(self, env, monkeypatch):
        resends = []

        async def fake_update_availability_message(self):
            resends.append(self)

        monkeypatch.setattr(env.sched.Event, "update_availability_message", fake_update_availability_message)
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12))
        event = env.make_event([env.make_participant("a")])
        run(event.update_timeout())
        assert resends == []
        event.availability_resent_at = env.sched.now() - env.sched.RESEND_INTERVAL
        run(event.update_timeout())
        assert resends == [event]
        assert event.availability_resent_at == at(0, 12)


class TestReschedule:
    def test_clears_guild_events_and_resets_state(self, env, monkeypatch):
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12))
        event, scheduled_events = make_created_event(env, days=(1, 2), reminder_flag=True)
        event.timeout_at = at(-1, 0)
        reminder = FakeMessage()
        event.reminder_message = reminder
        run(event.reschedule())
        assert all(se.deleted for se in scheduled_events)
        assert event.scheduled_events == [] and event.start_times == []
        assert not event.created and not event.ready_to_create and not event.reminder_flag
        assert event.timeout_at == at(0, 12) + env.sched.DEFAULT_EVENT_TIMEOUT
        assert reminder.deleted

    def test_rescheduler_availability_is_cleared(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(2, 23))])
        b = env.make_participant("b", [TimeBlock(at(1, 18), at(2, 23))])
        event, _ = make_created_event(env, participants=[a, b])
        run(event.reschedule(rescheduler=a))
        assert a.availability == []
        assert b.availability != []

    def test_deletion_errors_do_not_stop_reschedule(self, env):
        event, (scheduled_event,) = make_created_event(env)

        async def fail(reason=None):
            raise RuntimeError("already gone")

        scheduled_event.delete = fail
        run(event.reschedule())
        assert event.scheduled_events == []
        assert not event.created

    def test_restores_availability_for_other_events(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        event, _ = make_created_event(env, participants=[a])
        b_view_of_a = Participant(member=a.member, availability=[TimeBlock(at(1, 18), at(1, 23))])
        env.make_event([b_view_of_a])
        env.sched.remove_times_from_availabilities_for_events()
        run(event.reschedule())
        assert b_view_of_a.removed_times == []
        assert b_view_of_a.is_available_at(at(1, 20), event.duration)


class TestRescheduleButton:
    def test_participant_reschedules(self, env, monkeypatch):
        event, _ = make_created_event(env)
        reschedulers = []

        async def fake_reschedule(self, rescheduler=None):
            reschedulers.append(rescheduler)

        monkeypatch.setattr(env.sched.Event, "reschedule", fake_reschedule)

        async def click():
            await env.sched.EventButtons(event).reschedule_button.callback(FakeInteraction(event.participants[0].member))

        run(click())
        assert reschedulers == [event.participants[0]]


def event_buttons(env, event):
    async def build():
        return env.sched.EventButtons(event)
    return run(build())


def availability_buttons(env, event):
    async def build():
        return env.sched.AvailabilityButtons(event)
    return run(build())


def press(callback, member):
    interaction = FakeInteraction(member)
    run(callback(interaction))
    return interaction


class TestJoinPrompt:
    @pytest.fixture
    def scheduling(self, env):
        event = env.make_event([env.make_participant("a")])
        return event, availability_buttons(env, event)

    @pytest.fixture
    def created(self, env):
        event, _ = make_created_event(env)
        return event, event_buttons(env, event)

    @pytest.fixture
    def started(self, env):
        event, _ = make_created_event(env, started=True)
        return event, event_buttons(env, event)

    @pytest.mark.parametrize("fixture, button, label", [
        ("scheduling", "respond_button", "Enter Availability"),
        ("scheduling", "full_button", "Full Availability (Today)"),
        ("scheduling", "reuse_button", "Copy From Other Event"),
        ("scheduling", "unsub_button", "Unsubscribe / Resubscribe"),
        ("created", "start_end_button", "Start Event"),
        ("created", "unsubscribe_button", "Unsubscribe / Resubscribe"),
        ("created", "reschedule_button", "Reschedule Event"),
        ("started", "start_end_button", "End Event"),
        ("started", "end_and_forget_button", "End and Forget"),
    ])
    def test_non_participant_is_offered_join(self, env, request, fixture, button, label):
        event, buttons = request.getfixturevalue(fixture)
        outsider = env.make_participant("outsider").member
        participants_before = list(event.participants)
        interaction = press(getattr(buttons, button).callback, outsider)
        ((kind, kwargs),) = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"]
        assert isinstance(kwargs["view"], env.sched.JoinEventView)
        assert f"press {label} again" in kwargs["content"]
        assert event.participants == participants_before
        assert not event.ended and not event.cancelled

    def test_join_adds_participant(self, env, created):
        event, _ = created
        outsider = env.make_participant("outsider").member
        interaction = press(env.sched.JoinEventView(event, "Reschedule Event").join_button_callback, outsider)
        assert event.is_participant(outsider)
        ((kind, kwargs),) = interaction.responses
        assert kind == "edit_message" and kwargs["view"] is None
        assert kwargs["content"].endswith("Press Reschedule Event again.")

    def test_join_after_button_stopped_being_usable(self, env, created):
        event, _ = created
        outsider = env.make_participant("outsider").member
        view = env.sched.JoinEventView(event, "Reschedule Event", lambda: not event.started)
        event.started = True
        interaction = press(view.join_button_callback, outsider)
        assert "Reschedule Event can't be used anymore" in interaction.responses[0][1]["content"]

    def test_join_twice_does_not_duplicate(self, env, created):
        event, _ = created
        outsider = env.make_participant("outsider").member
        view = env.sched.JoinEventView(event, "Start Event")
        press(view.join_button_callback, outsider)
        interaction = press(view.join_button_callback, outsider)
        assert [p.member.id for p in event.participants].count(outsider.id) == 1
        assert "already a participant" in interaction.responses[0][1]["content"]


class TestReuseAvailability:
    def setup_events(self, env, monkeypatch, sources: int):
        """A target event and `sources` other events that the same member answered."""
        target_participant = env.make_participant("a")
        member = target_participant.member
        target = env.make_event([target_participant])
        source_events = []
        for index in range(sources):
            answered = Participant(member=member, availability=[TimeBlock(at(1, 8 + index), at(1, 12))], answered=True)
            source_events.append(env.make_event([answered]))
        inputs = []

        async def record_input(self, exclude=None):
            inputs.append(self)

        monkeypatch.setattr(env.sched.Event, "handle_input_received", record_input)
        return target, target_participant, source_events, inputs

    def test_single_existing_availability_updates_the_target_event(self, env, monkeypatch):
        target, participant, (source,), inputs = self.setup_events(env, monkeypatch, sources=1)
        press(availability_buttons(env, target).reuse_button.callback, participant.member)
        assert blocks_of(participant) == [(at(1, 8), at(1, 12))]
        assert inputs == [target]

    def test_chosen_existing_availability_updates_the_target_event(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        view = interaction.followups[0]["view"]
        assert isinstance(view, env.sched.ExistingAvailabilitiesSelectView)
        (select,) = view.children
        select._values = [second.id]
        press(select.callback, participant.member)
        assert blocks_of(participant) == [(at(1, 9), at(1, 12))]
        assert participant.answered and participant.subscribed
        # The event the availability was copied from didn't change, so only the target handles the input
        assert inputs == [target]


    def choose(self, env, target, participant, chosen):
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        select._values = [chosen.id]
        return press(select.callback, participant.member)

    def test_copies_availability_as_it_is_when_chosen(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        second.get_participant(participant.member.id).availability = [TimeBlock(at(2, 18), at(2, 20))]
        select._values = [second.id]
        press(select.callback, participant.member)
        assert blocks_of(participant) == [(at(2, 18), at(2, 20))]

    def test_chooses_by_id_between_events_with_the_same_name(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        second.name = first.name
        self.choose(env, target, participant, second)
        assert blocks_of(participant) == [(at(1, 9), at(1, 12))]

    def test_options_show_the_events_channel_and_server(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        expected = f"#{env.text_channel.name} in {env.guild.name}"
        assert [option.description for option in select.options] == [expected, expected]

    def test_long_option_descriptions_fit_discord(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        monkeypatch.setattr(env.guild, "name", "g" * 150)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        assert all(len(option.description) == 100 and option.description.endswith("...") for option in select.options)

    def test_source_event_gone_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        env.sched.client.events.remove(second)
        select._values = [second.id]
        interaction = press(select.callback, participant.member)
        assert "has ended or been cancelled" in interaction.followups[0]["content"]
        assert blocks_of(participant) == [] and inputs == []

    def test_source_availability_removed_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        second.get_participant(participant.member.id).set_no_availability()
        select._values = [second.id]
        interaction = press(select.callback, participant.member)
        assert "no longer have availability" in interaction.followups[0]["content"]
        assert blocks_of(participant) == [] and inputs == []

    def test_target_event_created_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, sources=2)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        (select,) = interaction.followups[0]["view"].children
        target.created = True
        select._values = [second.id]
        interaction = press(select.callback, participant.member)
        assert "already been created" in interaction.followups[0]["content"]
        assert blocks_of(participant) == [] and inputs == []

    def test_no_other_events(self, env, monkeypatch):
        target, participant, _, inputs = self.setup_events(env, monkeypatch, sources=0)
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        assert interaction.followups[0]["content"] == "You aren't in any other events."

    def test_no_other_answered_events(self, env, monkeypatch):
        target, participant, _, inputs = self.setup_events(env, monkeypatch, sources=0)
        env.make_event([Participant(member=participant.member)])
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        assert interaction.followups[0]["content"] == "You haven't entered availability for any other events."



class TestReuseNote:
    def setup_events(self, env, monkeypatch, notes: list[str]):
        """A target event and an answered source event for each note, with "" for no note."""
        target, participant, source_events, inputs = TestReuseAvailability().setup_events(env, monkeypatch, sources=len(notes))
        for source_event, note in zip(source_events, notes):
            source_event.find_participant(participant.member.id).note = note
        return target, participant, source_events, inputs

    def open_selects(self, env, target, participant):
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        return interaction, interaction.followups[0]

    def choose_note(self, select, participant, chosen):
        select._values = [chosen.id]
        return press(select.callback, participant.member)

    def test_no_note_select_without_notes(self, env, monkeypatch):
        target, participant, _, _ = self.setup_events(env, monkeypatch, ["", ""])
        _, followup = self.open_selects(env, target, participant)
        assert followup["content"] == "Select another event from which to grab your availability."
        (select,) = followup["view"].children
        assert isinstance(select, env.sched.ExistingAvailabilitiesSelect)

    def test_note_select_lists_only_events_with_notes(self, env, monkeypatch):
        target, participant, (first, second, third), _ = self.setup_events(env, monkeypatch, ["late", "", "n" * 150])
        _, followup = self.open_selects(env, target, participant)
        assert followup["content"] == "Select another event from which to grab your availability or note."
        availability_select, note_select = followup["view"].children
        assert [option.value for option in availability_select.options] == [first.id, second.id, third.id]
        assert isinstance(note_select, env.sched.ExistingNotesSelect)
        assert [option.value for option in note_select.options] == [first.id, third.id]
        assert note_select.options[0].description == "late"
        assert len(note_select.options[1].description) == 100 and note_select.options[1].description.endswith("...")
        assert note_select.placeholder == "Choose an event to copy your note from"

    def test_chosen_note_is_copied_without_changing_availability(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, ["late", "early"])
        participant.note = "old"
        _, followup = self.open_selects(env, target, participant)
        _, note_select = followup["view"].children
        self.choose_note(note_select, participant, second)
        assert participant.note == "early"
        assert blocks_of(participant) == [] and not participant.answered
        assert inputs == [target]

    def test_single_source_copies_availability_and_offers_note(self, env, monkeypatch):
        target, participant, (source,), inputs = self.setup_events(env, monkeypatch, ["late"])
        participant.note = "old"
        _, followup = self.open_selects(env, target, participant)
        assert blocks_of(participant) == [(at(1, 8), at(1, 12))]
        # The note isn't copied until it's chosen
        assert participant.note == "old"
        assert followup["content"] == "Select another event from which to grab your note."
        (note_select,) = followup["view"].children
        assert isinstance(note_select, env.sched.ExistingNotesSelect)
        self.choose_note(note_select, participant, source)
        assert participant.note == "late"

    def test_single_source_without_note_offers_nothing(self, env, monkeypatch):
        target, participant, (source,), _ = self.setup_events(env, monkeypatch, [""])
        interaction = press(availability_buttons(env, target).reuse_button.callback, participant.member)
        assert blocks_of(participant) == [(at(1, 8), at(1, 12))]
        assert all("view" not in sent for sent in interaction.followups)

    def test_source_note_removed_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, ["late", "early"])
        _, followup = self.open_selects(env, target, participant)
        _, note_select = followup["view"].children
        second.find_participant(participant.member.id).note = ""
        interaction = self.choose_note(note_select, participant, second)
        assert interaction.followups[0]["content"] == f"You no longer have a note in {second}."
        assert participant.note == "" and inputs == []

    def test_source_event_gone_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, ["late", "early"])
        _, followup = self.open_selects(env, target, participant)
        _, note_select = followup["view"].children
        env.sched.client.events.remove(second)
        interaction = self.choose_note(note_select, participant, second)
        assert interaction.followups[0]["content"] == f"{second} has ended or been cancelled, so its note can't be copied."
        assert participant.note == "" and inputs == []

    def test_target_event_created_since_opening(self, env, monkeypatch):
        target, participant, (first, second), inputs = self.setup_events(env, monkeypatch, ["late", "early"])
        _, followup = self.open_selects(env, target, participant)
        _, note_select = followup["view"].children
        target.created = True
        interaction = self.choose_note(note_select, participant, second)
        assert "already been created" in interaction.followups[0]["content"]
        assert participant.note == "" and inputs == []

    def make_unanswered_event_with_note(self, env, participant, note):
        source_participant = Participant(member=participant.member)
        source_participant.note = note
        return env.make_event([source_participant])

    def test_note_without_availability_can_be_copied(self, env, monkeypatch):
        target, participant, _, inputs = self.setup_events(env, monkeypatch, [])
        source = self.make_unanswered_event_with_note(env, participant, "late")
        _, followup = self.open_selects(env, target, participant)
        assert followup["content"] == "Select another event from which to grab your note."
        (note_select,) = followup["view"].children
        assert isinstance(note_select, env.sched.ExistingNotesSelect)
        assert [option.value for option in note_select.options] == [source.id]
        self.choose_note(note_select, participant, source)
        assert participant.note == "late"
        assert blocks_of(participant) == [] and not participant.answered
        assert inputs == [target]

    def test_note_without_availability_offered_with_availability(self, env, monkeypatch):
        target, participant, (first, second), _ = self.setup_events(env, monkeypatch, ["", ""])
        note_only = self.make_unanswered_event_with_note(env, participant, "late")
        _, followup = self.open_selects(env, target, participant)
        assert followup["content"] == "Select another event from which to grab your availability or note."
        availability_select, note_select = followup["view"].children
        assert [option.value for option in availability_select.options] == [first.id, second.id]
        assert [option.value for option in note_select.options] == [note_only.id]

    def test_single_availability_source_offers_note_from_another_event(self, env, monkeypatch):
        target, participant, (source,), _ = self.setup_events(env, monkeypatch, [""])
        note_only = self.make_unanswered_event_with_note(env, participant, "late")
        _, followup = self.open_selects(env, target, participant)
        assert blocks_of(participant) == [(at(1, 8), at(1, 12))]
        (note_select,) = followup["view"].children
        assert [option.value for option in note_select.options] == [note_only.id]


def blocks_of(participant):
    return [(tb.start_time, tb.end_time) for tb in participant.availability]


class TestCancelBlock:
    BLOCKED = "You're blocked from interacting with"

    def test_non_participant_cancel_is_blocked_without_join(self, env):
        event, _ = make_created_event(env)
        outsider = env.make_participant("outsider").member
        interaction = press(event_buttons(env, event).cancel_button.callback, outsider)
        ((kind, kwargs),) = interaction.responses
        assert kind == "send_message" and "view" not in kwargs
        assert kwargs["content"] == f"{self.BLOCKED} {event}. Try again later."
        assert event.is_blocked(outsider)

    def test_availability_cancel_blocks_non_participant(self, env):
        event = env.make_event([env.make_participant("a")])
        outsider = env.make_participant("outsider").member
        press(availability_buttons(env, event).cancel_button.callback, outsider)
        assert event.is_blocked(outsider)

    def test_voice_channel_prompt_cancel_blocks_non_participant(self, env):
        event = env.make_event([env.make_participant("a")])
        outsider = env.make_participant("outsider").member
        press(env.sched.VoiceChannelPrompt(event).cancel_button_callback, outsider)
        assert event.is_blocked(outsider)

    def test_participant_cancel_opens_modal(self, env):
        event, _ = make_created_event(env)
        interaction = press(event_buttons(env, event).cancel_button.callback, event.participants[0].member)
        assert interaction.responses[0][0] == "send_modal"
        assert event.blocked_users == []

    def test_blocked_user_gets_no_join_offer(self, env):
        event, _ = make_created_event(env)
        outsider = env.make_participant("outsider").member
        buttons = event_buttons(env, event)
        press(buttons.cancel_button.callback, outsider)
        for button in (buttons.reschedule_button, buttons.start_end_button, buttons.unsubscribe_button, buttons.cancel_button):
            ((_, kwargs),) = press(button.callback, outsider).responses
            assert kwargs["content"].startswith(self.BLOCKED) and "view" not in kwargs
        assert not event.is_participant(outsider)

    def test_join_prompt_from_before_block_is_refused(self, env):
        event, _ = make_created_event(env)
        outsider = env.make_participant("outsider").member
        view = env.sched.JoinEventView(event, "Start Event")
        press(event_buttons(env, event).cancel_button.callback, outsider)
        interaction = press(view.join_button_callback, outsider)
        assert interaction.responses[0][1]["content"].startswith(self.BLOCKED)
        assert not event.is_participant(outsider)

    def test_block_ends_after_five_minutes(self, env, monkeypatch):
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12))
        event, _ = make_created_event(env)
        outsider = env.make_participant("outsider").member
        press(event_buttons(env, event).cancel_button.callback, outsider)
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12, 4))
        assert event.is_blocked(outsider)
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12, 5))
        assert not event.is_blocked(outsider)
        assert event.blocked_users == []
        interaction = press(event_buttons(env, event).start_end_button.callback, outsider)
        assert isinstance(interaction.responses[0][1]["view"], env.sched.JoinEventView)

    def test_block_is_saved_and_restored(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")])
        outsider = env.make_participant("outsider").member
        press(availability_buttons(env, event).cancel_button.callback, outsider)
        data = event.to_dict()
        (saved,) = data["blocked_users"]
        assert saved["member_id"] == outsider.id
        assert env.sched.datetime.fromisoformat(saved["blocked_until"]) == event.blocked_users[0].blocked_until
        assert not any(p["member_id"] == outsider.id for p in data["participants"])
        env.sched.client.events.remove(event)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        restored = run(env.sched.Event.from_dict(json.loads(json.dumps(data))))
        assert restored.is_blocked(outsider)
        assert not restored.is_participant(outsider)

    def test_expired_block_is_not_saved(self, env, monkeypatch):
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12))
        event, _ = make_created_event(env)
        outsider = env.make_participant("outsider").member
        press(event_buttons(env, event).cancel_button.callback, outsider)
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 13))
        assert event.to_dict()["blocked_users"] == []


class TestButtonStyles:
    def test_start_is_green_and_reschedule_blurple(self, env):
        event, _ = make_created_event(env)
        buttons = env.sched.EventButtons(event)
        assert buttons.start_end_button.style == ButtonStyle.green
        assert buttons.reschedule_button.style == ButtonStyle.blurple

    def test_end_is_blurple(self, env):
        event, _ = make_created_event(env)
        buttons = env.sched.EventButtons(event)
        buttons.convert()
        assert buttons.start_end_button.style == ButtonStyle.blurple
        started, _ = make_created_event(env, started=True)
        assert env.sched.EventButtons(started).start_end_button.style == ButtonStyle.blurple


class TestNicknameCollision:
    def test_nickname_matching_username_does_not_steal_lookup(self, env):
        alice = env.make_participant("alice")
        bob = env.make_participant("bob")
        alice.member.nick = "bob"
        event, _ = make_created_event(env, participants=[alice, bob])
        assert event.get_participant("bob") is bob
        assert event.get_participant(bob.member.id) is bob

    def test_nickname_still_finds_participant(self, env):
        alice = env.make_participant("alice")
        alice.member.nick = "ally"
        event, _ = make_created_event(env, participants=[alice])
        assert event.get_participant("ally") is alice

    def test_unsubscribe_button_uses_clicker_not_nickname_match(self, env):
        alice = env.make_participant("alice")
        bob = env.make_participant("bob")
        alice.member.nick = "bob"
        event, _ = make_created_event(env, participants=[alice, bob, env.make_participant("c")])

        async def click():
            await env.sched.EventButtons(event).unsubscribe_button.callback(FakeInteraction(bob.member))

        run(click())
        assert alice.subscribed
        assert not bob.subscribed


class TestUpdateWhileCreated:
    @pytest.fixture(autouse=True)
    def bot_user(self, env, monkeypatch):
        # Reminder embeds use the bot's avatar in the footer
        bot_user = SimpleNamespace(avatar=SimpleNamespace(url="https://example.invalid/avatar.png"))
        monkeypatch.setattr(type(env.sched.client), "user", property(lambda self: bot_user))

    def test_guild_event_started_in_discord_starts_event(self, env):
        event, (scheduled_event,) = make_created_event(env)
        scheduled_event.status = EventStatus.active
        run(event.update())
        assert event.started

    def test_guild_event_started_in_discord_ends_active_event_at_location(self, env):
        active, (active_scheduled_event,) = make_created_event(env, started=True)
        event, (scheduled_event,) = make_created_event(env)
        scheduled_event.status = EventStatus.active
        run(event.update())
        assert event.started
        assert active.ended
        assert active_scheduled_event.deleted

    def test_guild_event_moved_in_discord_keeps_event_location(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2))
        scheduled_events[0].kwargs["channel"] = SimpleNamespace(id=99, members=[], mention="<#99>")
        run(event.update())
        assert event.voice_channel is env.voice_channel
        assert scheduled_events[1].edits == []

    def test_status_change_in_discord_is_seen_on_the_guilds_copy(self, env):
        # discord.py returns a separate copy when a guild event is created, and Discord only updates the guild's
        event, (returned,) = make_created_event(env)
        guild_copy = FakeScheduledEvent(at(1, 20), status=EventStatus.ended)
        guild_copy.id = returned.id
        env.guild.created.append(guild_copy)
        run(event.update())
        assert event.ended or event not in env.sched.client.events

    def test_bots_alone_do_not_keep_an_event_going(self, env):
        a = env.make_participant("a")
        bot = env.make_participant("bot")
        bot.member.bot = True
        a.subscribed = False
        event = env.make_event([a, bot])
        run(event.cancel_if_everyone_unsubscribed())
        assert event.cancelled

    def test_unsubscribed_participant_joining_voice_channel_is_resubscribed(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        b.subscribed = False
        event, _ = make_created_event(env, participants=[a, b], started=True)
        env.voice_channel.members[:] = [a.member, b.member]
        run(event.update())
        assert b.subscribed

    def test_unsubscribed_participant_outside_voice_channel_stays_unsubscribed(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        b.subscribed = False
        event, _ = make_created_event(env, participants=[a, b], started=True)
        env.voice_channel.members[:] = [a.member]
        run(event.update())
        assert not b.subscribed

    def press_unsubscribe(self, env, event, member):
        async def click():
            buttons = env.sched.EventButtons(event)
            interaction = FakeInteraction(member)
            await buttons.unsubscribe_button.callback(interaction)
            return interaction
        return run(click())

    def test_unsubscribe_refused_while_in_voice_channel_during_event(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        event, _ = make_created_event(env, participants=[a, b], started=True)
        env.voice_channel.members[:] = [a.member, b.member]
        interaction = self.press_unsubscribe(env, event, b.member)
        assert b.subscribed
        assert "you'd be resubscribed right away" in interaction.followups[0]["content"]

    def test_unsubscribe_allowed_outside_voice_channel_during_event(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        event, _ = make_created_event(env, participants=[a, b], started=True)
        env.voice_channel.members[:] = [a.member]
        self.press_unsubscribe(env, event, b.member)
        assert not b.subscribed

    def test_resubscribe_allowed_while_in_voice_channel_during_event(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        b.subscribed = False
        event, _ = make_created_event(env, participants=[a, b], started=True)
        env.voice_channel.members[:] = [a.member, b.member]
        self.press_unsubscribe(env, event, b.member)
        assert b.subscribed

    def test_unsubscribe_allowed_in_voice_channel_before_event_starts(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        event, _ = make_created_event(env, participants=[a, b])
        env.voice_channel.members[:] = [a.member, b.member]
        self.press_unsubscribe(env, event, b.member)
        assert not b.subscribed

    def test_guild_event_ended_in_discord_ends_event(self, env):
        event, (scheduled_event,) = make_created_event(env)
        scheduled_event.status = EventStatus.ended
        run(event.update())
        assert event not in env.sched.client.events

    def test_cancelled_in_discord_while_started_cancels(self, env, monkeypatch):
        event, (scheduled_event,) = make_created_event(env, started=True)
        scheduled_event.status = EventStatus.cancelled
        calls = []

        async def fake_cancel(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(event, "cancel", fake_cancel)
        run(event.update())
        assert calls == [{"reason": "Event cancelled manually."}]

    def test_ends_when_everyone_leaves_voice_channel(self, env):
        event, _ = make_created_event(env, started=True)
        run(event.update())
        assert event.ended

    def test_keeps_running_while_someone_is_in_voice_channel(self, env):
        event, _ = make_created_event(env, started=True)
        env.voice_channel.members.append(event.participants[0].member)
        run(event.update())
        assert not event.ended

    def test_sends_reminder_when_start_is_near(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(minutes=env.sched.REMINDER_TIME_MINUTES - 1)
        run(event.update())
        assert event.reminder_flag
        assert event.reminder_message is not None
        embed = env.text_channel.event_sent[-1]["embed"]
        assert embed.title == "Event Reminder!"
        start_timestamp = int(event.start_times[0].timestamp())
        assert f"<t:{start_timestamp}:R>" in embed.description

    def test_no_reminder_when_everyone_is_already_in_voice_channel(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(minutes=env.sched.REMINDER_TIME_MINUTES - 1)
        env.voice_channel.members.append(event.participants[0].member)
        run(event.update())
        assert event.reminder_flag
        assert event.reminder_message is None

    def test_starts_once_everyone_joins_after_reminder(self, env):
        event, _ = make_created_event(env, reminder_flag=True)
        event.start_times[0] = env.sched.now() + timedelta(minutes=5)
        env.voice_channel.members.append(event.participants[0].member)
        run(event.update())
        assert event.started

    def test_starts_without_waiting_for_bots(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(2, 23))])
        bot = env.make_participant("bot")
        bot.member.bot = True
        event, _ = make_created_event(env, participants=[a, bot], reminder_flag=True)
        event.start_times[0] = env.sched.now() + timedelta(minutes=5)
        env.voice_channel.members.append(a.member)
        run(event.update())
        assert event.started

    def test_does_not_start_while_another_event_is_running_in_channel(self, env):
        event, _ = make_created_event(env, reminder_flag=True)
        event.start_times[0] = env.sched.now() + timedelta(minutes=5)
        running = env.make_event([env.make_participant("b")], created=True, started=True, start_times=[env.sched.now()])
        running.voice_channel = env.voice_channel
        env.voice_channel.members.append(event.participants[0].member)
        run(event.update())
        assert not event.started

    def test_updates_existing_reminder_message_while_waiting_to_start(self, env):
        event, _ = make_created_event(env, reminder_flag=True)
        event.start_times[0] = env.sched.now() + timedelta(minutes=5)
        reminder = FakeMessage()
        event.reminder_message = reminder
        run(event.update())
        assert not event.started
        assert len(reminder.edits) == 1
        edit = reminder.edits[0]
        assert edit["content"] == event.get_reminder_message_content()
        start_timestamp = int(event.start_times[0].timestamp())
        assert f"<t:{start_timestamp}:R>" in edit["embed"].description

    def test_updating_messages_updates_the_reminder_message(self, env, monkeypatch):
        # Like after a restart, with a reminder sent before the event was pushed back out of the reminder window
        bot_user = SimpleNamespace(avatar=SimpleNamespace(url="https://example.invalid/avatar.png"))
        monkeypatch.setattr(type(env.sched.client), "user", property(lambda self: bot_user))
        event, _ = make_created_event(env, reminder_flag=True)
        reminder = FakeMessage()
        event.reminder_message = reminder
        run(REAL_UPDATE_MESSAGES(event))
        (edit,) = reminder.edits
        assert f"<t:{int(event.start_times[0].timestamp())}:R>" in edit["embed"].description

    @pytest.mark.parametrize("error", [DiscordServerError.__new__(DiscordServerError), RuntimeError("boom")])
    def test_reminder_message_edit_errors_are_logged(self, env, error):
        event, _ = make_created_event(env)

        class FailingMessage(FakeMessage):
            async def edit(self, **kwargs):
                raise error

        event.reminder_message = FailingMessage()
        run(event.update_reminder_message())
        assert event.reminder_message is not None


class TestCancelIfMissed:
    def missed_start(self, env, event, extra=timedelta(minutes=1)):
        return env.sched.now() - event.scheduled_duration - env.sched.MISSED_OCCURRENCE_GRACE - extra

    def test_keeps_occurrence_within_grace_period(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = self.missed_start(env, event, extra=-timedelta(minutes=1))
        assert not run(event.cancel_if_missed())
        assert event in env.sched.client.events

    def test_cancels_only_occurrence(self, env):
        event, (scheduled_event,) = make_created_event(env)
        event.start_times[0] = self.missed_start(env, event)
        run(event.update())
        assert event.cancelled
        assert scheduled_event.deleted
        assert event not in env.sched.client.events
        assert "## Event Cancelled\n" in sent_text(env.text_channel.event_sent[-1])

    def test_cancels_only_current_occurrence_of_multi_event(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2))
        event.start_times[0] = self.missed_start(env, event)
        run(event.update())
        assert not event.cancelled
        assert scheduled_events[0].deleted
        assert event.scheduled_events == [scheduled_events[1]]
        assert event.start_times == [at(2, 20)]
        assert "## Occurrence Cancelled\n" in sent_text(env.text_channel.event_sent[-1])

    def test_started_occurrence_is_not_cancelled(self, env):
        event, _ = make_created_event(env, started=True)
        event.start_times[0] = self.missed_start(env, event)
        assert not run(event.cancel_if_missed())
        assert not event.cancelled


class TestStartButtonLead:
    def test_disabled_before_start_button_lead(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + env.sched.START_BUTTON_LEAD + timedelta(minutes=1)
        assert env.sched.EventButtons(event).start_end_button.disabled

    def test_enabled_within_start_button_lead(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + env.sched.START_BUTTON_LEAD
        assert not env.sched.EventButtons(event).start_end_button.disabled

    def test_update_enables_button_once_within_start_button_lead(self, env):
        event, _ = make_created_event(env)
        event.event_buttons.start_end_button.disabled = True
        event.start_times[0] = env.sched.now() + env.sched.START_BUTTON_LEAD - timedelta(minutes=1)
        run(event.sync_start_button())
        assert not event.event_buttons.start_end_button.disabled

    def test_update_disables_button_when_rescheduled_later(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(hours=2)
        run(event.sync_start_button())
        assert event.event_buttons.start_end_button.disabled

    def test_start_callback_refuses_too_early(self, env, monkeypatch):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(hours=2)
        starts = []

        async def fake_start(self, reason=None):
            starts.append(reason)

        monkeypatch.setattr(env.sched.Event, "start", fake_start)

        async def press():
            buttons = env.sched.EventButtons(event)
            interaction = FakeInteraction(event.participants[0].member)
            await buttons.start_callback(interaction)
            return interaction

        interaction = run(press())
        assert starts == []
        assert "can't be started until" in interaction.responses[0][1]["content"]

    def test_start_callback_refuses_while_location_is_active(self, env, monkeypatch):
        active, _ = make_created_event(env, started=True)
        active.event_buttons_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(minutes=10)
        starts = []

        async def fake_start(self, reason=None):
            starts.append(reason)

        monkeypatch.setattr(env.sched.Event, "start", fake_start)

        async def press():
            buttons = env.sched.EventButtons(event)
            interaction = FakeInteraction(event.participants[0].member)
            await buttons.start_callback(interaction)
            return interaction

        interaction = run(press())
        assert starts == []
        assert interaction.responses[0][1]["content"] == (f"{active} is currently happening in {env.voice_channel.mention}\n"
                                                          "https://discord.com/channels/5/6/7")


class TestPingLastParticipant:
    def test_closed_dms_do_not_fail_the_input(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        b = env.make_participant("b")

        async def closed_dms(**kwargs):
            raise Exception("Cannot send messages to this user")

        b.member.send = closed_dms
        event = env.make_event([a, b])
        event.availability_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        run(event.ping_last_participant())

    def test_reminds_the_last_participant(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        b = env.make_participant("b")
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        b.member.send = send
        event = env.make_event([a, b])
        event.availability_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        run(event.ping_last_participant())
        assert len(sent) == 1

    def make_waiting_event(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        b = env.make_participant("b", [TimeBlock(at(1, 18), at(1, 23))])
        c = env.make_participant("c")
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        c.member.send = send
        event = env.make_event([a, b, c])
        event.availability_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        return event, b, c, sent

    def test_others_entering_availability_again_does_not_remind_again(self, env):
        event, _, _, sent = self.make_waiting_event(env)
        run(event.ping_last_participant())
        run(event.ping_last_participant())
        assert len(sent) == 1

    def test_second_to_last_unanswering_and_answering_again_does_not_remind_again(self, env):
        event, b, _, sent = self.make_waiting_event(env)
        run(event.ping_last_participant())
        b.set_no_availability()
        run(event.ping_last_participant())
        b.add_to_availability(TimeBlock(at(1, 18), at(1, 23)))
        run(event.ping_last_participant())
        assert len(sent) == 1

    def test_reminds_again_after_answering_and_being_last_again(self, env):
        event, _, c, sent = self.make_waiting_event(env)
        run(event.ping_last_participant())
        c.add_to_availability(TimeBlock(at(1, 18), at(1, 23)))
        # Their own input, which leaves nobody unanswered
        run(event.ping_last_participant(exclude=[c]))
        assert event.last_pinged_id is None
        c.set_no_availability()
        run(event.ping_last_participant())
        assert len(sent) == 2

    def test_participant_with_a_note_is_not_counted_as_reminded(self, env):
        event, _, c, sent = self.make_waiting_event(env)
        c.note = "maybe"
        run(event.ping_last_participant())
        assert sent == [] and event.last_pinged_id is None
        c.note = ""
        run(event.ping_last_participant())
        assert len(sent) == 1

    def test_reminded_participant_leaving_is_forgotten(self, env):
        event, _, c, _ = self.make_waiting_event(env)
        run(event.ping_last_participant())
        event.participants.remove(c)
        event.forget_answered_ping()
        assert event.last_pinged_id is None


class TestBackToBackStart:
    """A participant of both events can end the active event in a voice channel to start the one right after it."""

    @pytest.fixture
    def events(self, env, monkeypatch):
        bot_user = SimpleNamespace(name="Scheduler", avatar=None)
        monkeypatch.setattr(type(env.sched.client), "user", property(lambda self: bot_user))
        a = env.make_participant("a")
        now = env.sched.now()
        active, _ = make_created_event(env, participants=[a], started=True)
        active.start_times[0] = now - active.duration + timedelta(minutes=5)
        active.event_buttons_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        following, (scheduled_event,) = make_created_event(env, participants=[Participant(member=a.member)])
        following.start_times[0] = scheduled_event.start_time = active.start_times[0] + active.duration
        env.voice_channel.members.append(a.member)
        return SimpleNamespace(a=a, active=active, following=following)

    def press(self, env, event, member):
        async def go():
            interaction = FakeInteraction(member)
            await env.sched.EventButtons(event).start_callback(interaction)
            return interaction
        return run(go())

    def test_start_button_is_enabled(self, env, events):
        assert not events.following.start_button_disabled

    def test_start_button_stays_disabled_with_a_gap(self, env, events):
        events.following.start_times[0] += timedelta(minutes=1)
        assert events.following.start_button_disabled

    def test_participant_of_both_gets_a_modal_naming_the_active_event(self, env, events):
        interaction = self.press(env, events.following, events.a.member)
        (kind, modal), = interaction.responses
        assert kind == "send_modal"
        text = modal.children[0].content
        assert str(events.active) in text and env.voice_channel.mention in text

    def test_confirming_ends_the_active_event_and_starts_the_next(self, env, events, monkeypatch):
        ended = []

        async def fake_end(self, reason=None, forget=False):
            ended.append(self)
            self.started = False

        monkeypatch.setattr(env.sched.Event, "end", fake_end)
        interaction = self.press(env, events.following, events.a.member)
        modal = interaction.responses[0][1]
        run(modal.on_submit(FakeInteraction(events.a.member)))
        assert ended == [events.active]
        assert events.following.started

    def test_participant_of_only_the_next_event_is_told_it_is_happening(self, env, events):
        b = env.make_participant("b")
        events.following.participants.append(b)
        env.voice_channel.members.append(b.member)
        interaction = self.press(env, events.following, b.member)
        assert interaction.responses[0][0] == "send_message"
        assert "is currently happening" in interaction.responses[0][1]["content"]

    def test_must_be_in_the_voice_channel(self, env, events):
        env.voice_channel.members.remove(events.a.member)
        interaction = self.press(env, events.following, events.a.member)
        assert "You must be in" in interaction.responses[0][1]["content"]

    def test_confirming_after_another_event_started_does_not_end_it(self, env, events, monkeypatch):
        interaction = self.press(env, events.following, events.a.member)
        modal = interaction.responses[0][1]
        events.active.started = False
        other, _ = make_created_event(env, participants=[env.make_participant("c")], started=True)
        other.event_buttons_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/8")
        confirm = FakeInteraction(events.a.member)
        run(modal.on_submit(confirm))
        assert not events.following.started and other.started
        assert "is currently happening" in confirm.followups[0]["content"]

    def test_simultaneous_starts_at_the_same_location_start_one_event(self, env):
        first, (first_scheduled_event,) = make_created_event(env)
        second, (second_scheduled_event,) = make_created_event(env)
        for scheduled_event in (first_scheduled_event, second_scheduled_event):
            async def slow_start(reason=None, scheduled_event=scheduled_event):
                # Yield like a real HTTP call so the other start can run in between
                await asyncio.sleep(0)
                scheduled_event.status = EventStatus.active
            scheduled_event.start = slow_start

        async def start_both():
            return await asyncio.gather(first.start(), second.start())

        assert run(start_both()) == [True, False]
        assert first.started
        assert not second.started
        assert second_scheduled_event.status == EventStatus.scheduled


class TestAutoCancelWhenAllUnsubscribed:
    """Regression: auto cancelling after everyone unsubscribes must not send another availability message."""

    @pytest.fixture
    def real_availability_message(self, env, monkeypatch):
        monkeypatch.setattr(env.sched.Event, "update_availability_message", REAL_UPDATE_AVAILABILITY_MESSAGE)
        monkeypatch.setattr(env.sched.Event, "delete_availability_message", REAL_DELETE_AVAILABILITY_MESSAGE)

    def unsubscribed_participants(self, env):
        participants = [env.make_participant("a"), env.make_participant("b")]
        for participant in participants:
            participant.subscribed = False
            participant.answered = True
        return participants

    def assert_cancelled_once(self, env, event):
        assert event not in env.sched.client.events
        assert len(env.text_channel.event_sent) == 1
        assert "## Event Cancelled\n" in sent_text(env.text_channel.event_sent[0])
        assert not has_buttons(env.text_channel.event_sent[0])

    def test_unsubscribe_button_path(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        event = env.make_event(participants)
        old_message = FakeMessage()
        event.availability_message = old_message
        run(event.handle_input_received(exclude=[participants[-1]]))
        self.assert_cancelled_once(env, event)
        assert old_message.deleted
        assert event.availability_message is None

    def test_multi_event_cooldown_path(self, env, real_availability_message):
        event = env.make_event(self.unsubscribed_participants(env), multi_event=True)
        event.availability_message = FakeMessage()
        event.availability_input_timer = env.sched.now() - timedelta(seconds=env.sched.AVAILABILITY_COOLDOWN_SECONDS + 1)
        run(event.update())
        self.assert_cancelled_once(env, event)
        assert event.availability_message is None
        assert env.update_messages_calls == []

    def test_concurrent_callers_cancel_once(self, env, real_availability_message):
        event = env.make_event(self.unsubscribed_participants(env))

        async def both():
            await asyncio.gather(event.create_if_possible(), event.create_if_possible())

        run(both())
        self.assert_cancelled_once(env, event)

    def test_cancelled_flag_set(self, env, real_availability_message):
        event = env.make_event(self.unsubscribed_participants(env))
        run(event.create_if_possible())
        assert event.cancelled

    def test_created_event_cancelled_by_update(self, env, real_availability_message):
        event, (scheduled_event,) = make_created_event(env, participants=self.unsubscribed_participants(env))
        run(event.update())
        self.assert_cancelled_once(env, event)
        assert event.cancelled
        assert scheduled_event.deleted

    def test_created_multi_event_cancels_every_occurrence_with_one_message(self, env, real_availability_message):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3), participants=self.unsubscribed_participants(env))
        run(event.update())
        self.assert_cancelled_once(env, event)
        assert all(scheduled_event.deleted for scheduled_event in scheduled_events)

    def test_concurrent_multi_event_cancellation_cancels_once(self, env, real_availability_message):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3), participants=self.unsubscribed_participants(env))

        # Yield like a real HTTP call so the second caller runs while occurrences are being deleted
        def yielding_delete(scheduled_event):
            async def delete(reason=None):
                await asyncio.sleep(0.01)
                scheduled_event.deleted = True
            return delete

        for scheduled_event in scheduled_events:
            scheduled_event.delete = yielding_delete(scheduled_event)

        async def both():
            await asyncio.gather(event.update(), event.cancel_if_everyone_unsubscribed())

        run(both())
        self.assert_cancelled_once(env, event)

    def test_started_event_is_left_to_end(self, env, real_availability_message):
        event, (scheduled_event,) = make_created_event(env, participants=self.unsubscribed_participants(env), started=True)
        scheduled_event.status = EventStatus.active
        assert not run(event.cancel_if_everyone_unsubscribed())
        assert event in env.sched.client.events
        assert not event.cancelled
        assert not scheduled_event.deleted

    def test_remaining_subscriber_keeps_event(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        participants[0].subscribed = True
        event, _ = make_created_event(env, participants=participants)
        assert not run(event.cancel_if_everyone_unsubscribed())
        assert event in env.sched.client.events

    def test_everyone_left_the_text_channel(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        for participant in participants:
            participant.subscribed = True
            env.text_channel.members.remove(participant.member)
        event, _ = make_created_event(env, participants=participants)
        run(event.update())
        self.assert_cancelled_once(env, event)
        assert f"**Reason for Cancellation**\nAll participants left {env.text_channel.mention}." in sent_text(env.text_channel.event_sent[0])

    def test_unsubscribed_reason(self, env, real_availability_message):
        event = env.make_event(self.unsubscribed_participants(env))
        run(event.create_if_possible())
        assert "**Reason for Cancellation**\nAll participants unsubscribed." in sent_text(env.text_channel.event_sent[0])

    def test_event_buttons_unsubscribe_cancels_created_event(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        last = participants[0]
        last.subscribed = True
        event, (scheduled_event,) = make_created_event(env, participants=participants)

        async def click():
            buttons = env.sched.EventButtons(event)
            await buttons.unsubscribe_button.callback(FakeInteraction(last.member))

        run(click())
        self.assert_cancelled_once(env, event)
        assert scheduled_event.deleted

    def test_cancelled_event_buttons_do_not_revive_event(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        event = env.make_event(participants)
        run(event.create_if_possible())
        interaction = FakeInteraction(participants[0].member)

        async def click():
            buttons = env.sched.AvailabilityButtons(event)
            unsub_button = next(item for item in buttons.walk_children() if getattr(item, "label", None) == buttons.unsub_label)
            await unsub_button.callback(interaction)

        run(click())
        assert event not in env.sched.client.events
        assert not participants[0].subscribed
        assert interaction.responses == [("send_message", {"content": f"{event} has been cancelled.", "ephemeral": True})]
        self.assert_cancelled_once(env, event)

    def test_cancelling_one_occurrence_does_not_set_flag(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2))
        run(event.cancel())
        assert not event.cancelled
        assert event in env.sched.client.events

    def test_recreate_after_manual_cancellation_cleans_up(self, env, real_availability_message):
        participants = self.unsubscribed_participants(env)
        event, (scheduled_event,) = make_created_event(env, participants=participants)
        # Reminder already sent, so a fall through would try to start the cancelled event
        event.start_times[0] = env.sched.now() + timedelta(minutes=5)
        event.reminder_flag = True
        scheduled_event.status = EventStatus.cancelled
        buttons_message = FakeMessage()
        event.event_buttons_message = buttons_message
        start_attempts = []

        async def record_start(reason=None):
            start_attempts.append(reason)

        event.start = record_start
        run(event.update())
        self.assert_cancelled_once(env, event)
        assert start_attempts == []
        assert buttons_message.deleted
        assert event.event_buttons_message is None


class TestGuildEventCancelledInDiscord:
    def test_cancelled_before_its_start_time_is_recreated(self, env):
        event, (scheduled_event,) = make_created_event(env)
        scheduled_event.status = EventStatus.cancelled
        run(event.update())
        assert event.created and not event.cancelled
        (recreated,) = event.scheduled_events
        assert recreated is not scheduled_event and recreated.start_time == at(1, 20)

    def test_cancelled_after_its_start_time_cancels_the_event(self, env):
        event, (scheduled_event,) = make_created_event(env)
        late = env.sched.now() - timedelta(minutes=10)
        event.start_times = [late]
        scheduled_event.status = EventStatus.cancelled
        run(event.update())
        assert event.cancelled
        assert env.guild.created == []
        assert env.sched.client.schedule_again_events[-1].event is event

    def test_cancelled_after_its_start_time_cancels_only_that_occurrence(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2))
        event.start_times[0] = env.sched.now() - timedelta(minutes=10)
        first.status = EventStatus.cancelled
        run(event.update())
        assert not event.cancelled
        assert event.scheduled_events == [second]
        assert env.guild.created == []


class TestScheduleAgain:
    def cancel_with_schedule_again(self, env, **kwargs):
        event = env.make_event([env.make_participant("a")], **kwargs)
        run(event.cancel(schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        return event, after_buttons

    def restore(self, env, monkeypatch, data):
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        return run(env.sched.AfterButtons.from_dict(data))

    def test_cancel_has_no_buttons_by_default(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel())
        assert not has_buttons(env.text_channel.event_sent[-1])
        assert env.sched.client.schedule_again_events == []

    def test_cancel_with_schedule_again_attaches_buttons(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        assert env.text_channel.event_sent[-1]["view"] is after_buttons
        assert after_buttons.message is not None

    def test_cancelling_one_occurrence_ignores_schedule_again(self, env):
        event, _ = make_created_event(env, days=(1, 2))
        run(event.cancel(schedule_again=True))
        assert not has_buttons(env.text_channel.event_sent[-1])
        assert env.sched.client.schedule_again_events == []

    def test_cancelling_every_occurrence_passes_schedule_again(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3))
        run(event.cancel_occurrences(list(scheduled_events), schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        assert env.text_channel.event_sent[-1]["view"] is after_buttons

    def test_saved_like_a_normal_event(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        (saved,) = env.sched.client.event_data["schedule_again_events"]
        assert {key: value for key, value in saved.items() if key in event.to_dict()} == event.to_dict()
        assert saved["after_buttons_message_id"] == after_buttons.message.id
        assert saved["schedule_again_expires_at"] == after_buttons.expires_at.isoformat()
        json.dumps(saved)

    def test_round_trip_re_enables_buttons(self, env, monkeypatch):
        event, after_buttons = self.cancel_with_schedule_again(env, duration=timedelta(minutes=90), image_url="https://example.com/a.png")
        after_buttons.expires_at = at(3, 12)
        run(after_buttons.disable())
        (saved,) = env.sched.client.event_data["schedule_again_events"]
        env.sched.client.schedule_again_events.clear()
        restored = self.restore(env, monkeypatch, saved)
        assert env.sched.client.schedule_again_events == [restored]
        assert restored.event.name == event.name
        assert restored.event.voice_channel is env.voice_channel
        assert restored.event.duration == timedelta(minutes=90)
        assert restored.event.image_url == "https://example.com/a.png"
        assert [participant.member.id for participant in restored.event.participants] == [event.participants[0].member.id]
        assert restored.event.after_buttons is restored
        assert restored.expires_at == at(3, 12)
        assert restored.message is after_buttons.message
        assert restored.message.edits[-1]["view"] is restored
        assert not restored.schedule_again_button.disabled and not restored.forget_button.disabled
        assert restored.event not in env.sched.client.events

    def test_restores_legacy_tick_counter_as_deadline(self, env, monkeypatch):
        _, after_buttons = self.cancel_with_schedule_again(env)
        (saved,) = env.sched.client.event_data["schedule_again_events"]
        env.sched.client.schedule_again_events.clear()
        del saved["schedule_again_expires_at"]
        saved["schedule_again_timeout"] = 2 * 60 * 60 // env.sched.UPDATE_INTERVAL
        monkeypatch.setattr(env.sched, "now", lambda: at(0, 12))
        restored = self.restore(env, monkeypatch, saved)
        assert restored.expires_at == at(0, 14)

    def test_expires_at_deadline(self, env):
        _, after_buttons = self.cancel_with_schedule_again(env)
        run(after_buttons.update())
        assert env.sched.client.schedule_again_events == [after_buttons]
        after_buttons.expires_at = env.sched.now() - timedelta(minutes=1)
        run(after_buttons.update())
        assert env.sched.client.schedule_again_events == []

    def test_missing_message_is_dropped(self, env, monkeypatch):
        _, after_buttons = self.cancel_with_schedule_again(env)
        (saved,) = env.sched.client.event_data["schedule_again_events"]
        env.sched.client.schedule_again_events.clear()
        after_buttons.message.deleted = True
        with pytest.raises(LookupError):
            self.restore(env, monkeypatch, saved)
        assert env.sched.client.schedule_again_events == []

    def test_disable_keeps_buttons_saved(self, env):
        _, after_buttons = self.cancel_with_schedule_again(env)
        run(after_buttons.disable())
        assert after_buttons.schedule_again_button.disabled and after_buttons.forget_button.disabled
        assert after_buttons.message.edits[-1]["view"] is after_buttons
        assert env.sched.client.schedule_again_events == [after_buttons]

    def test_shutdown_disables_instead_of_removing(self, env, monkeypatch):
        _, after_buttons = self.cancel_with_schedule_again(env)
        monkeypatch.setattr(env.sched.client, "close", lambda: env.sched.asyncio.sleep(0))
        run(env.sched.cleanup())
        assert after_buttons.schedule_again_button.disabled
        assert env.sched.client.schedule_again_events == [after_buttons]

    def test_retrieve_events_restores_schedule_again_events(self, env, monkeypatch):
        _, after_buttons = self.cancel_with_schedule_again(env)
        env.sched.event_persist.write(env.sched.client.event_data)
        env.sched.client.schedule_again_events.clear()
        monkeypatch.setattr(env.sched.client, "loaded_json", False)
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        run(env.sched.client.retrieve_events())
        (restored,) = env.sched.client.schedule_again_events
        assert restored.message is after_buttons.message

    def test_retrieve_events_without_schedule_again_events(self, env, monkeypatch):
        env.sched.event_persist.write({"events": []})
        monkeypatch.setattr(env.sched.client, "loaded_json", False)
        run(env.sched.client.retrieve_events())
        assert env.sched.client.schedule_again_events == []

    def test_retrieve_events_loads_started_events_first(self, env, monkeypatch):
        env.sched.event_persist.write({"events": [{"name": "waiting", "started": False},
                                            {"name": "active", "started": True},
                                            {"name": "legacy"}]})
        monkeypatch.setattr(env.sched.client, "loaded_json", False)
        loaded = []

        async def fake_from_dict(data):
            loaded.append(data["name"])

        monkeypatch.setattr(env.sched.Event, "from_dict", fake_from_dict)
        run(env.sched.client.retrieve_events())
        assert loaded == ["active", "waiting", "legacy"]

    def test_retrieve_events_doesnt_wait_between_them(self, env, monkeypatch):
        # discord.py waits out rate limits itself, so loading isn't spaced out
        env.sched.event_persist.write({"events": [{"name": f"event {i}"} for i in range(3)],
                                       "schedule_again_events": [{"name": f"again {i}"} for i in range(3)]})
        monkeypatch.setattr(env.sched.client, "loaded_json", False)
        sleeps, loaded = [], []

        async def sleep(seconds, *args):
            sleeps.append(seconds)

        async def fake_event_from_dict(data):
            loaded.append(data["name"])

        async def fake_after_buttons_from_dict(data):
            loaded.append(data["name"])
            return SimpleNamespace(event=data["name"])

        monkeypatch.setattr(env.sched.asyncio, "sleep", sleep)
        monkeypatch.setattr(env.sched.Event, "from_dict", fake_event_from_dict)
        monkeypatch.setattr(env.sched.AfterButtons, "from_dict", fake_after_buttons_from_dict)
        run(env.sched.client.retrieve_events())
        assert loaded == [f"event {i}" for i in range(3)] + [f"again {i}" for i in range(3)]
        assert sleeps == []



class TestScheduleAgainParticipantsOnly:
    def cancel_with_schedule_again(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        return event, after_buttons

    def outsider(self, env):
        member = SimpleNamespace(id=70, name="outsider", nick=None, mention="<@70>", bot=False)
        env.guild.members[member.id] = member
        env.text_channel.members.append(member)
        return member

    def test_participant_opens_the_modal(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        interaction = FakeInteraction(event.participants[0].member)
        run(after_buttons.schedule_again_button.callback(interaction))
        assert interaction.responses[0][0] == "send_modal"

    def test_non_participant_is_offered_to_join_without_reposting_messages(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        outsider = self.outsider(env)
        interaction = FakeInteraction(outsider)
        run(after_buttons.schedule_again_button.callback(interaction))
        (kind, kwargs), = interaction.responses
        assert kwargs["content"] == f"You aren't a participant of {event}. Join it, then press Schedule Again again."
        sent_before = len(env.text_channel.event_sent)
        join = FakeInteraction(outsider)
        run(kwargs["view"].join_button_callback(join))
        assert event.is_participant(outsider)
        assert join.responses[0][1]["content"] == f"You joined {event}. Press Schedule Again again."
        assert len(env.text_channel.event_sent) == sent_before
        assert env.update_availability_message_calls == []

    def test_join_after_buttons_expired_says_so(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        outsider = self.outsider(env)
        interaction = FakeInteraction(outsider)
        run(after_buttons.schedule_again_button.callback(interaction))
        env.sched.client.schedule_again_events.clear()
        join = FakeInteraction(outsider)
        run(interaction.responses[0][1]["view"].join_button_callback(join))
        assert join.responses[0][1]["content"] == f"You joined {event}. Schedule Again can't be used anymore."

    def test_non_participant_forgetting_is_blocked(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        outsider = self.outsider(env)
        interaction = FakeInteraction(outsider)
        run(after_buttons.forget_button.callback(interaction))
        assert env.sched.client.schedule_again_events == [after_buttons]
        assert event.is_blocked(outsider)
        assert "blocked" in interaction.responses[0][1]["content"]

    def test_participant_forgets(self, env):
        event, after_buttons = self.cancel_with_schedule_again(env)
        interaction = FakeInteraction(event.participants[0].member)
        run(after_buttons.forget_button.callback(interaction))
        assert env.sched.client.schedule_again_events == []


class TestSavingBeforeLoading:
    """A restart while saved events are still loading must not overwrite the ones not loaded yet."""
    SAVED_EVENTS = {"events": [{"name": "saved"}], "schedule_again_events": []}

    @pytest.fixture
    def saved_file(self, sched, monkeypatch):
        monkeypatch.setattr(sched.client, "loaded_json", False)
        monkeypatch.setattr(sched.client, "events_loaded", False)
        monkeypatch.setattr(sched.client, "settings_loaded", False)
        write_json(sched.event_persist.filename, self.SAVED_EVENTS)
        return sched.event_persist.filename

    def signal(self, sched, monkeypatch):
        monkeypatch.setattr(sched, "cleanup", noop)

        async def send():
            sched.handle_signal(sched.signal.SIGTERM, None)

        run(send())

    def test_save_before_loading_keeps_the_file(self, sched, saved_file):
        sched.save()
        assert read_json(saved_file) == self.SAVED_EVENTS

    def test_signal_before_loading_keeps_the_file(self, sched, saved_file, monkeypatch):
        # The bot was stopped before it connected to Discord, with no events in memory
        self.signal(sched, monkeypatch)
        assert read_json(saved_file) == self.SAVED_EVENTS

    def test_signal_while_loading_keeps_the_file(self, sched, saved_file, monkeypatch):
        # The bot was stopped after loading some events but not others
        sched.client.events.append(SimpleNamespace(to_dict=lambda: {"name": "loaded"}))
        self.signal(sched, monkeypatch)
        assert read_json(saved_file) == self.SAVED_EVENTS

    def test_signal_after_login_saves_settings_but_not_events(self, sched, saved_file, monkeypatch):
        # Settings load on login, before connecting, so they're safe to save before events load
        write_json(sched.user_persist.filename, {"users": [{"id": 7, "name": "user", "cutoff": 3}]})
        sched.load_settings()
        sched.participant_lib.update_user(8, "user", cutoff=5)
        self.signal(sched, monkeypatch)
        assert [user["id"] for user in read_json(sched.user_persist.filename)["users"]] == [7, 8]
        assert read_json(saved_file) == self.SAVED_EVENTS

    def test_saves_once_loaded(self, sched, saved_file, monkeypatch):
        async def fake_from_dict(data):
            return None

        monkeypatch.setattr(sched.Event, "from_dict", fake_from_dict)
        run(sched.client.retrieve_events())
        assert sched.client.events_loaded
        sched.save()
        assert read_json(saved_file)["events"] == []

    def test_signal_once_loaded_saves(self, sched, saved_file, monkeypatch):
        monkeypatch.setattr(sched.client, "events_loaded", True)
        self.signal(sched, monkeypatch)
        assert read_json(saved_file)["events"] == []


class TestGeneralEmbedStartTime:
    # The status is its own field, so the description can be the event's own
    def start_in(self, env, event, minutes):
        event.start_times[0] = env.sched.now() + timedelta(minutes=minutes)
        return int(event.start_times[0].timestamp())

    def field_names(self, embed):
        return [field.name for field in embed.fields]

    def status(self, embed):
        statuses = [field.value for field in embed.fields if field.name == "Status"]
        assert len(statuses) <= 1
        return statuses[0] if statuses else None

    def test_upcoming_event_says_when_it_starts(self, env):
        event, _ = make_created_event(env)
        start_timestamp = self.start_in(env, event, 60)
        embed = event.get_general_embed()
        assert self.status(embed) == f"Starts <t:{start_timestamp}:R>"
        assert embed.fields[0].name == "Status"
        assert embed.description is None

    def test_description_is_the_events_own(self, env):
        event, _ = make_created_event(env, description="Bring snacks.")
        start_timestamp = self.start_in(env, event, 60)
        embed = event.get_general_embed()
        assert embed.description == "Bring snacks."
        assert self.status(embed) == f"Starts <t:{start_timestamp}:R>"

    def test_not_created_yet_shows_the_scheduling_status(self, env):
        event = env.make_event([env.make_participant("a")], description="Bring snacks.")
        embed = event.get_general_embed()
        assert embed.description == "Bring snacks."
        assert self.status(embed) == "Awaiting availability"

    def test_upcoming_event_with_a_card_leaves_it_to_the_card(self, env):
        event, _ = make_created_event(env, description="Bring snacks.")
        self.start_in(env, event, 60)
        embed = event.get_general_embed(card=True)
        assert embed.description is None and self.status(embed) is None

    def test_missed_start_with_a_card_still_says_when_it_was(self, env):
        event, _ = make_created_event(env, description="Bring snacks.")
        start_timestamp = self.start_in(env, event, -30)
        embed = event.get_general_embed(card=True)
        assert self.status(embed) == f"Scheduled start time was <t:{start_timestamp}:R>"
        assert embed.description is None

    def test_started_event_with_a_card_says_when_it_started(self, env):
        event, _ = make_created_event(env, started=True)
        embed = event.get_general_embed(card=True)
        assert self.status(embed) == f"Started <t:{int(event.start_times[0].timestamp())}:R>"

    def test_ended_event_with_a_card_says_so(self, env):
        event, _ = make_created_event(env, started=True)
        embed = event.get_general_embed(end_time=env.sched.now(), card=True)
        assert self.status(embed) == event.scheduling_status
        assert "Ended" in self.field_names(embed)

    def test_event_starting_within_a_minute_still_says_when_it_starts(self, env):
        event, _ = make_created_event(env)
        start_timestamp = self.start_in(env, event, 0.5)
        assert self.status(event.get_general_embed()) == f"Starts <t:{start_timestamp}:R>"

    def test_missed_start_says_when_it_was(self, env):
        event, _ = make_created_event(env)
        start_timestamp = self.start_in(env, event, -30)
        assert self.status(event.get_general_embed()) == f"Scheduled start time was <t:{start_timestamp}:R>"

    def test_started_event_says_when_it_started(self, env):
        event, _ = make_created_event(env, started=True)
        embed = event.get_general_embed()
        start_timestamp = int(event.start_times[0].timestamp())
        assert self.status(embed) == f"Started <t:{start_timestamp}:R>"
        started_fields = [field.value for field in embed.fields if field.name == "Start Time"]
        assert started_fields == [f"<t:{start_timestamp}:F>"]

    def occurrences(self, embed):
        return [field.value for field in embed.fields if field.name == "Occurrences"]

    def test_started_event_occurrences_keep_scheduled_start(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2))
        run(event.start(reason="test"))
        embed = event.get_general_embed()
        start_timestamp = int(event.started_at.timestamp())
        assert self.status(embed) == f"Started <t:{start_timestamp}:R>"
        assert [field.value for field in embed.fields if field.name == "Start Time"] == [f"<t:{start_timestamp}:F>"]
        assert self.occurrences(embed) == [f"<t:{int(first.start_time.timestamp())}:F>\n<t:{int(second.start_time.timestamp())}:F>"]
        assert embed.timestamp == event.started_at

    def test_ended_event_shows_actual_duration(self, env):
        event, _ = make_created_event(env)
        run(event.start(reason="test"))
        event.started_at -= timedelta(minutes=30)
        planned = event.duration
        embed = event.get_event_buttons_message_embeds(end_time=event.started_at + timedelta(minutes=45))[0]
        assert [field.value for field in embed.fields if field.name == "Duration"] == ["45 minutes"]
        assert event.duration == planned

    def test_ended_event_keeps_its_status(self, env):
        event, _ = make_created_event(env, started=True)
        embed = event.get_general_embed(end_time=env.sched.now())
        assert self.status(embed) == event.scheduling_status
        assert "Ended" in self.field_names(embed)


class TestShutdownWaitsForUpdates:
    @pytest.fixture
    def order(self, env, monkeypatch):
        order = []
        # A fresh lock, since a lock waited on is tied to the event loop of the test that waited
        monkeypatch.setattr(env.sched, "update_lock", env.sched.asyncio.Lock())

        async def update_pass():
            order.append("pass started")
            await env.sched.asyncio.sleep(0.01)
            order.append("pass finished")

        async def disable_and_close():
            order.append("disabled")

        monkeypatch.setattr(env.sched, "update_once", update_pass)
        monkeypatch.setattr(env.sched, "disable_and_close", disable_and_close)
        return order

    def test_shutdown_waits_for_a_pass_in_progress(self, env, monkeypatch, order):
        monkeypatch.setattr(env.sched.client, "is_closed", lambda: False)

        async def go():
            update_pass = env.sched.asyncio.create_task(env.sched.update.coro())
            await env.sched.asyncio.sleep(0)
            await env.sched.cleanup()
            await update_pass

        run(go())
        assert order == ["pass started", "pass finished", "disabled"]

    def test_a_pass_after_closing_does_nothing(self, env, monkeypatch, order):
        monkeypatch.setattr(env.sched.client, "is_closed", lambda: True)
        run(env.sched.update.coro())
        assert order == []


class TestStartMovesGuildEventEndTime:
    def started_early(self, env, minutes_early=30, end_time="scheduled"):
        event, (scheduled_event,) = make_created_event(env)
        event.start_times[0] = env.sched.now() + timedelta(minutes=minutes_early)
        if end_time == "scheduled":
            scheduled_event.kwargs["end_time"] = event.start_times[0] + event.scheduled_duration
        else:
            scheduled_event.kwargs["end_time"] = end_time
        return event, scheduled_event

    def end_time_edits(self, scheduled_event):
        return [edit["end_time"] for edit in scheduled_event.edits if "end_time" in edit]

    def test_started_early_moves_the_end_time_to_follow_the_start(self, env):
        event, scheduled_event = self.started_early(env)
        run(event.start(reason="test"))
        assert self.end_time_edits(scheduled_event) == [event.started_at + event.scheduled_duration]

    def test_started_on_time_leaves_it(self, env):
        event, scheduled_event = self.started_early(env, minutes_early=0)
        run(event.start(reason="test"))
        assert self.end_time_edits(scheduled_event) == []

    def test_missing_end_time_is_set(self, env):
        event, scheduled_event = self.started_early(env, end_time=None)
        run(event.start(reason="test"))
        assert self.end_time_edits(scheduled_event) == [event.started_at + event.scheduled_duration]

    def test_failing_to_move_it_still_starts(self, env, monkeypatch):
        event, scheduled_event = self.started_early(env)

        async def failing_edit(**kwargs):
            raise RuntimeError("Discord is down")

        monkeypatch.setattr(scheduled_event, "edit", failing_edit)
        run(event.start(reason="test"))
        assert event.started

    def test_nothing_is_left_to_undo_afterwards(self, env, monkeypatch):
        event, scheduled_event = self.started_early(env)

        async def edit(**kwargs):
            scheduled_event.kwargs.update(kwargs)
            return scheduled_event

        monkeypatch.setattr(scheduled_event, "edit", edit)
        scheduled_event.kwargs.update(name=event.name, entity_type=event.entity_type, channel=event.voice_channel)
        run(event.start(reason="test"))
        assert run(event.restore_guild_event(scheduled_event.id)) == []


class TestStartRacingCancellation:
    def test_nobody_subscribed_doesnt_start(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now()
        for participant in event.participants:
            participant.subscribed = False
        run(event.start_if_participants_in_vc())
        assert not event.started

    def test_only_bots_subscribed_doesnt_start(self, env):
        event, _ = make_created_event(env)
        event.start_times[0] = env.sched.now()
        event.participants[0].subscribed = False
        bot = env.make_participant("bot")
        bot.member.bot = True
        event.participants.append(bot)
        run(event.start_if_participants_in_vc())
        assert not event.started

    def test_cancelled_event_isnt_started(self, env):
        event, (scheduled_event,) = make_created_event(env)
        event.cancelled = True
        assert run(event.start(reason="test")) is False
        assert not event.started and scheduled_event.status == EventStatus.scheduled

    def test_cancelled_while_its_guild_event_was_starting(self, env, monkeypatch):
        event, (scheduled_event,) = make_created_event(env)

        async def start_then_cancelled(reason=None):
            scheduled_event.status = EventStatus.active
            # The cancellation runs while the start waits on Discord
            event.cancelled = True
            event.event_buttons = None

        monkeypatch.setattr(scheduled_event, "start", start_then_cancelled)
        assert run(event.start(reason="test")) is False
        assert not event.started

    def test_start_without_event_buttons_still_starts(self, env):
        event, _ = make_created_event(env)
        event.event_buttons = None
        assert run(event.start(reason="test"))
        assert event.started
