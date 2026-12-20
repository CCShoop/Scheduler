'''Things that happen at the same time, such as two people pressing buttons at once, or Discord reporting changes mid-update.'''

import asyncio

from fakes import at, run
from test_lifecycle import FakeInteraction, make_created_event


class TestOneThread:
    def test_messages_sent_at_once_share_one_thread(self, env, monkeypatch):
        event = env.make_event([env.make_participant("a")])
        real_create_thread = env.text_channel.create_thread

        async def slow_create_thread(**kwargs):
            # Discord takes a moment, which lets the other message get there meanwhile
            await asyncio.sleep(0)
            return await real_create_thread(**kwargs)

        monkeypatch.setattr(env.text_channel, "create_thread", slow_create_thread)

        async def both():
            return await asyncio.gather(event.get_message_channel(), event.get_message_channel())

        first, second = run(both())
        assert first is second
        assert len(env.text_channel.threads) == 1


class TestScheduleAgainOnce:
    def setup(self, env, monkeypatch):
        event, _ = make_created_event(env)
        run(event.cancel(reason="nope", canceller="a", schedule_again=True))
        (after_buttons,) = env.sched.client.schedule_again_events
        calls = []

        async def fake(**kwargs):
            # Making the event takes a moment, which lets another form's submission in meanwhile
            await asyncio.sleep(0)
            calls.append(kwargs)

        monkeypatch.setattr(env.sched, "schedule", fake)
        monkeypatch.setattr(env.sched, "create", fake)
        monkeypatch.setattr(env.sched, "parse_start_time", lambda text: at(2, 20))
        return event, after_buttons, calls

    @staticmethod
    def modal(env, event, after_buttons, start_time=""):
        modal = env.sched.ScheduleAgainModal(event=event, after_buttons=after_buttons, title="Schedule Event Again")
        modal.event_name._value = event.name
        modal.event_duration._value = "60"
        modal.event_start_time._value = start_time
        return modal

    def test_two_forms_submitted_at_once_schedule_it_once(self, env, monkeypatch):
        event, after_buttons, calls = self.setup(env, monkeypatch)
        first, second = FakeInteraction(event.participants[0].member), FakeInteraction(event.participants[0].member)

        async def both():
            # Modals need a running event loop
            modals = [self.modal(env, event, after_buttons), self.modal(env, event, after_buttons)]
            await asyncio.gather(modals[0].on_submit(first), modals[1].on_submit(second))

        run(both())
        assert len(calls) == 1
        assert second.followups[-1]["content"] == f"{event} was already scheduled again or forgotten."
        assert env.sched.client.schedule_again_events == []

    def test_a_form_submitted_after_forget_does_nothing(self, env, monkeypatch):
        event, after_buttons, calls = self.setup(env, monkeypatch)
        interaction = FakeInteraction(event.participants[0].member)

        async def submit_after_forget():
            modal = self.modal(env, event, after_buttons)
            await after_buttons.remove()
            await modal.on_submit(interaction)

        run(submit_after_forget())
        assert calls == []
        assert "already scheduled again or forgotten" in interaction.followups[-1]["content"]

    def test_a_bad_start_time_keeps_the_buttons_to_try_again(self, env, monkeypatch):
        event, after_buttons, calls = self.setup(env, monkeypatch)

        def bad_start_time(text):
            raise ValueError("Unrecognized time")

        monkeypatch.setattr(env.sched, "parse_start_time", bad_start_time)
        interaction = FakeInteraction(event.participants[0].member)

        async def submit():
            await self.modal(env, event, after_buttons, start_time="whenever").on_submit(interaction)

        run(submit())
        assert calls == []
        assert interaction.followups[-1]["content"].startswith("Error: Unrecognized time")
        assert env.sched.client.schedule_again_events == [after_buttons]

    def test_a_form_without_buttons_still_schedules(self, env, monkeypatch):
        event, _, calls = self.setup(env, monkeypatch)

        async def submit():
            await self.modal(env, event, None).on_submit(FakeInteraction(event.participants[0].member))

        run(submit())
        assert len(calls) == 1

    def test_forget_pressed_twice_at_once(self, env, monkeypatch):
        _, after_buttons, _ = self.setup(env, monkeypatch)

        async def both():
            await asyncio.gather(after_buttons.remove(), after_buttons.remove())

        run(both())
        assert env.sched.client.schedule_again_events == []


class TestShutdown:
    def test_events_removed_meanwhile_dont_skip_the_rest(self, env, monkeypatch):
        first = env.make_event([env.make_participant("a")])
        second = env.make_event([env.make_participant("b")])
        env.sched.client.events[:] = [first, second]
        updated = []

        async def update_messages(event):
            updated.append(event)
            # e.g. Forget pressed while shutting down
            if event is first:
                env.sched.client.events.remove(first)

        monkeypatch.setattr(env.sched.Event, "update_messages", update_messages)
        monkeypatch.setattr(env.sched.client, "close", lambda: asyncio.sleep(0))
        run(env.sched.disable_and_close())
        assert updated == [first, second]
