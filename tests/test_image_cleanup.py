import os
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from fakes import run
from test_lifecycle import FakeInteraction


@pytest.fixture
def images(env, tmp_path, monkeypatch):
    """A working directory for image files, with the cleanup due to run once the saved events have loaded."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(env.sched, "images_cleaned_up_at", None)
    monkeypatch.setattr(env.sched.client, "events_loaded", True)

    def make(file_name, age_minutes=60):
        path = tmp_path / file_name
        path.write_bytes(b"png")
        modified_at = time.time() - age_minutes * 60
        os.utime(path, (modified_at, modified_at))
        return path

    return make


class TestCleanUpImages:
    def test_waits_for_saved_events_to_load(self, env, images, monkeypatch):
        # A saved event that hasn't loaded yet still uses its image
        image = images("Not Loaded Yet.png")
        monkeypatch.setattr(env.sched.client, "events_loaded", False)
        env.sched.clean_up_images()
        assert image.exists()
        assert env.sched.images_cleaned_up_at is None

    def test_deletes_images_no_event_uses(self, env, images):
        leftover = images("Old Event.png")
        env.sched.clean_up_images()
        assert not leftover.exists()

    def test_keeps_images_of_events(self, env, images):
        event = env.make_event([env.make_participant("a")])
        image = images(event.image_path)
        env.sched.clean_up_images()
        assert image.exists()

    def test_keeps_images_of_schedule_again_events(self, env, images):
        event = env.make_event([env.make_participant("a")])
        env.sched.client.events.remove(event)
        env.sched.client.schedule_again_events.append(SimpleNamespace(event=event))
        image = images(event.image_path)
        env.sched.clean_up_images()
        assert image.exists()

    def test_keeps_image_of_renamed_event(self, env, images):
        event = env.make_event([env.make_participant("a")])
        image = images(event.image_path)
        event.name = "Renamed"
        env.sched.clean_up_images()
        assert image.exists()

    def test_keeps_new_images(self, env, images):
        # /create downloads an event's image before adding the event
        downloading = images("New Event.png", age_minutes=1)
        env.sched.clean_up_images()
        assert downloading.exists()

    def test_ignores_other_files(self, env, images):
        other = images("data.json")
        env.sched.clean_up_images()
        assert other.exists()

    def test_runs_once_per_interval(self, env, images):
        env.sched.clean_up_images()
        leftover = images("Old Event.png")
        env.sched.clean_up_images()
        assert leftover.exists()
        env.sched.images_cleaned_up_at -= env.sched.IMAGE_CLEANUP_INTERVAL
        env.sched.clean_up_images()
        assert not leftover.exists()

    def test_image_is_written_only_after_download(self, env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        event = env.make_event([env.make_participant("a")], image_url="https://example.invalid/image.png")
        seen_during_download = []
        fake_download(env, monkeypatch, lambda: seen_during_download.append(os.path.exists(event.image_path)))
        run(event.save_image_to_file())
        assert seen_during_download == [False]
        assert (tmp_path / event.image_path).read_bytes() == b"png"

    @pytest.mark.parametrize("name", ["あ" * 100, "Fate/Zero"])
    def test_image_is_named_by_event_id(self, env, tmp_path, monkeypatch, name):
        monkeypatch.chdir(tmp_path)
        event = env.make_event([env.make_participant("a")], image_url="https://example.invalid/image.png")
        event.name = name
        fake_download(env, monkeypatch)
        run(event.save_image_to_file())
        assert event.image_path == f"{event.id}.png"
        assert (tmp_path / event.image_path).read_bytes() == b"png"
        assert event.image_url is not None


class TestExpiringLinks:
    """Discord's image links can expire before everyone has answered."""

    URL = "https://example.invalid/image.png"

    def schedule(self, env):
        env.make_participant("b")
        return run(env.sched.schedule(event_name="Game Night", guild=env.guild, text_channel=env.text_channel,
                                      voice_channel=env.voice_channel, image_url=self.URL))

    def test_image_is_downloaded_when_scheduled(self, env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        fake_download(env, monkeypatch)
        event = self.schedule(env)
        assert (tmp_path / event.image_path).read_bytes() == b"png"
        # The link has expired by the time the event is created
        fake_download(env, monkeypatch, status=404)
        event.start_times = [env.sched.now() + timedelta(days=1)]
        run(event.make_scheduled_events())
        assert event.scheduled_events[0].edits == [{"image": b"png"}]
        assert event.image_url == self.URL

    def test_failed_download_is_retried_at_creation(self, env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        fake_download(env, monkeypatch, status=503)
        event = self.schedule(env)
        assert not event.has_image_saved
        assert event.image_url == self.URL
        fake_download(env, monkeypatch)
        event.start_times = [env.sched.now() + timedelta(days=1)]
        run(event.make_scheduled_events())
        assert event.scheduled_events[0].edits == [{"image": b"png"}]

    def test_name_taken_during_download(self, env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        other_event = env.make_event([env.make_participant("a")])

        def take_name():
            other_event.name = "Game Night"

        fake_download(env, monkeypatch, take_name)
        with pytest.raises(Exception, match="already have an event called Game Night"):
            self.schedule(env)
        assert env.sched.client.events == [other_event]
        assert list(tmp_path.glob("*.png")) == []


class TestScheduleAgainImage:
    URL = "https://example.invalid/image.png"

    @pytest.fixture
    def event(self, env, tmp_path, monkeypatch):
        """A cancelled event with Schedule Again buttons, whose image link has expired."""
        monkeypatch.chdir(tmp_path)
        event = env.make_event([env.make_participant("a")], image_url=self.URL)
        (tmp_path / event.image_path).write_bytes(b"saved")
        run(event.cancel(schedule_again=True))
        fake_download(env, monkeypatch, status=404)
        return event

    def submit(self, env, event, start_time="", image_url=URL):
        modal = env.sched.ScheduleAgainModal(event=event, after_buttons=event.after_buttons, title="Schedule Again")
        for item, value in [(modal.event_name, "Again"), (modal.event_duration, "60"), (modal.event_image_url, image_url),
                            (modal.event_start_time, start_time), (modal.event_description, "")]:
            item._value = value
        run(modal.on_submit(FakeInteraction(event.participants[0].member)))
        (new_event,) = env.sched.client.events
        return new_event

    def test_image_is_kept_until_forgotten(self, event):
        assert event.has_image_saved
        run(event.after_buttons.remove())
        assert not event.has_image_saved

    @pytest.mark.parametrize("start", [False, True])
    def test_saved_image_is_reused(self, env, event, tmp_path, start):
        start_time = (env.sched.now() + timedelta(days=1)).isoformat() if start else ""
        new_event = self.submit(env, event, start_time)
        assert new_event.created == start
        assert new_event.image_url == self.URL
        assert new_event.get_image() == b"saved"
        # The old event's copy is gone along with its buttons
        assert [path.name for path in tmp_path.glob("*.png")] == [new_event.image_path]
        if start:
            assert new_event.scheduled_events[0].edits == [{"image": b"saved"}]

    def test_changed_link_is_downloaded(self, env, event, monkeypatch):
        fake_download(env, monkeypatch)
        new_event = self.submit(env, event, image_url="https://example.invalid/new.png")
        assert new_event.get_image() == b"png"

    def test_removed_link_leaves_image_out(self, env, event):
        new_event = self.submit(env, event, image_url="")
        assert new_event.image_url is None
        assert not new_event.has_image_saved

    def test_downloads_image_that_cannot_be_copied(self, env, event, monkeypatch):
        fake_download(env, monkeypatch)

        def fail(source, target):
            raise OSError("missing")

        monkeypatch.setattr(env.sched.shutil, "copyfile", fail)
        assert self.submit(env, event).get_image() == b"png"


def fake_download(env, monkeypatch, on_read=None, status=200):
    """Makes image downloads return b"png" with the status, calling on_read() while the download is in progress."""

    class FakeResponse:
        def __init__(self):
            self.status = status

        async def read(self):
            if on_read is not None:
                on_read()
            return b"png"

    class FakeContext:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def get(self, url):
            return FakeContext(FakeResponse())

    monkeypatch.setattr(env.sched.aiohttp, "ClientSession", lambda: FakeContext(FakeSession()))
