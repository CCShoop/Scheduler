'''Right-click commands that open a scheduling form prefilled from a user or message.'''

from types import SimpleNamespace

import pytest

from fakes import FakeTextChannel, at, make_member, run
from test_lifecycle import FakeInteraction


@pytest.fixture
def menus(env, monkeypatch):
    """Lets the env's fake text channel count as a server text channel, and records what the forms schedule."""
    monkeypatch.setattr(env.sched, "TextChannel", FakeTextChannel)
    calls = []

    async def fake_schedule(**kwargs):
        calls.append(("schedule", kwargs))

    async def fake_create(**kwargs):
        calls.append(("create", kwargs))

    monkeypatch.setattr(env.sched, "schedule", fake_schedule)
    monkeypatch.setattr(env.sched, "create", fake_create)
    user = env.make_participant("host").member
    user.display_name = "host"

    def interaction(member=user, channel=env.text_channel):
        result = FakeInteraction(member)
        result.guild = env.guild
        result.channel = channel
        return result

    return SimpleNamespace(calls=calls, user=user, interaction=interaction)


def opened_modal(interaction):
    (kind, modal), = interaction.responses
    assert kind == "send_modal"
    return modal


def message(content):
    return SimpleNamespace(content=content)


def run_submit(env, modal, user, name=None, location=None, duration="", start_time="", description=None):
    """Fills in the form, keeping its prefilled values where none is given, and submits it."""
    for text_input, value in ((modal.event_name, name), (modal.event_location, location),
                              (modal.event_duration, duration), (modal.event_start_time, start_time),
                              (modal.event_description, description)):
        text_input._value = (text_input.default or "") if value is None else value
    interaction = FakeInteraction(user)
    interaction.guild = env.guild
    run(modal.on_submit(interaction))
    return interaction


def open_menu(command, interaction, target):
    run(command.callback(interaction, target))
    return interaction


class TestScheduleWith:
    def test_invites_only_them_and_you(self, env, menus):
        friend = env.make_participant("friend").member
        friend.display_name = "friend"
        interaction = open_menu(env.sched.schedule_with_context_menu, menus.interaction(), friend)
        modal = opened_modal(interaction)
        assert modal.title == "Schedule with friend"
        assert modal.usernames == str(friend.id)
        run_submit(env, modal, menus.user, name="Game Night")
        ((kind, kwargs),) = menus.calls
        assert kind == "schedule" and kwargs["usernames"] == str(friend.id)
        assert kwargs["scheduler_id"] == menus.user.id and kwargs["text_channel"] is env.text_channel

    def test_yourself_invites_only_you(self, env, menus):
        interaction = open_menu(env.sched.schedule_with_context_menu, menus.interaction(), menus.user)
        assert opened_modal(interaction).usernames == ""

    def test_someone_who_cant_see_the_channel_is_refused(self, env, menus):
        outsider = make_member(500, "outsider")
        outsider.display_name = "outsider"
        interaction = open_menu(env.sched.schedule_with_context_menu, menus.interaction(), outsider)
        (kind, kwargs), = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"] and "can't see this channel" in kwargs["content"]

    def test_this_bot_is_refused(self, env, menus, monkeypatch):
        bot = make_member(0, "Event Scheduler", bot=True)
        monkeypatch.setattr(env.sched, "is_this_bot", lambda member: member is bot)
        interaction = open_menu(env.sched.schedule_with_context_menu, menus.interaction(), bot)
        assert interaction.responses[0][1]["ephemeral"]

    def test_long_names_are_cut_to_discords_title_limit(self, env, menus):
        friend = env.make_participant("f").member
        friend.display_name = "f" * 60
        modal = opened_modal(open_menu(env.sched.schedule_with_context_menu, menus.interaction(), friend))
        assert len(modal.title) <= 45


class TestScheduleFromMessage:
    def test_as_event_name_prefills_the_name_on_one_line(self, env, menus):
        interaction = open_menu(env.sched.schedule_as_name_context_menu, menus.interaction(),
                                message("  Movie   night\n\n  Friday?  "))
        modal = opened_modal(interaction)
        assert modal.event_name.default == "Movie   night Friday?"
        assert modal.usernames is None
        run_submit(env, modal, menus.user)
        ((kind, kwargs),) = menus.calls
        # Everyone who can see the channel
        assert kind == "schedule" and kwargs["usernames"] is None
        assert kwargs["event_name"] == "Movie   night Friday?"

    def test_as_event_name_is_cut_to_the_name_limit(self, env, menus):
        modal = opened_modal(open_menu(env.sched.schedule_as_name_context_menu, menus.interaction(), message("x" * 300)))
        assert modal.event_name.default == "x" * env.sched.MAX_EVENT_NAME_LENGTH

    def test_as_event_description_prefills_the_description(self, env, menus):
        modal = opened_modal(open_menu(env.sched.schedule_as_description_context_menu, menus.interaction(),
                                       message("Bring snacks.\n\n  Starts at 8.")))
        assert modal.event_description.default == "Bring snacks.\nStarts at 8."
        assert modal.event_name.default is None
        run_submit(env, modal, menus.user, name="Party")
        ((_, kwargs),) = menus.calls
        assert kwargs["description"] == "Bring snacks.\nStarts at 8."

    def test_as_event_description_is_cut_to_the_description_limit(self, env, menus):
        modal = opened_modal(open_menu(env.sched.schedule_as_description_context_menu, menus.interaction(),
                                       message("y" * 3000)))
        assert modal.event_description.default == "y" * env.sched.MAX_DESCRIPTION_LENGTH

    @pytest.mark.parametrize("command", ["schedule_as_name_context_menu", "schedule_as_description_context_menu"])
    def test_message_without_text_is_refused(self, env, menus, command):
        interaction = open_menu(getattr(env.sched, command), menus.interaction(), message("  \n "))
        (kind, kwargs), = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"] and "no text" in kwargs["content"]


class TestTheForm:
    def open(self, env, menus, member=None):
        return opened_modal(open_menu(env.sched.schedule_as_name_context_menu, menus.interaction(member or menus.user),
                                      message("Game Night")))

    def test_location_defaults_to_your_voice_channel(self, env, menus):
        other = SimpleNamespace(name="Lounge", guild=env.guild)
        menus.user.voice = SimpleNamespace(channel=other)
        assert self.open(env, menus).event_location.default == "Lounge"

    def test_location_defaults_to_the_first_voice_channel(self, env, menus):
        menus.user.voice = None
        assert self.open(env, menus).event_location.default == env.voice_channel.name

    def test_voice_channel_in_another_server_isnt_used(self, env, menus):
        menus.user.voice = SimpleNamespace(channel=SimpleNamespace(name="Elsewhere", guild=SimpleNamespace(id=999)))
        assert self.open(env, menus).event_location.default == env.voice_channel.name

    def test_no_voice_channels_leaves_location_blank(self, env, menus):
        env.guild.voice_channels.clear()
        assert self.open(env, menus).event_location.default is None

    def test_voice_channel_name_resolves_to_the_channel(self, env, menus):
        run_submit(env, self.open(env, menus), menus.user, location=env.voice_channel.name)
        ((_, kwargs),) = menus.calls
        assert kwargs["voice_channel"] is env.voice_channel and kwargs["location"] is None

    def test_other_text_is_a_typed_location(self, env, menus):
        run_submit(env, self.open(env, menus), menus.user, location="123 Main St")
        ((_, kwargs),) = menus.calls
        assert kwargs["voice_channel"] is None and kwargs["location"] == "123 Main St"

    def test_start_time_creates_the_event(self, env, menus, monkeypatch):
        monkeypatch.setattr(env.sched, "parse_start_time", lambda text: at(2, 20))
        interaction = run_submit(env, self.open(env, menus), menus.user, start_time="20:00")
        ((kind, kwargs),) = menus.calls
        assert kind == "create" and kwargs["start_time"] == at(2, 20)
        # An automatic duration can't be worked out for a set start time
        assert kwargs["duration"] == env.sched.DEFAULT_EVENT_DURATION
        assert "Created" in interaction.followups[0]["content"]

    def test_duration_is_passed_on(self, env, menus):
        run_submit(env, self.open(env, menus), menus.user, duration="90")
        ((_, kwargs),) = menus.calls
        assert kwargs["duration"] == 90

    def test_blank_description_is_left_out(self, env, menus):
        run_submit(env, self.open(env, menus), menus.user, description="   ")
        ((_, kwargs),) = menus.calls
        assert kwargs["description"] is None

    @pytest.mark.parametrize("values", [{"duration": "abc"}, {"duration": "9999"}, {"duration": "-5"}])
    def test_invalid_input_is_reported(self, env, menus, values):
        interaction = run_submit(env, self.open(env, menus), menus.user, **values)
        assert menus.calls == []
        (followup,) = interaction.followups
        assert followup["ephemeral"] and "Couldn't schedule" in followup["content"]

    def test_scheduling_errors_are_reported(self, env, menus, monkeypatch):
        async def failing_schedule(**kwargs):
            raise Exception("Event name already in use")

        monkeypatch.setattr(env.sched, "schedule", failing_schedule)
        interaction = run_submit(env, self.open(env, menus), menus.user)
        assert "already in use" in interaction.followups[0]["content"]

    def test_refused_outside_a_server_text_channel(self, env, menus):
        interaction = open_menu(env.sched.schedule_as_name_context_menu,
                                menus.interaction(channel=SimpleNamespace(id=50)), message("Game Night"))
        (kind, kwargs), = interaction.responses
        assert kind == "send_message" and "server text channel" in kwargs["content"]


class TestEndToEnd:
    def test_schedule_with_invites_only_the_two_of_you(self, env, monkeypatch):
        monkeypatch.setattr(env.sched, "TextChannel", FakeTextChannel)
        host = env.make_participant("host").member
        friend = env.make_participant("friend").member
        env.make_participant("bystander")
        modal = env.sched.ContextScheduleModal(text_channel=env.text_channel, usernames=str(friend.id), title="t")
        run_submit(env, modal, host, name="Duo Night", location=env.voice_channel.name)
        (event,) = [event for event in env.sched.client.events if event.name == "Duo Night"]
        assert sorted(participant.member.id for participant in event.participants) == sorted([host.id, friend.id])


def test_form_field_order(env):
    modal = env.sched.ContextScheduleModal(text_channel=env.text_channel, title="t")
    assert [item.label for item in modal.children] == ["Name", "Description", "Location", "Duration (Minutes)", "Start Time"]
