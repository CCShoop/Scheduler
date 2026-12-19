'''Marking a bot event's guild event as interested joins the event.'''

from types import SimpleNamespace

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
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert not other.subscribed
        assert not event.cancelled

    def test_cancels_when_nobody_is_left(self, env, monkeypatch):
        event, scheduled_event, _ = setup(env)
        cancelled = []

        async def fake_cancel(self, *args, **kwargs):
            cancelled.append(self)

        monkeypatch.setattr(env.sched.Event, "cancel", fake_cancel)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, event.participants[0].member))
        assert cancelled == [event]

    def test_stays_subscribed_in_the_voice_channel_during_the_event(self, env):
        event, scheduled_event, _ = setup(env)
        owner = event.participants[0]
        event.started = True
        env.voice_channel.members.append(owner.member)
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, owner.member))
        assert owner.subscribed

    def test_non_participant_is_ignored(self, env):
        event, scheduled_event, _ = setup(env)
        stranger = new_member(env, "stranger")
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
        run(env.sched.on_scheduled_event_user_remove(scheduled_event, other.member))
        assert other.subscribed
