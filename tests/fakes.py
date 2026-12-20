"""Fakes standing in for discord.py objects in tests."""

import asyncio
import json
import itertools
from datetime import datetime, timedelta
from types import SimpleNamespace

from discord import ChannelType, EntityType, EventStatus, NotFound, Thread

from libs.participant import to_local

_ids = itertools.count(1000)


def next_id() -> int:
    return next(_ids)


def at(days: int, hour: int, minute: int = 0) -> datetime:
    """Local time `days` from today at hour:minute."""
    base = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return to_local((base + timedelta(days=days)).replace(hour=hour, minute=minute))


class FakeScheduledEvent:
    def __init__(self, start_time, status=EventStatus.scheduled, **kwargs):
        self.id = next_id()
        self.start_time = start_time
        self.status = status
        self.deleted = False
        # Arguments the guild event was created with, and each edit's arguments
        self.kwargs = kwargs
        self.edits = []
        # Users marked interested, listed by users()
        self.interested = []

    @property
    def name(self):
        return self.kwargs.get("name")

    @property
    def entity_type(self):
        return self.kwargs.get("entity_type", EntityType.voice)

    @property
    def channel(self):
        return self.kwargs.get("channel")

    @property
    def location(self):
        return self.kwargs.get("location")

    @property
    def end_time(self):
        return self.kwargs.get("end_time")

    @property
    def description(self):
        return self.kwargs.get("description")

    @property
    def url(self):
        # Like discord.py's, with FakeGuild's id
        return f"https://discord.com/events/5/{self.id}"

    @property
    def cover_image(self):
        return self.kwargs.get("cover_image")

    async def users(self, limit=None):
        for user in self.interested:
            yield user

    async def delete(self, reason=None):
        self.deleted = True

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def start(self, reason=None):
        # Like discord.py, which raises for guild events that aren't scheduled
        if self.status is not EventStatus.scheduled:
            raise ValueError("This scheduled event is already running.")
        self.status = EventStatus.active

    async def end(self, reason=None):
        # Like discord.py, which raises for guild events it doesn't know to be active
        if self.status is not EventStatus.active:
            raise ValueError("This scheduled event is not active.")
        self.status = EventStatus.ended

    def __repr__(self):
        return f"FakeScheduledEvent({self.start_time:%m/%d %H:%M})"


class FakeGuild:
    """Stands in for discord.Guild. create_scheduled_event yields to the loop like a real HTTP call."""

    def __init__(self, fail_on_call=None):
        self.id = 5
        self.name = "Test Server"
        self.created = []
        self.fail_on_call = fail_on_call
        self.channels = {}
        self.voice_channels = []
        self.stage_channels = []
        self.members = {}
        # Members missing from the cache that fetch_member can still find
        self.uncached_members = {}
        # Raised by fetch_member instead of looking the member up, e.g. a Discord outage
        self.fetch_member_error = None
        self.chunked = True
        # The bot's own member, whose permissions the stage channels decide
        self.me = make_member(0, "Event Scheduler", bot=True)
        # Threads started in the guild's text channels, by id
        self.threads = {}

    async def create_scheduled_event(self, start_time, **kwargs):
        await asyncio.sleep(0.01)
        if self.fail_on_call is not None and len(self.created) + 1 == self.fail_on_call:
            self.fail_on_call = None
            return None
        scheduled_event = FakeScheduledEvent(start_time, **kwargs)
        self.created.append(scheduled_event)
        return scheduled_event

    @property
    def scheduled_events(self):
        return [se for se in self.created if not se.deleted]

    def get_scheduled_event(self, scheduled_event_id):
        return next((se for se in self.created if se.id == scheduled_event_id and not se.deleted), None)

    async def fetch_scheduled_event(self, scheduled_event_id):
        scheduled_event = self.get_scheduled_event(scheduled_event_id)
        if scheduled_event is None:
            raise NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Guild Scheduled Event")
        return scheduled_event

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_member(self, member_id):
        return self.members.get(member_id)

    def get_member_named(self, name):
        return next((member for member in self.members.values() if member.name == name), None)

    def get_thread(self, thread_id):
        # Like discord.py, whose cache drops archived threads
        thread = self.threads.get(thread_id)
        return thread if thread is not None and not thread.archived and not thread.deleted else None

    async def fetch_channel(self, channel_id):
        thread = self.threads.get(channel_id)
        if thread is None or thread.deleted:
            raise NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")
        return thread

    async def fetch_member(self, member_id):
        if self.fetch_member_error is not None:
            raise self.fetch_member_error
        if member_id in self.uncached_members:
            return self.uncached_members[member_id]
        raise NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")


class FakeSentMessage:
    """Stands in for a discord.Message sent by the bot, recording edits."""

    def __init__(self, channel, **kwargs):
        self.id = next_id()
        self.channel = channel
        self.kwargs = kwargs
        self.edits = []
        self.deleted = False
        self.pinned = False
        self.jump_url = f"https://discord.com/channels/0/{getattr(channel, 'id', 0)}/{self.id}"
        # Like Discord, which flags messages sent with a Components V2 layout
        view = kwargs.get("view")
        self.flags = SimpleNamespace(components_v2=view is not None and view.has_components_v2())

    async def delete(self, delay=None):
        self.deleted = True

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self

    async def pin(self):
        self.pinned = True

    async def unpin(self):
        pass


class UnknownMessage(NotFound, LookupError):
    """Raised like discord.py's NotFound for a message that doesn't exist."""


class FakeThread(Thread):
    """Stands in for discord.Thread, which commands used in it are mapped to its channel by."""

    # Shadows discord.Thread's properties, which read Discord's state
    parent = None
    type = None

    def __init__(self, channel, name):
        self.id = next_id()
        self.parent = channel
        self.name = name
        self.archived = False
        self.deleted = False
        self.edits = []
        # Raised by edit instead of editing, e.g. missing permissions
        self.edit_error = None
        self.sent = []
        self.messages = {}
        self.added_users = []
        # Raised by add_user instead of adding, e.g. a member who can't see the thread
        self.add_user_error = None

    async def add_user(self, user):
        if self.add_user_error is not None:
            raise self.add_user_error
        self.added_users.append(user)

    async def edit(self, reason=None, **kwargs):
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(kwargs)
        for key, value in kwargs.items():
            setattr(self, key, value)
        return self

    async def send(self, **kwargs):
        # Like Discord, sending in an archived thread reopens it
        self.archived = False
        self.sent.append(kwargs)
        message = FakeSentMessage(self, **kwargs)
        self.messages[message.id] = message
        return message

    async def fetch_message(self, message_id):
        if message_id not in self.messages or self.messages[message_id].deleted:
            raise UnknownMessage(SimpleNamespace(status=404, reason="Not Found"), f"Unknown message {message_id}")
        return self.messages[message_id]


class FakeTextChannel:
    def __init__(self, channel_id=1, guild=None):
        self.id = channel_id
        self.members = []
        self.name = "scheduling"
        self.mention = f"<#{channel_id}>"
        self.sent = []
        self.messages = {}
        # The guild whose thread list started threads are added to
        self.guild = guild
        self.threads = []
        # Whether the bot has Create Public Threads here
        self.bot_can_create_threads = True
        # Raised by create_thread instead of starting one
        self.create_thread_error = None

    async def create_thread(self, name, type=None, auto_archive_duration=None, reason=None):
        if self.create_thread_error is not None:
            raise self.create_thread_error
        thread = FakeThread(self, name)
        thread.type = type
        thread.auto_archive_duration = auto_archive_duration
        self.threads.append(thread)
        if self.guild is not None:
            self.guild.threads[thread.id] = thread
        return thread

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        message = FakeSentMessage(self, **kwargs)
        self.messages[message.id] = message
        return message

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=member in self.members, create_public_threads=self.bot_can_create_threads)

    @property
    def event_sent(self):
        """What was sent in the channel and then in its threads, where event messages go."""
        return self.sent + [kwargs for thread in self.threads for kwargs in thread.sent]

    @property
    def event_messages(self):
        """The messages of the channel and its threads, by id."""
        messages = dict(self.messages)
        for thread in self.threads:
            messages.update(thread.messages)
        return messages

    async def fetch_message(self, message_id):
        if message_id not in self.messages or self.messages[message_id].deleted:
            raise UnknownMessage(SimpleNamespace(status=404, reason="Not Found"), f"Unknown message {message_id}")
        return self.messages[message_id]


class FakeVoiceChannel:
    """Stands in for discord.VoiceChannel, recording the statuses the bot sets."""

    def __init__(self, channel_id=2, name="General"):
        self.id = channel_id
        self.name = name
        self.type = ChannelType.voice
        self.members = []
        self.mention = f"<#{channel_id}>"
        self.status = None
        # Each status set, None for clearing it
        self.status_edits = []
        # Whether the bot has Set Voice Channel Status here
        self.bot_can_set_status = True
        # Raised by edit instead of setting the status, e.g. a Discord outage
        self.edit_error = None

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=True, set_voice_channel_status=self.bot_can_set_status)

    async def edit(self, status=None, reason=None):
        if self.edit_error is not None:
            raise self.edit_error
        self.status = status
        self.status_edits.append(status)


class FakeStageInstance:
    def __init__(self, channel, topic, scheduled_event_id):
        self.channel = channel
        self.topic = topic
        self.scheduled_event_id = scheduled_event_id
        self.deleted = False

    async def delete(self, reason=None):
        self.deleted = True
        self.channel.instance = None


class FakeStageChannel:
    def __init__(self, channel_id=4, name="Stage", fail_create=False):
        self.id = channel_id
        self.name = name
        self.type = ChannelType.stage_voice
        self.members = []
        self.mention = f"<#{channel_id}>"
        self.instance = None
        self.fail_create = fail_create
        # Whether the bot has Mention Everyone here, which notifying members of an opened stage needs
        self.bot_can_mention_everyone = False

    def permissions_for(self, member):
        return SimpleNamespace(mention_everyone=self.bot_can_mention_everyone, view_channel=True)

    async def create_instance(self, topic, scheduled_event, send_start_notification=False, reason=None):
        if self.fail_create or (send_start_notification and not self.bot_can_mention_everyone):
            raise RuntimeError("Missing Permissions")
        self.instance = FakeStageInstance(self, topic, scheduled_event.id)
        self.instance.send_start_notification = send_start_notification
        scheduled_event.status = EventStatus.active
        return self.instance


async def noop(*args, **kwargs):
    pass


def make_member(member_id, name, bot=False):
    return SimpleNamespace(id=member_id, name=name, nick=None, avatar=None, mention=f"<@{member_id}>", bot=bot)


def run(coro):
    return asyncio.run(coro)


def read_json(path):
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file)


def layout_text(view):
    """All the text of a Components V2 message's layout, in order."""
    from discord.ui import TextDisplay
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, TextDisplay))


def sent_text(kwargs):
    """The text of a sent message, whether it was laid out with Components V2 or put in an embed."""
    view = kwargs.get("view")
    if view is not None and view.has_components_v2():
        return layout_text(view)
    embed = kwargs["embed"]
    return "\n".join([f"## {embed.title}", embed.description or ""] + [f"**{field.name}**\n{field.value}" for field in embed.fields])


def has_buttons(kwargs):
    """Whether a sent message has any buttons."""
    from discord.ui import Button
    view = kwargs.get("view")
    return view is not None and any(isinstance(item, Button) for item in view.walk_children())
