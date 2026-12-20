import os
import time
from types import SimpleNamespace

import pytest

from fakes import run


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


def fake_download(env, monkeypatch, on_read=None):
    """Makes image downloads return b"png", calling on_read() while the download is in progress."""

    class FakeResponse:
        status = 200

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
