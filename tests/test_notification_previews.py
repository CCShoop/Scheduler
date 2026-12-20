'''Each message's content starts with what it's about, since a push notification's preview only shows the start of it.'''

from types import SimpleNamespace

from libs.participant import TimeBlock
from fakes import at, layout_text, run
from test_lifecycle import make_created_event


def first_line(content):
    return content.split("\n")[0]


class TestLeadWith:
    def test_lead_comes_before_the_mentions(self, sched):
        assert sched.Event.lead_with("Created Game Night", " <@1> <@2> ") == "Created Game Night\n<@1> <@2>"

    def test_without_mentions_only_the_lead(self, sched):
        assert sched.Event.lead_with("Created Game Night", "  ") == "Created Game Night"


class TestAvailabilityMessage:
    def test_says_its_scheduling_the_event(self, env):
        event = env.make_event([env.make_participant("a")])
        content = event.get_availability_request_content()
        assert first_line(content) == f"Scheduling {event}"
        assert "Waiting for a response from:" in content

    def test_everyone_answered(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")])
        monkeypatch.setattr(env.sched.Event, "everyone_answered", property(lambda self: True))
        monkeypatch.setattr(env.sched.Event, "scheduling_status", property(lambda self: "Creating event"))
        assert event.get_availability_request_content() == f"Scheduling {event}\nEveryone has responded."

    def test_waiting_for_more_multi_event_availability(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")], multi_event=True)
        monkeypatch.setattr(env.sched.Event, "everyone_answered", property(lambda self: False))
        monkeypatch.setattr(env.sched.Event, "input_timer_running", property(lambda self: True))
        monkeypatch.setattr(env.sched.Event, "get_names_string", lambda self, **kwargs: "")
        content = event.get_availability_request_content()
        assert content.startswith(f"Scheduling {event}\nWaiting {env.sched.AVAILABILITY_COOLDOWN_SECONDS} second")

    def test_laid_out_above_the_panel(self, env):
        event = env.make_event([env.make_participant("a")])

        async def render():
            return env.sched.AvailabilityButtons(event=event)

        assert layout_text(run(render())).startswith(f"Scheduling {event}\n")


class TestEventMessage:
    def test_created(self, env):
        event, _ = make_created_event(env)
        content = event.get_event_buttons_message_content()
        assert first_line(content) == f"Created {event}"
        assert "<@" in content

    def test_created_after_the_reminder_mentions_only_whos_missing(self, env):
        event, _ = make_created_event(env)
        event.reminder_flag = True
        assert first_line(event.get_event_buttons_message_content()) == f"Created {event}"

    def test_started(self, env):
        event, _ = make_created_event(env, started=True)
        assert first_line(event.get_event_buttons_message_content()) == f"Started {event}"

    def test_ended(self, env):
        event, _ = make_created_event(env, started=True)
        assert first_line(event.get_event_buttons_message_content(end_time=env.sched.now())) == f"Ended {event}"

    def test_link_still_follows_for_the_card(self, env):
        event, scheduled_events = make_created_event(env)
        assert event.get_event_buttons_message_content().endswith(scheduled_events[0].url)


class TestReminder:
    def test_says_it_starts_soon(self, env):
        event, scheduled_events = make_created_event(env)
        content = event.get_reminder_message_content()
        assert first_line(content) == f"Reminder: {event} starts soon"
        assert content.endswith(scheduled_events[0].url)


class TestCancellations:
    def test_cancelled(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain."))
        assert layout_text(env.text_channel.event_sent[0]["view"]).startswith(f"Cancelled {event}\n<@")

    def test_cancelled_with_schedule_again(self, env):
        event = env.make_event([env.make_participant("a")])
        run(event.cancel(reason="Rain.", schedule_again=True))
        assert event.after_buttons.content.startswith(f"Cancelled {event}\n")

    def test_one_date(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3))
        run(event.cancel_occurrences([scheduled_events[2]], reason="Rain."))
        assert layout_text(env.text_channel.event_sent[-1]["view"]).startswith(f"Cancelled a date of {event}\n")

    def test_several_dates(self, env):
        event, scheduled_events = make_created_event(env, days=(1, 2, 3))
        run(event.cancel_occurrences(scheduled_events[1:], reason="Rain."))
        assert layout_text(env.text_channel.event_sent[-1]["view"]).startswith(f"Cancelled 2 dates of {event}\n")


class TestDirectMessages:
    def capture(self, member):
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        member.send = send
        return sent

    def test_last_one_to_answer(self, env):
        a = env.make_participant("a", [TimeBlock(at(1, 18), at(1, 23))])
        b = env.make_participant("b")
        sent = self.capture(b.member)
        event = env.make_event([a, b])
        event.availability_message = SimpleNamespace(jump_url="https://discord.com/channels/5/6/7")
        run(event.ping_last_participant())
        assert sent[0]["content"] == f"Waiting on you for {event}"

    def test_availability_expired(self, env):
        a = env.make_participant("a")
        sent = self.capture(a.member)
        event = env.make_event([a, env.make_participant("b")])
        event.expired_participants.append(a)
        run(event.send_expired_availability_messages())
        assert sent[0]["content"] == f"Your availability for {event} expired"
