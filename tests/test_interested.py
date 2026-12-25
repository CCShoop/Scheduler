'''Marking a bot event's guild event as interested joins the event.'''

from types import SimpleNamespace

import pytest
from discord import EventStatus

from fakes import FakeScheduledEvent, at, make_member, noop, run
from test_lifecycle import FakeInteraction


def setup(env, external=False):
    """An event with one participant and a guild event, and a voice channel whose visibility the tests control."""
    visible = set()
    env.voice_channel.permissions_for = lambda member: SimpleNamespace(view_channel=member.id in visible)
    owner = env.make_participant("owner")
    visible.add(owner.member.id)
    kwargs = {"location": "The Park"} if external else {}
    event = env.make_event([owner], created=True, **kwargs)
    scheduled_event = FakeScheduledEvent(at(1, 20))
    event.scheduled_events = [scheduled_event]
    return event, scheduled_event, visible


def new_member(env, name, in_text=True):
    member = make_member(100 + len(env.guild.members), name)
    env.guild.members[member.id] = member
    if in_text:
        env.text_channel.members.append(member)
    return member


def mark_interested(env, scheduled_event, member):
    """Marks the member interested in the guild event, as Discord reports it."""
    run(env.sched.on_scheduled_event_user_add(scheduled_event, member))


def ids(event):
    return [participant.member.id for participant in event.participants]


class TestInterested:
    def test_added_when_they_can_see_both_channels(self, env):
        event, scheduled_event, visible = setup(env)
        member = new_member(env, "fan")
        visible.add(member.id)
        run(env.sched.on_scheduled_event_user_add(scheduled_event, member))
        assert member.id in ids(event)
        joined = event.get_participant(member.id)
        assert joined.answered and joined.subscribed

    def test_not_added_without_the_text_channel(self, env):
        event, scheduled_event, visible = setup(env)
        member = new_member(env, "outsider", in_text=False)
        visible.add(member.id)
        run(env.sched.on_scheduled_event_user_add(scheduled_event, member))
        assert member.id not in ids(event)

    def test_not_added_without_the_voice_channel(self, env):
        event, scheduled_event, _ = setup(env)
        member = new_member(env, "no-voice")
        run(env.sched.on_scheduled_event_user_add(scheduled_event, member))
        assert member.id not in ids(event)

    def test_external_events_only_need_the_text_channel(self, env):
        event, scheduled_event, _ = setup(env, external=True)
        member = new_member(env, "hiker")
        run(env.sched.on_scheduled_event_user_add(scheduled_event, member))
        assert member.id in ids(event)

    def test_resubscribes_unsubscribed_participant(self, env):
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        owner.subscribed = False
        run(env.sched.on_scheduled_event_user_add(scheduled_event, owner.member))
        assert owner.subscribed
        assert ids(event) == [owner.member.id]

    def test_bots_are_not_added(self, env):
        event, scheduled_event, visible = setup(env)
        bot = make_member(999, "bot", bot=True)
        env.guild.members[bot.id] = bot
        env.text_channel.members.append(bot)
        visible.add(bot.id)
        run(env.sched.on_scheduled_event_user_add(scheduled_event, bot))
        assert bot.id not in ids(event)

    def test_member_who_left_is_not_added(self, env):
        event, scheduled_event, _ = setup(env)
        gone = make_member(555, "gone")
        run(env.sched.on_scheduled_event_user_add(scheduled_event, gone))
        assert gone.id not in ids(event)

    def test_unmanaged_guild_event_is_ignored(self, env):
        event, _, visible = setup(env)
        member = new_member(env, "fan")
        visible.add(member.id)
        run(env.sched.on_scheduled_event_user_add(FakeScheduledEvent(at(2, 20)), member))
        assert member.id not in ids(event)


class TestNotInterested:
    def test_unsubscribes_participant(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert not other.subscribed
        assert not event.cancelled

    def test_cancels_when_nobody_is_left(self, env, monkeypatch):
        event, scheduled_event, _ = setup(env)
        cancelled = []

        async def fake_cancel(self, *args, **kwargs):
            cancelled.append(self)

        monkeypatch.setattr(env.sched.Event, "cancel", fake_cancel)
        mark_interested(env, scheduled_event, event.participants[0].member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, event.participants[0].member))
        assert cancelled == [event]

    def test_stays_subscribed_in_the_voice_channel_during_the_event(self, env):
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        event.started = True
        env.voice_channel.members.append(owner.member)
        mark_interested(env, scheduled_event, owner.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, owner.member))
        assert owner.subscribed

    def test_non_participant_is_ignored(self, env):
        event, scheduled_event, _ = setup(env)
        stranger = new_member(env, "stranger")
        mark_interested(env, scheduled_event, stranger)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, stranger))
        assert stranger.id not in ids(event)


class TestSync:
    def test_adds_interested_users_who_can_see_the_channels(self, env):
        event, scheduled_event, visible = setup(env)
        fan, no_voice = new_member(env, "fan"), new_member(env, "no-voice")
        visible.add(fan.id)
        scheduled_event.interested = [fan, no_voice]
        assert run(event.add_interested_users())
        assert fan.id in ids(event) and no_voice.id not in ids(event)

    def test_doesnt_resubscribe(self, env):
        # They may have unsubscribed with the button after marking themselves interested
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        owner.subscribed = False
        scheduled_event.interested = [owner.member]
        assert not run(event.add_interested_users())
        assert not owner.subscribed

    def test_failing_guild_event_doesnt_stop_the_rest(self, env):
        event, scheduled_event, visible = setup(env)
        fan = new_member(env, "fan")
        visible.add(fan.id)
        broken = FakeScheduledEvent(at(2, 20))

        async def users(limit=None):
            raise RuntimeError("Discord is down")
            yield

        broken.users = users
        scheduled_event.interested = [fan]
        event.scheduled_events = [broken, scheduled_event]
        assert run(event.add_interested_users())
        assert fan.id in ids(event)

    def test_on_startup(self, env, monkeypatch):
        event, scheduled_event, visible = setup(env)
        env.sched.client.events.remove(event)
        fan = new_member(env, "fan")
        visible.add(fan.id)
        scheduled_event.interested = [fan]
        env.sched.event_persist.write({"events": [{"name": event.name}]})
        monkeypatch.setattr(env.sched.client, "loaded_json", False)

        async def fake_from_dict(data):
            return event

        monkeypatch.setattr(env.sched.Event, "from_dict", fake_from_dict)
        run(env.sched.client.retrieve_events())
        assert env.sched.client.events == [event]
        assert fan.id in ids(event)

    def test_on_attach(self, env, monkeypatch):
        monkeypatch.setattr(env.sched.Event, "save_image_to_file", lambda self: env.sched.asyncio.sleep(0))
        visible = set()
        env.voice_channel.permissions_for = lambda member: SimpleNamespace(view_channel=member.id in visible)
        existing = env.make_event([env.make_participant("a")])
        fan = new_member(env, "fan")
        visible.add(fan.id)
        guild_event = FakeScheduledEvent(at(1, 20), name=existing.name, channel=env.voice_channel)
        guild_event.interested = [fan]
        env.guild.created.append(guild_event)
        host = existing.participants[0].member
        interaction = FakeInteraction(host)
        interaction.guild, interaction.channel = env.guild, env.text_channel
        interaction.delete_original_response = noop
        run(env.sched.attach_command.callback(interaction, str(guild_event.id)))
        assert existing.scheduled_events == [guild_event]
        assert fan.id in ids(existing)


class TestNotInterestedOtherDates:
    def test_stays_subscribed_while_interested_in_another_date(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        second_date = FakeScheduledEvent(at(2, 20))
        second_date.interested = [other.member]
        event.scheduled_events.append(second_date)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed

    def test_unsubscribed_when_other_dates_lack_their_interest(self, env):
        event, scheduled_event, _ = setup(env)
        owner, other = event.participants[0], env.make_participant("other")
        event.participants.append(other)
        # Still marked on the date they unmarked, as if Discord's list hadn't caught up, which mustn't count
        scheduled_event.interested = [other.member]
        second_date = FakeScheduledEvent(at(2, 20))
        second_date.interested = [owner.member]
        event.scheduled_events.append(second_date)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert not other.subscribed

    def test_stays_subscribed_when_another_date_cant_be_checked(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        broken = FakeScheduledEvent(at(2, 20))

        async def users(limit=None):
            raise RuntimeError("Discord is down")
            yield

        broken.users = users
        event.scheduled_events.append(broken)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed


class TestOnlySeenInterestUnsubscribes:
    def test_unmarking_interest_never_seen_marked_is_ignored(self, env):
        # An event that starts right away leaves no time to mark it, so the bot never saw it
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, owner.member))
        assert owner.subscribed and not event.cancelled

    def test_marking_it_is_remembered_even_for_participants(self, env):
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        mark_interested(env, scheduled_event, owner.member)
        assert owner.member.id in event.interested_user_ids

    def test_unmarking_it_forgets_them(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.member.id not in event.interested_user_ids

    def test_catch_up_remembers_everyone_interested(self, env):
        event, scheduled_event, visible = setup(env)
        owner = event.participants[0]
        outsider = new_member(env, "outsider", in_text=False)
        scheduled_event.interested = [owner.member, outsider]
        run(event.add_interested_users())
        assert event.interested_user_ids == {owner.member.id, outsider.id}

    @pytest.mark.parametrize("status", [EventStatus.ended, EventStatus.cancelled])
    def test_removals_from_a_guild_event_thats_over_are_ignored(self, env, status):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        mark_interested(env, scheduled_event, other.member)
        scheduled_event.status = status
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed

    def test_removals_from_a_guild_event_the_bot_deleted_are_ignored(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        mark_interested(env, scheduled_event, other.member)
        event.bot_deleted_guild_event_ids.add(scheduled_event.id)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed


class TestInterestPersistence:
    def load(self, env, monkeypatch, data):
        monkeypatch.setattr(env.sched.client, "get_guild", lambda guild_id: env.guild)
        return run(env.sched.Event.from_dict(data))

    def saved(self, env):
        event, scheduled_event, _ = setup(env)
        env.guild.created.append(scheduled_event)
        event.start_times = [scheduled_event.start_time]
        event.interested_user_ids = {7, 3}
        data = event.to_dict()
        env.sched.client.events.remove(event)
        return data

    def test_round_trip(self, env, monkeypatch):
        data = self.saved(env)
        assert data["interested_user_ids"] == [3, 7]
        assert self.load(env, monkeypatch, data).interested_user_ids == {3, 7}

    @pytest.mark.parametrize("value", ["missing", None, "7", [7, "x", None]])
    def test_missing_or_invalid(self, env, monkeypatch, value):
        data = self.saved(env)
        if value == "missing":
            del data["interested_user_ids"]
        else:
            data["interested_user_ids"] = value
        assert self.load(env, monkeypatch, data).interested_user_ids == ({7} if isinstance(value, list) else set())


class TestRaces:
    def test_marking_interested_again_during_the_other_date_check_keeps_them_subscribed(self, env):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        event.participants.append(other)
        second_date = FakeScheduledEvent(at(2, 20))
        event.scheduled_events.append(second_date)
        mark_interested(env, scheduled_event, other.member)

        async def users(limit=None):
            # Discord reports them marking interested again while their other dates are listed
            await env.sched.on_scheduled_event_user_add(scheduled_event, other.member)
            return
            yield

        second_date.users = users
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed
        assert other.member.id in event.interested_user_ids

    def test_marking_two_dates_at_once_adds_them_once(self, env, monkeypatch):
        event, scheduled_event, visible = setup(env)
        second_date = FakeScheduledEvent(at(2, 20))
        event.scheduled_events.append(second_date)
        member = new_member(env, "newbie")
        visible.add(member.id)
        real_find_member = env.sched.find_member

        async def slow_find_member(guild, member_id):
            # Not cached, so it's fetched from Discord, which lets the other date's report through meanwhile
            await env.sched.asyncio.sleep(0)
            return await real_find_member(guild, member_id)

        monkeypatch.setattr(env.sched, "find_member", slow_find_member)

        async def both():
            await env.sched.asyncio.gather(env.sched.on_scheduled_event_user_add(scheduled_event, member),
                                           env.sched.on_scheduled_event_user_add(second_date, member))

        run(both())
        assert ids(event).count(member.id) == 1


class TestSubscriptionMessage:
    @pytest.fixture
    def sent(self, env, monkeypatch):
        """What's sent in the event's thread."""
        contents = []

        async def send(content):
            contents.append(content)

        async def get_message_channel(self):
            return SimpleNamespace(send=send)

        monkeypatch.setattr(env.sched.Event, "get_message_channel", get_message_channel)
        return contents

    def test_says_when_interest_resubscribes_and_unsubscribes(self, env, sent):
        event, scheduled_event, _ = setup(env)
        other = env.make_participant("other")
        other.subscribed = False
        event.participants.append(other)
        mark_interested(env, scheduled_event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert sent == [f"{other.member.mention} is now subscribed to {event}.",
                        f"{other.member.mention} is now unsubscribed from {event}."]

    def test_says_when_someone_joins(self, env, sent):
        event, scheduled_event, visible = setup(env)
        member = new_member(env, "fan")
        visible.add(member.id)
        mark_interested(env, scheduled_event, member)
        assert sent == [f"{member.mention} is now subscribed to {event}."]

    def test_says_nothing_when_nothing_changes(self, env, sent):
        event, scheduled_event, _ = setup(env)
        mark_interested(env, scheduled_event, event.participants[0].member)
        assert sent == []

    def test_catch_up_says_nothing(self, env, sent):
        event, scheduled_event, visible = setup(env)
        fan = new_member(env, "fan")
        visible.add(fan.id)
        scheduled_event.interested = [fan]
        assert run(event.add_interested_users())
        assert sent == []

    def test_failing_to_send_is_not_fatal(self, env, monkeypatch):
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        owner.subscribed = False

        async def get_message_channel(self):
            raise RuntimeError("Discord is down")

        monkeypatch.setattr(env.sched.Event, "get_message_channel", get_message_channel)
        mark_interested(env, scheduled_event, owner.member)
        assert owner.subscribed


class TestSubscriptionCooldown:
    def press(self, env, event, member):
        async def go():
            interaction = FakeInteraction(member)
            await env.sched.EventButtons(event).unsubscribe_button.callback(interaction)
            return interaction

        return run(go())

    def expire(self, env, event, member):
        event.subscription_changed_at[member.id] -= env.sched.SUBSCRIPTION_COOLDOWN

    def setup(self, env, subscribed):
        event, scheduled_event, _ = setup(env)
        event.start_times = [scheduled_event.start_time]
        other = env.make_participant("other")
        other.subscribed = subscribed
        event.participants.append(other)
        return event, scheduled_event, other

    @pytest.mark.parametrize("subscribed", [False, True])
    def test_button_is_refused_after_interested(self, env, subscribed):
        event, scheduled_event, other = self.setup(env, subscribed)
        mark_interested(env, scheduled_event, other.member)
        interaction = self.press(env, event, other.member)
        assert other.subscribed
        ((kind, kwargs),) = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"]
        assert kwargs["content"].startswith(f"You're subscribed to {event}. You can change that <t:")
        self.expire(env, event, other.member)
        self.press(env, event, other.member)
        assert not other.subscribed

    def test_button_is_refused_after_taking_interest_back(self, env):
        event, scheduled_event, other = self.setup(env, True)
        mark_interested(env, scheduled_event, other.member)
        self.expire(env, event, other.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        interaction = self.press(env, event, other.member)
        assert not other.subscribed
        assert interaction.responses[0][1]["content"].startswith(f"You're unsubscribed from {event}.")

    @pytest.mark.parametrize("subscribed", [False, True])
    def test_button_is_refused_after_itself(self, env, subscribed):
        event, _, other = self.setup(env, subscribed)
        self.press(env, event, other.member)
        self.press(env, event, other.member)
        assert other.subscribed is not subscribed

    def test_others_are_not_affected(self, env):
        event, scheduled_event, other = self.setup(env, True)
        mark_interested(env, scheduled_event, event.participants[0].member)
        self.press(env, event, other.member)
        assert not other.subscribed

    def test_interested_still_works_after_the_button(self, env):
        event, scheduled_event, other = self.setup(env, True)
        self.press(env, event, other.member)
        mark_interested(env, scheduled_event, other.member)
        assert other.subscribed
