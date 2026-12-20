'''Things that happen at the same time, such as two people pressing buttons at once, or Discord reporting changes mid-update.'''

import asyncio
from types import SimpleNamespace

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


def yielding(fake):
    """Makes a fake guild event call take a moment, as Discord does, so other tasks get a turn meanwhile."""
    async def call(*args, **kwargs):
        await asyncio.sleep(0)
        return await fake(*args, **kwargs)
    return call


class TestEndOnce:
    def test_ending_twice_at_once_moves_past_only_one_date(self, env):
        event, (first, second, third) = make_created_event(env, days=(1, 2, 3), started=True)
        first.end = yielding(first.end)

        async def both():
            await asyncio.gather(event.end(reason="End pressed"), event.end(reason="Everyone left"))

        run(both())
        assert event.scheduled_events == [second, third]
        assert event.start_times == [second.start_time, third.start_time]


    def test_ending_again_once_it_ended_leaves_the_next_date(self, env):
        # End pressed as the bot ends it, the press handled once the bot's ending finished
        event, (first, second, third) = make_created_event(env, days=(1, 2, 3), started=True)
        run(event.end(reason="Everyone left"))
        run(event.end(reason="End pressed"))
        assert event.scheduled_events == [second, third]
        assert not second.deleted


class TestRescheduleOnce:
    def test_rescheduling_twice_at_once_reschedules_once(self, env):
        event, (scheduled_event,) = make_created_event(env)
        deletes = []
        real_delete = scheduled_event.delete

        async def delete(reason=None):
            deletes.append(reason)
            await asyncio.sleep(0)
            await real_delete(reason=reason)

        scheduled_event.delete = delete

        async def both():
            await asyncio.gather(event.reschedule(), event.reschedule())

        run(both())
        assert len(deletes) == 1
        assert not event.created and event.scheduled_events == []

    def test_rescheduling_waits_for_missing_guild_events_being_made(self, env):
        event, (first, _) = make_created_event(env, days=(1, 2))
        # The second date's guild event is missing, e.g. the bot shut down partway through making them
        event.scheduled_events = [first]
        env.guild.created.append(first)

        async def both():
            # The update loop makes it, which takes Discord a moment, while Reschedule is pressed
            await asyncio.gather(event.update(), event.reschedule())

        run(both())
        assert not event.created
        assert event.scheduled_events == [] and event.start_times == []
        assert all(guild_event.deleted for guild_event in env.guild.created)

    def test_missing_guild_events_arent_made_after_a_reschedule_that_got_there_first(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2))
        first.delete = yielding(first.delete)
        event.scheduled_events = [first]
        env.guild.created.append(first)

        async def both():
            await asyncio.gather(event.reschedule(), event.update())

        run(both())
        assert not event.created and event.scheduled_events == []
        assert all(guild_event.deleted for guild_event in env.guild.created)

    def test_recreating_a_deleted_guild_event_after_a_reschedule_does_nothing(self, env):
        event, (first, second) = make_created_event(env, days=(1, 2))
        first.delete = yielding(first.delete)
        second.delete = yielding(second.delete)

        async def both():
            # Deleted in Discord as Reschedule is pressed, which gets the lock first
            reschedule = asyncio.ensure_future(event.reschedule())
            await asyncio.sleep(0)
            recreated = await event.recreate_guild_event(second.id)
            await reschedule
            return recreated

        assert run(both()) is False
        assert not event.created and event.scheduled_events == []
        assert env.guild.created == []


class TestCancellingDatesAtOnce:
    def test_each_cancels_the_date_it_chose(self, env, monkeypatch):
        event, dates = make_created_event(env, days=(1, 2, 3, 4))
        first, second, third, fourth = dates
        second.delete = yielding(second.delete)
        # Slower, so the other cancellation finishes first
        third.delete = yielding(yielding(third.delete))

        async def both():
            # Two people each cancel a date, the second one's finishing first
            await asyncio.gather(event.cancel_occurrences([third], reason="busy", canceller="a"),
                                 event.cancel_occurrences([second], reason="away", canceller="b"))

        run(both())
        assert event.scheduled_events == [first, fourth]
        assert event.start_times == [first.start_time, fourth.start_time]
        assert second.deleted and third.deleted and not fourth.deleted

    def test_the_same_date_cancelled_by_two_people_at_once(self, env):
        event, (first, second, third) = make_created_event(env, days=(1, 2, 3))
        second.delete = yielding(second.delete)

        async def both():
            await asyncio.gather(event.cancel_occurrences([second], reason="busy", canceller="a"),
                                 event.cancel_occurrences([second], reason="away", canceller="b"))

        run(both())
        assert event.scheduled_events == [first, third]
        assert event.start_times == [first.start_time, third.start_time]

    def test_a_date_that_ended_meanwhile_isnt_cancelled_by_position(self, env):
        event, (first, second, third) = make_created_event(env, days=(1, 2, 3), started=True)
        third.delete = yielding(third.delete)

        async def both():
            cancel = asyncio.ensure_future(event.cancel_occurrences([third], reason="busy", canceller="a"))
            await asyncio.sleep(0)
            # The first date ends while the third is being deleted, moving the rest up
            await event.end()
            await cancel

        run(both())
        assert event.scheduled_events == [second]
        assert event.start_times == [second.start_time]


class TestLoopsOverEvents:
    def test_ending_updates_every_other_event_even_if_one_is_removed_meanwhile(self, env, monkeypatch):
        event, _ = make_created_event(env, started=True)
        others = [make_created_event(env)[0] for _ in range(2)]
        synced = []

        async def sync_start_button(other):
            synced.append(other)
            # e.g. Forget pressed on another event meanwhile
            if other is others[0] and other in env.sched.client.events:
                env.sched.client.events.remove(other)

        monkeypatch.setattr(env.sched.Event, "sync_start_button", sync_start_button)
        monkeypatch.setattr(env.sched.Event, "shares_voice_channel", lambda self, other: True)
        run(event.end())
        assert synced == others


class TestFinishedEventsStayFinished:
    def button(self, view, label):
        return next(item for item in view.walk_children() if getattr(item, "label", None) == label)

    def test_buttons_pressed_as_the_last_date_ends_dont_bring_it_back(self, env):
        event, _ = make_created_event(env, started=True)
        member = event.participants[0].member

        async def press_after_it_ended():
            buttons = env.sched.EventButtons(event)
            await event.end(reason="Everyone left")
            interactions = []
            for label in (buttons.unsubscribe_label, buttons.end_label):
                interaction = FakeInteraction(member)
                await self.button(buttons, label).callback(interaction)
                interactions.append(interaction)
            return interactions

        for interaction in run(press_after_it_ended()):
            assert interaction.responses == [("send_message", {"content": f"{event} is over.", "ephemeral": True})]
        assert event not in env.sched.client.events

    def test_availability_buttons_of_a_discarded_event(self, env):
        event = env.make_event([env.make_participant("a")])
        member = event.participants[0].member

        async def press_after_discard():
            buttons = env.sched.AvailabilityButtons(event)
            await event.remove()
            interaction = FakeInteraction(member)
            await self.button(buttons, buttons.full_label).callback(interaction)
            return interaction

        interaction = run(press_after_discard())
        assert interaction.responses[-1][1]["content"] == f"{event} is over."
        assert event not in env.sched.client.events
        assert not event.participants[0].full_availability_flag


class TestReconnectingWhileLoading:
    def test_the_update_loop_waits_for_saved_events_to_load(self, env, monkeypatch):
        steps = []

        async def retrieve_events():
            if env.sched.client.loaded_json:
                return
            env.sched.client.loaded_json = True
            steps.append("loading")
            # Discord reconnects meanwhile, calling on_ready again
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            steps.append("loaded")

        running = []
        update = SimpleNamespace(is_running=lambda: bool(running), start=lambda: running.append(1) or steps.append("update loop"))
        monkeypatch.setattr(env.sched.client, "loaded_json", False)
        monkeypatch.setattr(env.sched.client, "retrieve_events", retrieve_events)
        monkeypatch.setattr(env.sched.client, "change_presence", lambda **kwargs: asyncio.sleep(0))
        monkeypatch.setattr(env.sched.client, "server_is_running", False)

        async def start_server():
            env.sched.client.server_is_running = True
            steps.append("server")

        monkeypatch.setattr(env.sched.client, "start_server", start_server)
        monkeypatch.setattr(env.sched, "update", update)
        monkeypatch.setattr(env.sched, "startup_lock", asyncio.Lock())

        async def twice():
            await asyncio.gather(env.sched.on_ready(), env.sched.on_ready())

        run(twice())
        assert steps == ["loading", "loaded", "server", "update loop"]
