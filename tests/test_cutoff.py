from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from libs.participant import DEFAULT_HOURS_PAST_MIDNIGHT_CUTOFF, TimeBlock
from fakes import FakeGuild, at, layout_text, make_member, read_json, run, write_json
from test_lifecycle import FakeInteraction


@pytest.fixture
def guilds(sched, monkeypatch):
    """The guilds the client is in, as a list tests can change."""
    guild_list = []
    monkeypatch.setattr(type(sched.client), "guilds", property(lambda self: guild_list))
    return guild_list


def cutoffs(sched):
    """The saved cutoffs by user ID."""
    return {user.id: user.cutoff for user in sched.participant_lib.users}


def add_member(guild, member_id, name="user"):
    member = make_member(member_id, name)
    guild.members[member_id] = member
    return member


class TestFullAvailability:
    def test_uses_the_users_cutoff(self, env):
        a = env.make_participant("a")
        b = env.make_participant("b")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=4)
        a.set_full_availability(date=at(1, 0))
        b.set_full_availability(date=at(1, 0))
        assert (a.availability[0].start_time, a.availability[0].end_time) == (at(1, 0), at(2, 4))
        assert (b.availability[0].start_time, b.availability[0].end_time) == (at(1, 0), at(2, DEFAULT_HOURS_PAST_MIDNIGHT_CUTOFF))

    def test_full_keyword_uses_the_users_cutoff(self, env):
        a = env.make_participant("a")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=3)
        a.set_specific_availability("full", at(1, 0).strftime("%Y-%m-%d"))
        assert (a.availability[0].start_time, a.availability[0].end_time) == (at(1, 0), at(2, 3))


class TestCutoffCommand:
    def use(self, env, user_id, hours):
        interaction = FakeInteraction(SimpleNamespace(id=user_id, name="user", nick=None))
        run(env.sched.cutoff_command.callback(interaction, hours))
        (kind, kwargs), = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"]
        return kwargs["content"]

    def test_saves_the_users_cutoff(self, env):
        self.use(env, 7, 3)
        assert cutoffs(env.sched) == {7: 3}

    def test_blank_resets_to_the_default(self, env):
        env.sched.participant_lib.update_user(7, "user", cutoff=3)
        content = self.use(env, 7, None)
        assert cutoffs(env.sched) == {}
        assert content == "Your Full Availability now extends to midnight."

    def test_default_value_is_not_saved(self, env):
        env.sched.participant_lib.update_user(7, "user", cutoff=3)
        self.use(env, 7, DEFAULT_HOURS_PAST_MIDNIGHT_CUTOFF)
        assert cutoffs(env.sched) == {}

    def test_discord_limits_hours_to_negative_6_through_23(self, sched):
        (hours,) = sched.cutoff_command.parameters
        assert (hours.min_value, hours.max_value, hours.required) == (-6, 23, False)

    @pytest.mark.parametrize("hours", [-7, 24])
    def test_rejects_out_of_range(self, env, hours):
        content = self.use(env, 7, hours)
        assert "between -6 and 23" in content
        assert cutoffs(env.sched) == {}

    @pytest.mark.parametrize("hours, time", [(-6, "6 PM"), (-2, "10 PM"), (1, "1 AM"), (12, "noon"), (23, "11 PM")])
    def test_reply_shows_the_time_of_day(self, env, hours, time):
        content = self.use(env, 7, hours)
        assert cutoffs(env.sched) == {7: hours}
        assert content == f"Your Full Availability now extends to {time}."

    def test_only_changes_the_users_own_cutoff(self, env):
        env.sched.participant_lib.update_user(8, "user", cutoff=5)
        self.use(env, 7, 3)
        assert cutoffs(env.sched) == {7: 3, 8: 5}


class TestPersistence:
    def save_users(self, sched, users):
        write_json(sched.user_persist.filename, {"users": users})

    def load(self, sched, monkeypatch):
        monkeypatch.setattr(sched.client, "loaded_json", False)
        monkeypatch.setattr(sched.client, "settings_loaded", False)
        run(sched.client.retrieve_events())

    def test_saved_with_string_keys(self, sched):
        sched.participant_lib.update_user(7, "user", cutoff=3)
        assert sched.client.user_data["users"] == [{"id": 7, "name": "user", "cutoff": 3, "timezone": "ET"}]

    def test_saved_to_the_user_data_file(self, sched, monkeypatch):
        monkeypatch.setattr(sched.client, "settings_loaded", True)
        sched.participant_lib.update_user(7, "user", cutoff=3)
        sched.save()
        assert read_json(sched.user_persist.filename)["users"][0]["cutoff"] == 3

    def test_loaded_on_startup(self, sched, guilds, monkeypatch):
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        self.save_users(sched, [{"id": 7, "name": "user", "cutoff": 3}])
        self.load(sched, monkeypatch)
        assert cutoffs(sched) == {7: 3}

    def test_users_who_left_while_offline_are_deleted_on_startup(self, sched, guilds, monkeypatch):
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        self.save_users(sched, [{"id": 7, "name": "user", "cutoff": 3}, {"id": 8, "name": "user", "cutoff": 5}])
        self.load(sched, monkeypatch)
        assert cutoffs(sched) == {7: 3}

    @pytest.mark.parametrize("contents", ["{not json", "[]"])
    def test_unreadable_data_file_is_moved_aside(self, sched, guilds, monkeypatch, tmp_path, contents):
        path = tmp_path / "event_data.json"
        path.write_text(contents)
        monkeypatch.setattr(sched.event_persist, "filename", str(path))
        self.load(sched, monkeypatch)
        assert not path.exists()
        (backup,) = tmp_path.glob("event_data.json.corrupt-*")
        assert backup.read_text() == contents
        assert sched.client.events == []

    def test_unreadable_event_data_keeps_users(self, sched, guilds, monkeypatch):
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        self.save_users(sched, [{"id": 7, "name": "user", "cutoff": 3}])
        with open(sched.event_persist.filename, "w") as file:
            file.write("{not json")
        self.load(sched, monkeypatch)
        assert cutoffs(sched) == {7: 3}

    def test_no_data_files_loads(self, sched, guilds, monkeypatch):
        self.load(sched, monkeypatch)
        assert cutoffs(sched) == {}


class TestPruning:
    def leave(self, sched, guild, user_id):
        del guild.members[user_id]
        run(sched.on_raw_member_remove(SimpleNamespace(user=SimpleNamespace(id=user_id), guild_id=guild.id)))

    def test_deleted_when_user_leaves_their_last_shared_guild(self, sched, guilds):
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        sched.participant_lib.update_user(7, "user", cutoff=3)
        self.leave(sched, guild, 7)
        assert cutoffs(sched) == {}

    def test_kept_while_user_shares_another_guild(self, sched, guilds):
        first, second = FakeGuild(), FakeGuild()
        add_member(first, 7)
        add_member(second, 7)
        guilds.extend([first, second])
        sched.participant_lib.update_user(7, "user", cutoff=3)
        self.leave(sched, first, 7)
        assert cutoffs(sched) == {7: 3}

    def test_other_users_are_untouched(self, sched, guilds):
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        sched.participant_lib.update_user(7, "user", cutoff=3)
        sched.participant_lib.update_user(8, "user", cutoff=5)
        self.leave(sched, guild, 7)
        assert cutoffs(sched) == {8: 5}

    def test_kept_while_member_cache_is_incomplete(self, sched, guilds):
        guild = FakeGuild()
        add_member(guild, 7)
        other = FakeGuild()
        other.chunked = False
        guilds.extend([guild, other])
        sched.participant_lib.update_user(7, "user", cutoff=3)
        self.leave(sched, guild, 7)
        assert cutoffs(sched) == {7: 3}

    def test_deleted_when_bot_leaves_the_only_shared_guild(self, sched, guilds):
        guild, other = FakeGuild(), FakeGuild()
        add_member(guild, 7)
        add_member(other, 8)
        guilds.extend([guild, other])
        sched.participant_lib.update_user(7, "user", cutoff=3)
        sched.participant_lib.update_user(8, "user", cutoff=5)
        guilds.remove(guild)
        run(sched.on_guild_remove(guild))
        assert cutoffs(sched) == {8: 5}


class FixedNow:
    """Pins datetime.now() in libs.participant, and the scheduler's now(), to a time of day today."""

    @staticmethod
    def install(monkeypatch, sched, hour, minute=0):
        fixed = at(0, hour, minute)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        monkeypatch.setattr(sched.participant_lib, "datetime", FixedDatetime)
        monkeypatch.setattr(sched, "now", lambda: fixed)
        return fixed


class TestNegativeCutoff:
    def test_ends_before_midnight(self, env):
        a = env.make_participant("a")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=-2)
        a.set_full_availability(date=at(1, 0))
        assert (a.availability[0].start_time, a.availability[0].end_time) == (at(1, 0), at(1, 22))

    def test_today_before_cutoff_runs_until_cutoff(self, env, monkeypatch):
        fixed = FixedNow.install(monkeypatch, env.sched, 20)
        a = env.make_participant("a")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=-2)
        a.set_full_availability()
        assert (a.availability[0].start_time, a.availability[0].end_time) == (fixed, at(0, 22))

    def test_today_after_cutoff_raises_without_changing_availability(self, env, monkeypatch):
        FixedNow.install(monkeypatch, env.sched, 23)
        a = env.make_participant("a")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=-2)
        with pytest.raises(Exception, match="ends at 10 PM .* already passed"):
            a.set_full_availability()
        assert a.availability == []
        assert not a.full_availability_flag and not a.answered

    def test_full_availability_button_reports_passed_cutoff(self, env, monkeypatch):
        FixedNow.install(monkeypatch, env.sched, 23)
        a = env.make_participant("a")
        env.sched.participant_lib.update_user(a.member.id, "user", cutoff=-2)
        event = env.make_event([a])

        async def press():
            buttons = env.sched.AvailabilityButtons(event)
            interaction = FakeInteraction(a.member)
            await buttons.full_button.callback(interaction)
            return interaction

        interaction = run(press())
        assert "already passed" in interaction.followups[0]["content"]
        assert a.availability == []


class TestFullAvailabilityTooShort:
    def press(self, env, event, member):
        async def click():
            buttons = env.sched.AvailabilityButtons(event)
            interaction = FakeInteraction(member)
            await buttons.full_button.callback(interaction)
            return interaction
        return run(click())

    def ends_in(self, env, monkeypatch, participant, minutes):
        end_time = env.sched.now() + timedelta(minutes=minutes)
        monkeypatch.setattr(participant, "get_full_availability_end", lambda date=None: end_time)

    def test_refuses_window_too_short_for_the_event(self, env, monkeypatch):
        a = env.make_participant("a")
        # Pressed at 11:48 PM with a midnight cutoff
        self.ends_in(env, monkeypatch, a, 12)
        event = env.make_event([a], duration=timedelta(minutes=30))
        interaction = self.press(env, event, a.member)
        content = interaction.followups[0]["content"]
        assert "ends at midnight, 12 minutes from now" in content and "/cutoff" in content
        assert a.availability == []
        assert not a.full_availability_flag and not a.answered

    def test_counts_the_start_delay(self, env, monkeypatch):
        a = env.make_participant("a")
        # Long enough for the 30 minute event now, but not one starting START_TIME_DELAY from now
        self.ends_in(env, monkeypatch, a, env.sched.START_TIME_DELAY + 29)
        event = env.make_event([a], duration=timedelta(minutes=30))
        interaction = self.press(env, event, a.member)
        assert "too soon" in interaction.followups[0]["content"]

    def test_accepts_window_long_enough(self, env, monkeypatch):
        a = env.make_participant("a")
        self.ends_in(env, monkeypatch, a, env.sched.START_TIME_DELAY + 30)
        event = env.make_event([a, env.make_participant("b")], duration=timedelta(minutes=30))
        self.press(env, event, a.member)
        assert a.full_availability_flag and a.answered


def test_every_command_and_option_description_fits_discord(sched):
    # Discord rejects the whole command sync if any description is over 100 characters,
    # or a right-click command's name, which is all it has, is over 32
    for command in sched.client.tree.get_commands():
        if isinstance(command, sched.app_commands.ContextMenu):
            assert len(command.name) <= 32, command.name
            continue
        assert len(command.description) <= 100, command.name
        for parameter in command.parameters:
            assert len(parameter.description) <= 100, f"{command.name} {parameter.name}"


class TestRespondTooSoon:
    """The Enter Availability form reports times that end too soon to fit the event, instead of dropping them silently."""

    def submit(self, env, monkeypatch, event, participant, blocks):
        def fake_set_specific_availability(avail_string, date_string):
            participant.availability.extend(blocks)
            participant.answered = True

        monkeypatch.setattr(participant, "set_specific_availability", fake_set_specific_availability)

        async def go():
            modal = env.sched.AvailabilityModal(event, participant, title="Respond")
            interaction = FakeInteraction(participant.member)
            await modal.on_submit(interaction)
            return interaction
        return run(go())

    def test_reports_and_drops_times_ending_too_soon(self, env, monkeypatch):
        now = env.sched.now()
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")], duration=timedelta(minutes=30))
        too_soon = TimeBlock(now, now + timedelta(minutes=env.sched.START_TIME_DELAY + 29))
        later = TimeBlock(at(1, 20), at(1, 22))
        interaction = self.submit(env, monkeypatch, event, a, [too_soon, later])
        content = interaction.followups[0]["content"]
        assert "weren't saved because they end too soon" in content
        assert f"<t:{int(too_soon.end_time.timestamp())}:t>" in content
        assert "still need to respond" not in content
        assert [(tb.start_time, tb.end_time) for tb in a.availability] == [(at(1, 20), at(1, 22))]
        assert a.answered

    def test_says_when_nothing_usable_is_left(self, env, monkeypatch):
        now = env.sched.now()
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")], duration=timedelta(minutes=30))
        interaction = self.submit(env, monkeypatch, event, a, [TimeBlock(now, now + timedelta(minutes=env.sched.START_TIME_DELAY + 29))])
        assert "still need to respond" in interaction.followups[0]["content"]
        assert a.availability == []
        assert not a.answered

    def test_times_that_fit_are_saved_without_a_message(self, env, monkeypatch):
        now = env.sched.now()
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")], duration=timedelta(minutes=30))
        fits = TimeBlock(now, now + timedelta(minutes=env.sched.START_TIME_DELAY + 30))
        interaction = self.submit(env, monkeypatch, event, a, [fits])
        assert interaction.followups == []
        assert a.answered


class TestTimezone:
    def submit(self, env, participant, event, timezone):
        async def go():
            modal = env.sched.AvailabilityModal(event, participant, title="Enter Availability")
            modal.timezone._value = timezone
            await modal.on_submit(FakeInteraction(participant.member))
        run(go())

    def form_timezone(self, env, participant, event):
        return env.sched.AvailabilityModal(event, participant, title="Enter Availability").timezone.default

    def test_form_defaults_to_et(self, env):
        a = env.make_participant("a")
        assert self.form_timezone(env, a, env.make_event([a])) == "ET"

    def test_form_prefills_last_timezone(self, env):
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")])
        self.submit(env, a, event, "PT")
        assert self.form_timezone(env, a, event) == "PT"
        (user,) = env.sched.participant_lib.users
        assert (user.id, user.name, user.timezone) == (a.member.id, a.member.name, "PT")

    @pytest.mark.parametrize("timezone", ["ET", "et", " "])
    def test_default_timezone_removes_the_user(self, env, timezone):
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")])
        self.submit(env, a, event, "PT")
        self.submit(env, a, event, timezone)
        assert env.sched.participant_lib.users == []

    def test_kept_while_cutoff_is_set(self, env):
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")])
        env.sched.participant_lib.update_user(a.member.id, a.member.name, cutoff=3)
        self.submit(env, a, event, "PT")
        self.submit(env, a, event, "ET")
        (user,) = env.sched.participant_lib.users
        assert (user.cutoff, user.timezone) == (3, "ET")

    def test_saved_and_loaded(self, sched, guilds, monkeypatch):
        sched.participant_lib.update_user(7, "user", timezone="CT")
        data = sched.client.user_data
        assert data["users"] == [{"id": 7, "name": "user", "cutoff": 0, "timezone": "CT"}]
        sched.participant_lib.users.clear()
        guild = FakeGuild()
        add_member(guild, 7)
        guilds.append(guild)
        write_json(sched.user_persist.filename, data)
        monkeypatch.setattr(sched.client, "settings_loaded", False)
        sched.load_settings()
        assert sched.participant_lib.get_timezone(7) == "CT"


def test_help_embeds_fit_discord(sched):
    # Discord rejects the whole help message if any embed limit is exceeded
    for embed in sched.HELP_TOPICS.values():
        assert len(embed) <= 6000, embed.title
        assert len(embed.description or "") <= 4096, embed.title
        assert len(embed.fields) <= 25, embed.title
        for field in embed.fields:
            assert len(field.name) <= 256 and len(field.value) <= 1024, field.name


def test_help_topics_fit_choices(sched):
    # A slash command option allows at most 25 choices, each named in up to 100 characters
    assert "overview" in sched.HELP_TOPICS
    assert len(sched.HELP_TOPICS) <= 25
    assert all(1 <= len(embed.title) <= 100 for embed in sched.HELP_TOPICS.values())


class TestHelpCommand:
    def use(self, sched, topic):
        interaction = FakeInteraction(SimpleNamespace(id=7, name="user", nick=None))
        run(sched.help_command.callback(interaction, topic))
        (kind, kwargs), = interaction.responses
        assert kind == "send_message" and kwargs["ephemeral"]
        assert kwargs["view"].has_components_v2()
        return layout_text(kwargs["view"])

    def shows_in_full(self, sched, text, topic):
        embed = sched.HELP_TOPICS[topic]
        # Nothing is cut to fit Components V2's limit
        assert sched.get_embed_heading(embed) in text
        assert sched.get_embed_fields_text(embed) in text

    def test_blank_shows_the_overview(self, sched):
        self.shows_in_full(sched, self.use(sched, None), "overview")

    @pytest.mark.parametrize("topic", ["scheduling", "locations", "commands", "buttons", "availability", "managing", "announcements"])
    def test_shows_the_chosen_topic(self, sched, topic):
        self.shows_in_full(sched, self.use(sched, topic), topic)

    def test_offers_each_topic(self, sched):
        (topic,) = sched.help_command.parameters
        assert [choice.value for choice in topic.choices] == list(sched.HELP_TOPICS)
        assert not topic.required


class TestFullAvailabilityToggle:
    def press(self, env, event, member):
        async def click():
            buttons = env.sched.AvailabilityButtons(event)
            interaction = FakeInteraction(member)
            await buttons.full_button.callback(interaction)
            return interaction
        return run(click())

    def test_pressing_it_again_clears_only_today(self, env):
        tomorrow = TimeBlock(at(1, 18), at(1, 22))
        a = env.make_participant("a", [tomorrow])
        b = env.make_participant("b")
        event = env.make_event([a, b])
        a.set_full_availability()
        assert a.full_availability_flag
        self.press(env, event, a.member)
        assert [(tb.start_time, tb.end_time) for tb in a.availability] == [(tomorrow.start_time, tomorrow.end_time)]
        assert not a.full_availability_flag and a.answered

    def test_pressing_it_again_with_nothing_else_leaves_them_unanswered(self, env):
        a = env.make_participant("a")
        event = env.make_event([a, env.make_participant("b")])
        a.set_full_availability()
        self.press(env, event, a.member)
        assert a.availability == [] and not a.answered
