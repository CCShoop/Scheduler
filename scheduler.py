'''Written by Cael Shoop.'''

import os
import math
import shutil
import uuid
import signal
import logging
import asyncio
import aiohttp
from typing import Literal
from dotenv import load_dotenv
from typing import Callable, Optional
from datetime import datetime, timedelta
from discord import (app_commands, Interaction, Intents, Client, Embed, Color, Activity,
                     ButtonStyle, EntityType, TextChannel, ActivityType, Status, EventStatus,
                     VoiceChannel, StageChannel, Message, SelectOption, ScheduledEvent, ChannelType,
                     Guild, Member, Role, PrivacyLevel, User, utils, NotFound, DiscordServerError, TextStyle, SeparatorSpacing,
                     Thread, HTTPException)
from discord.ui import (View, LayoutView, Button, Modal, TextInput, TextDisplay, Select, ChannelSelect, UserSelect, RoleSelect, Label,
                        Checkbox, Container, Section, Thumbnail, Separator, ActionRow, Item)
from discord.ext import tasks

from libs.persistence import Persistence
from libs.backups import Backups
import libs.participant as participant_lib
import libs.announcer as announcer_lib
from libs.announcer import Announcer
from libs.participant import Participant, TimeBlock, add_local_days, print_date_time, print_time, print_time_until, to_local
from libs.help import HELP_TOPICS
from server import Server

# .env
load_dotenv()

# Logger setup
logger = logging.getLogger("Event Scheduler")
logger.setLevel(logging.DEBUG)
formatter = logging.Formatter(fmt='[Scheduler] [%(asctime)s] [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

# UTF-8 whatever the system's default encoding, so lines with e.g. Japanese event names are never lost
file_handler = logging.FileHandler('scheduler.log', encoding='utf-8')
file_handler.setLevel(logging.DEBUG)
file_handler.setFormatter(formatter)

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.DEBUG)
console_handler.setFormatter(formatter)

logger.addHandler(file_handler)
logger.addHandler(console_handler)

# Persistence, in separate files so losing one kind of data doesn't lose the others
event_persist = Persistence('event_data.json')
user_persist = Persistence('user_data.json')
guild_persist = Persistence('guild_data.json')
DATA_FILES = (event_persist, user_persist, guild_persist)
# Everything was saved in one file before it was split, and is moved into the files above on startup
legacy_persist = Persistence('data.json')
# Hourly snapshots of the data files, kept for 2 days, then one a day for 30 days
backups = Backups('backups', [persist.filename for persist in (*DATA_FILES, legacy_persist)])

# Reads out events starting and ending in their voice channels
announcer = Announcer()

# Literals
INCLUDE = 'INCLUDE'
EXCLUDE = 'EXCLUDE'
INCLUDE_EXCLUDE: Literal = Literal[INCLUDE, EXCLUDE]
# The commands' third choice, an event of just the user's, which others join by clicking Interested on it
JUST_ME = 'JUST_ME'
# The commands' choices for who takes part, by name
PARTICIPANT_CHOICES = [app_commands.Choice(name="Just Me", value=JUST_ME),
                       app_commands.Choice(name="Include User(s)", value=INCLUDE),
                       app_commands.Choice(name="Exclude User(s)", value=EXCLUDE)]

# Time in seconds to wait before making multi-event events
AVAILABILITY_COOLDOWN_SECONDS = 30

# Time between attempts to look up participants that could not be found when loading an event
PARTICIPANT_RESOLVE_RETRY: timedelta = timedelta(minutes=1)

# Time in minutes to delay "immediate" start. Discord requires a scheduled event to start in the future
START_TIME_DELAY = 1

# Time in minutes before an event start time to send reminder
REMINDER_TIME_MINUTES = 15

# Time in seconds between updates
UPDATE_INTERVAL: int = 1

# Default length of events in minutes
DEFAULT_EVENT_DURATION: int = 30
MAX_EVENT_DURATION: int = 24 * 60

# Discord's limit for a guild event's name
MAX_EVENT_NAME_LENGTH: int = 100

# Default time between events in minutes
EVENT_BUFFER_MINUTES: int = 0
# Typed locations of events whose voice or stage channel was deleted, until a new one is chosen.
# The trailing space keeps typed locations from matching them, since those are stripped.
DELETED_VOICE_CHANNEL_LOCATION: str = "Deleted Voice Channel "
DELETED_STAGE_CHANNEL_LOCATION: str = "Deleted Stage Channel "
DELETED_CHANNEL_LOCATIONS: tuple = (DELETED_VOICE_CHANNEL_LOCATION, DELETED_STAGE_CHANNEL_LOCATION)

# Seconds to wait before deleting a followup message
FOLLOWUP_DELAY_SECONDS: int = 3

# Time before an unscheduled event is cleared
DEFAULT_EVENT_TIMEOUT_DAYS: int = 7
MAX_EVENT_TIMEOUT_DAYS: int = 30
DEFAULT_EVENT_TIMEOUT: timedelta = timedelta(days=DEFAULT_EVENT_TIMEOUT_DAYS)

SCHEDULE_AGAIN_TIMEOUT_DAYS: int = 8
SCHEDULE_AGAIN_TIMEOUT: timedelta = timedelta(days=SCHEDULE_AGAIN_TIMEOUT_DAYS)

RESEND_INTERVAL_HOURS: int = 24
# Discord's longest inactivity before a thread is archived, in minutes
THREAD_AUTO_ARCHIVE_MINUTES: int = 10080
# Discord's error code for changing a message in an archived thread
ARCHIVED_THREAD_ERROR_CODE: int = 50083
# How long renaming a thread is waited on, since Discord only allows two renames every 10 minutes
# and discord.py would otherwise wait out the limit
THREAD_RENAME_TIMEOUT_SECONDS: int = 10

RESEND_INTERVAL: timedelta = timedelta(hours=RESEND_INTERVAL_HOURS)

# Time after an occurrence's end time to cancel it if it was never started
MISSED_OCCURRENCE_GRACE: timedelta = timedelta(hours=1)
# How long to wait after a guild event is changed in Discord before undoing it, so that several changes in a row
# are undone together and the bot's own edits have returned
GUILD_EVENT_RESTORE_DELAY_SECONDS: float = 3
# Start and end times this close to the bot's count as unchanged, since Discord may round them
GUILD_EVENT_TIME_TOLERANCE: timedelta = timedelta(minutes=1)
# How often to check that the voice channel prompt message still exists, to send a new one if it was deleted
VOICE_CHANNEL_PROMPT_CHECK_INTERVAL: timedelta = timedelta(minutes=5)

# A running voice event ends once at least ATTENDEES_LEFT_FRACTION of its attendees have been out of
# the voice channel for longer than ATTENDEES_LEFT_GRACE, if it had at least ATTENDEES_LEFT_MIN_GROUP attendees.
# Larger groups only need to be down to ATTENDEES_REMAINING_CAP attendees.
ATTENDEES_LEFT_MIN_GROUP: int = 4
ATTENDEES_LEFT_FRACTION: float = 0.5
ATTENDEES_REMAINING_CAP: int = 5
ATTENDEES_LEFT_GRACE: timedelta = timedelta(minutes=5)

# Time before an occurrence's start time that its start button becomes enabled.
# At least START_TIME_DELAY, so events scheduled to start "immediately" can be started right away.
START_BUTTON_LEAD: timedelta = timedelta(minutes=max(REMINDER_TIME_MINUTES, START_TIME_DELAY))

# How long a non-participant who presses an event's cancel button is blocked from its buttons
BLOCK_DURATION: timedelta = timedelta(minutes=5)

# How long after someone clicks Interested or presses a created event's Unsubscribe / Resubscribe button that the button
# is refused, so that pressing it right after Interested resubscribed them doesn't unsubscribe them again
SUBSCRIPTION_COOLDOWN: timedelta = timedelta(seconds=30)


# Time between cleanups of image files left behind by events the bot no longer has
IMAGE_CLEANUP_INTERVAL: timedelta = timedelta(minutes=10)
# Image files newer than this are kept, since /create downloads an event's image before adding the event
IMAGE_CLEANUP_MIN_AGE: timedelta = timedelta(minutes=10)


def now() -> datetime:
    return datetime.now().astimezone().replace(second=0, microsecond=0)


def get_thread_name(event_name: str) -> str:
    """Gets the name of an event's thread, marked as the event's so that it doesn't look like any other thread."""
    return f"Event: {event_name}"[:100]


# When images were last cleaned up, None until the first cleanup
images_cleaned_up_at: Optional[datetime] = None


def clean_up_images() -> None:
    """
    Deletes image files every IMAGE_CLEANUP_INTERVAL that don't belong to an event or schedule again event,
    and are older than IMAGE_CLEANUP_MIN_AGE.
    """
    global images_cleaned_up_at
    # Saved events still loading would look like they have no image
    if not client.events_loaded:
        return
    current_time = datetime.now().astimezone()
    if images_cleaned_up_at is not None and current_time - images_cleaned_up_at < IMAGE_CLEANUP_INTERVAL:
        return
    images_cleaned_up_at = current_time
    events = client.events + [after_buttons.event for after_buttons in client.schedule_again_events]
    # Compared by path rather than name, since an event keeps its image path when renamed
    kept_paths = {os.path.abspath(event.image_path) for event in events}
    for file_name in os.listdir('.'):
        if not file_name.lower().endswith('.png') or os.path.abspath(file_name) in kept_paths:
            continue
        try:
            modified_at = datetime.fromtimestamp(os.path.getmtime(file_name)).astimezone()
            if current_time - modified_at < IMAGE_CLEANUP_MIN_AGE:
                continue
            os.remove(file_name)
            logger.info(f"Deleted image file {file_name}, which no event uses")
        except Exception as e:
            logger.error(f"Error deleting unused image file {file_name}: {e}")


def save() -> None:
    """
    Saves the bot's events, users' settings, and guilds' settings to their data files.

    Each file is only written once its saved data has been loaded, since until then
    the data in memory is only part of the saved data, and writing it would delete the rest.
    """
    if client.settings_loaded:
        user_persist.write(client.user_data)
        guild_persist.write(client.guild_data)
    if client.events_loaded:
        event_persist.write(client.event_data)


def read_data_file(persist: Persistence) -> Optional[dict]:
    """
    Reads a data file. If it can't be read, moves it aside so saving can't overwrite it, and returns None.
    """
    try:
        data = persist.read()
        if data is not None and not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return data
    except Exception as e:
        backup = persist.quarantine()
        logger.critical(f"{persist.filename} is unreadable ({e}); moved it to {backup} and starting without its data")
        return None


def migrate_legacy_data() -> None:
    """
    Splits the single data file used before the data was split into the event, user, and guild data files.
    The old file is deleted, since load_settings backs it up first, and the backup is pruned like any other.
    """
    if not os.path.exists(legacy_persist.filename):
        return
    if any(os.path.exists(persist.filename) for persist in DATA_FILES):
        logger.warning(f"Ignoring {legacy_persist.filename}, since the split data files already exist")
        return
    data = read_data_file(legacy_persist)
    if data is None:
        return
    event_persist.write({'events': data.get('events', []),
                         'schedule_again_events': data.get('schedule_again_events', [])})
    user_persist.write({'users': data.get('users', [])})
    guild_persist.write({guild_id: {'tts_engine': engine} for guild_id, engine in data.get('tts_engines', {}).items()})
    os.remove(legacy_persist.filename)
    logger.info(f"Split {legacy_persist.filename} into the event, user, and guild data files")


# Guilds whose stages notify their members when the bot opens them for an event, set with /stagenotify
stage_notification_guilds: set[int] = set()


def load_settings() -> None:
    """
    Loads users' and guilds' saved settings, which don't depend on anything from Discord.
    """
    if client.settings_loaded:
        return
    # Before anything on startup can change the data files
    try:
        backups.back_up()
    except Exception as e:
        logger.exception(f"Error backing up data files: {e}")
    migrate_legacy_data()
    saved_users = read_data_file(user_persist) or {}
    for user_data in saved_users.get('users', []):
        try:
            participant_lib.users.append(participant_lib.User.from_dict(user_data))
        except Exception as e:
            logger.error(f"Could not load saved settings of user {user_data}: {e}")
    saved_guilds = read_data_file(guild_persist) or {}
    for guild_id, settings in saved_guilds.items():
        try:
            engine = settings.get('tts_engine')
            if engine in announcer_lib.ENGINES:
                announcer_lib.guild_engines[int(guild_id)] = engine
            for text_channel_id, channel_engine in settings.get('channel_tts_engines', {}).items():
                if channel_engine in announcer_lib.ENGINES:
                    announcer_lib.set_channel_engine(int(guild_id), int(text_channel_id), channel_engine)
            if settings.get('stage_notifications') is True:
                stage_notification_guilds.add(int(guild_id))
        except Exception as e:
            logger.error(f"Could not load saved settings of guild {guild_id}: {e}")
    client.settings_loaded = True


def get_time_str_from_minutes(minutes: int) -> str:
    """
    Makes a formatted string including weeks, days, hours, and minutes.

    Arguments
    ---------
    minutes: :class:`int`
        The number of minutes to format.
    """
    if minutes < 0:
        minutes *= -1
    output = []
    weeks = int(minutes // 60 // 24 // 7)
    if weeks != 0:
        output.append(f"{weeks} weeks" if weeks != 1 else "1 week")
    days = int(minutes // 60 // 24 % 7)
    if days != 0:
        output.append(f"{days} days" if days != 1 else "1 day")
    hours = int(minutes // 60 % 24)
    if hours != 0 and weeks == 0:
        output.append(f"{hours} hours" if hours != 1 else "1 hour")
    mins = int(minutes % 60)
    if mins != 0 and weeks == 0 and days == 0:
        output.append(f"{mins} minutes" if mins != 1 else "1 minute")
    if mins == 0 and hours == 0 and days == 0 and weeks == 0:
        output.append("0 minutes")
    return ", ".join(output)


# Add a 0 if the digit is < 10
def double_digit_string(digit_string: str) -> str:
    """
    Adds 0 if a digit string is < 10.

    Arguments
    ---------
    digit_string: :class`str`
        The digit string that may need a 0 inserted at the beginning.

    Returns
    -------
    digit_string: :class`str`
        The digit string with a 0 appended if appropriate.

    Raises
    -------
    ValueError
        An invalid string was passed in.
    """
    try:
        if int(digit_string) < 10 and len(digit_string) == 1:
            digit_string = '0' + digit_string
    except ValueError as e:
        raise e
    except Exception as e:
        raise e
    return digit_string


# Parse start time string
def parse_start_time(start_time: str) -> datetime:
    try:
        start_time_obj = datetime.fromisoformat(start_time)
        # An ISO time without a UTC offset is local time
        if start_time_obj.tzinfo is None:
            start_time_obj = to_local(start_time_obj)
    except Exception as e:
        try:
            start_time = start_time.strip()
            start_time = start_time.replace(':', '')
            if len(start_time) == 1 or len(start_time) == 2:
                start_time = start_time + '00'
            if len(start_time) == 3:
                start_time = '0' + start_time
            elif len(start_time) != 4:
                logger.info(f"Start time was not in iso format: {e}")
                raise Exception("Invalid start time format. Examples: \"1630\" or \"00:30\"")
            hour = int(start_time[:2])
            minute = int(start_time[2:])
            start_time_obj = to_local(now().replace(hour=hour, minute=minute))
        except Exception:
            logger.info(f"Start time was not in iso format: {e}")
            raise Exception("Invalid start time format. Examples: \"1630\" or \"00:30\"")
    while start_time_obj <= now():
        start_time_obj = add_local_days(start_time_obj, 1)
    return start_time_obj


# Discord's limit for an external guild event's location
MAX_LOCATION_LENGTH = 100
# Prefixes of the location suggestions, which some clients submit along with the text instead of the suggestion's value
LOCATION_SUGGESTION_PREFIXES = ('🔊', '🎙️', '🎙', '📍')
# Discord's limit for a guild event's description
MAX_DESCRIPTION_LENGTH = 1000
# Entered as /edit's description to remove it, since a slash command option can't be set to blank
CLEAR_DESCRIPTION = "none"
# The description guild events were created with before events had their own
LEGACY_GUILD_EVENT_DESCRIPTION = "Bot-generated event"

# Slash command option types, which Discord enforces before the command reaches the bot
EventName = app_commands.Range[str, 1, MAX_EVENT_NAME_LENGTH]
Location = app_commands.Range[str, 1, MAX_LOCATION_LENGTH]
Description = app_commands.Range[str, 1, MAX_DESCRIPTION_LENGTH]
Duration = app_commands.Range[int, 0, MAX_EVENT_DURATION]
CreateDuration = app_commands.Range[int, 1, MAX_EVENT_DURATION]
TimeoutDays = app_commands.Range[int, 1, MAX_EVENT_TIMEOUT_DAYS]


def validate_event_options(event_name: Optional[str] = None,
                           duration: Optional[int] = None,
                           timeout_days: Optional[int] = None,
                           min_duration: int = 0,
                           description: Optional[str] = None) -> None:
    """
    Checks event options that didn't come through a slash command, e.g. a modal or a json packet.
    Created events pass a min_duration of 1, since only scheduling can work out a duration of 0.

    Raises
    ------
    Exception
        A message describing the invalid option.
    """
    if event_name is not None and not 1 <= len(event_name) <= MAX_EVENT_NAME_LENGTH:
        raise Exception(f"Event name must be 1 to {MAX_EVENT_NAME_LENGTH} characters.")
    if description is not None and len(description) > MAX_DESCRIPTION_LENGTH:
        raise Exception(f"Description must be {MAX_DESCRIPTION_LENGTH} characters or fewer.")
    if duration is not None and not min_duration <= duration <= MAX_EVENT_DURATION:
        raise Exception(f"Duration must be {min_duration} to {MAX_EVENT_DURATION} minutes.")
    if timeout_days is not None and not 1 <= timeout_days <= MAX_EVENT_TIMEOUT_DAYS:
        raise Exception(f"Timeout must be 1 to {MAX_EVENT_TIMEOUT_DAYS} days.")


def clean_description(description: Optional[str]) -> Optional[str]:
    """A description without surrounding whitespace, or None if it's blank, so that it's left out."""
    return (description or "").strip() or None


def get_voice_channels(guild: Guild) -> list[VoiceChannel | StageChannel]:
    """Gets the guild's voice and stage channels that events can take place in, voice channels first."""
    return list(guild.voice_channels) + list(guild.stage_channels)


def is_stage_channel(channel) -> bool:
    """Indicates whether the channel is a stage channel."""
    return getattr(channel, "type", None) == ChannelType.stage_voice


def resolve_location(guild: Guild, location: Optional[str]) -> tuple[Optional[VoiceChannel], Optional[str]]:
    """
    Resolves a location option into a voice channel or an external location.

    Arguments
    ---------
    guild: :class:`Guild`
        The guild to look for voice channels in.
    location: :class:`Optional[str]`
        A voice or stage channel id (sent when a suggestion is picked), a voice or stage channel name,
        or any other text for an external location such as a physical address.

    Returns
    -------
    location: :class:`tuple`
        (voice_channel, None) for a voice channel, (None, location) for an external location,
        or (None, None) if no location was provided.
    """
    if location is None or location.strip() == "":
        return None, None
    location = location.strip()
    for prefix in LOCATION_SUGGESTION_PREFIXES:
        if location.startswith(prefix):
            location = location.removeprefix(prefix).strip()
            break
    if location == "":
        return None, None
    if location.isdigit():
        voice_channel = utils.get(get_voice_channels(guild), id=int(location))
        if voice_channel is not None:
            return voice_channel, None
    for voice_channel in get_voice_channels(guild):
        if voice_channel.name.casefold() == location.lstrip('#').casefold():
            return voice_channel, None
    if len(location) > MAX_LOCATION_LENGTH:
        raise Exception(f"Location must be {MAX_LOCATION_LENGTH} characters or fewer.")
    return None, location


# The fields every json packet of a type must have, though some may be null
PACKET_FIELDS = {
    "schedule": ["name", "guild_id", "text_channel_id", "image_url", "include_exclude",
                 "usernames", "roles", "duration", "multi_event"],
    "create": ["name", "guild_id", "text_channel_id", "start_time", "image_url", "include_exclude",
               "usernames", "roles", "duration"],
}


def is_number(value) -> bool:
    """Indicates whether a json value is a whole number, since bools are ints in Python."""
    return isinstance(value, int) and not isinstance(value, bool)


def get_packet_id(data: dict, key: str) -> Optional[int]:
    """
    Gets a Discord id from a json packet, as a number or a string of digits,
    since JavaScript can't hold ids as numbers. Returns None for a null id.
    """
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    if is_number(value):
        return value
    raise Exception(f'"{key}" must be an id, as a number or a string of digits')


def check_packet_names(data: dict, key: str) -> None:
    """Checks that a packet's usernames or roles are null, a string, an id, or a list of strings and ids."""
    value = data[key]
    if value is None or isinstance(value, str) or is_number(value):
        return
    if isinstance(value, list) and all(isinstance(name, str) or is_number(name) for name in value):
        return
    raise Exception(f'"{key}" must be null, a comma separated string, an id, or a list of names and ids')


def is_packet_participant(scheduler: Member, usernames) -> bool:
    """Indicates whether a packet's scheduler takes part in the event: a person always does, a bot only when named."""
    if not scheduler.bot:
        return True
    if isinstance(usernames, str):
        usernames = usernames.split(',')
    elif is_number(usernames):
        usernames = [usernames]
    names = strip_names(usernames or [])
    return scheduler.name in names or str(scheduler.id) in names


async def parse_packet(guild_getter, data: dict, packet_type: str) -> dict:
    """
    Checks a json packet and looks up its guild, channels, and scheduler.
    The scheduler is optional, e.g. for a bot scheduling events that nobody in particular asked for.

    Arguments
    ---------
    guild_getter: :class:`Callable[[int], Optional[Guild]]`
        Gets a guild by id.
    data: :class:`dict`
        The json packet.
    packet_type: :class:`str`
        "schedule" or "create".

    Returns
    -------
    options: :class:`dict`
        The packet's fields as arguments for schedule() or create().

    Raises
    ------
    Exception
        A message describing the first problem with the packet.
    """
    missing = [key for key in PACKET_FIELDS[packet_type] if key not in data]
    if missing:
        raise Exception(f"missing field(s): {', '.join(missing)}")
    if not isinstance(data["name"], str):
        raise Exception('"name" must be a string')

    guild_id = get_packet_id(data, "guild_id")
    guild = guild_getter(guild_id) if guild_id is not None else None
    if guild is None:
        raise Exception(f'server {data["guild_id"]} not found, or the bot isn\'t in it')
    text_channel_id = get_packet_id(data, "text_channel_id")
    text_channel = guild.get_channel(text_channel_id) if text_channel_id is not None else None
    if text_channel is None:
        raise Exception(f'text channel {data["text_channel_id"]} not found in {guild.name}')
    if not hasattr(text_channel, "send") or text_channel in get_voice_channels(guild):
        raise Exception(f'channel {data["text_channel_id"]} is not a text channel')

    location = data.get("location")
    if location is not None and not isinstance(location, str):
        raise Exception('"location" must be a string or null')
    voice_channel_id = get_packet_id(data, "voice_channel_id")
    if voice_channel_id is not None:
        if location is not None and location.strip():
            raise Exception('set "location" or "voice_channel_id", not both')
        voice_channel = utils.get(get_voice_channels(guild), id=voice_channel_id)
        if voice_channel is None:
            raise Exception(f'voice channel {data["voice_channel_id"]} not found in {guild.name}')
        location = None
    else:
        # A location naming a voice channel uses it, like /schedule's location option
        voice_channel, location = resolve_location(guild, location)
    # Without a location, the event falls back to the first voice channel
    if voice_channel is None and location is None and get_voice_channels(guild):
        voice_channel = get_voice_channels(guild)[0]

    scheduler_id = get_packet_id(data, "scheduler_id")
    if scheduler_id is not None:
        try:
            scheduler = await find_member(guild, scheduler_id)
        except NotFound:
            raise Exception(f'scheduler {data["scheduler_id"]} not found in {guild.name}')
        # Scheduling mustn't put an event somewhere the scheduler can't go,
        # though a bot scheduler that isn't a participant only posts in the text channel
        if not can_see_channel(text_channel, scheduler):
            raise Exception(f"the scheduler can't see text channel {text_channel.name}")
        if voice_channel is not None and is_packet_participant(scheduler, data["usernames"]) \
                and not voice_channel.permissions_for(scheduler).view_channel:
            raise Exception(f"the scheduler can't see voice channel {voice_channel.name}")
    if data["image_url"] is not None and not isinstance(data["image_url"], str):
        raise Exception('"image_url" must be a string or null')
    # Optional, like the commands' description option
    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise Exception('"description" must be a string or null')
    validate_event_options(description=description)
    if data["include_exclude"] is not None and not isinstance(data["include_exclude"], str):
        raise Exception('"include_exclude" must be "INCLUDE", "EXCLUDE", or null')
    check_packet_names(data, "usernames")
    check_packet_names(data, "roles")
    if not is_number(data["duration"]):
        raise Exception('"duration" must be a whole number of minutes')

    options = dict(event_name=data["name"],
                   guild=guild,
                   text_channel=text_channel,
                   voice_channel=voice_channel,
                   location=location,
                   scheduler_id=scheduler_id,
                   image_url=data["image_url"],
                   description=description,
                   include_exclude=data["include_exclude"],
                   usernames=data["usernames"],
                   roles=data["roles"],
                   duration=data["duration"])
    if packet_type == "schedule":
        if not isinstance(data["multi_event"], bool):
            raise Exception('"multi_event" must be true or false')
        options["multi_event"] = data["multi_event"]
        # Optional, like /schedule's timeout option
        if data.get("timeout_days") is not None:
            if not is_number(data["timeout_days"]):
                raise Exception('"timeout_days" must be a whole number of days or null')
            options["timeout_days"] = data["timeout_days"]
    else:
        if not isinstance(data["start_time"], str):
            raise Exception('"start_time" must be a string')
        options["start_time"] = data["start_time"]
    return options


async def find_member(guild: Guild, member_id: int) -> Member:
    """
    Gets a guild member from the cache, or from Discord if the cache doesn't have them.

    Raises
    ------
    NotFound
        The member is no longer in the guild.
    """
    member = guild.get_member(member_id)
    if member is None:
        member = await guild.fetch_member(member_id)
    return member


def prune_users(user_ids: Optional[list[int]] = None) -> None:
    """
    Deletes the saved settings of users who no longer share a guild with the bot.

    Arguments
    ---------
    user_ids: :class:`Optional[list[int]]`
        The users to check. Default: every saved user.
    """
    # A member missing from an incomplete member cache would look like they left
    if not all(guild.chunked for guild in client.guilds):
        return
    for user in participant_lib.users.copy():
        if user_ids is not None and user.id not in user_ids:
            continue
        if not any(guild.get_member(user.id) is not None for guild in client.guilds):
            participant_lib.users.remove(user)
            logger.info(f"Deleted saved settings of user {user.name} ({user.id}), who no longer shares a server with the bot")


def get_location_key(voice_channel: Optional[VoiceChannel], location: Optional[str]) -> tuple:
    """Gets a value that is equal for events in the same voice channel or at the same external location."""
    if location:
        return ("external", location.strip().casefold())
    return ("voice", voice_channel.id if voice_channel is not None else None)


# Held while starting an event, so two events in the same voice channel can't start at once
location_start_locks: dict[tuple, asyncio.Lock] = {}


def get_location_start_lock(location_key: tuple) -> asyncio.Lock:
    """Gets the lock held while starting an event at the location with the provided key."""
    return location_start_locks.setdefault(location_key, asyncio.Lock())


def get_guild_event_location(guild_event: ScheduledEvent) -> tuple[Optional[VoiceChannel], Optional[str]]:
    """Gets the (voice_channel, location) of a guild event, like :func:`resolve_location`."""
    if guild_event.entity_type == EntityType.external:
        # Stripped like typed locations, so it can't match the location of an event whose voice channel was deleted
        return None, (guild_event.location or "").strip() or None
    return guild_event.channel, None


async def location_autocomplete(interaction: Interaction, current: str) -> list[app_commands.Choice[str]]:
    """
    Suggests the guild's voice and stage channels for a location option, so pressing enter picks the first one.
    Text that doesn't match a channel is offered as an external location.
    """
    current = current.strip()
    voice_channels = get_voice_channels(interaction.guild)
    choices = [app_commands.Choice(name=f"{'🎙️' if is_stage_channel(voice_channel) else '🔊'} {voice_channel.name}"[:100],
                                   value=str(voice_channel.id))
               for voice_channel in voice_channels
               if current.casefold() in voice_channel.name.casefold()]
    if current and not any(voice_channel.name.casefold() == current.casefold() for voice_channel in voice_channels):
        choices.append(app_commands.Choice(name=f"📍 {current}"[:100], value=current[:100]))
    return choices[:25]


# Functions to strip participants based on member status
def get_subscribed_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if participant.subscribed]


def get_unsubscribed_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if not participant.subscribed]


def get_answered_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if participant.answered]


def get_unanswered_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if not participant.answered]


def get_available_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if not participant.unavailable]


def get_unavailable_participants(participants: list[Participant]) -> list[Participant]:
    return [participant for participant in participants if participant.unavailable]


class SchedulerClient(Client):
    """
    Represents the Scheduler Client.

    This client assists guild members in scheduling an event
    using slash commands and accepting json packets on udp.

    Attributes
    -----------
    tree: :class:`app_commands.CommandTree`
        The command tree for slash commands.
    loaded_json: :class:`bool`
        Whether or not the client has started loading the event data file.
    events_loaded: :class:`bool`
        Whether the client has finished loading the event data file, so saving won't lose events it hasn't loaded.
    settings_loaded: :class:`bool`
        Whether the client has loaded the user and guild data files, so saving won't lose settings it hasn't loaded.
    server_is_running: :class:`bool`
        Whether or not the client's server is running to accept event scheduling from json packets.
    server: :class:`Server`
        The server to accept event scheduling from json packets.
    server.callback: :class:`callable`
        The callback for the server to use when it receives an event json packet.
    events: :class:`list`
        The list of events that the client is managing.
    """

    def __init__(self, intents) -> None:
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.loaded_json = False
        self.events_loaded = False
        self.settings_loaded = False
        self.server_is_running = False
        self.server = Server()
        self.server.callback = self.handle_packet
        self.events = []
        self.schedule_again_events = []
        self.cur_presence_index = -1

    async def start_server(self):
        """
        Starts the client's server for accepting event scheduling json packets.
        """
        self.server_is_running = True
        asyncio.create_task(self.server.start_server())

    async def handle_packet(self, data: dict) -> None:
        """
        The server callback: routes a json packet by its "type".

        "schedule" (the default when "type" is missing) collects availability like /schedule;
        "create" makes the event at a given start time like /create.
        """
        if not isinstance(data, dict):
            raise Exception("the packet must be a JSON object")
        packet_type = data.get("type", "schedule")
        if packet_type == "schedule":
            await self.schedule_from_dict(data)
        elif packet_type == "create":
            await self.create_from_dict(data)
        else:
            raise Exception(f"unknown packet type \"{packet_type}\"")

    async def create_from_dict(self, data: dict) -> None:
        """
        The callback to process an event creation json packet.

        Arguments
        ---------
        data: :class:`dict`
            The json packet with the information necessary for creating an event at a set time.
        """
        logger.info(f"[{data.get('name')}] Create from dict triggered")
        await create(**await parse_packet(self.get_guild, data, "create"))

    async def schedule_from_dict(self, data: dict) -> None:
        """
        The callback to process an event scheduling json packet.

        Arguments
        ---------
        data: :class:`dict`
            The json packet with the information necessary for scheduling an event.
        """
        logger.info(f"[{data.get('name')}] Schedule from dict triggered")
        await schedule(**await parse_packet(self.get_guild, data, "schedule"))

    async def retrieve_events(self) -> None:
        """
        Load event data from the event data file to resume operations after a restart.

        If an event has an invalid field, it will receive a default value or be discarded
        dependant on which field. Availability and event control buttons are reconfigured from scratch.
        """
        if not self.loaded_json:
            self.loaded_json = True
            # Normally already loaded on login
            load_settings()
            # Users who left while the bot was offline
            prune_users()
            events_data = read_data_file(event_persist)
            if events_data:
                # Load started events first so the start buttons of events waiting on their location
                # are built disabled, instead of enabled then disabled by the first update
                # One at a time, and discord.py waits out any rate limit, so there's no need to space them out
                for event_data in sorted(events_data.get('events', []), key=lambda data: not data.get('started', False)):
                    try:
                        event = await Event.from_dict(event_data)
                        if not event:
                            raise Exception('Failed to create event object')
                        client.events.append(event)
                        logger.info(f'[{event}] event loaded and added to client event list')
                        # People who became interested in its guild events while the bot was offline
                        await event.add_interested_users()
                    except Exception as e:
                        logger.error(f"[{event_data.get('name')}] Could not add event to client event list: {e}")
                        continue
                    try:
                        await event.update_messages()
                    except Exception as e:
                        logger.error(f"[{event}] Error updating messages: {e}")
                # Data saved before schedule again buttons were persisted has no entry
                for after_buttons_data in events_data.get('schedule_again_events', []):
                    try:
                        after_buttons = await AfterButtons.from_dict(after_buttons_data)
                        logger.info(f'[{after_buttons.event}] schedule again buttons loaded and re-enabled')
                    except Exception as e:
                        logger.error(f"[{after_buttons_data.get('name')}] Could not restore schedule again buttons: {e}")
            else:
                logger.info('No saved events found')
            self.events_loaded = True

    @property
    def event_data(self) -> dict:
        """
        The events and schedule again buttons, for writing to the event data file.
        """
        return {'events': [event.to_dict() for event in self.events],
                'schedule_again_events': [after_buttons.to_dict() for after_buttons in self.schedule_again_events]}

    @property
    def user_data(self) -> dict:
        """
        Users' saved settings, for writing to the user data file.
        """
        return {'users': [user.to_dict() for user in participant_lib.users]}

    @property
    def guild_data(self) -> dict:
        """
        Guilds' saved settings by guild ID, for writing to the guild data file.
        """
        # JSON keys are strings
        data = {}
        for guild_id, engine in announcer_lib.guild_engines.items():
            data.setdefault(str(guild_id), {})['tts_engine'] = engine
        for guild_id, overrides in announcer_lib.channel_engines.items():
            data.setdefault(str(guild_id), {})['channel_tts_engines'] = {str(text_channel_id): engine
                                                                         for text_channel_id, engine in overrides.items()}
        for guild_id in stage_notification_guilds:
            data.setdefault(str(guild_id), {})['stage_notifications'] = True
        return data

    async def setup_hook(self):
        """
        Loads saved settings and syncs the command tree, on login before connecting to Discord.
        """
        load_settings()
        await self.tree.sync()


OWNER_ID = int(os.getenv('OWNER_ID'))
DISCORD_TOKEN = os.getenv('DISCORD_TOKEN')

# Only what the bot uses. Owner commands and event images arrive as DMs,
# whose content Discord sends without the message content intent.
intents = Intents.none()
intents.guilds = True
# Member cache, text channel membership, and role filtering
intents.members = True
# Who is in an event's voice or stage channel
intents.voice_states = True
# Guild event status changes made in Discord
intents.guild_scheduled_events = True
intents.dm_messages = True
client = SchedulerClient(intents=intents)


def handle_signal(signum, frame):
    logger.info(f"Received signal {signum}")
    update.stop()
    if client.events_loaded:
        logger.info("Saving and exiting")
    else:
        logger.info("Saving settings and exiting, without saving events, since saved events haven't finished loading")
    save()
    for persist in DATA_FILES:
        persist.pause()
    loop = asyncio.get_running_loop()
    loop.create_task(cleanup())


async def cleanup():
    # Stopping the update loop lets its current pass finish, which could edit the messages again after they're disabled,
    # or after the client is closed
    async with update_lock:
        await disable_and_close()


async def disable_and_close():
    # Buttons pressed meanwhile can add or remove events
    for event in client.events.copy():
        if event.availability_buttons is not None:
            event.availability_buttons.respond_button.disabled = True
            event.availability_buttons.full_button.disabled = True
            event.availability_buttons.reuse_button.disabled = True
            event.availability_buttons.unsub_button.disabled = True
            event.availability_buttons.cancel_button.disabled = True
        if event.event_buttons is not None:
            event.event_buttons.start_end_button.disabled = True
            event.event_buttons.end_and_forget_button.disabled = True
            event.event_buttons.unsubscribe_button.disabled = True
            event.event_buttons.reschedule_button.disabled = True
            event.event_buttons.cancel_button.disabled = True
        logger.info(f"[{event}] Updating message with disabled buttons")
        await event.update_messages()
        if event.voice_channel_prompt is not None:
            await event.voice_channel_prompt.disable()
    # Already saved by handle_signal, re-enabled by retrieve_events on startup
    for schedule_again_event in client.schedule_again_events.copy():
        await schedule_again_event.disable()
    logger.info("Closing client")
    await client.close()


# Held by each update pass and by shutdown, so shutdown waits for a pass in progress
update_lock = asyncio.Lock()
# Held while the bot loads its saved data and starts up, which on_ready can be called for again
startup_lock = asyncio.Lock()

signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


class Event:
    """
    Represents an event that the bot will manage.

    Events can be scheduled through slash commands or network json packets.
    They can be also be manually created for a specific time.

    Attributes
    -----------
    name: :class:`str`
        The name for the event. Two events cannot share the same name.
    voice_channel: :class:`Optional[VoiceChannel]`
        The voice channel that the event will occur in. None if the event has an external location.
    location: :class:`Optional[str]`
        The external location (e.g. a physical address) that the event will occur at instead of a voice channel.
    guild: :class:`Guild`
        The guild that the event will occur in.
    text_channel: :class:`TextChannel`
        The text channel that event related messages will be sent in.
    image_url: :class:`Optional[str]`
        The url to an image to use for the event.
    description: :class:`Optional[str]`
        The description for the event's guild events, left out when None.
    scheduler: :class:`Optional[Participant]`
        The :class:`Participant` who scheduled the event.
    rescheduler: :class:`Optional[Participant]`
        The most recent :class:`Participant` to reschedule the event.
    participants: :class:`Optional[list]`
        The list of :class:`Participant`s invited to the event.
    duration: :class:`Optional[timedelta]`
        The duration of the event.
    multi_event: :class:`Optional[bool]`
        Whether or not this :class:`Event` will have multiple guild events.
    start_times: :class:`Optional[list]`
        The list of guild event start times.
    availability_message_lock: :class:`Optional[asyncio].Lock`
        The lock to prevent the availability message update from being called twice simultaneously.
    availability_message: :class:`Optional[Message]`
        The message object that is requesting availability from participants.
    availability_buttons: :class:`Optional[AvailabilityButtons]`
        The availability buttons attached to the availability message that users can
        use to submit their availability, unsubscribe, or cancel.
    event_buttons_message_lock: :class:`Optional[asyncio].Lock`
        The lock to prevent the event buttons message update from being called twice simultaneously.
    event_buttons_message: :class:`Optional[Message]`
        The event control buttons message. States the start time, time remaining until
        the start time, when the event was started, when the event was rescheduled,
        the event's duration, and when the event was ended.
    event_buttons: :class:`Optional[EventButtons]`
        The event control buttons attached to the event_buttons_message. These allow
        for starting, ending, unsubscribing from, rescheduling, and cancelling the event.
    ready_to_create: :class:`Optional[bool]`
        Indicator of whether (a) start time(s) has been set and the event(s) is(/are) ready to create.
    created: :class:`Optional[bool]`
        Indicator of whether or not the event has had (a) guild event(s) created.
    started: :class:`Optional[bool]`
        Indicator of whether or not the first in line guild event has been started.
    ended: :class:`Optional[bool]`
        Indicator of whether or not the first in line guild event has been ended.
    attendee_ids: :class:`set[int]`
        Member ids of participants who have been in the voice channel during the current occurrence.
    attendees_left_at: :class:`Optional[datetime]`
        When enough attendees were first out of the voice channel to end the event, None if they aren't.
    voice_status_channel_id: :class:`Optional[int]`
        The voice channel whose status the bot set to the running event's name, None if it hasn't set one.
    thread_id: :class:`Optional[int]`
        The event's discussion thread in its text channel, None if it doesn't have one.
    interested_user_ids: :class:`set[int]`
        Users the bot has seen marked interested in the event's guild events, the only ones that unmarking it unsubscribes.
    thread_member_ids: :class:`set[int]`
        Participants the bot has added to the event's thread, so it adds each only once and doesn't add back ones who left.
    cancelled: :class:`bool`
        Indicator of whether or not the event has been cancelled entirely, rather than just one occurrence.
    scheduled_events: :class:`Optional[list]`
        List of guild scheduled event objects.
    reminder_flag: :class:`Optional[bool]`
        Indicator of whether a reminder message has been sent.
    reminder_message: :class:`Optional[Message]`
        The message object warning participants that an event is starting soon.
    timeout_at: :class:`Optional[datetime]`
        When scheduling times out and the event is cancelled.
        Default: DEFAULT_EVENT_TIMEOUT from now
    availability_resent_at: :class:`Optional[datetime]`
        When the availability message was last resent for visibility.
        Default: Now
    voice_channel_deleted: :class:`Optional[bool]`
        Whether the event's voice channel was deleted, leaving voice_channel None until a new one is chosen.
    availability_input_timer: :class:`Optional[datetime]`
        When the multi event availability cooldown started, None if it isn't running.
    unresolved_participants: :class:`Optional[list[dict]]`
        Saved data of participants whose members could not be looked up yet.
    unresolved_scheduler_id: :class:`Optional[int]`
        The scheduler's member id while they are an unresolved participant, otherwise 0.
    unresolved_rescheduler_id: :class:`Optional[int]`
        The rescheduler's member id while they are an unresolved participant, otherwise 0.
    blocked_users: :class:`Optional[list[Participant]]`
        Non-participants blocked from the event's buttons, until their blocked_until.
    last_pinged_id: :class:`Optional[int]`
        Member id of the last participant reminded that everyone is waiting on them, until they answer.
    """

    def __init__(self,
                 name: str,
                 voice_channel: VoiceChannel,
                 guild: Guild,
                 text_channel: TextChannel,
                 image_url: Optional[str] = None,
                 description: Optional[str] = None,
                 scheduler: Optional[Participant] = None,
                 rescheduler: Optional[Participant] = None,
                 participants: Optional[list[Participant]] = None,
                 duration: Optional[timedelta] = timedelta(minutes=DEFAULT_EVENT_DURATION),
                 multi_event: Optional[bool] = False,
                 start_times: Optional[list] = None,
                 availability_message: Optional[Message] = None,
                 availability_buttons=None,
                 event_buttons_message: Optional[Message] = None,
                 event_buttons=None,
                 ready_to_create: Optional[bool] = False,
                 created: Optional[bool] = False,
                 started: Optional[bool] = False,
                 scheduled_events: Optional[list] = None,
                 reminder_flag: Optional[bool] = False,
                 reminder_message: Optional[Message] = None,
                 timeout_at: Optional[datetime] = None,
                 availability_resent_at: Optional[datetime] = None,
                 location: Optional[str] = None,
                 voice_channel_deleted: Optional[bool] = False,
                 availability_input_timer: Optional[datetime] = None,
                 attendee_ids: Optional[set[int]] = None,
                 attendees_left_at: Optional[datetime] = None,
                 voice_status_channel_id: Optional[int] = None,
                 thread_id: Optional[int] = None,
                 interested_user_ids: Optional[set[int]] = None,
                 thread_member_ids: Optional[set[int]] = None,
                 started_at: Optional[datetime] = None,
                 unresolved_participants: Optional[list[dict]] = None,
                 unresolved_scheduler_id: Optional[int] = 0,
                 unresolved_rescheduler_id: Optional[int] = 0,
                 blocked_users: Optional[list[Participant]] = None,
                 last_pinged_id: Optional[int] = None,
                 event_id: Optional[str] = None) -> None:
        # Names can repeat, so this tells events apart, e.g. in dropdowns
        self.id: str = event_id or uuid.uuid4().hex
        self.name: str = name
        self.guild: Guild = guild
        self.text_channel: TextChannel = text_channel
        self.availability_message_lock: asyncio.Lock = asyncio.Lock()
        self.availability_message: Message = availability_message
        self.location: Optional[str] = location or None
        if self.location:
            self.voice_channel: Optional[VoiceChannel] = None
        elif voice_channel:
            self.voice_channel: VoiceChannel = voice_channel
        elif voice_channel_deleted:
            # Waits for a new voice channel to be chosen through the voice channel prompt
            self.location = DELETED_VOICE_CHANNEL_LOCATION
            self.voice_channel: Optional[VoiceChannel] = None
        else:
            try:
                self.voice_channel: VoiceChannel = get_voice_channels(self.guild)[0]
            except Exception as e:
                message = f"Failed to get voice channel: {e}"
                logger.exception(message)
                raise Exception(message)
        self.privacy_level = PrivacyLevel.guild_only
        # The description and image key of each guild event as the bot left them, by guild event ID,
        # since the event doesn't keep them itself. Used to undo changes made in Discord.
        self.guild_event_descriptions: dict[int, Optional[str]] = {}
        self.guild_event_image_keys: dict[int, Optional[str]] = {}
        # Pending tasks undoing changes made to guild events in Discord, by guild event ID
        self.guild_event_restores: dict[int, asyncio.Task] = {}
        # IDs of guild events the bot deleted itself, so that only ones deleted in Discord are recreated
        self.bot_deleted_guild_event_ids: set[int] = set()
        self.scheduler: Participant = scheduler
        self.rescheduler: Participant = rescheduler
        self.participants: list[Participant] = participants
        self.image_url: str = image_url
        self.description: Optional[str] = clean_description(description)
        # Named by id, since names can contain "/" or be too long in bytes for a file name, e.g. in Japanese
        self.image_path: str = f'{self.id}.png'
        self.availability_buttons: AvailabilityButtons = availability_buttons
        self.event_buttons_message_lock: asyncio.Lock = asyncio.Lock()
        self.event_buttons_message: Message = event_buttons_message
        self.event_buttons: EventButtons = event_buttons
        self.create_lock: asyncio.Lock = asyncio.Lock()
        # Held while getting the thread, so messages sent at once don't each start a thread
        self.thread_lock: asyncio.Lock = asyncio.Lock()
        self.ready_to_create: bool = ready_to_create
        self.created: bool = created
        self.started: bool = started
        self.ended: bool = False
        # Whether the ended occurrence's guild event was ended in Discord rather than deleted, so its link still shows a card
        self.guild_event_completed: bool = False
        self.attendee_ids: set[int] = attendee_ids if attendee_ids is not None else set()
        self.attendees_left_at: Optional[datetime] = attendees_left_at
        self.voice_status_channel_id: Optional[int] = voice_status_channel_id
        self.thread_id: Optional[int] = thread_id
        self.interested_user_ids: set[int] = interested_user_ids if interested_user_ids is not None else set()
        self.thread_member_ids: set[int] = set(thread_member_ids) if thread_member_ids is not None else set()
        self.cancelled: bool = False
        self.scheduled_events: list[ScheduledEvent] = scheduled_events if scheduled_events is not None else []
        self.reminder_flag: bool = reminder_flag
        self.reminder_message: Message = reminder_message
        self.start_times: list[datetime] = start_times or []
        # When the current occurrence actually started, start_times keeps the scheduled start
        self.started_at: Optional[datetime] = started_at
        self.duration: timedelta = duration
        self.multi_event: bool = multi_event
        self.timeout_at: datetime = timeout_at or now() + DEFAULT_EVENT_TIMEOUT
        self.availability_resent_at: datetime = availability_resent_at or now()
        self.availability_input_timer: Optional[datetime] = availability_input_timer
        self.after_buttons: AfterButtons = None
        # When each user last clicked Interested or pressed Unsubscribe / Resubscribe, by user ID
        self.subscription_changed_at: dict[int, datetime] = {}
        self.voice_channel_prompt: Optional[VoiceChannelPrompt] = None
        self.voice_channel_prompt_checked_at: Optional[datetime] = None
        self.unresolved_participants: list[dict] = unresolved_participants or []
        self.unresolved_scheduler_id: int = unresolved_scheduler_id
        self.unresolved_rescheduler_id: int = unresolved_rescheduler_id
        self.participants_resolve_retry_at: datetime = now()
        # Participants left without availability by expiry or another event, to be told on the next update
        self.expired_participants: list[Participant] = []
        self.blocked_users: list[Participant] = blocked_users or []
        # Reminded once until they answer, however often others' input leaves them last
        self.last_pinged_id: Optional[int] = last_pinged_id

    async def update(self) -> None:
        """
        Heartbeat of the event.
        Scheduling:
            Check timeout status, cancel if timed out.
            Confirm and trim availability of participants.
            Clean up any remnant removed times of participants.
            Cancel the event if everyone responded and no common availability was found.
            Ensure start time is in the future and create the event.
        Event Created:
            Send reminder message when appropriate.
            Start the event if all participants are in the voice channel, or at the start time for an external location.
            End the event if nobody is in the voice channel, or when its duration passes for an external location.
        """
        # Cancel the event if the text channel has vaporized
        text_channel = self.guild.get_channel(self.text_channel.id)
        if not text_channel:
            await self.discard(reason="Its text channel was deleted.")
            return
        if self.unresolved_participants:
            if await self.resolve_participants():
                await self.update_messages()
        # Remove participants who are not longer in the text channel.
        # Skipped while the member cache is incomplete, since members missing from it would be removed too.
        if self.guild.chunked:
            keep_participants = []
            for participant in self.participants:
                if participant.member in self.text_channel.members:
                    keep_participants.append(participant)
            self.participants = keep_participants
        self.forget_answered_ping()
        # Wait for a new voice channel to be chosen or the event to be cancelled
        if self.voice_channel_missing:
            if self.created and await self.drop_missed_start_times():
                return
            prompt = self.voice_channel_prompt
            mention = True
            # Resent when voice channels were made or deleted so that it shows the dropdown only when there's one to pick,
            # or when its message was deleted
            if prompt is not None and ((prompt.channel_select is not None) != bool(get_voice_channels(self.guild))
                                       or await self.voice_channel_prompt_deleted()):
                await self.delete_voice_channel_prompt()
                # Without mentions, so that deleting it or changing channels can't be used to ping the participants
                mention = False
            if self.voice_channel_prompt is None:
                await self.send_voice_channel_prompt(mention=mention)
            if not self.created:
                await self.update_timeout()
            return
        # A new location was set some other way, e.g. /edit
        if self.voice_channel_prompt is not None:
            await self.delete_voice_channel_prompt()
        if not self.created:
            self.reminder_flag = False
            # Timeout check
            if await self.update_timeout():
                return
            availability_state = self.availability_state
            self.confirm_participants()
            if self.input_timer_elapsed:
                # Multi event availability cooldown finished
                self.stop_input_timer()
                await self.create_if_possible()
                # Creation updates messages itself, otherwise clear the "waiting" status
                # unless creation cancelled the event
                if not self.created and not self.cancelled:
                    await self.update_messages()
            elif not self.input_timer_running:
                await self.create_if_possible()
            # Availability can expire or be taken by another event without any input,
            # e.g. Full Availability passing its cutoff
            if not self.created and not self.cancelled and self.availability_state != availability_state:
                await self.update_availability_message()
            await self.send_expired_availability_messages()
        # Event has been created
        else:
            self.refresh_scheduled_events()
            if await self.cancel_if_everyone_unsubscribed():
                return
            # Create guild events for start times that are missing one,
            # e.g. the bot shut down partway through creating a multi event
            if len(self.scheduled_events) < len(self.start_times):
                logger.warning(f"[{self}] {len(self.start_times) - len(self.scheduled_events)} start time(s) missing a guild event, creating")
                async with self.create_lock:
                    # Unless it was rescheduled while waiting
                    if self.created:
                        await self.make_scheduled_events()
                if not self.created:
                    return
            # Every guild event was deleted while the bot was offline
            if not self.scheduled_events and not self.start_times:
                logger.warning(f"[{self}] No guild events or start times remain, removing")
                await self.remove()
                return
            if not self.started:
                if await self.cancel_if_missed():
                    return
                await self.sync_start_button()
                # A guild event cancelled after its start time, e.g. by Discord for never being started,
                # cancels the occurrence, since recreating it would move it to now
                if self.scheduled_events[0].status == EventStatus.cancelled and self.start_times[0] <= now():
                    reason = "Its Discord event was cancelled."
                    logger.info(f"[{self}] Cancelling occurrence starting {self.start_times[0]}, its guild event was cancelled after its start time")
                    if self.on_last_occurrence:
                        await self.cancel(reason=reason, canceller="Event Scheduler", schedule_again=True)
                    else:
                        await self.cancel_occurrences([self.scheduled_events[0]], reason=reason, canceller="Event Scheduler")
                    return
                # Recreate the event if it was manually cancelled
                if self.scheduled_events[0].status == EventStatus.cancelled:
                    # make_scheduled_events only creates trailing missing guild events,
                    # so drop the cancelled one and delete any later ones to recreate them all
                    for scheduled_event in self.scheduled_events[1:]:
                        try:
                            await self.delete_guild_event(scheduled_event, reason="Event recreated after manual cancellation.")
                        except Exception as e:
                            logger.error(f"[{self}] Error deleting guild event to recreate: {e}")
                    self.scheduled_events.clear()
                    self.created = False
                    self.ready_to_create = True
                    await self.create_if_possible()
                    # Recreation may have cancelled the event or put it back into scheduling,
                    # either way the reminder and start checks below no longer apply
                    return
                elif self.scheduled_events[0].status == EventStatus.active:
                    await self.start(end_active_event=True)
                elif self.scheduled_events[0].status == EventStatus.ended:
                    await self.start()
                    await self.end()
                # If reminder message has not been sent yet
                if not self.reminder_flag:
                    if (now() + timedelta(minutes=REMINDER_TIME_MINUTES)) >= self.start_times[0]:
                        await self.send_reminder_message()
                # Reminder message has been sent
                else:
                    await self.start_if_participants_in_vc()
            # Event has started
            else:
                if self.scheduled_events[0].status == EventStatus.cancelled:
                    await self.cancel(reason="Event cancelled manually.")
                # Unless it's being ended already, since the bot ends its guild event too
                elif self.scheduled_events[0].status == EventStatus.ended and not self.ended:
                    await self.end(reason="Event ended manually.")
                else:
                    await self.resubscribe_participants_in_voice_channel()
                    await self.end_if_participants_leave_vc()
                return

    async def update_timeout(self) -> bool:
        """
        Resends the availability message every RESEND_INTERVAL,
        and cancels the event if it times out.

        Returns
        -------
        cancelled: :class:`bool`
            Whether or not the event timed out and was cancelled.
        """
        if self.created:
            return
        cancelled = False
        if now() < self.timeout_at:
            # Resend availability message
            if now() - self.availability_resent_at >= RESEND_INTERVAL:
                self.availability_resent_at = now()
                await self.delete_availability_message()
                await self.update_availability_message()
        # Event has timed out
        else:
            notif_msg = f"{self.get_names_string(subscribed_only=True, mention=True)}\n"
            notif_msg += f"Scheduling for **{self}** has expired and has been cancelled.\n"
            logger.info(f"[{self}] timed out and is being cancelled")
            await self.cancel(reason=notif_msg, canceller="Event Scheduler", schedule_again=True)
            cancelled = True
        return cancelled

    async def create_if_possible(self) -> None:
        # Serialize creation so the update loop and an input callback can't both
        # pass the `created` check while the first create_scheduled_event is in flight
        async with self.create_lock:
            # Another caller may have cancelled the event while this one waited on the lock
            if self.cancelled:
                return
            # Don't create the event without the availability of participants that couldn't be looked up yet,
            # or while it has no voice channel
            if self.unresolved_participants or self.voice_channel_missing:
                return
            if not self.created:
                if self.everyone_answered:
                    if await self.cancel_if_everyone_unsubscribed():
                        return
                    self.compare_availabilities()
                    # Create the event
                    if self.ready_to_create:
                        # Create the event
                        await self.make_scheduled_events()
                        availability_states = get_availability_states()
                        remove_times_from_availabilities_for_events()
                        await self.update_messages()
                        await update_changed_availability_messages(availability_states, exclude=self)
                        return

    def intersect_time_blocks(self, timeblocks1: list, timeblocks2: list) -> list[TimeBlock]:
        """
        Gets all timeblocks in the two availabilities that intersect.

        Arguments
        ---------
        timeblocks1: :class:`list`
            The first availability to compare.
        timeblocks2: :class:`list`
            The second availability to compare.

        Returns
        -------
        intersected_time_blocks: :class:`list`
            A list of timeblocks representing the overlapping time between the two availabilities.
        """
        intersected_time_blocks = []
        for block1 in timeblocks1:
            for block2 in timeblocks2:
                start_time = max(block1.start_time, block2.start_time)
                end_time = min(block1.end_time, block2.end_time)
                if start_time < end_time:
                    intersected_time_blocks.append(TimeBlock(start_time, end_time))
        return intersected_time_blocks

    def get_occupied_timeblocks(self) -> list[TimeBlock]:
        """
        Gets the time blocks taken by created events in the same voice channel, including every occurrence of a multi event.
        """
        conflicting_events = [event for event in client.events if event.shares_voice_channel(self) and event.created]
        return [
            TimeBlock(start_time=start_time, end_time=start_time + event.scheduled_duration)
            for event in conflicting_events
            for start_time in event.current_start_times
        ]

    def compare_availabilities(self) -> None:
        """
        Compares availabilites of all subscribed participants to select (a) start time(s) for the event.
        """
        if self.created or self.ready_to_create:
            return
        # Bots can't enter availability, so they're always available
        subbed_participants = []
        for participant in self.participants:
            if participant.subscribed and not participant.is_bot:
                subbed_participants.append(participant)

        current_time = now() + timedelta(minutes=START_TIME_DELAY)

        occupied_timeblocks = self.get_occupied_timeblocks()

        # Check if the voice channel is available in [START_TIME_DELAY] minutes
        all_participants_and_vc_available = True
        self_timeblock = TimeBlock(start_time=current_time, end_time=current_time + (self.duration if self.duration_minutes != 0 else timedelta(minutes=DEFAULT_EVENT_DURATION)))
        for occupied_timeblock in occupied_timeblocks:
            if occupied_timeblock.overlaps_with(self_timeblock):
                all_participants_and_vc_available = False
                break

        # Check if all participants are available in [START_TIME_DELAY] minutes
        for participant in subbed_participants:
            if not participant.is_available_at(current_time, (self.duration if self.duration_minutes != 0 else timedelta(minutes=DEFAULT_EVENT_DURATION))):
                all_participants_and_vc_available = False
                break

        # Make an event if all participants are available when the voice channel is next available,
        # then exit if it's a single event or continue if it's a multi event
        dates_scheduled = []
        cur_date = current_time.date()
        if all_participants_and_vc_available:
            self.start_times.append(current_time)
            self.reminder_flag = True
            self.ready_to_create = True
            # Make the duration as long as possible
            if self.duration_minutes == 0:
                shortest_availability = subbed_participants[0].availability[0].end_time - current_time
                if len(subbed_participants) > 1:
                    for participant in subbed_participants[1:]:
                        current_block = participant.availability[0].end_time - current_time
                        if current_block < shortest_availability:
                            shortest_availability = current_block
                self.duration = shortest_availability
            if not self.multi_event:
                return
            dates_scheduled.append(cur_date)

        # Find the earliest common availability

        # Get all availabilities
        available_timeblocks = [participant.availability for participant in subbed_participants]

        # Get intersected availability
        intersected_timeblocks = available_timeblocks[0]
        for timeblocks in available_timeblocks[1:]:
            intersected_timeblocks = self.intersect_time_blocks(intersected_timeblocks, timeblocks)

        # Remove conflicting time blocks
        filtered_timeblocks = []
        for timeblock in intersected_timeblocks:
            remaining_blocks = [timeblock]
            for occupied_timeblock in occupied_timeblocks:
                new_blocks = []
                for block in remaining_blocks:
                    new_blocks.extend(block.subtract(occupied_timeblock))
                remaining_blocks = new_blocks
            filtered_timeblocks.extend(remaining_blocks)

        # Find valid start times, no sooner than an immediate start. Earlier ones would have to be pushed back
        # when the event is created, which doesn't recheck availability or the location.
        for timeblock in filtered_timeblocks:
            if timeblock.end_time <= current_time:
                continue
            if timeblock.start_time < current_time:
                timeblock = TimeBlock(start_time=current_time, end_time=timeblock.end_time)
            date_scheduled = False
            tb_date = timeblock.start_time.date()
            for date in dates_scheduled:
                if tb_date.month == date.month and tb_date.day == date.day and tb_date.year == date.year:
                    date_scheduled = True
                    break
            if timeblock.duration >= self.duration and not date_scheduled:
                if self.duration_minutes == 0:
                    self.duration = timeblock.duration
                self.start_times.append(timeblock.start_time)
                self.ready_to_create = True
                dates_scheduled.append(tb_date)

        # Limit to one event if not scheduled as a multi event
        if not self.multi_event and len(self.start_times) > 1:
            self.start_times = self.start_times[:1]

    async def reschedule(self, rescheduler: Participant = None) -> None:
        # Waits for guild events being made, which would otherwise be added after they're cleared
        async with self.create_lock:
            # Rescheduled by someone else meanwhile, e.g. Reschedule pressed by two people
            if not self.created:
                logger.info(f"[{self}] Already rescheduled")
                return
            self.reset_timeout()
            for scheduled_event in self.scheduled_events:
                try:
                    if rescheduler is not None:
                        await self.delete_guild_event(scheduled_event, reason=f"Event rescheduled by {rescheduler}.")
                    else:
                        await self.delete_guild_event(scheduled_event, reason="Event rescheduled.")
                except Exception as e:
                    logger.error(f"[{self}] Error cancelling guild event to reschedule: {e}")
            self.scheduled_events.clear()
            self.start_times.clear()
            self.ready_to_create = False
            self.created = False
            self.reminder_flag = False
        if rescheduler is not None:
            rescheduler.set_no_availability()
        await self.delete_reminder_message()
        await self.update_event_buttons_message()
        if rescheduler is not None:
            await self.update_availability_message(rescheduler=rescheduler)
        else:
            await self.update_availability_message()
        # Restore removed availabilities
        for other_event in client.events.copy():
            other_event.restore_availabilities(self)
            await other_event.update_messages()

    @property
    def guild_event_url(self) -> Optional[str]:
        """
        The link to the current occurrence's guild event, which Discord shows as a card with its details,
        or None while there isn't one to show.
        """
        if not self.created or self.cancelled or not self.scheduled_events:
            return None
        # A deleted guild event's link shows nothing
        if self.ended and not self.guild_event_completed:
            return None
        return self.scheduled_events[0].url

    def add_guild_event_url(self, content: str) -> str:
        """Puts the guild event's link after the content, since Discord only shows its card for links in the content."""
        url = self.guild_event_url
        if url is None:
            return content
        return f"{content}\n{url}" if content else url

    @staticmethod
    def lead_with(lead: str, text: str) -> str:
        """
        Puts what a message is about before the rest of its content, usually mentions,
        since a push notification's preview only shows the start of the content.
        """
        text = text.strip()
        return f"{lead}\n{text}" if text else lead

    def get_reminder_message_content(self) -> str:
        mentions = self.get_names_string(subscribed_only=True, mention=True, not_in_voice_channel_only=True)
        return self.add_guild_event_url(self.lead_with(f"Reminder: {self} starts soon", mentions))

    def get_reminder_message_embed(self) -> Embed:
        start_timestamp = int(self.start_times[0].timestamp())
        embed = Embed(title="Event Reminder!",
                      description=f"{self} is scheduled to start <t:{start_timestamp}:R>.",
                      color=Color.orange(),
                      url=self.event_buttons_message.jump_url if self.event_buttons_message else None)
        embed.timestamp = self.start_times[0]
        # The guild event's card shows the image
        if self.image_url and self.guild_event_url is None:
            embed.set_thumbnail(url=self.image_url)
        embed.set_footer(text="Courtesy of Event Scheduler", icon_url=client.user.avatar.url)
        return embed

    async def send_reminder_message(self) -> None:
        """Sends the reminder message."""
        if self.reminder_flag:
            return
        self.reminder_flag = True
        # No need to send reminder message if all
        # participants are already in the voice channel
        if not self.is_external and all(participant.member in self.voice_channel.members for participant in self.subscribed_participants):
            return
        content = self.get_reminder_message_content()
        embed = self.get_reminder_message_embed()
        channel = await self.get_message_channel()
        # A reply has to be in the same channel, which an event buttons message sent before threads may not be
        reference = self.event_buttons_message
        if reference is not None and reference.channel.id != channel.id:
            reference = None
        self.reminder_message = await channel.send(content=content, embed=embed, reference=reference)

    async def ping_last_participant(self, exclude: Optional[list[Participant]] = None) -> None:
        """If one subscribed and unanswered person is remaining, send them a DM, once until they answer."""
        self.forget_answered_ping()
        if self.created or self.started or self.ended \
                or self.availability_message is None or len(self.participants) == 1:
            return
        unanswered_participants = self.unanswered_participants
        if len(unanswered_participants) == 1:
            unanswered_participant = unanswered_participants[0]
            if exclude is not None and \
               len(exclude) > 0 and \
               any(participant.member.id == unanswered_participant.member.id for participant in exclude):
                return
            if unanswered_participant.member.id == self.last_pinged_id:
                return
            if unanswered_participant.subscribed and unanswered_participant.note == "":
                self.last_pinged_id = unanswered_participant.member.id
                desc = "Remember to respond with your availability, or at least a note...\nEveryone else is waiting for you!"
                embed = Embed(title=self.get_limited_name(256),
                              description=desc,
                              url=self.availability_message.jump_url)
                # Their DMs may be closed, which mustn't fail the input of whoever answered
                try:
                    await unanswered_participant.member.send(content=f"Waiting on you for {self}", embed=embed)
                except Exception as e:
                    logger.warning(f"[{self}] Could not remind {unanswered_participant.name} to respond: {e}")

    def forget_answered_ping(self) -> None:
        """Forgets the last participant reminded to respond once they've answered or left, so they can be reminded again later."""
        if self.last_pinged_id is None:
            return
        participant = self.find_participant(self.last_pinged_id)
        if participant is None or participant.answered or not participant.subscribed:
            self.last_pinged_id = None

    async def update_reminder_message(self) -> None:
        if self.reminder_message is not None:
            content = self.get_reminder_message_content()
            embed = self.get_reminder_message_embed()
            try:
                await self.edit_message(self.reminder_message, content=content, embed=embed)
            except DiscordServerError as e:
                logger.error(f"[{self}] Discord server error while editing reminder message: {e}")
            except Exception as e:
                logger.exception(f"[{self}] Error editing reminder message: {e}")

    async def delete_reminder_message(self) -> None:
        """Deletes the reminder message."""
        if self.reminder_message is not None:
            await self.reminder_message.delete()
            self.reminder_message = None

    async def start(self, reason: Optional[str] = None, end_active_event: Optional[bool] = False) -> bool:
        """
        Starts the event, unless a different event is active at its location.

        Arguments
        ---------
        reason: :class:`Optional[str]`
            Reason to provide for guild event start in audit log.
        end_active_event: :class:`Optional[bool]`
            Whether to end a different event active at the location instead of not starting.

        Returns
        -------
        started: :class:`bool`
            True if the event was started, or had already been started.
        """
        if reason is None:
            reason = f"Event started by {client.user}."
        async with get_location_start_lock(self.location_key):
            if self.started:
                return True
            # Cancelled while the update loop was on its way here
            if self.cancelled:
                logger.info(f"[{self}] Not starting, it was cancelled")
                return False
            active_event = self.active_event_at_location
            if active_event is not None:
                if not end_active_event:
                    logger.info(f"[{self}] Not starting, {active_event} is active at its location")
                    return False
                await active_event.end(reason=f"Event ended by {client.user} because {self} was started at its location.")
            logger.info(f"[{self}] Starting, reason: {reason}")
            return await self._start(reason)

    async def move_guild_event_end_time(self) -> None:
        """
        Moves the started guild event's end time to follow its actual start, since Discord keeps the scheduled one
        when it's started early or late, which would otherwise look like a change made in Discord.
        """
        scheduled_event = self.guild.get_scheduled_event(self.scheduled_events[0].id) or self.scheduled_events[0]
        end_time = self.started_at + self.scheduled_duration
        if scheduled_event.end_time is not None and abs(scheduled_event.end_time - end_time) <= GUILD_EVENT_TIME_TOLERANCE:
            return
        try:
            edited = await scheduled_event.edit(end_time=end_time, reason="The event started at a different time than scheduled.")
        except Exception as e:
            logger.warning(f"[{self}] Failed to move its guild event's end time to follow its start: {e}")
            return
        self.remember_guild_event(edited)

    async def _start(self, reason: str) -> bool:
        """Starts the event, while holding its location's start lock."""
        await self.delete_reminder_message()
        try:
            # Already active if it was started in Discord
            if self.scheduled_events[0].status == EventStatus.scheduled and not await self.open_stage(reason):
                await self.scheduled_events[0].start(reason=reason)
        except Exception as e:
            logger.error(f"[{self}] Failed to start: {e}")
            return False
        # Cancelled while its guild event was starting, the cancellation deletes the guild event
        if self.cancelled:
            logger.info(f"[{self}] Not starting, it was cancelled")
            return False
        self.started_at = now()
        if not self.start_times:
            logger.warning(f"[{self}] Started without a start time, using the actual start")
            self.start_times.append(self.started_at)
        self.started = True
        self.attendee_ids = set()
        self.attendees_left_at = None
        await self.move_guild_event_end_time()
        await self.update_voice_channel_status(reason)
        self.announce("starting")
        if self.event_buttons is not None:
            self.event_buttons.convert()
        await self.update_event_buttons_message()
        # Push back start times of all other events that share
        # this voice channel or participants to start after the end of this event
        buffer_time = timedelta(minutes=EVENT_BUFFER_MINUTES)
        buffered_end = self.started_at + self.duration + buffer_time
        affected_events = []
        for event in client.events:
            # A running event has already started, so it can't be pushed back
            if event == self or not event.created or event.started:
                continue
            if event.shares_voice_channel(self) or event.shares_participants(self):
                affected_events.append(event)
        for event in sorted(affected_events, key=lambda e: min(e.start_times)):
            if event.start_times[0] < buffered_end:
                await event.move_first_start_time(buffered_end)
            buffered_end = event.start_times[0] + event.duration + buffer_time
            await event.update_event_buttons_message()
        # Disable start buttons of events scheduled for the same voice channel
        for event in client.events.copy():
            if event is not self and event.created and event.shares_voice_channel(self):
                await event.sync_start_button()
        return True

    async def open_stage(self, reason: str) -> bool:
        """
        Opens the stage for the current occurrence of an event in a stage channel,
        which also starts its guild event.

        Returns
        -------
        opened: :class:`bool`
            True if the stage was opened. False if the event isn't in a stage channel,
            or the stage couldn't be opened and the guild event should be started directly.
        """
        if not self.is_stage:
            return False
        if self.voice_channel.instance is not None:
            logger.info(f"[{self}] {self.voice_channel.name} already has a live stage, starting the guild event without one")
            return False
        # Requesting the notification without Mention Everyone fails to open the stage at all
        notify = self.guild.id in stage_notification_guilds
        if notify and not self.voice_channel.permissions_for(self.guild.me).mention_everyone:
            logger.warning(f"[{self}] Opening the stage without notifying members, "
                           f"the bot lacks Mention Everyone in {self.voice_channel.name}")
            notify = False
        try:
            await self.voice_channel.create_instance(topic=self.name[:120],
                                                     scheduled_event=self.scheduled_events[0],
                                                     send_start_notification=notify,
                                                     reason=reason)
        except Exception as e:
            logger.error(f"[{self}] Failed to open stage, starting the guild event without one: {e}")
            return False
        logger.info(f"[{self}] Opened stage in {self.voice_channel.name}")
        return True

    async def close_stage(self, reason: str) -> None:
        """Closes the stage opened for the current occurrence, if there is one."""
        if not self.is_stage or not self.scheduled_events:
            return
        instance = self.voice_channel.instance
        # Leave stages that were opened for something else alone
        if instance is None or instance.scheduled_event_id != self.scheduled_events[0].id:
            return
        try:
            await instance.delete(reason=reason)
            logger.info(f"[{self}] Closed stage in {self.voice_channel.name}")
        except Exception as e:
            logger.error(f"[{self}] Failed to close stage: {e}")

    async def update_voice_channel_status(self, reason: str) -> None:
        """
        Shows the running event's name as its voice channel's status, so the channel list shows what's happening there,
        and clears the status the bot set on a channel the event moved out of.
        Stages show the event as their topic instead, and typed locations have no channel.
        """
        channel = self.voice_channel
        running = (self.started and not self.ended and not self.cancelled
                   and not self.is_external and not self.is_stage and channel is not None)
        if self.voice_status_channel_id is not None and (not running or channel.id != self.voice_status_channel_id):
            await self.clear_voice_channel_status(reason)
        if not running:
            return
        if not channel.permissions_for(self.guild.me).set_voice_channel_status:
            logger.info(f"[{self}] Not setting the status of {channel.name}, the bot lacks Set Voice Channel Status there")
            return
        try:
            await channel.edit(status=self.name, reason=reason)
        except Exception as e:
            logger.warning(f"[{self}] Failed to set the status of {channel.name}: {e}")
            return
        self.voice_status_channel_id = channel.id
        logger.info(f"[{self}] Set the status of {channel.name}")

    async def clear_voice_channel_status(self, reason: str) -> None:
        """Clears the voice channel status the bot set for the event, if it set one."""
        channel_id, self.voice_status_channel_id = self.voice_status_channel_id, None
        if channel_id is None:
            return
        # Gone with its status if it was deleted
        channel = self.guild.get_channel(channel_id)
        if channel is None:
            return
        try:
            await channel.edit(status=None, reason=reason)
            logger.info(f"[{self}] Cleared the status of {channel.name}")
        except Exception as e:
            logger.warning(f"[{self}] Failed to clear the status of {channel.name}: {e}")

    async def ensure_thread(self) -> None:
        """
        Starts the event's thread in its text channel, where its messages are sent, if it doesn't have one.
        """
        if self.thread_id is not None:
            return
        if not self.text_channel.permissions_for(self.guild.me).create_public_threads:
            logger.info(f"[{self}] Not starting a thread, the bot lacks Create Public Threads in #{self.text_channel.name}")
            return
        try:
            thread = await self.text_channel.create_thread(name=get_thread_name(self.name),
                                                           type=ChannelType.public_thread,
                                                           auto_archive_duration=THREAD_AUTO_ARCHIVE_MINUTES,
                                                           reason="Thread for the event's messages.")
        except Exception as e:
            logger.warning(f"[{self}] Failed to start a thread: {e}")
            return
        self.thread_id = thread.id
        # No one is in a new thread yet, including people who left an old one
        self.thread_member_ids = set()
        logger.info(f"[{self}] Started thread")

    def forget_messages_in(self, channel_id: int) -> None:
        """Forgets the event's messages that were in a deleted channel or thread, so that new ones are sent."""
        if self.availability_message is not None and self.availability_message.channel.id == channel_id:
            self.availability_message = None
        if self.event_buttons_message is not None and self.event_buttons_message.channel.id == channel_id:
            self.event_buttons_message = None
        if self.reminder_message is not None and self.reminder_message.channel.id == channel_id:
            self.reminder_message = None

    async def get_message_channel(self):
        """
        Gets where the event's messages are sent: its thread, started if it doesn't have one and reopened if it was archived
        for inactivity, or its text channel if it can't have one.
        """
        # The availability and event buttons messages have their own locks, so they can get here at the same time
        async with self.thread_lock:
            await self.ensure_thread()
            thread = await self.get_thread()
            if thread is None and self.thread_id is None:
                # It was deleted, so a new one is started
                await self.ensure_thread()
                thread = await self.get_thread()
            if thread is None:
                return self.text_channel
            if thread.name != get_thread_name(self.name):
                # Scheduled again under a new name in the same thread
                await self.rename_thread()
            else:
                await self.unarchive_thread(thread)
            await self.add_participants_to_thread(thread)
            return thread

    async def add_participants_to_thread(self, thread) -> None:
        """
        Adds the participants the bot hasn't added to the event's thread yet, so it shows under the text channel for them.
        Each is added once, so people who leave the thread stay out of it. Adding someone doesn't notify them.
        Unsubscribed participants aren't added until they resubscribe.
        """
        for participant in self.participants:
            member = participant.member
            if participant.is_bot or not participant.subscribed or member is None or member.id in self.thread_member_ids:
                continue
            # Tried once, so a failure isn't retried on every update; they can still join it themselves
            self.thread_member_ids.add(member.id)
            try:
                await thread.add_user(member)
                logger.info(f"[{self}] Added {member.name} to its thread")
            except Exception as e:
                logger.warning(f"[{self}] Failed to add {member.name} to its thread: {e}")

    async def unarchive_thread(self, thread) -> None:
        """Reopens the event's thread if Discord archived it for inactivity, so that its messages can be changed."""
        if not thread.archived:
            return
        try:
            await thread.edit(archived=False, reason="The event is still going.")
            logger.info(f"[{self}] Reopened its thread")
        except Exception as e:
            logger.warning(f"[{self}] Failed to reopen its thread: {e}")

    async def edit_message(self, message: Message, **kwargs) -> Message:
        """Edits one of the event's messages, reopening its thread first if Discord archived it for inactivity."""
        try:
            return await message.edit(**kwargs)
        except HTTPException as e:
            if getattr(e, "code", None) != ARCHIVED_THREAD_ERROR_CODE:
                raise
        thread = await self.get_thread()
        if thread is not None:
            await self.unarchive_thread(thread)
        return await message.edit(**kwargs)

    async def get_thread(self):
        """Gets the event's discussion thread, which isn't cached once archived, or None if it's gone."""
        if self.thread_id is None:
            return None
        thread = self.guild.get_thread(self.thread_id)
        if thread is not None:
            return thread
        try:
            return await self.guild.fetch_channel(self.thread_id)
        except NotFound:
            self.thread_id = None
        except Exception as e:
            logger.warning(f"[{self}] Failed to get its discussion thread: {e}")
        return None

    async def rename_thread(self, name: Optional[str] = None, required: bool = False) -> None:
        """
        Renames the event's thread for the event's name, reopening it if it was archived for inactivity.

        Arguments
        ---------
        name: :class:`Optional[str]`
            The event name to name it for, the event's current name by default.
        required: :class:`bool`
            Whether failing to rename it raises, instead of being logged.

        Raises
        ------
        Exception:
            If it's required and couldn't be renamed.
        """
        thread = await self.get_thread()
        if thread is None:
            return
        try:
            await asyncio.wait_for(thread.edit(name=get_thread_name(name or self.name), archived=False, reason="Event renamed."),
                                   timeout=THREAD_RENAME_TIMEOUT_SECONDS)
        except Exception as e:
            if isinstance(e, asyncio.TimeoutError):
                problem = "Discord only allows renaming it twice every 10 minutes, try again later"
            else:
                problem = str(e)
            if required:
                raise Exception(f"the event's thread couldn't be renamed ({problem})") from e
            logger.warning(f"[{self}] Failed to rename its thread: {problem}")

    async def archive_thread(self) -> None:
        """Archives the event's thread once the event is over and nothing in it can be pressed. Posting in it reopens it."""
        thread = await self.get_thread()
        if thread is None or thread.archived:
            return
        try:
            await thread.edit(archived=True, reason="The event is over.")
            logger.info(f"[{self}] Archived its discussion thread")
        except Exception as e:
            logger.warning(f"[{self}] Failed to archive its discussion thread: {e}")

    async def start_if_participants_in_vc(self) -> None:
        """
        Starts the event if all of the participants are in the voice channel
        and there are no active events in that voice channel.
        Events at an external location start at their start time instead.
        """
        if now() < self.start_times[0] - timedelta(minutes=REMINDER_TIME_MINUTES):
            return
        if self.location_has_active_event:
            return
        # Everyone is trivially in the voice channel when nobody is left, which is cancelling the event instead
        if not any(not participant.is_bot for participant in self.subscribed_participants):
            return
        if self.is_external:
            if now() >= self.start_times[0]:
                await self.start(f"Event started by {client.user} at its start time.")
            else:
                await self.update_reminder_message()
        # Bots can join whenever they like
        elif all(participant.member in self.voice_channel.members
                 for participant in self.subscribed_participants if not participant.is_bot):
            await self.start(f"Event started by {client.user} because all users were in the voice channel.")
        else:
            await self.update_reminder_message()

    async def end(self, reason: Optional[str] = None, forget: Optional[bool] = False) -> None:
        """
        Ends the event. If there are more scheduled events in this event, shift them forward and prep them.

        Arguments
        ---------
        reason: :class:`Optional[str]`
            The reason to provide to the audit log for ending the guild event.
        """
        if reason is None:
            reason = f"Event ended by {client.user}."
        # Already ending or ended, e.g. End pressed by two people, or pressed as the bot ends it,
        # which would end the next occurrence too
        if self.ended or not self.started:
            logger.info(f"[{self}] Not ending, it already ended, reason: {reason}")
            return
        logger.info(f"[{self}] Ending, reason: {reason}")
        self.ended = True
        self.announce("ending")
        await self.close_stage(reason)
        await self.clear_voice_channel_status(reason)
        # Ended rather than deleted, so its link keeps showing a card of the ended event
        try:
            self.guild_event_completed = await self.complete_guild_event(self.scheduled_events[0], reason=reason)
        except Exception as e:
            logger.error(f"[{self}] Error ending its guild event: {e}")
        # Update event buttons message
        self.event_buttons = None
        if self.event_buttons_message is not None:
            await unpin_legacy_message(self.event_buttons_message)
            end_time: datetime = now()
            content = self.get_event_buttons_message_content(end_time)
            embeds = self.get_event_buttons_message_embeds(end_time)
            buttons = None if (self.has_more_events or forget) else self.get_after_buttons()
            try:
                if buttons is not None:
                    buttons.message = await self.edit_message(self.event_buttons_message, content=content, embeds=embeds, view=buttons)
                else:
                    await self.edit_message(self.event_buttons_message, content=content, embeds=embeds, view=None)
            except Exception as e:
                logger.error(f"[{self}] Error in event control end button callback while editing event buttons message: {e}")
            self.event_buttons_message = None
        # Clears started or removes this event, so it no longer blocks its location
        await self.prep_next_scheduled_event()
        # Re-enable start buttons of events scheduled for the same voice channel
        for event in client.events.copy():
            if event is not self and event.created and event.shares_voice_channel(self):
                await event.sync_start_button()
        # Restore availability taken by this event, then take it again for any remaining occurrences
        availability_states = get_availability_states()
        for event in client.events:
            if event is not self:
                event.restore_availabilities(self)
        remove_times_from_availabilities_for_events()
        await update_changed_availability_messages(availability_states, exclude=self)

    def announce(self, action: str) -> None:
        """Reads out that the event is starting or ending now in its voice channel, if announcements are on for its text channel."""
        if self.is_external or self.voice_channel is None:
            return
        announcer.announce(self.guild, self.voice_channel, self.name, action, text_channel_id=self.text_channel.id)

    @property
    def earliest_usable_end(self) -> datetime:
        """
        The earliest a participant's availability can end and still fit the event,
        which starts at least START_TIME_DELAY from now.
        """
        return now() + timedelta(minutes=START_TIME_DELAY) + self.scheduled_duration

    def get_too_soon_message(self, ends: str) -> str:
        """Explains that availability ending as described is too soon to fit the event."""
        duration = get_time_str_from_minutes(int(self.scheduled_duration.total_seconds() // 60))
        return (f"{ends}. That's too soon for {self}, which lasts {duration} "
                f"and starts at least {get_time_str_from_minutes(START_TIME_DELAY)} from now.")

    def in_voice_channel_during_event(self, participant: Participant) -> bool:
        """Indicates whether the participant is in the voice channel while the event is running, which resubscribes them."""
        return (self.started and not self.is_external and self.voice_channel is not None
                and participant.member in self.voice_channel.members)

    async def resubscribe_participants_in_voice_channel(self) -> None:
        """Resubscribes unsubscribed participants who joined the voice channel during the event, since they participated."""
        joined = [participant for participant in self.unsubscribed_participants
                  if self.in_voice_channel_during_event(participant)]
        if not joined:
            return
        for participant in joined:
            participant.subscribed = True
            logger.info(f"[{self}] {participant.member.name} resubscribed by joining the voice channel")
        await self.update_event_buttons_message()

    async def end_if_participants_leave_vc(self) -> None:
        """
        Ends the event if all of the participants have left the voice channel, or if ATTENDEES_LEFT_FRACTION of a group
        of at least ATTENDEES_LEFT_MIN_GROUP attendees, or all but ATTENDEES_REMAINING_CAP of a larger group,
        have been gone for longer than ATTENDEES_LEFT_GRACE.
        Events at an external location end once their duration has passed instead.
        """
        if self.is_external:
            if now() >= self.current_start_time + self.scheduled_duration:
                await self.end(f'Event ended by {client.user} because its duration passed.')
            return
        in_channel_ids = {participant.member.id for participant in self.participants
                          if participant.member in self.voice_channel.members}
        if not in_channel_ids:
            await self.end(f'Event ended by {client.user} because no users were in the voice channel.')
            return
        # Only count attendees who are still participants
        participant_ids = {participant.member.id for participant in self.participants}
        self.attendee_ids = (self.attendee_ids | in_channel_ids) & participant_ids
        left_count = len(self.attendee_ids - in_channel_ids)
        remaining_count = len(self.attendee_ids) - left_count
        max_remaining = min(len(self.attendee_ids) * (1 - ATTENDEES_LEFT_FRACTION), ATTENDEES_REMAINING_CAP)
        if len(self.attendee_ids) < ATTENDEES_LEFT_MIN_GROUP or remaining_count > max_remaining:
            self.attendees_left_at = None
            return
        # Not truncated to the minute like now(), so the grace period is exact
        current_time = datetime.now().astimezone()
        if self.attendees_left_at is None:
            self.attendees_left_at = current_time
            logger.info(f"[{self}] {left_count} of {len(self.attendee_ids)} attendees left the voice channel")
        elif current_time - self.attendees_left_at > ATTENDEES_LEFT_GRACE:
            await self.end(f'Event ended by {client.user} because {left_count} of {len(self.attendee_ids)} attendees '
                           'left the voice channel.')

    async def prep_next_scheduled_event(self) -> None:
        """Preps the next guild scheduled event and update the event control buttons message."""
        if not self.on_last_occurrence:
            try:
                self.start_times = self.start_times[1:]
                self.scheduled_events = self.scheduled_events[1:]
            except Exception as e:
                logger.error(f"[{self}] Error shifting scheduled_events and start_times: {e}")
            self.reminder_flag = bool(self.start_times[0] < (now() + timedelta(minutes=REMINDER_TIME_MINUTES)))
            if self.event_buttons_message is not None:
                await self.event_buttons_message.edit(view=None)
                self.event_buttons_message = None
            if self.reminder_message is not None:
                await self.reminder_message.delete()
                self.reminder_message = None
            self.event_buttons = None
            self.started = False
            self.ended = False
            self.guild_event_completed = False
            self.started_at = None
            await self.update_event_buttons_message()
            logger.info(f"[{self}] Next event starts at {self.start_times[0]}")
        else:
            logger.info(f"[{self}] Last event ended")
            await self.remove()

    async def move_first_start_time(self, start_time: datetime) -> None:
        """
        Moves the first occurrence to the start time, along with its guild event so that Discord shows it
        and it's kept after a restart, which loads start times from guild events,
        and its reminder message so that it shows the new start.
        """
        logger.info(f"[{self}] Pushing back start to {start_time.strftime('%A, %m/%d/%Y: %H:%M %Z')}")
        self.start_times[0] = start_time
        await self.update_reminder_message()
        if not self.scheduled_events:
            return
        # The guild event's end time has to stay after the start
        kwargs = {"start_time": start_time, "end_time": start_time + self.scheduled_duration}
        try:
            await self.scheduled_events[0].edit(**kwargs)
        except Exception as e:
            logger.error(f"[{self}] Error pushing back guild event start: {e}")

    async def make_scheduled_events(self) -> None:
        """
        Creates a scheduled event for each start time that doesn't have one yet
        and sets the guild event's image if appropriate.
        scheduled_events and start_times are index-aligned, so creation stops at the first failure
        and the remaining start times are retried by update().
        """
        self.stop_input_timer()
        if len(self.name) > 100:
            self.name = self.name[:99]
        for i in range(len(self.scheduled_events), len(self.start_times)):
            start_time = self.start_times[i]
            # Ensure start time is in the future
            if start_time <= now() + timedelta(seconds=5):
                logger.warning(f"[{self}] Tried to create event in the past, moving to {START_TIME_DELAY} minutes from now")
                self.start_times[i] = now() + timedelta(minutes=START_TIME_DELAY)
                start_time = self.start_times[i]
            if self.description:
                description_kwargs = {"description": self.description}
            else:
                description_kwargs = {}
            scheduled_event = await self.guild.create_scheduled_event(name=self.name,
                                                                      start_time=start_time,
                                                                      entity_type=self.entity_type,
                                                                      privacy_level=self.privacy_level,
                                                                      **description_kwargs,
                                                                      **self.get_location_kwargs(start_time))
            if scheduled_event is not None:
                # Usually saved when it was set, since Discord's image links expire
                if not self.has_image_saved:
                    await self.save_image_to_file()
                self.remember_guild_event(scheduled_event)
                if self.has_image_saved:
                    self.remember_guild_event(await scheduled_event.edit(image=self.get_image()))
                self.scheduled_events.append(scheduled_event)
                logger.info(f'[{self}] Created event starting {start_time.strftime("%A, %m/%d/%Y: %H:%M %Z")}')
                self.ready_to_create = False
                self.created = True
            else:
                logger.error(f"[{self}] Failed to create event!")
                break
        self.reminder_flag = bool(self.start_times[0] < (now() + timedelta(minutes=REMINDER_TIME_MINUTES)))

    async def handle_input_received(self, exclude: Optional[list[Participant]] = None) -> None:
        self.start_input_timer()
        await self.create_if_possible()
        # Creation may have cancelled the event
        if self.cancelled:
            return
        await self.update_availability_message()
        await self.ping_last_participant(exclude=exclude)

    def start_input_timer(self) -> None:
        """Starts the availability input timer."""
        if self.multi_event:
            self.availability_input_timer = datetime.now().astimezone()

    def stop_input_timer(self) -> None:
        """Stops the availability input timer."""
        self.availability_input_timer = None

    @property
    def input_timer_running(self) -> bool:
        """
        Checks if the availability input timer is running.

        Returns
        -------
        running: :class:`bool`
            True if the timer is running, otherwise False.
        """
        return self.availability_input_timer is not None

    @property
    def input_timer_elapsed(self) -> bool:
        """
        Checks if the availability input timer has expired.

        Returns
        -------
        elapsed: :class:`bool`
            True if the timer has elapsed, otherwise False.
        """
        if self.input_timer_running:
            return (self.availability_input_timer + timedelta(seconds=AVAILABILITY_COOLDOWN_SECONDS)) <= datetime.now().astimezone()
        return False

    def get_general_embed(self, end_time: Optional[datetime] = None, card: bool = False, listed: bool = False) -> Embed:
        """
        Gets the general embed for the event with status, image thumbnail, duration, location, etc.

        Arguments
        ---------
        end_time: :class:`Optional[datetime]`
            If the event has ended, includes the provided end time in the embed.
        card: :class:`bool`
            Whether the message shows the guild event's card, which already shows the name, image, location,
            description, and next start and end time, so the embed leaves them out, with a status only when it's news.
        listed: :class:`bool`
            Whether the event is listed with others, whose footers would run together,
            so who scheduled it is a field instead.

        Returns
        -------
        embed: :class:`Embed`
            The general embed for the event.
        """
        embed = Embed(title=None if card else f"{self.get_limited_name(256)}",
                      description=self.scheduling_status,
                      color=Color.green())
        if self.image_url and not card:
            embed.set_thumbnail(url=self.image_url)
        # The card shows the planned start and end, but not how long an ended occurrence actually ran
        if not card or end_time is not None:
            embed.add_field(name="Duration",
                            value=self.duration_string,
                            inline=False)
        if not card:
            embed.add_field(name="Location",
                            value=f"{self.text_channel.mention}\n{self.location_string}",
                            inline=False)
        if self.multi_event:
            embed.add_field(name="Multi Event",
                            value="",
                            inline=False)
        if not self.created:
            embed.add_field(name="Expires",
                            value=print_time_until(self.timeout_at),
                            inline=False)
        else:
            if end_time is None and not self.started:
                # Worked out in the description, then moved to the Status field below
                if self.mins_until_start >= 0:
                    if not card:
                        embed.description = f"Starts {print_time_until(self.start_times[0])}"
                    else:
                        # The card shows the start time and description, and "Event created" adds nothing
                        embed.description = None
                else:
                    embed.description = f"Scheduled start time was {print_time_until(self.start_times[0])}"
            # Event is in progress
            elif end_time is None and self.started:
                embed.timestamp = self.current_start_time
                embed.description = f"Started {print_time_until(self.current_start_time)}"
                embed.add_field(name="Start Time",
                                value=f"{print_date_time(self.current_start_time)}",
                                inline=False)
            # Event has ended
            else:
                embed.add_field(name="Ended",
                                value=f'{print_date_time(end_time)}',
                                inline=False)
        if self.created:
            # The card shows the next occurrence, so a single one isn't listed
            if len(self.start_times) > (1 if card else 0):
                # Scheduled starts, a started occurrence's actual start is shown above
                embed.add_field(name="Occurrences",
                                value="\n".join(print_date_time(start_time) for start_time in self.start_times),
                                inline=False)
            embed.timestamp = self.current_start_time
        # The status worked out above becomes its own field, so that the description can be the event's own
        status = embed.description
        if card:
            # The card shows the description and counts down to the start, so only what it doesn't say is shown
            embed.description = None
            if status and (self.started or end_time is not None or self.mins_until_start < 0):
                embed.insert_field_at(0, name="Status", value=status, inline=False)
        else:
            embed.description = self.description or None
            embed.insert_field_at(0, name="Status", value=status, inline=False)
        if listed:
            if self.rescheduler:
                embed.add_field(name="Rescheduled by", value=str(self.rescheduler), inline=False)
            elif self.scheduler:
                embed.add_field(name="Scheduled by", value=str(self.scheduler), inline=False)
            return embed
        if self.scheduler:
            if self.scheduler.member.avatar:
                embed.set_footer(text=f"Scheduled by {self.scheduler}",
                                 icon_url=self.scheduler.member.avatar.url)
            else:
                embed.set_footer(text=f"Scheduled by {self.scheduler}")
        if self.rescheduler:
            if self.rescheduler.member.avatar:
                embed.set_footer(text=f"Rescheduled by {self.rescheduler}",
                                 icon_url=self.rescheduler.member.avatar.url)
            else:
                embed.set_footer(text=f"Rescheduled by {self.rescheduler}")
        return embed

    async def save_image_to_file(self) -> None:
        """
        Saves the image from the url to a file to allow for sending in messages.
        """
        if self.image_url == "":
            self.image_url = None
        if self.image_url is None:
            return
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(self.image_url) as response:
                    logger.info(f"[{self}] Retrieving image from {self.image_url}")
                    if response.status == 200:
                        # Downloaded before opening the file, so a partly written image is never on disk
                        image = await response.read()
                        with open(self.image_path, 'wb') as file:
                            file.write(image)
                        logger.info(f"[{self}] Saved image")
                    else:
                        logger.error(f"[{self}] Request returned: {response.status}")
                        self.image_url = None
        except Exception as e:
            logger.exception(f"[{self}] Failed to download or save image: {e}")
            logger.error(f"[{self}] Image link: {self.image_url}")
            self.image_url = None

    def get_image(self) -> bytes:
        """
        Gets the image from the file as bytes for use in messages.

        Returns
        -------
        image_bytes: :class:`bytes`
            The image file loaded as bytes.
        """
        with open(self.image_path, 'rb') as file:
            return file.read()

    def copy_image_file(self, image_path: str) -> None:
        """
        Copies another event's saved image to use as this event's.

        Arguments
        ---------
        image_path: :class:`str`
            The path of the other event's image file.
        """
        try:
            shutil.copyfile(image_path, self.image_path)
            logger.info(f"[{self}] Copied image from {image_path}")
        except Exception as e:
            logger.error(f"[{self}] Failed to copy image from {image_path}: {e}")

    def delete_image_file(self) -> None:
        """
        Deletes the image file if one has been downloaded for the event.
        """
        if not self.has_image_saved:
            return
        try:
            os.remove(self.image_path)
            logger.info(f"[{self}] Deleted image file")
        except Exception as e:
            logger.exception(f"[{self}] Failed to delete image: {e}")

    def get_names_string(self,
                         subscribed_only: bool = False,
                         unsubscribed_only: bool = False,
                         unanswered_only: bool = False,
                         mention: bool = False,
                         not_in_voice_channel_only: bool = False) -> str:
        """
        Gets a string of names meeting the criteria provided through arguments.

        Arguments
        ---------
        subscribed_only: :class:`bool`
            Only include subscribed participants in the string.
        unsubscribed_only: :class:`bool`
            Only include unsubscribed participants in the string.
        unanswered_only: :class:`bool`
            Only include unanswered participants in the string.
        mention: :class:`bool`
            Use mentions instead of nicknames or usernames.
        not_in_voice_channel_only: :class:`bool`
            Only include users who are not in the event's voice channel.
        """
        names = []

        if subscribed_only and unsubscribed_only:
            subscribed_only = False
            unsubscribed_only = False
        voice_channel_members = self.voice_channel.members if self.voice_channel is not None else []

        for participant in self.participants:
            if mention:
                name_string = f"{participant.member.mention}"
            else:
                name_string = f"{participant}"

            # No conditions are true
            if (not subscribed_only) and (not unsubscribed_only) and (not unanswered_only):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)

            # One condition is true
            if (subscribed_only and participant.subscribed) and (not unsubscribed_only) and (not unanswered_only):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)
            if (not subscribed_only) and (unsubscribed_only and not participant.subscribed) and (not unanswered_only):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)
            if (not subscribed_only) and (not unsubscribed_only) and (unanswered_only and not participant.answered):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)

            # Two conditions are true
            if (subscribed_only and participant.subscribed) and (unanswered_only and not participant.answered):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)
            if (unsubscribed_only and not participant.subscribed) and (unanswered_only and not participant.answered):
                if not not_in_voice_channel_only or (not_in_voice_channel_only and participant.member not in voice_channel_members):
                    names.append(name_string)

        return "\n".join(names)

    def add_user_as_participant(self, user: User) -> None:
        """
        Adds the user to the event as a participant if they are not one already.

        Arguments
        ---------
        user: :class:`User` or :class:`Member`
            The user to add to the event.
        """
        if user.id not in [participant.member.id for participant in self.participants]:
            member = self.guild.get_member(user.id)
            participant = Participant(member=member)
            self.participants.append(participant)

    def start_subscription_cooldown(self, user_id: int) -> None:
        """Has the created event's Unsubscribe / Resubscribe button refuse the user for SUBSCRIPTION_COOLDOWN."""
        # Not truncated to the minute like now()
        self.subscription_changed_at[user_id] = datetime.now().astimezone()

    def get_subscription_cooldown_end(self, user_id: int) -> Optional[datetime]:
        """Gets when the user can press Unsubscribe / Resubscribe again, or None if they already can."""
        changed_at = self.subscription_changed_at.get(user_id)
        if changed_at is None or datetime.now().astimezone() >= changed_at + SUBSCRIPTION_COOLDOWN:
            return None
        return changed_at + SUBSCRIPTION_COOLDOWN

    async def send_subscription_message(self, participant: Participant) -> None:
        """
        Tells a participant in the event's thread that clicking Interested subscribed or unsubscribed them,
        since Discord doesn't let the bot reply to that click.
        """
        change = "subscribed to" if participant.subscribed else "unsubscribed from"
        try:
            await (await self.get_message_channel()).send(content=f"{participant.member.mention} is now {change} {self}.")
        except Exception as e:
            logger.warning(f"[{self}] Failed to tell {participant.member.name} they're {change} it: {e}")

    async def add_interested_user(self, user: User, resubscribe: bool = True, update_message: bool = True) -> bool:
        """
        Adds someone who marked themselves interested in one of the event's guild events as a participant,
        if they can see the event's text channel and, unless it's at an external location, its voice channel.
        Bots are never added. Joiners have answered, like attached events' participants, since the event's time is already set.

        Arguments
        ---------
        user: :class:`User` or :class:`Member`
            The interested user.
        resubscribe: :class:`bool`
            Whether interest resubscribes them if they're an unsubscribed participant.
            Off when syncing interest that may predate their unsubscribing.
        update_message: :class:`bool`
            Whether to update the event buttons message, and tell them in the thread, when they're added or resubscribed.

        Returns
        -------
        True:
            If they were added or resubscribed.
        """
        if user.bot:
            return False
        participant = next((participant for participant in self.participants if participant.member.id == user.id), None)
        if participant is not None:
            if resubscribe:
                self.start_subscription_cooldown(user.id)
            if participant.subscribed or not resubscribe:
                return False
            participant.subscribed = True
            logger.info(f"[{self}] {participant.member.name} resubscribed by marking themselves interested")
        else:
            try:
                member = await find_member(self.guild, user.id)
            except NotFound:
                return False
            if not can_see_channel(self.text_channel, member):
                return False
            if not self.is_external and self.voice_channel is not None \
                    and not self.voice_channel.permissions_for(member).view_channel:
                return False
            # Added while their member was looked up, e.g. by marking another date interested at the same time
            if self.is_participant(member):
                return False
            participant = Participant(member=member, answered=True)
            self.participants.append(participant)
            self.start_subscription_cooldown(user.id)
            logger.info(f"[{self}] {member.name} joined by marking themselves interested")
        if update_message:
            await self.update_event_buttons_message()
            await self.send_subscription_message(participant)
        return True

    async def add_interested_users(self) -> bool:
        """
        Adds everyone interested in the event's guild events as participants, e.g. those who became interested
        while the bot was offline. Unsubscribed participants stay unsubscribed. Doesn't update the event's messages.

        Returns
        -------
        True:
            If anyone was added.
        """
        added = False
        for scheduled_event in list(self.scheduled_events):
            try:
                async for user in scheduled_event.users(limit=None):
                    self.interested_user_ids.add(user.id)
                    if await self.add_interested_user(user, resubscribe=False, update_message=False):
                        added = True
            except Exception as e:
                logger.warning(f"[{self}] Could not get the interested users of guild event {scheduled_event.id}: {e}")
        return added

    async def is_interested_in_another_date(self, user: User, guild_event_id: int) -> bool:
        """
        Indicates whether the user is interested in any of the event's guild events other than the one given.
        A guild event whose interested users can't be listed counts as one they're interested in,
        so that nobody is unsubscribed without it being certain they've lost interest.
        """
        for scheduled_event in list(self.scheduled_events):
            if scheduled_event.id == guild_event_id:
                continue
            try:
                async for interested_user in scheduled_event.users(limit=None):
                    if interested_user.id == user.id:
                        return True
            except Exception as e:
                logger.warning(f"[{self}] Could not get the interested users of guild event {scheduled_event.id}: {e}")
                return True
        return False

    async def unsubscribe_uninterested_user(self, user: User, guild_event_id: int) -> bool:
        """
        Unsubscribes a participant who unmarked themselves as interested in one of the event's guild events,
        unless they're still interested in another of its dates, or they're in the voice channel during the event,
        which would resubscribe them right away.

        Arguments
        ---------
        user: :class:`User` or :class:`Member`
            The user who is no longer interested.
        guild_event_id: :class:`int`
            The ID of the guild event they're no longer interested in.

        Returns
        -------
        True:
            If they were unsubscribed.
        """
        # Only interest the bot saw being marked counts, since an event can start before anyone has time to mark it
        if user.id not in self.interested_user_ids:
            logger.info(f"[{self}] Ignoring {user.name} unmarking interest that the bot never saw marked")
            return False
        self.interested_user_ids.discard(user.id)
        participant = next((participant for participant in self.participants if participant.member.id == user.id), None)
        if participant is None or not participant.subscribed or self.in_voice_channel_during_event(participant):
            return False
        if await self.is_interested_in_another_date(user, guild_event_id):
            logger.info(f"[{self}] {participant.member.name} unmarked a date as interested, but is still interested in another")
            return False
        # Marked interested again while that was checked
        if user.id in self.interested_user_ids:
            logger.info(f"[{self}] {participant.member.name} marked themselves interested again, so they stay subscribed")
            return False
        participant.subscribed = False
        self.start_subscription_cooldown(user.id)
        logger.info(f"[{self}] {participant.member.name} unsubscribed by unmarking themselves as interested")
        if not await self.cancel_if_everyone_unsubscribed():
            await self.update_event_buttons_message()
            await self.send_subscription_message(participant)
        return True

    def is_participant(self, user: User) -> bool:
        """Indicates whether the user is a participant of the event."""
        return user.id in [participant.member.id for participant in self.participants]

    def is_blocked(self, user: User) -> bool:
        """Indicates whether the user is blocked from the event's buttons, forgetting blocks that have ended."""
        self.blocked_users = [blocked for blocked in self.blocked_users if blocked.blocked_until > now()]
        return user.id in [blocked.member.id for blocked in self.blocked_users]

    def block(self, user: User) -> None:
        """Blocks the user from the event's buttons for BLOCK_DURATION."""
        self.blocked_users = [blocked for blocked in self.blocked_users if blocked.member.id != user.id]
        member = self.guild.get_member(user.id) or user
        self.blocked_users.append(Participant(member=member, blocked_until=now() + BLOCK_DURATION))

    def get_participant(self, username_or_id) -> Participant:
        """
        Gets a participant with their nickname, username, or id.

        Arguments
        ---------
        username_or_id: :class:`str` or :class:`int`
            The nickname, username, or id to get the participant object for.

        Returns
        -------
        participant: :class:`Participant`
            If a participant with that nickname, username, or id is found.
        None:
            If no participant is found matching the provided data.
        """
        # Ids and usernames are unique, but anyone can set a nickname matching another member's username
        for participant in self.participants:
            if participant.member.id == username_or_id or participant.member.name == username_or_id:
                return participant
        for participant in self.participants:
            if participant.member.nick and participant.member.nick == username_or_id:
                return participant
        if type(username_or_id) is str:
            member = self.guild.get_member_named(username_or_id)
        else:
            member = self.guild.get_member(username_or_id)
        if member:
            participant = Participant(member)
            self.participants.append(participant)
            return participant
        return None

    def shares_participants(self, event) -> bool:
        """
        Indicates whether this event shares participants with the event provided.

        Arguments
        ---------
        event: :class:`Event`
            The event to compare participants with.

        Returns
        -------
        True:
            If a participant with a matching member id is found.
        False:
            If no participants with a matching member id are found.
        """
        for self_participant in self.participants:
            for other_participant in event.participants:
                if self_participant.member.id == other_participant.member.id:
                    return True
        return False

    def shared_participants(self, event) -> list[Participant]:
        """
        Gets the list of this event's participants shared with the provided event.

        Arguments
        ---------
        event: :class:`Event`
            The event to compare participants with.

        Returns
        -------
        participants: :class:`list`
            The list of this event's participants shared with the other event.
            Empty if the events are the same or do not share participants.
        """
        participants = []
        if event is not self:
            for participant in self.participants:
                for other_participant in event.participants:
                    if participant.member.id == other_participant.member.id:
                        participants.append(participant)
        return participants

    def other_shared_participants(self, event, subscribed_only: Optional[bool] = False) -> list[Participant]:
        """
        Gets the list of the other event's participants shared with this event.

        Arguments
        ---------
        event: :class:`Event`
            The event to compare participants with.
        subscribed_only: :class:`Optional[bool]`
            Default: False. Whether or not to only return subscribed participants.

        Returns
        -------
        other_participants: :class:`list`
            The list of the other event's participants shared with this event.
            Empty if the events are the same or do not share participants.
        """
        other_participants = []
        if event is not self:
            for participant in self.participants:
                for other_participant in event.participants:
                    if participant.member.id == other_participant.member.id:
                        if (subscribed_only and other_participant.subscribed) or not subscribed_only:
                            other_participants.append(other_participant)
                        break
        return other_participants

    def get_events_to_copy_availability_from(self, participant: Participant) -> list:
        """
        Gets the other events that a participant has answered, preferring those in the same guild.

        Arguments
        ---------
        participant: :class:`Participant`
            The participant to find events for.

        Returns
        -------
        events: :class:`list[Event]`
            The other events the participant has answered.
        """
        return self.get_other_events_preferring_guild(lambda other_event: other_event.has_answered(participant.member.id))

    def get_events_to_copy_note_from(self, participant: Participant) -> list:
        """
        Gets the other events that a participant has a note in, preferring those in the same guild.
        A note can be left without entering availability, so these don't have to be answered.

        Arguments
        ---------
        participant: :class:`Participant`
            The participant to find events for.

        Returns
        -------
        events: :class:`list[Event]`
            The other events the participant has a note in.
        """
        return self.get_other_events_preferring_guild(lambda other_event: other_event.has_note(participant.member.id))

    def get_other_events_preferring_guild(self, matches: Callable[['Event'], bool]) -> list:
        """Gets the other events that match, only keeping those in the same guild if there are any."""
        events = [other_event for other_event in client.events if other_event != self and matches(other_event)]
        same_guild_events = [other_event for other_event in events if other_event.guild == self.guild]
        return same_guild_events or events

    def find_participant(self, user_id: int) -> Optional[Participant]:
        """Gets the participant with the id, without adding them like get_participant() does."""
        return next((participant for participant in self.participants if participant.member.id == user_id), None)

    def has_answered(self, user_id: int) -> bool:
        """Whether the user is a participant who has answered the event."""
        other_participant = self.find_participant(user_id)
        return other_participant is not None and other_participant.answered

    def has_note(self, user_id: int) -> bool:
        """Whether the user is a participant with a note in the event."""
        other_participant = self.find_participant(user_id)
        return other_participant is not None and other_participant.note != ""

    def copy_availability(self, participant: Participant, source_event: 'Event') -> bool:
        """
        Copies a participant's availability from another event, as it is now.

        Arguments
        ---------
        participant: :class:`Participant`
            The participant of this event to copy availability to.
        source_event: :class:`Event`
            The event to copy the availability from.

        Returns
        -------
        copied: :class:`bool`
            False if the participant hasn't answered the source event, so nothing was copied.
        """
        source_participant = source_event.find_participant(participant.member.id)
        if source_participant is None or not source_participant.answered:
            return False
        participant.set_no_availability()
        participant.availability = [TimeBlock(tb.start_time, tb.end_time) for tb in source_participant.availability]
        participant.full_availability_flag = source_participant.full_availability_flag
        participant.answered = True
        participant.subscribed = True
        return True

    def copy_note(self, participant: Participant, source_event: 'Event') -> bool:
        """
        Copies a participant's note from another event, as it is now.

        Arguments
        ---------
        participant: :class:`Participant`
            The participant of this event to copy the note to.
        source_event: :class:`Event`
            The event to copy the note from.

        Returns
        -------
        copied: :class:`bool`
            False if the participant has no note in the source event, so nothing was copied.
        """
        source_participant = source_event.find_participant(participant.member.id)
        if source_participant is None or source_participant.note == "":
            return False
        participant.note = source_participant.note
        return True

    def reset_timeout(self) -> None:
        """
        Resets the timeout to the default length from now.
        """
        self.timeout_at = now() + DEFAULT_EVENT_TIMEOUT

    def get_availability_request_content(self) -> str:
        """
        Gets the content string for the availability message.

        Returns
        -------
        output: :class:`str`
            The content string for the availability message, starting with what it's about for notifications.
        """
        output = f"Scheduling {self}"
        if not self.everyone_answered:
            mentions = self.get_names_string(subscribed_only=True, unanswered_only=True, mention=True)
            if mentions.strip() == "" and self.multi_event and self.input_timer_running:
                output += f"\nWaiting {AVAILABILITY_COOLDOWN_SECONDS} second"
                if AVAILABILITY_COOLDOWN_SECONDS != 1:
                    output += "s"
                output += " for additional multi event availabilities."
            else:
                output += f"\nWaiting for a response from:\n{mentions}"
        elif self.scheduling_status == "No common availability":
            mentions = self.get_names_string(subscribed_only=True, mention=True)
            output += f"\nWaiting for additional availability from:\n{mentions}"
        else:
            output += "\nEveryone has responded."
        return output

    def get_availability_request_embeds(self) -> list[Embed]:
        """
        Gets the embeds for the availability message.

        Returns
        -------
        embeds: :class:`list[Embed]`
            The list of embeds for the availability message.
        """
        # Event info embed
        embeds = [self.get_general_embed()]
        # Availabilities embed, without the status the general embed already shows
        embeds.append(self.get_availability_embed(status=False))
        return embeds

    def get_availability_embed(self, status: bool = True) -> Embed:
        """
        Gets the availability embed.

        Arguments
        ---------
        status: :class:`bool`
            Whether to say when there's no common availability, for when it's shown without the general embed's status.

        Returns
        -------
        embed: :class:`Embed`
            The embed containing each participant's availability.
        """
        embed = Embed(title="Availabilities", color=Color.blue())
        if status and self.scheduling_status == "No common availability":
            embed.description = self.scheduling_status
        for participant in self.participants:
            participantName = f"{participant}"
            availString = participant.availability_string
            if not participant.subscribed:
                availString = "[Unsubscribed]\n" + availString
            if availString != "":
                embed.add_field(name=participantName, value=availString, inline=False)
        return embed

    def restore_availabilities(self, event) -> None:
        """
        Restores availabilities that were modified by the provided event's creation.

        Arguments
        ---------
        event: :class:`Event`
            The name of the event to restore availability for shared participants.
        """
        if event == self:
            return
        for participant in self.participants:
            participant.restore_availability_for_event(event.name)
            participant.confirm_answered(duration=self.duration)

    def get_event_buttons_message_content(self, end_time: Optional[datetime] = None) -> str:
        """
        Gets the content for the event buttons message.

        Returns
        -------
        content: :class:`str`
            The content for the event buttons message.
        """
        if end_time is not None:
            content = f"Ended {self}"
        elif self.started:
            content = f"Started {self}"
        elif self.reminder_flag:
            content = self.lead_with(f"Created {self}",
                                     self.get_names_string(subscribed_only=True, mention=True, not_in_voice_channel_only=True))
        else:
            content = self.lead_with(f"Created {self}", self.get_names_string(subscribed_only=True, mention=True))
        return self.add_guild_event_url(content)

    def get_event_buttons_message_embeds(self, end_time: Optional[datetime] = None) -> list[Embed]:
        """
        Gets the embeds for the event buttons message.

        Arguments
        ---------
        end_time: :class:`Optional[datetime]`
            The end time of the event to put in the embed.

        Returns
        -------
        embed: :class:`list[Embed]`
            The embeds for the event buttons message.
        """
        planned_duration = self.duration
        if end_time is not None:
            # Show the actual duration without overwriting the planned duration used by later occurrences
            self.duration = end_time - self.current_start_time
        try:
            # The guild event's card shows what the embed would repeat
            card = self.guild_event_url is not None
            embeds = [self.get_general_embed(end_time=end_time, card=card)]
        finally:
            self.duration = planned_duration
        # Interested on the card joins the event, which isn't obvious when it's just one person's
        if card and end_time is None and self.is_solo:
            embeds[0].add_field(name="Join", value="Anyone in this channel can join by clicking **Interested** on the event.", inline=False)
        # With nothing the card doesn't already show, only the footer would be left
        if card and not embeds[0].fields:
            return []
        return embeds

    @property
    def is_solo(self) -> bool:
        """Indicates whether only one person takes part in the event, bots aside."""
        return len([participant for participant in self.participants if not participant.is_bot]) == 1

    async def update_messages(self) -> None:
        """
        Update the availability, event buttons, and reminder messages,
        so the reminder keeps showing the same start time as the event buttons message.
        """
        await self.update_availability_message()
        await self.update_event_buttons_message()
        await self.update_reminder_message()

    async def update_availability_message(self, rescheduler: Optional[Participant] = None) -> None:
        """
        Update the availability message.

        Arguments
        ---------
        rescheduler: :class:`Participant`
            Optional. The participant who rescheduled the event.
            Default: None
        """
        async with self.availability_message_lock:
            # Delete the message if the event was created or cancelled
            if self.created or self.cancelled:
                await self.delete_availability_message()
                return
            if rescheduler is not None:
                self.scheduler = None
                self.rescheduler = rescheduler
            if self.availability_buttons is None:
                self.availability_buttons = AvailabilityButtons(event=self)
            else:
                self.availability_buttons.render()
            # Send a new message
            if self.availability_message is None:
                self.availability_message = await (await self.get_message_channel()).send(view=self.availability_buttons)
            # Sent by an older version of the bot, without Components V2, which it can't be edited into
            elif not is_layout_message(self.availability_message):
                logger.info(f'[{self}] Replacing availability message sent without Components V2')
                old_message = self.availability_message
                self.availability_message = await (await self.get_message_channel()).send(view=self.availability_buttons)
                try:
                    await old_message.delete()
                except Exception as e:
                    logger.warning(f'[{self}] Failed to delete the old availability message: {e}')
            # Update existing message
            else:
                try:
                    await self.edit_message(self.availability_message, view=self.availability_buttons)
                except NotFound as e:
                    logger.warning(f'[{self}] Availability message not found, sending a new one: {e}')
                    self.availability_message = await (await self.get_message_channel()).send(view=self.availability_buttons)
                except Exception as e:
                    logger.error(f'[{self}] Failed to edit availability message: {e}')

    async def delete_availability_message(self) -> None:
        if self.availability_message is not None:
            await self.availability_message.delete()
            self.availability_message = None
        self.availability_buttons = None

    async def update_event_buttons_message(self) -> None:
        """Updates the event buttons message."""
        async with self.event_buttons_message_lock:
            # Delete the message if the event was rescheduled
            if not self.created:
                await self.delete_event_buttons_message()
                return
            content = self.get_event_buttons_message_content()
            embeds = self.get_event_buttons_message_embeds()
            if not self.event_buttons:
                self.event_buttons = EventButtons(self)
            # Send a new message
            if self.event_buttons_message is None:
                self.event_buttons_message = await (await self.get_message_channel()).send(content=content,
                                                                                           embeds=embeds,
                                                                                           view=self.event_buttons)
            # Edit existing message
            else:
                try:
                    await self.edit_message(self.event_buttons_message,
                                            content=content,
                                            embeds=embeds,
                                            view=self.event_buttons)
                except NotFound as e:
                    logger.warning(f'[{self}] Event buttons message not found, sending a new one: {e}')
                    self.event_buttons_message = await (await self.get_message_channel()).send(content=content,
                                                                                               embeds=embeds,
                                                                                               view=self.event_buttons)
                except Exception as e:
                    logger.error(f'[{self}] Failed to edit event buttons message: {e}')

    async def delete_event_buttons_message(self) -> None:
        """Deletes the event buttons message."""
        if self.event_buttons_message is not None:
            await self.event_buttons_message.delete()
            self.event_buttons_message = None
        self.event_buttons = None

    def get_cancel_embed(self, reason: Optional[str] = "", canceller: Optional[str] = "") -> Embed:
        """
        Get the embed for the cancel message.

        Arguments
        ---------
        reason: :class:`str`
            The reason the event is being cancelled.
        canceller: :class:`str`
            The name of the canceller of the event.

        Returns
        -------
        embed: :class:`Embed`
            The cancel message embed.
        """
        embed = Embed(title="Event Cancelled",
                      description=f"{self} has been cancelled.",
                      color=0xFF0000)
        if self.image_url:
            embed.set_thumbnail(url=self.image_url)
        if reason != "":
            embed.add_field(name="Reason for Cancellation", value=reason, inline=False)
        if canceller != "":
            for participant in self.participants:
                participant_name = participant.member.name
                if participant.member.nick:
                    participant_name = participant.member.nick
                if participant_name == canceller:
                    if participant.member.avatar:
                        embed.set_footer(text=f"Cancelled by {participant}",
                                         icon_url=participant.member.avatar.url)
                    else:
                        embed.set_footer(text=f"Cancelled by {participant}")
                    break
        return embed

    def get_after_buttons(self) -> View:
        """Gets the Schedule Again buttons for the event's ended message, which stays classic to keep its event card."""
        if not self.after_buttons:
            self.after_buttons = AfterButtons(self)
        return self.after_buttons

    def get_cancel_buttons(self, content: str, reason: str, canceller: str) -> "LayoutAfterButtons":
        """Gets the Schedule Again buttons laid out with the event's cancellation message."""
        if self.after_buttons is not None and self.after_buttons in client.schedule_again_events:
            # Classic ones from an ending can't go on a Components V2 message
            client.schedule_again_events.remove(self.after_buttons)
        self.after_buttons = LayoutAfterButtons(self, content=content, reason=reason, canceller=canceller)
        return self.after_buttons

    async def cancel(self, reason: Optional[str] = "", canceller: Optional[str] = "", schedule_again: Optional[bool] = False) -> None:
        """
        Cancels the event.

        Arguments
        ---------
        reason: :class:`str`
            The reason for the cancellation of the event.
        canceller: :class:`str`
            The name of the canceller of the event.
        schedule_again: :class:`bool`
            Whether to add Schedule Again and Forget buttons to the cancel message.
            Ignored unless the whole event is cancelled.
        """
        if reason == "":
            reason = "(No reason provided)"
        # Set before any awaits so concurrent callbacks and the update loop see it
        if self.on_last_occurrence:
            self.cancelled = True
        content = self.lead_with(f"Cancelled {self}", self.get_names_string(subscribed_only=True, mention=True))
        if schedule_again and self.cancelled:
            buttons = self.get_cancel_buttons(content, reason, canceller)
            buttons.message = await (await self.get_message_channel()).send(view=buttons)
        else:
            await (await self.get_message_channel()).send(view=laid_out(content, [self.get_cancel_embed(reason, canceller)]))
        # An event reset to scheduling after a manual cancellation can still have its event buttons message
        await self.delete_availability_message()
        await self.delete_event_buttons_message()
        await self.delete_reminder_message()
        if self.cancelled:
            await self.delete_voice_channel_prompt()
        if self.started:
            await self.close_stage(f"Cancelled by {canceller}: {reason}")
        await self.clear_voice_channel_status(f"Cancelled by {canceller}: {reason}")
        try:
            if len(self.scheduled_events) > 0:
                await self.delete_guild_event(self.scheduled_events[0], reason=f"Cancelled by {canceller}: {reason}")
        except Exception as e:
            logger.error(f'[{self}] Error in cancel while deleting scheduled event: {e}')
        await self.prep_next_scheduled_event()
        # Restore availability taken by this event, then take it again for any remaining occurrences
        availability_states = get_availability_states()
        for event in client.events:
            event.restore_availabilities(self)
        remove_times_from_availabilities_for_events()
        # A cancelled event's messages were deleted above, but one reset to scheduling gets its availability message back
        if self in client.events:
            await self.update_messages()
        await update_changed_availability_messages(availability_states, exclude=self)

    async def cancel_if_everyone_unsubscribed(self) -> bool:
        """
        Cancels the event, including every remaining occurrence, if no subscribed participants remain.
        A started occurrence is left to end on its own, the rest are cancelled once it has.

        Returns
        -------
        cancelled: :class:`bool`
            True if the event was cancelled.
        """
        # Bots alone don't keep an event going
        if self.cancelled or self.started or any(not participant.is_bot for participant in self.subscribed_participants):
            return False
        if self.participants:
            reason = "All participants unsubscribed."
        else:
            reason = f"All participants left {self.text_channel.mention}."
        logger.info(f"[{self}] Cancelling, no subscribed participants remain")
        if self.created and len(self.scheduled_events) > 1:
            await self.cancel_occurrences(list(self.scheduled_events), reason=reason, canceller="Event Scheduler")
        else:
            await self.cancel(reason=reason, canceller="Event Scheduler")
        return True

    async def cancel_if_missed(self) -> bool:
        """
        Cancels the current occurrence if it was never started by MISSED_OCCURRENCE_GRACE after its end time.
        Cancels the whole event if it is the only remaining occurrence.

        Returns
        -------
        cancelled: :class:`bool`
            True if the occurrence was cancelled.
        """
        if self.cancelled or self.started or not self.scheduled_events:
            return False
        if now() < self.start_times[0] + self.scheduled_duration + MISSED_OCCURRENCE_GRACE:
            return False
        reason = "The event was never started."
        logger.info(f"[{self}] Cancelling occurrence starting {self.start_times[0]}, the event was never started")
        if self.on_last_occurrence:
            await self.cancel(reason=reason, canceller="Event Scheduler", schedule_again=True)
        else:
            await self.cancel_occurrences([self.scheduled_events[0]], reason=reason, canceller="Event Scheduler")
        return True

    async def drop_missed_start_times(self) -> bool:
        """
        Drops the start times missed while waiting for a new voice channel, like :meth:`cancel_if_missed`,
        so they aren't all moved to now once one is chosen. Cancels the event if none are left.

        Returns
        -------
        cancelled: :class:`bool`
            True if the event was cancelled.
        """
        missed = [i for i, start_time in enumerate(self.current_start_times)
                  if now() >= start_time + self.scheduled_duration + MISSED_OCCURRENCE_GRACE]
        if not missed:
            return False
        logger.info(f"[{self}] {len(missed)} occurrence(s) missed while waiting for a new voice channel")
        if len(missed) == len(self.start_times):
            await self.cancel(reason="It was never started, since its voice channel was deleted.",
                              canceller="Event Scheduler", schedule_again=True)
            return True
        # The guild events were deleted with the voice channel, so only start times are left to drop
        self.start_times = [start_time for i, start_time in enumerate(self.start_times) if i not in missed]
        self.reminder_flag = False
        await self.update_messages()
        return False

    async def cancel_occurrences(self, occurrences: list[ScheduledEvent], reason: Optional[str] = "", canceller: Optional[str] = "",
                                 schedule_again: Optional[bool] = False) -> None:
        """
        Cancels specific occurrences of a multi event.
        Cancels the whole event if every remaining occurrence is selected.

        Arguments
        ---------
        occurrences: :class:`list[ScheduledEvent]`
            The guild scheduled events to cancel.
        reason: :class:`str`
            The reason for the cancellation.
        canceller: :class:`str`
            The name of the canceller.
        schedule_again: :class:`bool`
            Whether to add Schedule Again and Forget buttons to the cancel message if every occurrence is cancelled.
        """
        if reason == "":
            reason = "(No reason provided)"
        # The modal may have been open while the event started or occurrences changed
        indices = [i for i, scheduled_event in enumerate(self.scheduled_events) if scheduled_event in occurrences]
        if self.started and 0 in indices:
            indices.remove(0)
        if not indices:
            return
        cancel_all = len(indices) == len(self.scheduled_events)
        # Set before deleting occurrences so concurrent callers don't start their own cancellation
        if cancel_all:
            self.cancelled = True
        cancelled_times = []
        # Pop from the end so the remaining indices stay aligned between scheduled_events and start_times
        for i in sorted(indices, reverse=True):
            scheduled_event = self.scheduled_events[i]
            cancelled_times.insert(0, scheduled_event.start_time)
            # Leave the first occurrence for cancel() to delete when cancelling everything
            if i == 0 and cancel_all:
                continue
            try:
                await self.delete_guild_event(scheduled_event, reason=f'Cancel button pressed by {canceller}: {reason}')
            except Exception as e:
                logger.error(f'[{self}] Error in cancel_occurrences while deleting scheduled event: {e}')
            # Found again, since occurrences ending or cancelled meanwhile move the rest up
            if scheduled_event not in self.scheduled_events:
                continue
            i = self.scheduled_events.index(scheduled_event)
            self.scheduled_events.pop(i)
            if i < len(self.start_times):
                self.start_times.pop(i)
        if cancel_all:
            await self.cancel(reason=reason, canceller=canceller, schedule_again=schedule_again)
            return
        if 0 in indices:
            await self.delete_reminder_message()
            self.reminder_flag = bool(self.start_times[0] < (now() + timedelta(minutes=REMINDER_TIME_MINUTES)))
        dates = "a date" if len(cancelled_times) == 1 else f"{len(cancelled_times)} dates"
        content = self.lead_with(f"Cancelled {dates} of {self}", self.get_names_string(subscribed_only=True, mention=True))
        embed = self.get_cancel_embed(reason, canceller)
        if len(cancelled_times) == 1:
            embed.title = "Occurrence Cancelled"
        else:
            embed.title = "Occurrences Cancelled"
        embed.description = f"The following occurrences of {self} have been cancelled:\n"
        embed.description += "\n".join(print_date_time(cancelled_time) for cancelled_time in cancelled_times)
        await (await self.get_message_channel()).send(view=laid_out(content, [embed]))
        logger.info(f"[{self}] Cancelled {len(cancelled_times)} occurrence(s), next starts at {self.start_times[0]}")
        # Restore availability taken by the cancelled occurrences, then take it again for the remaining ones
        availability_states = get_availability_states()
        for event in client.events:
            event.restore_availabilities(self)
        remove_times_from_availabilities_for_events()
        await self.update_messages()
        await update_changed_availability_messages(availability_states, exclude=self)

    async def discard(self, reason: str) -> None:
        """
        Cancels the event without messaging its text channel, for when its guild or text channel is gone.

        Arguments
        ---------
        reason: :class:`str`
            The reason for the cancellation, used in the log and the audit log.
        """
        if self.cancelled:
            return
        logger.info(f"[{self}] Cancelling without a message: {reason}")
        self.cancelled = True
        if self.started:
            await self.close_stage(f"Cancelled by {client.user}: {reason}")
        await self.clear_voice_channel_status(f"Cancelled by {client.user}: {reason}")
        for scheduled_event in self.scheduled_events:
            try:
                await self.delete_guild_event(scheduled_event, reason=f"Cancelled by {client.user}: {reason}")
            except Exception as e:
                logger.warning(f"[{self}] Error deleting guild event while discarding: {e}")
        if self.voice_channel_prompt is not None:
            self.voice_channel_prompt.stop()
            self.voice_channel_prompt = None
        await self.remove()
        # Restore availability taken by this event
        availability_states = get_availability_states()
        for event in client.events:
            event.restore_availabilities(self)
        remove_times_from_availabilities_for_events()
        for event, availability_state in availability_states:
            # Events in the same missing text channel or guild are discarded too
            if event.text_channel.id == self.text_channel.id or client.get_guild(event.guild.id) is None:
                continue
            if event.availability_state == availability_state:
                continue
            try:
                await event.update_availability_message()
            except Exception as e:
                logger.error(f"[{event}] Error updating messages after discarding {self}: {e}")

    async def handle_voice_channel_deleted(self) -> None:
        """
        Ends a started occurrence whose voice channel was deleted, then asks participants
        to choose a new voice channel or cancel the event.
        Guild events are deleted and recreated once a new voice channel is chosen.
        """
        if self.is_external or self.cancelled:
            return
        logger.info(f"[{self}] Voice channel was deleted")
        was_stage = self.is_stage
        if self.started:
            await self.end(reason=f"Event ended by {client.user} because its voice channel was deleted.")
            if self not in client.events:
                return
        # A typed location, so it can't conflict with other events while it waits for a new voice channel
        self.location = DELETED_STAGE_CHANNEL_LOCATION if was_stage else DELETED_VOICE_CHANNEL_LOCATION
        self.voice_channel = None
        await self.delete_scheduled_events_for_missing_voice_channel()
        await self.send_voice_channel_prompt()
        await self.update_messages()

    async def delete_scheduled_events_for_missing_voice_channel(self) -> None:
        """
        Deletes the event's guild events, keeping its start times so they're recreated
        by update() once a new voice channel is chosen.
        """
        for scheduled_event in self.scheduled_events:
            try:
                await self.delete_guild_event(scheduled_event, reason=f"Voice channel deleted, recreated once {client.user} is given a new one.")
            except Exception as e:
                # Discord may have already deleted it along with the voice channel
                logger.info(f"[{self}] Could not delete guild event of deleted voice channel: {e}")
        self.scheduled_events.clear()
        self.started = False

    async def voice_channel_prompt_deleted(self) -> bool:
        """
        Indicates whether the voice channel prompt message was deleted, checked every VOICE_CHANNEL_PROMPT_CHECK_INTERVAL,
        since the bot doesn't get message deletions.
        """
        prompt = self.voice_channel_prompt
        if prompt is None or prompt.message is None:
            return False
        if self.voice_channel_prompt_checked_at is not None and now() - self.voice_channel_prompt_checked_at < VOICE_CHANNEL_PROMPT_CHECK_INTERVAL:
            return False
        self.voice_channel_prompt_checked_at = now()
        try:
            await prompt.message.channel.fetch_message(prompt.message.id)
        except NotFound:
            logger.info(f"[{self}] Voice channel prompt message was deleted, sending a new one")
            return True
        except Exception as e:
            logger.warning(f"[{self}] Error checking voice channel prompt message: {e}")
        return False

    async def send_voice_channel_prompt(self, mention: bool = True) -> None:
        """
        Sends a message asking participants to choose a new voice channel or cancel the event.

        Arguments
        ---------
        mention: :class:`bool`
            Whether to mention the subscribed participants.
        """
        prompt = VoiceChannelPrompt(self)
        kind = "stage channel" if self.location == DELETED_STAGE_CHANNEL_LOCATION else "voice channel"
        if prompt.channel_select is not None:
            instructions = "Please select a voice channel from the dropdown, or cancel the event."
        else:
            instructions = "There are no voice channels in the server. Once one is made, you can select it here, or cancel the event."
        embed = Embed(title="Voice Channel Deleted",
                      description=f"The {kind} for **{self}** has been deleted.\n{instructions}",
                      color=Color.orange())
        mentions = self.get_names_string(subscribed_only=True, mention=True) if mention else ""
        prompt.message = await (await self.get_message_channel()).send(content=self.lead_with(f"Voice channel deleted for {self}", mentions),
                                                                       embed=embed,
                                                                       view=prompt)
        self.voice_channel_prompt = prompt
        self.voice_channel_prompt_checked_at = now()
        logger.info(f"[{self}] Sent voice channel prompt")

    async def delete_voice_channel_prompt(self) -> None:
        """Deletes the voice channel prompt message, if there is one."""
        prompt = self.voice_channel_prompt
        if prompt is None:
            return
        self.voice_channel_prompt = None
        prompt.stop()
        if prompt.message is not None:
            try:
                await prompt.message.delete()
            except Exception as e:
                logger.warning(f"[{self}] Error deleting voice channel prompt message: {e}")

    async def move_to_voice_channel(self, voice_channel: VoiceChannel, mover: str) -> None:
        """
        Moves the event to a new voice channel after its voice channel was deleted.
        Its guild events are recreated in the new voice channel by update().

        Arguments
        ---------
        voice_channel: :class:`VoiceChannel`
            The new voice channel.
        mover: :class:`str`
            The name of whoever chose the new voice channel.
        """
        self.voice_channel = voice_channel
        self.location = None
        await self.delete_voice_channel_prompt()
        logger.info(f"[{self}] Moved to voice channel {voice_channel.name} by {mover}")
        await (await self.get_message_channel()).send(embed=Embed(title="Voice Channel Changed",
                                                      description=f"{mover} moved **{self}** to {voice_channel.mention}.",
                                                      color=Color.blue()))
        await self.update_messages()

    async def resolve_participants(self) -> bool:
        """
        Looks up the members of unresolved participants, at most once every PARTICIPANT_RESOLVE_RETRY.
        Participants who left the guild are dropped, the rest are retried later.

        Returns
        -------
        resolved: :class:`bool`
            True if any participant was added.
        """
        if now() < self.participants_resolve_retry_at:
            return False
        self.participants_resolve_retry_at = now() + PARTICIPANT_RESOLVE_RETRY
        resolved = False
        still_unresolved = []
        for participant_data in self.unresolved_participants:
            member_id = participant_data["member_id"]
            try:
                member = await find_member(self.guild, member_id)
            except NotFound:
                logger.info(f"[{self}] Participant {participant_data.get('member_name')} left the server, removing")
                continue
            except Exception as e:
                logger.warning(f"[{self}] Could not look up participant {participant_data.get('member_name')}, retrying later: {e}")
                still_unresolved.append(participant_data)
                continue
            participant = Participant.from_dict(self.guild, participant_data, member=member)
            self.participants.append(participant)
            resolved = True
            if member_id == self.unresolved_scheduler_id:
                self.scheduler = participant
                self.unresolved_scheduler_id = 0
            if member_id == self.unresolved_rescheduler_id:
                self.rescheduler = participant
                self.unresolved_rescheduler_id = 0
        self.unresolved_participants = still_unresolved
        if not self.unresolved_participants:
            # A scheduler who isn't a participant, e.g. a bot that sent a json packet, is only shown on the event
            if self.unresolved_scheduler_id and self.scheduler is None:
                try:
                    self.scheduler = Participant(member=await find_member(self.guild, self.unresolved_scheduler_id))
                except Exception as e:
                    logger.info(f"[{self}] Could not look up the scheduler, who isn't a participant: {e}")
            self.unresolved_scheduler_id = 0
            self.unresolved_rescheduler_id = 0
        return resolved

    @property
    def voice_channel_missing(self) -> bool:
        """Indicates whether the event's voice channel was deleted and a new one hasn't been chosen yet."""
        return self.location in DELETED_CHANNEL_LOCATIONS

    async def remove(self) -> None:
        """
        Deletes the event's image file, archives its thread, and removes the event from the client's event list.
        If its Schedule Again buttons can still be pressed, its image is deleted and its thread archived once they're gone instead.
        """
        if self.after_buttons is None or self.after_buttons not in client.schedule_again_events:
            await self.archive_thread()
            self.delete_image_file()
        if self in client.events:
            client.events.remove(self)
        logger.info(f'[{self}] Removed from client events list')

    def get_limited_name(self, length: int) -> str:
        if length < 3:
            raise Exception("Invalid name length; must be at least 3.")
        return self.name if len(self.name) <= length else f"{self.name[:length - 3]}..."

    @property
    def subscribed_participants(self) -> list[Participant]:
        return get_subscribed_participants(self.participants)

    @property
    def unsubscribed_participants(self) -> list[Participant]:
        return get_unsubscribed_participants(self.participants)

    @property
    def answered_participants(self) -> list[Participant]:
        return get_answered_participants(self.participants)

    @property
    def unanswered_participants(self) -> list[Participant]:
        return get_unanswered_participants(self.participants)

    @property
    def available_participants(self) -> list[Participant]:
        return get_available_participants(self.participants)

    @property
    def unavailable_participants(self) -> list[Participant]:
        return get_unavailable_participants(self.participants)

    @property
    def has_any_events(self) -> bool:
        """
        Returns
        -------
        more_events: :class:`bool`
            True if the event has future occurences.
            False if this is the last occurence.
        """
        return len(self.scheduled_events) >= 1

    @property
    def on_last_occurrence(self) -> bool:
        """
        Returns
        -------
        last: :class:`bool`
            True if moving past the current occurrence would leave none, removing the event.
        """
        return len(self.scheduled_events) <= 1 or len(self.start_times) <= 1

    @property
    def has_more_events(self) -> bool:
        """
        Returns
        -------
        more_events: :class:`bool`
            True if the event has future occurences.
            False if this is the last occurence.
        """
        return self.multi_event and len(self.scheduled_events) > 1

    @property
    def scheduling_status(self) -> str:
        """
        Gets the current event status.

        Returns
        -------
        status: :class:`str`
            A string describing the current status of the event.
        """
        if self.ended:
            return "Event ended"
        if self.started:
            return "Event started"
        if self.created:
            return "Event created"
        if self.ready_to_create:
            return "Creating event"
        if self.everyone_answered and not self.input_timer_running:
            return "No common availability"
        elif self.input_timer_running:
            return "Waiting for final availability changes"
        return "Awaiting availability"

    @property
    def everyone_answered(self) -> bool:
        """
        Indicates whether or not all participants have responded.

        Returns
        -------
        True
            If all participants have responded.
        False
            If at least one participant has not yet responded.
        """
        # Confirm everyone, so participants after an unanswered one are shown as unanswered too
        self.confirm_participants()
        if self.multi_event:
            if self.input_timer_running and not self.input_timer_elapsed:
                return False
        return all(participant.answered for participant in self.participants if participant.subscribed)

    def confirm_participants(self) -> None:
        """Drops expired and too short availability of subscribed participants, unanswering those left without any."""
        for participant in self.participants:
            if participant.subscribed:
                was_answered = participant.answered
                participant.confirm_answered(duration=self.duration)
                if was_answered and not participant.answered and participant not in self.expired_participants:
                    self.expired_participants.append(participant)

    async def send_expired_availability_messages(self) -> None:
        """DMs participants whose availability expired or was taken by another event without any input from them."""
        expired_participants, self.expired_participants = self.expired_participants, []
        if self.created or self.cancelled:
            return
        for participant in expired_participants:
            # Responded again or left since
            if participant.answered or not participant.subscribed or participant not in self.participants:
                continue
            embed = Embed(title=self.get_limited_name(256),
                          description="Your availability has expired or was taken by another event.",
                          url=self.availability_message.jump_url if self.availability_message else None)
            try:
                await participant.member.send(content=f"Your availability expired for {self}", embed=embed)
            except Exception as e:
                logger.error(f"[{self}] Failed to send expired availability message to {participant.name}: {e}")

    @property
    def availability_state(self) -> list:
        """
        What the availability message shows of each participant,
        ignoring availability start times that are trimmed to the current time.
        """
        return [(participant.member.id,
                 participant.answered,
                 participant.full_availability_flag,
                 [timeblock.end_time for timeblock in participant.availability],
                 [(removed_time.event_name, removed_time.event_timeblock.start_time) for removed_time in participant.removed_times])
                for participant in self.participants]

    @property
    def has_image_saved(self) -> bool:
        """
        Indicates whether the event has an image saved.

        Returns
        -------
        True
            If an image is saved.
        False
            If an image is not saved.
        """
        return os.path.exists(self.image_path)

    @property
    def number_of_responded(self) -> int:
        """
        Gets the number of participants who are subscribed and have responded to the event.

        Returns
        -------
        responded: :class:`int`
            The number of participants who are subscribed and have responded to the event.
        """
        responded = 0
        for participant in self.participants:
            if participant.subscribed and participant.answered:
                responded += 1
        return responded

    @property
    def too_early_to_start(self) -> bool:
        """Indicates if the current occurrence is more than START_BUTTON_LEAD before its start time."""
        return now() < self.start_times[0] - START_BUTTON_LEAD

    @property
    def start_button_disabled(self) -> bool:
        """Indicates if the start button should be disabled."""
        active_event = self.active_event_at_location
        # A participant of both events can end the active event to start the one right after it
        return self.too_early_to_start or (active_event is not None and not self.follows(active_event))

    async def sync_start_button(self) -> None:
        """Enables or disables the start button as its start time approaches or is rescheduled."""
        if self.event_buttons is None or self.started:
            return
        disabled = self.start_button_disabled
        if self.event_buttons.start_end_button.disabled != disabled:
            self.event_buttons.start_end_button.disabled = disabled
            await self.update_event_buttons_message()

    @property
    def active_event_at_location(self):
        """
        The different event active in the event's voice channel.

        Returns
        -------
        event: :class:`Optional[Event]`
            The active event, or None if the location has no active event.
        """
        for event in client.events:
            if event is self or not event.started:
                continue
            if event.shares_voice_channel(self):
                return event
        return None

    def follows(self, event) -> bool:
        """Indicates whether this event is scheduled to start when the provided event ends, or before."""
        return self.current_start_time <= event.current_start_time + event.scheduled_duration + timedelta(minutes=EVENT_BUFFER_MINUTES)

    @property
    def location_has_active_event(self) -> bool:
        """Indicates if the event's voice channel has a different active event in it."""
        return self.active_event_at_location is not None

    @property
    def happening_message(self) -> str:
        """Says where the event is happening, with a link to its event buttons message."""
        content = f"{self} is currently happening in {self.location_string}"
        if self.event_buttons_message is not None:
            content += f"\n{self.event_buttons_message.jump_url}"
        return content

    def refresh_scheduled_events(self) -> None:
        """
        Swaps in the guild's copies of the guild events, which Discord keeps up to date,
        unlike the copies discord.py returns when one is created or edited, so that changes made in Discord are seen.
        """
        self.scheduled_events = [self.guild.get_scheduled_event(scheduled_event.id) or scheduled_event
                                 for scheduled_event in self.scheduled_events]

    def remember_guild_event(self, guild_event: Optional[ScheduledEvent]) -> None:
        """Remembers the description and image of a guild event as the bot left it, to undo changes made in Discord."""
        if guild_event is None:
            return
        self.guild_event_descriptions[guild_event.id] = getattr(guild_event, "description", None)
        cover_image = guild_event.cover_image
        self.guild_event_image_keys[guild_event.id] = cover_image.key if cover_image is not None else None

    async def clear_legacy_guild_event_descriptions(self) -> None:
        """
        Removes the placeholder description that guild events were created with before events had their own,
        since Discord shows it on the event's link. Events with a description keep theirs.
        """
        if self.description:
            return
        for scheduled_event in self.scheduled_events:
            if getattr(scheduled_event, "description", None) != LEGACY_GUILD_EVENT_DESCRIPTION:
                continue
            try:
                self.remember_guild_event(await scheduled_event.edit(description=None))
            except Exception as e:
                logger.warning(f"[{self}] Error removing placeholder guild event description: {e}")

    async def complete_guild_event(self, scheduled_event: ScheduledEvent, reason: str) -> bool:
        """
        Ends the current occurrence's guild event in Discord, so that its link keeps showing a card of the ended event.
        One that can't be ended, such as one that never started in Discord, is deleted instead.

        Returns
        -------
        completed: :class:`bool`
            True if the guild event has ended in Discord, False if it was deleted.
        """
        # The guild's copy, since the copy discord.py returned when it was started still says it's scheduled
        guild_event = self.guild.get_scheduled_event(scheduled_event.id) or scheduled_event
        # Ended in Discord, or by closing its stage
        if guild_event.status == EventStatus.ended:
            return True
        if guild_event.status == EventStatus.active:
            try:
                await guild_event.end(reason=reason)
                return True
            except Exception as e:
                # Closing its stage ends it too, possibly before Discord said so
                try:
                    if (await self.guild.fetch_scheduled_event(scheduled_event.id)).status == EventStatus.ended:
                        return True
                except Exception:
                    pass
                logger.warning(f"[{self}] Could not end its guild event, deleting it instead: {e}")
        await self.delete_guild_event(scheduled_event, reason=reason)
        return False

    async def delete_guild_event(self, scheduled_event: ScheduledEvent, reason: str) -> None:
        """Deletes one of the event's guild events, remembering that the bot did so that it isn't recreated."""
        self.bot_deleted_guild_event_ids.add(scheduled_event.id)
        await scheduled_event.delete(reason=reason)

    def queue_guild_event_recreate(self, guild_event_id: int) -> None:
        """Recreates one of the event's guild events that was deleted in Discord, after GUILD_EVENT_RESTORE_DELAY_SECONDS."""
        if guild_event_id in self.bot_deleted_guild_event_ids:
            self.bot_deleted_guild_event_ids.discard(guild_event_id)
            return
        asyncio.create_task(self.recreate_guild_event_later(guild_event_id))

    async def recreate_guild_event_later(self, guild_event_id: int) -> None:
        # Waits for Discord's other updates, e.g. a deleted voice channel that took its guild events with it
        await asyncio.sleep(GUILD_EVENT_RESTORE_DELAY_SECONDS)
        try:
            await self.recreate_guild_event(guild_event_id)
        except Exception as e:
            logger.error(f"[{self}] Error recreating guild event deleted in Discord: {e}")

    async def recreate_guild_event(self, guild_event_id: int) -> bool:
        """
        Recreates one of the event's guild events that was deleted in Discord, since the bot manages it.
        A deleted guild event that already started ends the event instead, like ending it in Discord does.

        Returns
        -------
        handled: :class:`bool`
            True if the guild event was recreated or the event was ended.
        """
        if self.cancelled or self.voice_channel_missing or self not in client.events:
            return False
        index = next((i for i, scheduled_event in enumerate(self.scheduled_events) if scheduled_event.id == guild_event_id), None)
        if index is None:
            return False
        if index == 0 and self.started:
            await self.end(reason="Event ended manually.")
            return True
        async with self.create_lock:
            # Found again, since a reschedule or another recreation while waiting changes the guild events
            index = next((i for i, scheduled_event in enumerate(self.scheduled_events) if scheduled_event.id == guild_event_id), None)
            if index is None or not self.created:
                return False
            logger.warning(f"[{self}] Recreating guild event deleted in Discord")
            # make_scheduled_events only creates trailing guild events, so later ones are recreated too
            later = self.scheduled_events[index + 1:]
            self.scheduled_events = self.scheduled_events[:index]
            for scheduled_event in later:
                try:
                    await self.delete_guild_event(scheduled_event, reason="Recreated after an earlier occurrence was deleted in Discord.")
                except Exception as e:
                    logger.error(f"[{self}] Error deleting guild event to recreate: {e}")
            await self.make_scheduled_events()
        return True

    def queue_guild_event_restore(self, guild_event_id: int) -> None:
        """Undoes changes made in Discord to one of the event's guild events, after GUILD_EVENT_RESTORE_DELAY_SECONDS."""
        task = self.guild_event_restores.get(guild_event_id)
        if task is not None and not task.done():
            return
        self.guild_event_restores[guild_event_id] = asyncio.create_task(self.restore_guild_event_later(guild_event_id))

    async def restore_guild_event_later(self, guild_event_id: int) -> None:
        await asyncio.sleep(GUILD_EVENT_RESTORE_DELAY_SECONDS)
        try:
            # Waits for an /edit or creation in progress, so the event's details are final
            async with self.create_lock:
                await self.restore_guild_event(guild_event_id)
        except Exception as e:
            logger.error(f"[{self}] Error undoing changes made to its guild event in Discord: {e}")

    async def restore_guild_event(self, guild_event_id: int) -> list[str]:
        """
        Puts back what the bot has for a guild event that was changed in Discord, since the bot manages it.
        Status changes, such as starting, ending, or cancelling it, are handled by update() instead.

        Returns
        -------
        restored: :class:`list[str]`
            The names of the guild event's fields that were put back.
        """
        if self.cancelled or self.voice_channel_missing:
            return []
        index = next((i for i, scheduled_event in enumerate(self.scheduled_events) if scheduled_event.id == guild_event_id), None)
        if index is None or index >= len(self.start_times):
            return []
        guild_event = self.guild.get_scheduled_event(guild_event_id) or self.scheduled_events[index]
        if guild_event.status not in (EventStatus.scheduled, EventStatus.active):
            return []
        # A started guild event's start time isn't edited, so its end time follows the actual start
        start_time = self.current_start_times[index]
        end_time = start_time + self.scheduled_duration
        kwargs = {}
        if guild_event.name != self.name:
            kwargs["name"] = self.name
        description = getattr(guild_event, "description", None)
        if description != self.guild_event_descriptions.get(guild_event_id, description):
            kwargs["description"] = self.guild_event_descriptions[guild_event_id]
        # A started guild event's start time can't be changed
        if guild_event.status == EventStatus.scheduled and abs(guild_event.start_time - start_time) > GUILD_EVENT_TIME_TOLERANCE:
            kwargs["start_time"] = start_time
        # Discord can't end a guild event in the past
        if end_time > now() and (guild_event.end_time is None or abs(guild_event.end_time - end_time) > GUILD_EVENT_TIME_TOLERANCE):
            kwargs["end_time"] = end_time
        guild_voice_channel, guild_location = get_guild_event_location(guild_event)
        # Typed locations are compared exactly, so a change in case is put back too
        moved = (get_location_key(guild_voice_channel, guild_location) != self.location_key
                 or guild_event.entity_type != self.entity_type
                 or (self.is_external and guild_location != self.location.strip()))
        if moved:
            location_kwargs = self.get_location_kwargs(start_time)
            if end_time <= now():
                del location_kwargs["end_time"]
            # Discord needs an end time to move a guild event to a typed location, and can't take one in the past
            if not self.is_external or "end_time" in location_kwargs:
                kwargs["entity_type"] = self.entity_type
                kwargs.update(location_kwargs)
        image_key = guild_event.cover_image.key if guild_event.cover_image is not None else None
        if image_key != self.guild_event_image_keys.get(guild_event_id, image_key):
            kwargs["image"] = self.get_image() if self.has_image_saved else None
        if not kwargs:
            return []
        logger.warning(f"[{self}] Undoing changes made to its guild event in Discord: {', '.join(kwargs)}")
        edited = await self.scheduled_events[index].edit(**kwargs)
        self.remember_guild_event(edited)
        return list(kwargs)

    @property
    def is_external(self) -> bool:
        """Indicates whether the event is at an external location instead of a voice channel."""
        return self.location is not None

    @property
    def is_stage(self) -> bool:
        """Indicates whether the event takes place in a stage channel."""
        return not self.is_external and is_stage_channel(self.voice_channel)

    @property
    def entity_type(self) -> EntityType:
        if self.is_external:
            return EntityType.external
        return EntityType.stage_instance if self.is_stage else EntityType.voice

    @property
    def location_key(self) -> tuple:
        return get_location_key(self.voice_channel, self.location)

    @property
    def location_string(self) -> str:
        """The voice channel mention, or the external location."""
        if self.is_external:
            return self.location.strip()
        return self.voice_channel.mention if self.voice_channel is not None else "(Deleted voice channel)"

    def shares_voice_channel(self, event) -> bool:
        """
        Indicates whether this event takes place in the same voice channel as the provided event, so they can't overlap.
        Events at the same external location can overlap, e.g. separate groups at a range.
        """
        return (not self.is_external and self.voice_channel is not None
                and self.location_key == event.location_key)

    def get_voice_channel_conflict(self, voice_channel: VoiceChannel | StageChannel) -> Optional['Event']:
        """
        Gets a created event in the voice channel that one of this event's occurrences would overlap with if moved there.
        Events that haven't been created yet avoid taken times when they're scheduled, so only created ones are checked.
        """
        location_key = get_location_key(voice_channel, None)
        for other_event in client.events:
            if other_event is self or not other_event.created or other_event.is_external or other_event.location_key != location_key:
                continue
            for start_time in self.current_start_times:
                timeblock = TimeBlock(start_time=start_time, end_time=start_time + self.scheduled_duration)
                for other_start_time in other_event.current_start_times:
                    if timeblock.overlaps_with(TimeBlock(start_time=other_start_time,
                                                         end_time=other_start_time + other_event.scheduled_duration)):
                        return other_event
        return None

    def get_availability_duration_limit(self) -> Optional[timedelta]:
        """
        Gets the longest duration every occurrence can have within the common availability of subscribed participants,
        from the availability block each one has during the occurrence. Once it has started, the block may start
        after it, since availability is cut to start now, or have ended already if the occurrence is running long.
        Participants without availability at that time, such as those invited with /create, don't limit it here,
        only through their other events in get_shared_participant_duration_limit().
        Returns None when nobody limits it.
        """
        limit = None
        for start_time in self.current_start_times:
            anchor = max(start_time, now())
            for participant in self.participants:
                if not participant.subscribed or participant.is_bot or not participant.answered:
                    continue
                for timeblock in participant.availability:
                    if timeblock.start_time <= anchor and start_time < timeblock.end_time:
                        available = timeblock.end_time - start_time
                        if limit is None or available < limit:
                            limit = available
                        break
        return limit

    def get_shared_participant_duration_limit(self) -> tuple[Optional[timedelta], Optional[str]]:
        """
        Gets the longest duration every occurrence can have before the next other event of a subscribed participant,
        leaving EVENT_BUFFER_MINUTES before it, and that event's name.
        This also covers participants without availability, such as those invited with /create, whose other events
        are saved as removed times. Returns (None, None) when none of them have another event after it.
        """
        limit, other_event_name = None, None
        for start_time in self.current_start_times:
            for participant in self.participants:
                if not participant.subscribed or participant.is_bot:
                    continue
                for removed_time in participant.removed_times:
                    if removed_time.event_name == self.name or removed_time.start_time <= start_time:
                        continue
                    gap = removed_time.start_time - start_time - timedelta(minutes=EVENT_BUFFER_MINUTES)
                    if limit is None or gap < limit:
                        limit, other_event_name = gap, removed_time.event_name
        return limit, other_event_name

    def get_voice_channel_duration_limit(self) -> tuple[Optional[timedelta], Optional['Event']]:
        """
        Gets the longest duration every occurrence can have before reaching the next created event in the same voice channel,
        including this event's own later occurrences, leaving EVENT_BUFFER_MINUTES before it, and the event that sets the limit.
        Returns (None, None) when nothing follows, such as for an external location.
        """
        limit, limiting_event = None, None
        for start_time in self.current_start_times:
            for event in client.events:
                if not event.created or not event.shares_voice_channel(self):
                    continue
                for other_start_time in event.current_start_times:
                    if other_start_time <= start_time:
                        continue
                    gap = other_start_time - start_time - timedelta(minutes=EVENT_BUFFER_MINUTES)
                    if limit is None or gap < limit:
                        limit, limiting_event = gap, event
        return limit, limiting_event

    def get_location_kwargs(self, start_time: datetime) -> dict:
        """
        Gets the location arguments for creating or editing a guild event that starts at the provided time,
        with an end time so that Discord shows the duration. External guild events require one.
        """
        end_time = start_time + self.scheduled_duration
        if self.is_external:
            return {"location": self.location, "end_time": end_time}
        return {"channel": self.voice_channel, "end_time": end_time}

    @property
    def scheduled_duration(self) -> timedelta:
        """The duration, or the default duration if it is still automatic."""
        return self.duration if self.duration_minutes != 0 else timedelta(minutes=DEFAULT_EVENT_DURATION)

    @property
    def current_start_time(self) -> datetime:
        """When the current occurrence actually started, or is scheduled to start if it hasn't started."""
        if self.started and self.started_at is not None:
            return self.started_at
        return self.start_times[0]

    @property
    def current_start_times(self) -> list[datetime]:
        """
        The start times, with the current occurrence's actual start once it has started,
        for the times the event takes up. start_times keeps the scheduled starts.
        """
        if self.started and self.started_at is not None and self.start_times:
            return [self.started_at] + self.start_times[1:]
        return list(self.start_times)

    @property
    def timeblock(self) -> TimeBlock:
        return TimeBlock(start_time=self.current_start_time,
                         end_time=self.current_start_time + self.duration)

    @property
    def timeblocks(self) -> list[TimeBlock]:
        return [TimeBlock(start_time=start_time,
                          end_time=start_time + self.duration)
                for start_time in self.current_start_times]

    @property
    def mins_until_start(self) -> int:
        time_until_start: timedelta = self.start_times[0] - now()
        return int(time_until_start.total_seconds() // 60)

    @property
    def duration_minutes(self) -> int:
        return int(self.duration.total_seconds() // 60)

    @property
    def duration_string(self) -> str:
        if self.duration_minutes == 0:
            return "Automatic"
        else:
            return get_time_str_from_minutes(self.duration_minutes)

    @property
    def timeout_minutes(self) -> int:
        return max(0, int((self.timeout_at - now()).total_seconds() // 60))

    @classmethod
    async def from_dict(cls, data):
        """
        Constructs an :class:`Event` from a data dict.
        If the event is discarded, a message is sent to its text channel when possible.

        Arguments
        ---------
        data: :class:`dict`
            The data to create the :class:`Event` from.

        Returns
        -------
        class: :class:`Event`
            The :class:`Event` object.
        """
        # Guild and text channel are read first so a discarded event can be reported in its text channel
        event_guild = client.get_guild(data["guild_id"])
        if not event_guild:
            raise Exception(f'[{data.get("name")}] Could not find guild, discarding event')
        event_text_channel = event_guild.get_channel(data["text_channel_id"])
        if not event_text_channel:
            # Cancel the event's guild events, nowhere is left to manage them from
            for scheduled_event_id in data.get("scheduled_event_ids", []):
                scheduled_event = event_guild.get_scheduled_event(scheduled_event_id)
                if scheduled_event is not None:
                    try:
                        await scheduled_event.delete(reason=f"Cancelled by {client.user}: Its text channel was deleted.")
                    except Exception as e:
                        logger.warning(f'[{data.get("name")}] Error deleting guild event of deleted text channel: {e}')
            raise Exception(f'[{data.get("name")}] Could not find text channel, discarding event')
        try:
            return await cls._from_dict(data, event_guild, event_text_channel)
        except Exception:
            try:
                await event_text_channel.send(content=f'Event Scheduler has restarted and an error occurred, so the event **{data.get("name")}** was dropped.')
            except Exception as e:
                logger.error(f'[{data.get("name")}] Error sending dropped event message: {e}')
            raise

    @classmethod
    async def _from_dict(cls, data, event_guild: Guild, event_text_channel: TextChannel):
        """Constructs an :class:`Event` from a data dict, given its already resolved guild and text channel."""
        # Name
        event_name = data["name"]
        if event_name == '':
            raise Exception('Event has no name, discarding event')
        elif event_name in [event.name for event in client.events]:
            raise Exception(f'[{event_name}] Event name already in use, discarding repeat event')

        # Location: an external location, otherwise a voice channel
        event_location = data.get("location") or None
        event_voice_channel = None
        event_voice_channel_deleted = event_location in DELETED_CHANNEL_LOCATIONS
        if event_location is None:
            event_voice_channel = utils.get(get_voice_channels(event_guild), id=data["voice_channel_id"])
            if not event_voice_channel:
                logger.warning(f'[{event_name}] Could not find voice channel, asking for a new one')
                event_voice_channel_deleted = True

        # Participants are looked up after the event is made, by resolve_participants()
        event_participants = []
        event_unresolved_participants = data["participants"]
        if not event_unresolved_participants:
            event_participants = get_participants_from_channel(event_name=event_name,
                                                               guild=event_guild,
                                                               channel=event_text_channel)
            logger.warning(f'[{event_name}] no participant(s) saved, added everyone in the text channel')

        # Availability message id
        event_availability_message_id = data["availability_message_id"]
        event_availability_message = None
        if event_availability_message_id != 0:
            try:
                event_availability_message = await fetch_event_message(event_guild, event_text_channel, data.get("thread_id"), event_availability_message_id)
            except NotFound:
                event_availability_message_id = 0
                logger.warning(f"[{event_name}] availability message not found")
            except Exception as e:
                event_availability_message_id = 0
                logger.error(f"[{event_name}] error retrieving availability message: {e}")

        # Event buttons message id
        event_event_buttons_message_id = data["event_buttons_message_id"]
        event_event_buttons_message = None
        if event_event_buttons_message_id != 0:
            try:
                event_event_buttons_message = await fetch_event_message(event_guild, event_text_channel, data.get("thread_id"), event_event_buttons_message_id)
            except NotFound:
                event_event_buttons_message_id = 0
                logger.warning(f"[{event_name}] event buttons message not found")
            except Exception as e:
                event_event_buttons_message_id = 0
                logger.error(f"[{event_name}] error retrieving event buttons message: {e}")

        # Image url
        event_image_url = data["image_url"]

        # Description, which data saved before descriptions doesn't have
        event_description = data.get("description") or None

        # Ready to create
        event_ready_to_create = data["ready_to_create"]

        # Created
        event_created = data["created"]

        # Started
        event_started = data["started"]

        # Scheduled event
        event_scheduled_events = []
        # Their descriptions and images are taken as the bot's, since changes made while the bot was offline can't be told apart
        loaded_guild_events = []
        # Indices of saved guild events that were deleted while the bot was offline
        missing_scheduled_event_indices = []
        try:
            scheduled_event_ids = data["scheduled_event_ids"]
            for i, scheduled_event_id in enumerate(scheduled_event_ids):
                guild_scheduled_event = event_guild.get_scheduled_event(scheduled_event_id)
                if guild_scheduled_event is not None:
                    event_scheduled_events.append(guild_scheduled_event)
                    loaded_guild_events.append(guild_scheduled_event)
                else:
                    missing_scheduled_event_indices.append(i)
        except Exception as e:
            logger.warning(f'[{event_name}] error getting guild scheduled events: {e}')
        # Guild events of a deleted voice channel are recreated once a new one is chosen,
        # so every start time is kept
        if event_voice_channel_deleted:
            missing_scheduled_event_indices = []

        # Reminder flag
        event_reminder_flag = data["reminder_flag"]

        # Reminder message
        event_reminder_message_id = data["reminder_message_id"]
        event_reminder_message = None
        if event_reminder_message_id != 0:
            try:
                event_reminder_message = await fetch_event_message(event_guild, event_text_channel, data.get("thread_id"), event_reminder_message_id)
            except NotFound:
                event_reminder_message_id = 0
                logger.warning(f"[{event_name}] reminder message not found")
            except Exception as e:
                event_reminder_message_id = 0
                logger.error(f"[{event_name}] error retrieving reminder message: {e}")

        # Start time
        try:
            event_start_times = [datetime.fromisoformat(start_time) for start_time in data["start_times"]]
        except Exception:
            event_start_times = []
        # Keep start_times index-aligned with scheduled_events.
        # Start times past the saved guild events were never created and are created by update().
        if missing_scheduled_event_indices:
            logger.warning(f'[{event_name}] {len(missing_scheduled_event_indices)} guild event(s) no longer exist, dropping their start time(s)')
            event_start_times = [start_time for i, start_time in enumerate(event_start_times)
                                 if i not in missing_scheduled_event_indices]
        # A created event needs a start time, otherwise its messages can't be rendered.
        # Before discarding it, attach to any guild events that match its name and location.
        if event_created and not event_start_times:
            location_key = get_location_key(event_voice_channel, event_location)
            event_scheduled_events = sorted((guild_event for guild_event in event_guild.scheduled_events
                                             if is_open_guild_event(guild_event) and guild_event.name == event_name and get_location_key(*get_guild_event_location(guild_event)) == location_key),
                                            key=lambda guild_event: guild_event.start_time)
            if not event_scheduled_events:
                raise Exception(f'[{event_name}] No guild events or start times remain, discarding event')
            event_start_times = [guild_event.start_time.astimezone() for guild_event in event_scheduled_events]
            logger.info(f'[{event_name}] attached to {len(event_scheduled_events)} matching guild event(s)')

        # Duration
        event_duration = timedelta(minutes=data["duration"])

        # Multi-event
        try:
            event_multi_event = data["multi_event"]
        except Exception as e:
            logger.warning(f'Failed to read multi_event data: {e}')
            event_multi_event = False

        # Timeout
        try:
            if "timeout_at" in data:
                event_timeout_at = datetime.fromisoformat(data["timeout_at"])
            else:
                # Saved before timeouts were deadlines, the counter was decremented every UPDATE_INTERVAL seconds
                event_timeout_at = now() + timedelta(seconds=data["timeout_counter"] * UPDATE_INTERVAL)
        except Exception as e:
            logger.warning(f'Failed to read timeout data: {e}')
            event_timeout_at = None
        try:
            event_availability_resent_at = datetime.fromisoformat(data["availability_resent_at"])
        except Exception as e:
            logger.warning(f'Failed to read availability resent data: {e}')
            event_availability_resent_at = None

        # Multi event availability cooldown
        try:
            event_availability_input_timer = data["availability_input_timer"]
            if event_availability_input_timer is not None:
                event_availability_input_timer = datetime.fromisoformat(event_availability_input_timer)
        except Exception as e:
            logger.warning(f'Failed to read availability input timer data: {e}')
            event_availability_input_timer = None

        # Missing from data saved before the bot set voice channel statuses
        event_voice_status_channel_id = data.get("voice_status_channel_id")
        if not isinstance(event_voice_status_channel_id, int):
            event_voice_status_channel_id = None
        # Missing from data saved before events had discussion threads
        event_thread_id = data.get("thread_id")
        if not isinstance(event_thread_id, int):
            event_thread_id = None
        # Missing from data saved before interest was tracked
        event_interested_user_ids = data.get("interested_user_ids")
        if not isinstance(event_interested_user_ids, list):
            event_interested_user_ids = []
        event_interested_user_ids = {user_id for user_id in event_interested_user_ids if isinstance(user_id, int)}
        event_thread_member_ids = get_saved_thread_member_ids(data)

        # Attendees of the current occurrence, missing from data saved before they were tracked
        try:
            event_attendee_ids = set(data.get("attendee_ids", []))
            event_attendees_left_at = data.get("attendees_left_at")
            if event_attendees_left_at is not None:
                event_attendees_left_at = datetime.fromisoformat(event_attendees_left_at)
        except Exception as e:
            logger.warning(f'Failed to read attendee data: {e}')
            event_attendee_ids = set()
            event_attendees_left_at = None
        # Actual start of the current occurrence. Data saved before it was tracked
        # had the actual start in place of the scheduled one in start_times.
        try:
            if "started_at" in data:
                event_started_at = data["started_at"]
                if event_started_at is not None:
                    event_started_at = datetime.fromisoformat(event_started_at)
            else:
                event_started_at = event_start_times[0] if event_started and event_start_times else None
        except Exception as e:
            logger.warning(f'Failed to read started at data: {e}')
            event_started_at = event_start_times[0] if event_started and event_start_times else None

        # Blocked users, dropped when their member can't be found since blocks are short
        event_blocked_users = [Participant.from_dict(event_guild, blocked_data) for blocked_data in data.get("blocked_users", [])]
        event_blocked_users = [blocked for blocked in event_blocked_users
                               if blocked.member is not None and blocked.blocked_until is not None and blocked.blocked_until > now()]

        # Voice channel prompt message
        event_voice_channel_prompt_message = None
        if event_voice_channel_deleted and data.get("voice_channel_prompt_message_id"):
            try:
                event_voice_channel_prompt_message = await fetch_event_message(event_guild, event_text_channel, data.get("thread_id"),
                                                                               data["voice_channel_prompt_message_id"])
            except Exception as e:
                logger.warning(f"[{event_name}] voice channel prompt message not found, sending a new one: {e}")

        event = cls(
            # Data saved before event IDs has no entry, so it gets a new one
            event_id=data.get("id"),
            name=event_name,
            guild=event_guild,
            text_channel=event_text_channel,
            availability_message=event_availability_message,
            availability_buttons=None,
            voice_channel=event_voice_channel,
            location=event_location,
            participants=event_participants,
            image_url=event_image_url,
            description=event_description,
            event_buttons_message=event_event_buttons_message,
            event_buttons=None,
            ready_to_create=event_ready_to_create,
            created=event_created,
            started=event_started,
            scheduled_events=event_scheduled_events,
            reminder_flag=event_reminder_flag,
            reminder_message=event_reminder_message,
            start_times=event_start_times,
            duration=event_duration,
            multi_event=event_multi_event,
            timeout_at=event_timeout_at,
            availability_resent_at=event_availability_resent_at,
            voice_channel_deleted=event_voice_channel_deleted,
            availability_input_timer=event_availability_input_timer,
            attendee_ids=event_attendee_ids,
            attendees_left_at=event_attendees_left_at,
            voice_status_channel_id=event_voice_status_channel_id,
            thread_id=event_thread_id,
            interested_user_ids=event_interested_user_ids,
            thread_member_ids=event_thread_member_ids,
            started_at=event_started_at,
            unresolved_participants=event_unresolved_participants,
            unresolved_scheduler_id=data["scheduler_id"],
            unresolved_rescheduler_id=data["rescheduler_id"],
            blocked_users=event_blocked_users,
            # Missing from data saved before reminders were tracked
            last_pinged_id=data["last_pinged_id"] if isinstance(data.get("last_pinged_id"), int) else None
        )
        # Participants added from the text channel when none were saved
        for participant in event.participants:
            if participant.member.id == event.unresolved_scheduler_id:
                event.scheduler = participant
            if participant.member.id == event.unresolved_rescheduler_id:
                event.rescheduler = participant
        for guild_event in loaded_guild_events:
            event.remember_guild_event(guild_event)
        await event.clear_legacy_guild_event_descriptions()
        await event.resolve_participants()
        if event.voice_channel_missing:
            if event.created:
                await event.delete_scheduled_events_for_missing_voice_channel()
            if event_voice_channel_prompt_message is not None:
                # Re-enable the prompt on its existing message, otherwise update() sends a new one
                prompt = VoiceChannelPrompt(event)
                try:
                    prompt.message = await event_voice_channel_prompt_message.edit(view=prompt)
                    event.voice_channel_prompt = prompt
                except Exception as e:
                    logger.warning(f"[{event_name}] Error re-enabling voice channel prompt: {e}")
        return event

    def to_dict(self) -> dict:
        """
        Packs the event into a dict for saving.

        Returns
        -------
        data: :class:`dict`
            The event data dict.
        """
        try:
            availability_message_id = self.availability_message.id
        except Exception:
            availability_message_id = 0
        try:
            event_buttons_message_id = self.event_buttons_message.id
        except Exception:
            event_buttons_message_id = 0
        try:
            reminder_message_id = self.reminder_message.id
        except Exception:
            reminder_message_id = 0
        try:
            scheduler_id = self.scheduler.member.id
        except Exception:
            scheduler_id = self.unresolved_scheduler_id
        try:
            rescheduler_id = self.rescheduler.member.id
        except Exception:
            rescheduler_id = self.unresolved_rescheduler_id
        try:
            participants = [participant.to_dict() for participant in self.participants]
        except Exception as e:
            logger.warning(f'Failed getting participants dict list: {e}')
            participants = []
        # Kept so they can be looked up again after another restart
        participants += self.unresolved_participants
        try:
            voice_channel_prompt_message_id = self.voice_channel_prompt.message.id
        except Exception:
            voice_channel_prompt_message_id = 0
        if self.image_url is not None:
            image_url = self.image_url
        else:
            image_url = ''
        try:
            scheduled_event_ids = [scheduled_event.id for scheduled_event in self.scheduled_events]
        except Exception as e:
            logger.warning(f'Failed getting scheduled event ids: {e}')
            scheduled_event_ids = []
        try:
            start_times = [start_time.isoformat() for start_time in self.start_times]
        except Exception as e:
            logger.warning(f'Failed getting start times: {e}')
            start_times = []
        return {
            'id': self.id,
            'name': self.name,
            'guild_id': self.guild.id,
            'text_channel_id': self.text_channel.id,
            'availability_message_id': availability_message_id,
            'voice_channel_id': self.voice_channel.id if self.voice_channel is not None else 0,
            'location': self.location or '',
            'scheduler_id': scheduler_id,
            'rescheduler_id': rescheduler_id,
            'participants': participants,
            'image_url': image_url,
            'description': self.description or '',
            'event_buttons_message_id': event_buttons_message_id,
            'ready_to_create': self.ready_to_create,
            'created': self.created,
            'started': self.started,
            'scheduled_event_ids': scheduled_event_ids,
            'reminder_flag': self.reminder_flag,
            'reminder_message_id': reminder_message_id,
            'start_times': start_times,
            'duration': self.duration_minutes,
            'multi_event': self.multi_event,
            'timeout_at': self.timeout_at.isoformat(),
            'availability_resent_at': self.availability_resent_at.isoformat(),
            'availability_input_timer': self.availability_input_timer.isoformat() if self.availability_input_timer is not None else None,
            'attendee_ids': sorted(self.attendee_ids),
            'attendees_left_at': self.attendees_left_at.isoformat() if self.attendees_left_at is not None else None,
            'voice_status_channel_id': self.voice_status_channel_id,
            'thread_id': self.thread_id,
            'interested_user_ids': sorted(self.interested_user_ids),
            'thread_member_ids': sorted(self.thread_member_ids),
            'started_at': self.started_at.isoformat() if self.started_at is not None else None,
            'voice_channel_prompt_message_id': voice_channel_prompt_message_id,
            'blocked_users': [blocked.to_dict() for blocked in self.blocked_users if self.is_blocked(blocked.member)],
            'last_pinged_id': self.last_pinged_id
        }

    def __repr__(self) -> str:
        """
        Gets the name of the event for string formatting purposes.

        Returns
        -------
        name: :class:`str`
            The name of the event.
        """
        return f'{self.name}'


class EndActiveEventModal(Modal):
    """
    Confirms starting an event by ending the event still active in its voice channel,
    when the event is scheduled right after it.
    """

    def __init__(self, event: Event, active_event: Event):
        super().__init__(title=f"Start {event.get_limited_name(39)}")
        self.event = event
        self.active_event = active_event
        self.add_item(TextDisplay(f"{active_event} is still going in {event.voice_channel.mention}. "
                                  f"Starting {event} will end {active_event}."))

    async def on_submit(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.event.started or not self.event.created or self.event.cancelled:
            return
        # A different event may have started in the voice channel since the modal opened
        active_event = self.event.active_event_at_location
        if active_event is not None and active_event is not self.active_event:
            await interaction.followup.send(content=active_event.happening_message, ephemeral=True)
            return
        logger.info(f"[{self.event}] {interaction.user} started by button press, ending {self.active_event}")
        if not await self.event.start(reason=f"Event started by {interaction.user} pressing start button.", end_active_event=True):
            await interaction.followup.send(content=f"Couldn't start {self.event}.", ephemeral=True)


class ScheduleAgainModal(Modal):
    """
    Represents a modal for scheduling an event again.

    Attributes
    ----------
    event_name: :class:`str`
        The name for the reused event.
    event_duration: :class:`str`
        The duration for the reused event.
    image_url: :class:`str`
        The image url for the reused event.
    event_description: :class:`str`
        The description for the reused event, left out if blank.
    """

    def __init__(self, event: Event, after_buttons: View = None, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.event = event
        self.after_buttons = after_buttons
        self.event_name = TextInput(label="Name",
                                    default=event.name,
                                    placeholder=event.get_limited_name(100),
                                    max_length=MAX_EVENT_NAME_LENGTH)
        self.event_duration = TextInput(label="Duration (Minutes)",
                                        default=str(event.duration_minutes),
                                        placeholder=f"0 to {MAX_EVENT_DURATION}, \"0\" for automatic",
                                        max_length=len(str(MAX_EVENT_DURATION)),
                                        required=False)
        if event.image_url:
            image_url = event.image_url
        else:
            image_url = ""
        self.event_image_url = TextInput(label="Image URL",
                                         default=image_url,
                                         placeholder=image_url[:100],
                                         required=False)
        self.event_start_time = TextInput(label="Start Time",
                                          placeholder="ISO 8601 format or a 24-hour time",
                                          required=False)
        self.event_description = TextInput(label="Description",
                                           style=TextStyle.paragraph,
                                           default=event.description or "",
                                           max_length=MAX_DESCRIPTION_LENGTH,
                                           required=False)
        self.add_item(self.event_name)
        self.add_item(self.event_duration)
        self.add_item(self.event_image_url)
        self.add_item(self.event_start_time)
        self.add_item(self.event_description)

    async def on_submit(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.after_buttons is None:
            await self.schedule_again(interaction)
            return
        # Only one of the forms open on the buttons schedules the event again
        async with self.after_buttons.schedule_again_lock:
            if self.after_buttons not in client.schedule_again_events:
                await interaction.followup.send(content=f"{self.event} was already scheduled again or forgotten.",
                                                ephemeral=True)
                return
            await self.schedule_again(interaction)

    async def schedule_again(self, interaction: Interaction) -> None:
        """Schedules the event again from the submitted form, removing the buttons it was opened from if it was."""
        logger.info(f"[{self.event_name.value}] {interaction.user.name} scheduled again")
        event_name = self.event_name.value
        try:
            event_duration = int(self.event_duration.value or 0)
            validate_event_options(event_name=event_name, duration=event_duration)
        except Exception as e:
            logger.exception(f"[{event_name}] Error scheduling again: {e}")
            await interaction.followup.send(content=f"Error scheduling again: {e}",
                                            ephemeral=True)
            return
        event_image_url = self.event_image_url.value
        # The event's saved image is used unless the link was changed, since Discord's image links expire
        image_path = None
        if event_image_url and event_image_url == self.event.image_url and self.event.has_image_saved:
            image_path = self.event.image_path
        event_description = self.event_description.value
        voice_channel, location = self.event.voice_channel, self.event.location
        voice_channels = get_voice_channels(self.event.guild)
        # The voice channel was deleted, even if only after the event ended, so the server's first one is used instead
        if self.event.voice_channel_missing or (voice_channel is not None
                                                and voice_channel.id not in [it.id for it in voice_channels]):
            if not voice_channels:
                await interaction.followup.send(content="Error scheduling again: the event's voice channel was deleted "
                                                        "and there are no voice channels in the server.",
                                                ephemeral=True)
                return
            voice_channel, location = voice_channels[0], None
        if self.event_start_time.value != "":
            # An automatic duration can't be worked out for a set start time
            if event_duration == 0:
                event_duration = DEFAULT_EVENT_DURATION
            try:
                event_start_time: datetime = parse_start_time(self.event_start_time.value)
                await create(event_name=event_name,
                             guild=self.event.guild,
                             text_channel=self.event.text_channel,
                             voice_channel=voice_channel,
                             location=location,
                             start_time=event_start_time,
                             scheduler_id=interaction.user.id,
                             image_url=event_image_url,
                             image_path=image_path,
                             description=event_description,
                             usernames=self.event.participants,
                             duration=event_duration,
                             thread_id=self.event.thread_id,
                             thread_member_ids=self.event.thread_member_ids)
                followup = await interaction.followup.send(content="Event created.",
                                                           silent=True,
                                                           ephemeral=True)
                await followup.delete(delay=3)
            except Exception as e:
                content = f"Error: {e}\n"
                content += "You can get the correct format from https://time.lol."
                await interaction.followup.send(content=content, ephemeral=True)
                # Kept, so it can be tried again
                return
        else:
            [participant.confirm_answered() for participant in self.event.participants]
            await schedule(event_name=event_name,
                           guild=self.event.guild,
                           text_channel=self.event.text_channel,
                           voice_channel=voice_channel,
                           location=location,
                           scheduler_id=interaction.user.id,
                           image_url=event_image_url,
                           image_path=image_path,
                           description=event_description,
                           usernames=", ".join([str(p.member.id) for p in self.event.participants]),
                           duration=event_duration,
                           thread_id=self.event.thread_id,
                           thread_member_ids=self.event.thread_member_ids)
            followup = await interaction.followup.send(content="Event scheduling started.",
                                                       silent=True,
                                                       ephemeral=True)
            await followup.delete(delay=3)
        if self.after_buttons:
            await self.after_buttons.remove()

    async def on_error(self, interaction: Interaction, error: Exception) -> None:
        await interaction.followup.send(content=f"Error scheduling again: {error}",
                                        ephemeral=True)
        logger.exception(f"[{self.event_name.value}] Error scheduling again: {error}")


class ContextScheduleModal(Modal):
    """
    Represents the form a right-click command opens to schedule an event, prefilled from what was right-clicked.
    A blank start time collects availability like /schedule, and a start time creates the event like /create.

    Attributes
    ----------
    text_channel: :class:`TextChannel`
        The channel the event is scheduled in.
    usernames: :class:`Optional[str]`
        The ids of the people to invite besides the scheduler, or None to invite everyone who can see the channel.
    """

    def __init__(self,
                 text_channel: TextChannel,
                 usernames: Optional[str] = None,
                 name: str = "",
                 location: str = "",
                 description: str = "",
                 *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.text_channel = text_channel
        self.usernames = usernames
        self.event_name = TextInput(label="Name",
                                    default=name[:MAX_EVENT_NAME_LENGTH] or None,
                                    max_length=MAX_EVENT_NAME_LENGTH)
        self.event_location = TextInput(label="Location",
                                        default=location[:MAX_LOCATION_LENGTH] or None,
                                        placeholder="A voice or stage channel's name, or a place such as an address",
                                        max_length=MAX_LOCATION_LENGTH)
        self.event_duration = TextInput(label="Duration (Minutes)",
                                        placeholder=f"0 to {MAX_EVENT_DURATION}, blank or \"0\" for automatic",
                                        max_length=len(str(MAX_EVENT_DURATION)),
                                        required=False)
        self.event_start_time = TextInput(label="Start Time",
                                          placeholder="Blank to collect availability, or ISO 8601 or a 24-hour time",
                                          required=False)
        self.event_description = TextInput(label="Description",
                                           style=TextStyle.paragraph,
                                           default=description[:MAX_DESCRIPTION_LENGTH] or None,
                                           max_length=MAX_DESCRIPTION_LENGTH,
                                           required=False)
        self.add_item(self.event_name)
        self.add_item(self.event_description)
        self.add_item(self.event_location)
        self.add_item(self.event_duration)
        self.add_item(self.event_start_time)

    async def on_submit(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        event_name = self.event_name.value.strip()
        logger.info(f"[{event_name}] Received right-click scheduling request from {interaction.user.name}")
        try:
            duration = int(self.event_duration.value or 0)
            description = self.event_description.value.strip() or None
            validate_event_options(event_name=event_name, duration=duration, description=description)
            voice_channel, location = resolve_location(interaction.guild, self.event_location.value)
            if self.event_start_time.value.strip():
                # An automatic duration can't be worked out for a set start time
                await create(event_name=event_name,
                             guild=interaction.guild,
                             text_channel=self.text_channel,
                             voice_channel=voice_channel,
                             location=location,
                             start_time=parse_start_time(self.event_start_time.value.strip()),
                             scheduler_id=interaction.user.id,
                             description=description,
                             usernames=self.usernames,
                             duration=duration or DEFAULT_EVENT_DURATION)
                content = f"Created {event_name}."
            else:
                await schedule(event_name=event_name,
                               guild=interaction.guild,
                               text_channel=self.text_channel,
                               voice_channel=voice_channel,
                               location=location,
                               scheduler_id=interaction.user.id,
                               description=description,
                               usernames=self.usernames,
                               duration=duration)
                content = f"Scheduling started for {event_name}."
        except Exception as e:
            logger.error(f"[{event_name}] Failed to schedule from a right-click command: {e}")
            await interaction.followup.send(content=f"Couldn't schedule {event_name}: {e}", ephemeral=True)
            return
        followup = await interaction.followup.send(content=content, silent=True, ephemeral=True)
        await followup.delete(delay=3)


def get_default_location_name(member: Member, guild: Guild) -> str:
    """The voice or stage channel the member is in, or else the server's first voice channel, as a location to prefill."""
    voice = getattr(member, "voice", None)
    if voice is not None and voice.channel is not None and voice.channel.guild.id == guild.id:
        return voice.channel.name
    voice_channels = get_voice_channels(guild)
    return voice_channels[0].name if voice_channels else ""


async def open_context_schedule_modal(interaction: Interaction,
                                      title: str,
                                      usernames: Optional[str] = None,
                                      name: str = "",
                                      description: str = "") -> None:
    """Opens the form of a right-click scheduling command, if it was used somewhere events can be scheduled."""
    if interaction.guild is None or not isinstance(get_text_channel(interaction.channel), TextChannel):
        await interaction.response.send_message(content="Events can only be scheduled in a server text channel.", ephemeral=True)
        return
    await interaction.response.send_modal(ContextScheduleModal(text_channel=get_text_channel(interaction.channel),
                                                               usernames=usernames,
                                                               name=name,
                                                               location=get_default_location_name(interaction.user, interaction.guild),
                                                               description=description,
                                                               title=get_limited_text(title, 45)))


def get_message_text(message: Message) -> str:
    """The message's text, without the extra spaces and blank lines that Discord collapses when showing it."""
    return "\n".join(line.strip() for line in message.content.strip().splitlines() if line.strip())


async def respond_if_cancelled(event: Event, interaction: Interaction) -> bool:
    """
    Tells the user the event was cancelled, or is over, if it is.
    A finished event's buttons and modals can still be used while the change to its messages reaches Discord,
    and acting on them would bring a finished event back.

    Arguments
    ---------
    event: :class:`Event`
        The event the interaction is for.
    interaction: :class:`Interaction`
        The interaction to respond to.

    Returns
    -------
    cancelled: :class:`bool`
        True if the event was cancelled or is over, and the interaction has been responded to.
    """
    if event.cancelled:
        await interaction.response.send_message(content=f"{event} has been cancelled.", ephemeral=True)
        return True
    # Ended, forgotten or discarded
    if event not in client.events:
        await interaction.response.send_message(content=f"{event} is over.", ephemeral=True)
        return True
    return False


async def respond_if_refused(event: Event,
                             interaction: Interaction,
                             button_label: Optional[str] = None,
                             still_usable: Optional[Callable[[], bool]] = None,
                             verb: str = "press") -> bool:
    """
    Refuses an event button press if the event was cancelled, the user is blocked, or the user isn't a participant.
    Non-participants are offered to join the event, unless button_label is None, which blocks them instead.

    Arguments
    ---------
    event: :class:`Event`
        The event the interaction is for.
    interaction: :class:`Interaction`
        The interaction to respond to.
    button_label: :class:`Optional[str]`
        The label of the pressed button, to tell non-participants to press it again after joining.
        None blocks non-participants for BLOCK_DURATION instead.
    still_usable: :class:`Optional[Callable[[], bool]]`
        Whether the pressed button is still usable when the user joins.
    verb: :class:`str`
        How the user used it, e.g. "press" for a button or "use" for a command or dropdown.

    Returns
    -------
    refused: :class:`bool`
        True if the press was refused and the interaction has been responded to.
    """
    if await respond_if_cancelled(event, interaction):
        return True
    return await respond_if_not_participant(event, interaction, button_label, still_usable, verb)


async def respond_if_not_participant(event: Event,
                                     interaction: Interaction,
                                     button_label: Optional[str] = None,
                                     still_usable: Optional[Callable[[], bool]] = None,
                                     verb: str = "press",
                                     finished: bool = False) -> bool:
    """
    Refuses an interaction if the user is blocked or isn't a participant, like :func:`respond_if_refused`
    without the cancellation check, for the buttons of events that ended or were cancelled.

    Arguments
    ---------
    finished: :class:`bool`
        Whether the event ended or was cancelled, so that joining it doesn't update its messages.

    Returns
    -------
    refused: :class:`bool`
        True if the interaction was refused and has been responded to.
    """
    if not event.is_blocked(interaction.user):
        if event.is_participant(interaction.user):
            return False
        # Only events in a text channel the user can see can be joined
        if button_label is not None and not can_see_channel(event.text_channel, interaction.user):
            await interaction.response.send_message(content=f"You aren't a participant of {event}.", ephemeral=True)
            return True
        if button_label is not None:
            await interaction.response.send_message(content=f"You aren't a participant of {event}. Join it, then {verb} {button_label} again.",
                                                    view=JoinEventView(event, button_label, still_usable, verb, finished),
                                                    ephemeral=True)
            return True
        logger.info(f"[{event}] {interaction.user} blocked for using a cancelling button as a non-participant")
        event.block(interaction.user)
    await interaction.response.send_message(content=f"You're blocked from interacting with {event}. Try again later.",
                                            ephemeral=True)
    return True


class CancelModal(Modal):
    """
    Represents a modal for cancelling an event.

    Attributes
    ----------
    event: :class:`Event`
        The event that is being cancelled.
    reason: :class:`TextInput`
        The reason for the event's cancellation.
    schedule_again: :class:`Checkbox`
        Whether to offer Schedule Again and Forget buttons on the cancel message.
    """

    def __init__(self, event: Event, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.event = event
        self.reason = TextInput(label='Reason', placeholder="Why are you cancelling?", required=False)
        self.add_item(self.reason)
        self.occurrences = None
        if self.event.multi_event and len(self.event.scheduled_events) > 1:
            # Every occurrence shares the event's name, so label by start time.
            # Select labels can't render Discord timestamps, so use the bot's local timezone.
            # Discord allows at most 25 options per select.
            options = [SelectOption(label=occurrence.start_time.astimezone().strftime("%a %m/%d/%Y %I:%M %p %Z"),
                                    value=str(occurrence.id),
                                    default=True)
                       for occurrence in self.event.scheduled_events[:25]]
            self.occurrences = Select(options=options,
                                      min_values=1,
                                      max_values=len(options))
            self.add_item(Label(text="Occurrences to Cancel", component=self.occurrences))
        self.schedule_again = Checkbox(default=False)
        description = "Adds Schedule Again and Forget buttons to the cancel message"
        if self.occurrences is not None:
            description += " when every occurrence is cancelled"
        self.add_item(Label(text="Schedule Again", description=description, component=self.schedule_again))

    async def on_submit(self, interaction: Interaction) -> None:
        if await respond_if_cancelled(self.event, interaction):
            return
        await interaction.response.defer(ephemeral=True)
        canceller = interaction.user.name
        if interaction.user.nick:
            canceller = interaction.user.nick
        if self.occurrences is None:
            logger.info(f"[{self.event}] {interaction.user} cancelled event with reason: {self.reason.value}")
            await self.event.cancel(reason=self.reason.value, canceller=canceller, schedule_again=self.schedule_again.value)
            return
        selected_ids = [int(value) for value in self.occurrences.values]
        selected = [occurrence for occurrence in self.event.scheduled_events if occurrence.id in selected_ids]
        logger.info(f"[{self.event}] {interaction.user} cancelled {len(selected)} occurrence(s) with reason: {self.reason.value}")
        await self.event.cancel_occurrences(occurrences=selected, reason=self.reason.value, canceller=canceller,
                                            schedule_again=self.schedule_again.value)

    async def on_error(self, interaction: Interaction, error: Exception) -> None:
        await interaction.response.send_message(content=f"Error cancelling event: {error}",
                                                ephemeral=True)
        logger.exception(f"[{self.event}] Error cancelling event through modal: {error}")


class AvailabilityModal(Modal):
    """
    Represents a modal for inputting availability for an event.

    Attributes
    ----------
    event: :class:`Event`
        The event that the availability is being collected for.
    timeslot: :class`TextInput`
        The field for availability time input.
    date: :class:`TextInput`
        The date for the availability.
    timezone: :class:`TextInput`
        The timezone that the time input is in.
    """

    def __init__(self, event, participant, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.event = event
        self.participant = participant
        date = now().strftime("%Y-%m-%d")
        self.timeslot = TextInput(label="Timeslot", placeholder="e.g. 8-11, 1pm-3pm, 22-x3, 1730-2030", default="", required=False)
        self.note = TextInput(label="Note", placeholder="A note to show with or instead of your availability", default=self.participant.note, required=False)
        self.date = TextInput(label="Date", placeholder="YYYY-MM-DD", default=date)
        self.timezone = TextInput(label="Timezone", placeholder="AT|AST|ADT|ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT",
                                  default=participant_lib.get_timezone(participant.member.id))
        self.add_item(self.timeslot)
        self.add_item(self.note)
        self.add_item(self.date)
        self.add_item(self.timezone)

    async def on_submit(self, interaction: Interaction) -> None:
        if await respond_if_cancelled(self.event, interaction):
            return
        await interaction.response.defer(ephemeral=True)
        embed = None
        content = None
        # Participant availability
        avail_string = f'{self.timeslot.value} {self.timezone.value}'
        timezone = self.timezone.value.strip()
        if not timezone or timezone.upper() == participant_lib.DEFAULT_TIMEZONE:
            timezone = participant_lib.DEFAULT_TIMEZONE
        participant_lib.update_user(interaction.user.id, interaction.user.name, timezone=timezone)
        try:
            logger.info(f'[{self.event}] Received availability from {interaction.user.name}')
            self.participant.note = self.note.value
            self.participant.set_specific_availability(avail_string, self.date.value)
            # Times too soon for the event would be dropped without the participant knowing
            too_soon = self.participant.remove_availability_ending_before(self.event.earliest_usable_end)
            if too_soon:
                logger.info(f"[{self.event}] Dropped {len(too_soon)} timeblock(s) from {interaction.user.name} that end too soon for the event")
                ends = ", ".join(f"{print_time(timeblock.start_time)}-{print_time(timeblock.end_time)}" for timeblock in too_soon)
                content = self.event.get_too_soon_message(f"These times weren't saved because they end too soon: {ends}")
                if not self.participant.availability:
                    content += " You have no other availability for it, so you still need to respond."
            self.participant.confirm_answered(duration=self.event.duration)
            embed = get_participants_other_unanswered_events_embed(self.event, self.participant)
            remove_times_from_availabilities_for_events()
            await self.event.handle_input_received(exclude=[self.participant])
        except Exception as e:
            embed = Embed(title="Error",
                          color=Color.red(),
                          description=e.__str__())
            logger.info(f"[{self.event}] Failure setting specific availability: {e}")
        if content is not None or embed is not None:
            kwargs = {"content": content} if content is not None else {}
            if embed is not None:
                kwargs["embed"] = embed
            await interaction.followup.send(**kwargs, ephemeral=True)

    async def on_error(self, interaction: Interaction, error: Exception) -> None:
        await interaction.response.send_message(f"Error getting availability: {error}", ephemeral=True)
        logger.exception(f"[{self.event}] Error getting availability from {interaction.user.name} (AvailabilityModal): {error}")


class AvailabilityButtons(LayoutView):
    """
    Represents the availability message's Components V2 layout, with its buttons.
    The layout is redone around the same buttons on every update, so that they keep their state.

    Attributes
    ----------
    event: :class:`Event`
        The event that the buttons are for.
    respond_label: :class:`str`
        The label for the Enter Availability button.
    full_label: :class:`str`
        The label for the Full Availability button.
    reuse_label: :class:`str`
        The label for the Copy From Other Event button.
    unsub_label: :class:`str`
        The label for the Unsubscribe button.
    cancel_label: :class:`str`
        The label for the Cancel button.
    respond_button: :class:`callable`
        The Enter Availability button.
    full_button: :class:`callable`
        The Full Availability button.
    reuse_button: :class:`callable`
        The Copy From Other Event button.
    unsub_button: :class:`callable`
        The Unsubscribe button.
    cancel_button: :class:`callable`
        The Cancel button.
    """

    def __init__(self, event: Event) -> None:
        super().__init__(timeout=None)
        self.event = event
        self.respond_label = "Enter Availability"
        self.full_label = "Full Availability (Today)"
        self.reuse_label = "Copy From Other Event"
        self.unsub_label = "Unsubscribe / Resubscribe"
        self.cancel_label = "Cancel Scheduling"
        self.respond_button = self.add_respond_button()
        self.full_button = self.add_full_button()
        self.reuse_button = self.add_reuse_button()
        self.unsub_button = self.add_unsub_button()
        self.cancel_button = self.add_cancel_button()
        self.render()

    def render(self) -> None:
        """Lays out the availability message as the event currently is."""
        lay_out_message(self,
                        content=self.event.get_availability_request_content(),
                        embeds=self.event.get_availability_request_embeds(),
                        button_rows=[[self.respond_button, self.full_button, self.reuse_button],
                                     [self.unsub_button, self.cancel_button]])

    def add_respond_button(self) -> Button:
        """
        Sets up and gets the Enter Availability button.

        Returns
        -------
        button: :class:`Button`
            The Enter Availability button.
        """
        button = Button(label=self.respond_label, style=ButtonStyle.green)

        async def respond_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.respond_label, lambda: not self.event.created):
                return
            am_title = f'Availability for {self.event}'
            if len(am_title) >= 45:
                am_title = f"{am_title[:41]}..."
            participant = self.event.get_participant(interaction.user.id)
            if participant is None:
                member = self.event.guild.get_member(interaction.user.id)
                participant = Participant(member=member)
                self.event.participants.append(participant)
            await interaction.response.send_modal(AvailabilityModal(event=self.event,
                                                                    participant=participant,
                                                                    title=am_title))
        button.callback = respond_button_callback
        return button

    def add_full_button(self) -> Button:
        """
        Sets up and gets the Full Availability button.

        Returns
        -------
        button: :class:`Button`
            The Full Availability button.
        """
        button = Button(label=self.full_label, style=ButtonStyle.green)

        async def full_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.full_label, lambda: not self.event.created):
                return
            await interaction.response.defer(ephemeral=True)
            participant = self.event.get_participant(interaction.user.id)
            if participant is None:
                await interaction.followup.send(content="Could not add you as a participant.",
                                                ephemeral=True)
                return
            participant.subscribed = True
            # Participant has full availability
            if not participant.full_availability_flag:
                # Too short a window would be dropped by the next update without the participant knowing
                end_time = participant.get_full_availability_end()
                if now() < end_time < self.event.earliest_usable_end:
                    logger.info(f"[{self.event}] {participant} selected full availability, but it's too short for the event")
                    minutes_left = int((end_time - now()).total_seconds() // 60)
                    cutoff = participant_lib.format_cutoff(participant_lib.get_cutoff(participant.member.id))
                    content = self.event.get_too_soon_message(f"Your Full Availability today ends at {cutoff}, {minutes_left} minutes from now")
                    content += " Extend your Full Availability past midnight with /cutoff, or enter later times with Enter Availability."
                    await interaction.followup.send(content=content, ephemeral=True)
                    return
                logger.info(f'[{self.event}] {participant} selected full availability')
                try:
                    participant.set_full_availability()
                except Exception as e:
                    await interaction.followup.send(content=str(e), ephemeral=True)
                    return
                remove_times_from_availabilities_for_events()
                await self.event.handle_input_received(exclude=[participant])
            # Participant no longer has full availability
            else:
                logger.info(f'[{self.event}] {participant} deselected full availability')
                # Only today's, which is all Full Availability covers, so other days' availability stays
                participant.clear_full_availability()
                await self.event.update_availability_message()
            embed = get_participants_other_unanswered_events_embed(self.event, participant)
            if embed:
                await interaction.followup.send(embed=embed,
                                                ephemeral=True)
        button.callback = full_button_callback
        return button

    def add_reuse_button(self) -> Button:
        """
        Sets up and gets the Copy From Other Event button.

        Returns
        -------
        button: :class:`Button`
            The Copy From Other Event button.
        """
        button = Button(label=self.reuse_label, style=ButtonStyle.blurple)

        async def reuse_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.reuse_label, lambda: not self.event.created):
                return
            await interaction.response.defer(ephemeral=True)
            participant = self.event.get_participant(interaction.user.id)
            if participant is None:
                await interaction.followup.send(content="Could not add you as a participant.",
                                                ephemeral=True)
                return
            source_events = self.event.get_events_to_copy_availability_from(participant)
            note_source_events = self.event.get_events_to_copy_note_from(participant)
            if not source_events and not note_source_events:
                if any(other_event != self.event and other_event.is_participant(interaction.user) for other_event in client.events):
                    content = "You haven't entered availability for any other events."
                else:
                    content = "You aren't in any other events."
                await interaction.followup.send(content=content, ephemeral=True)
                return
            if not source_events:
                await interaction.followup.send(content="Select another event from which to grab your note.",
                                                view=ExistingAvailabilitiesSelectView(self.event, [], note_source_events, participant.member.id),
                                                ephemeral=True)
            elif len(source_events) == 1:
                self.event.copy_availability(participant, source_events[0])
                await self.event.handle_input_received(exclude=[participant])
                # Notes are often specific to an event, so one is only copied when chosen
                if note_source_events:
                    await interaction.followup.send(content="Select another event from which to grab your note.",
                                                    view=ExistingAvailabilitiesSelectView(self.event, [], note_source_events, participant.member.id),
                                                    ephemeral=True)
            else:
                content = "Select another event from which to grab your availability"
                content += " or note." if note_source_events else "."
                await interaction.followup.send(content=content,
                                                view=ExistingAvailabilitiesSelectView(self.event, source_events, note_source_events, participant.member.id),
                                                ephemeral=True)
            embed = get_participants_other_unanswered_events_embed(self.event, participant)
            if embed:
                await interaction.followup.send(embed=embed,
                                                ephemeral=True)
        button.callback = reuse_button_callback
        return button

    def add_unsub_button(self) -> Button:
        """
        Sets up and gets the Unsubscribe button.

        Returns
        -------
        button: :class:`Button`
            The Unsubscribe button.
        """
        button = Button(label=self.unsub_label, style=ButtonStyle.gray)

        async def unsub_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.unsub_label, lambda: not self.event.created):
                return
            await interaction.response.defer(ephemeral=True)
            participant = self.event.get_participant(interaction.user.id)
            if participant.subscribed:
                logger.info(f'[{self.event}] {interaction.user.name} unsubscribed')
                participant.subscribed = False
                participant.answered = True
            else:
                logger.info(f'[{self.event}] {interaction.user.name} resubscribed')
                participant.subscribed = True
                participant.confirm_answered(duration=self.event.duration)
            await self.event.handle_input_received(exclude=[participant])
        button.callback = unsub_button_callback
        return button

    def add_cancel_button(self) -> Button:
        """
        Sets up and gets the Cancel button.

        Returns
        -------
        button: :class:`Button`
            The Cancel button.
        """
        button = Button(label=self.cancel_label, style=ButtonStyle.red)

        async def cancel_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction):
                return
            title = f"Cancel {self.event.get_limited_name(38)}"
            await interaction.response.send_modal(CancelModal(event=self.event,
                                                              title=title))
        button.callback = cancel_button_callback
        return button


class EventButtons(View):
    """
    Represents the event buttons attached to an event control message.

    Attributes
    ----------
    event: :class:`Event`
        The event that the buttons are for.
    start_label: :class:`str`
        The label for the Start version of the Start/End button.
    end_label: :class:`str`
        The label for the End version of the Start/End button.
    unsubscribe_label: :class:`str`
        The label for the Unsubscribe button.
    reschedule_label: :class:`str`
        The label for the Reschedule button.
    cancel_label: :class:`str`
        The label for the Cancel button.
    start_end_button: :class:`Button`
        The Start/End button.
    unsubscribe_button: :class:`Button`
        The Unsubscribe button.
    reschedule_button: :class:`Button`
        The Reschedule button.
    cancel_button: :class:`Button`
        The Cancel button.
    """

    def __init__(self, event: Event) -> None:
        super().__init__(timeout=None)
        self.event = event
        self.start_label = "Start Event"
        self.end_label = "End Event"
        self.end_and_forget_label = "End and Forget"
        self.unsubscribe_label = "Unsubscribe / Resubscribe"
        self.reschedule_label = "Reschedule Event"
        self.cancel_label = "Cancel Event"
        self.start_callback = None
        self.end_callback = None
        self.start_end_button = Button(label=self.start_label, style=ButtonStyle.green)
        self.end_and_forget_button = Button(label=self.end_and_forget_label, style=ButtonStyle.red)
        self.unsubscribe_button = Button(label=self.unsubscribe_label, style=ButtonStyle.gray)
        self.reschedule_button = Button(label=self.reschedule_label, style=ButtonStyle.blurple)
        self.cancel_button = Button(label=self.cancel_label, style=ButtonStyle.red)
        self.add_start_end_button()
        self.add_end_and_forget_button()
        self.add_unsubscribe_button()
        self.add_reschedule_button()
        self.add_cancel_button()

    def add_start_end_button(self) -> None:
        """Sets up the Start/End button."""
        async def end_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.end_label, lambda: self.event.started):
                return
            await interaction.response.defer(ephemeral=True)
            self.remove_item(self.start_end_button)
            self.remove_item(self.end_and_forget_button)
            self.remove_item(self.unsubscribe_button)
            await self.event.end(f"Event ended by {interaction.user} pressing end button.")
        self.end_callback = end_button_callback

        async def start_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.start_label, lambda: self.event.created and not self.event.started):
                return
            # Refusals are the response rather than a followup, so the press can still open a modal
            if self.event.voice_channel_missing:
                await interaction.response.send_message(content=f"{self.event}'s voice channel was deleted, choose a new one before starting it.",
                                                        ephemeral=True)
                return
            active_event = self.event.active_event_at_location
            # A participant of both events can end the active event to start the one right after it
            can_end_active_event = active_event is not None and self.event.follows(active_event) \
                and active_event.is_participant(interaction.user)
            if active_event is not None and not can_end_active_event:
                await interaction.response.send_message(content=active_event.happening_message, ephemeral=True)
                return
            if self.event.too_early_to_start:
                start_button_time = int((self.event.start_times[0] - START_BUTTON_LEAD).timestamp())
                await interaction.response.send_message(content=f"{self.event} can't be started until <t:{start_button_time}:R>.",
                                                        ephemeral=True)
                return
            if not self.event.is_external and interaction.user.id not in [member.id for member in self.event.voice_channel.members]:
                logger.info(f"[{self.event}] {interaction.user} tried to press start button while not in the event's voice channel")
                await interaction.response.send_message(content=f"You must be in {self.event.voice_channel.mention} to start {self.event}.",
                                                        ephemeral=True)
                return
            if active_event is not None:
                await interaction.response.send_modal(EndActiveEventModal(self.event, active_event))
                return
            await interaction.response.defer(ephemeral=True)
            logger.info(f"[{self.event}] {interaction.user} started by button press")
            if not await self.event.start(reason=f"Event started by {interaction.user} pressing start button."):
                # Another event started at the location first
                active_event = self.event.active_event_at_location
                if active_event is not None:
                    await interaction.followup.send(content=active_event.happening_message, ephemeral=True)
        self.start_callback = start_button_callback

        if not self.event.started:
            self.start_end_button.callback = start_button_callback
            self.start_end_button.disabled = self.event.start_button_disabled
        else:
            self.start_end_button.label = self.end_label
            self.start_end_button.style = ButtonStyle.blurple
            self.start_end_button.callback = end_button_callback
        self.add_item(self.start_end_button)

    def add_end_and_forget_button(self) -> None:
        """Sets up the End and Forget button."""
        async def end_and_forget_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.end_and_forget_label, lambda: self.event.started):
                return
            await interaction.response.defer(ephemeral=True)
            self.remove_item(self.start_end_button)
            self.remove_item(self.end_and_forget_button)
            self.remove_item(self.unsubscribe_button)
            await self.event.end(f"Event ended by {interaction.user} pressing end button.", forget=True)
            if self.event.after_buttons:
                await self.event.after_buttons.remove()
        self.end_and_forget_button.callback = end_and_forget_button_callback
        if self.event.started:
            self.add_item(self.end_and_forget_button)

    def add_unsubscribe_button(self) -> None:
        """
        Sets up the Unsubscribe button.

        Returns
        -------
        button: :class:`Button`
            The Unsubscribe button.
        """
        async def unsubscribe_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.unsubscribe_label, lambda: self.event.created):
                return
            participant = self.event.get_participant(interaction.user.id)
            cooldown_end = self.event.get_subscription_cooldown_end(interaction.user.id)
            if cooldown_end is not None:
                logger.info(f"[{self.event}] {interaction.user.name} pressed {self.unsubscribe_label} during its cooldown")
                status = "subscribed to" if participant.subscribed else "unsubscribed from"
                await interaction.response.send_message(content=f"You're {status} {self.event}. "
                                                                f"You can change that <t:{math.ceil(cooldown_end.timestamp())}:R>.",
                                                        ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            if participant.subscribed:
                if self.event.in_voice_channel_during_event(participant):
                    logger.info(f"[{self.event}] {interaction.user.name} tried to unsubscribe while in the event's voice channel")
                    await interaction.followup.send(content=f"You're in {self.event.voice_channel.mention}, so you'd be resubscribed right away. "
                                                            f"Leave it to unsubscribe from {self.event}.",
                                                    ephemeral=True)
                    return
                self.event.start_subscription_cooldown(interaction.user.id)
                logger.info(f'[{self.event}] {interaction.user.name} unsubscribed')
                participant.subscribed = False
                if await self.event.cancel_if_everyone_unsubscribed():
                    return
            else:
                self.event.start_subscription_cooldown(interaction.user.id)
                logger.info(f'[{self.event}] {interaction.user.name} resubscribed')
                participant.subscribed = True
            await self.event.update_event_buttons_message()

        self.unsubscribe_button.callback = unsubscribe_button_callback
        self.add_item(self.unsubscribe_button)

    def add_reschedule_button(self) -> None:
        """
        Sets up the Reschedule button.

        Returns
        -------
        button: :class:`Button`
            The Reschedule button.
        """
        if self.event.started:
            return

        async def reschedule_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction, self.reschedule_label, lambda: self.event.created and not self.event.started):
                return
            await interaction.response.defer(ephemeral=True)
            logger.info(f'[{self.event}] {interaction.user} rescheduled by button press')
            for participant in self.event.participants:
                participant.confirm_answered(duration=self.event.duration)
            participant = self.event.get_participant(interaction.user.id)
            participant.set_no_availability()
            participant.subscribed = True
            await self.event.reschedule(rescheduler=participant)

        self.reschedule_button.callback = reschedule_button_callback
        self.add_item(self.reschedule_button)

    def add_cancel_button(self) -> None:
        """
        Sets up the Cancel button.

        Returns
        -------
        button: :class:`Button`
            The Cancel button.
        """
        if self.event.started:
            return

        async def cancel_button_callback(interaction: Interaction):
            if await respond_if_refused(self.event, interaction):
                return
            title = f"Cancel {self.event}"
            if len(title) >= 38:
                title = f"{title[:34]}..."
            await interaction.response.send_modal(CancelModal(event=self.event,
                                                              title=title))

        self.cancel_button.disabled = self.event.started
        self.cancel_button.callback = cancel_button_callback
        self.add_item(self.cancel_button)

    def convert(self) -> None:
        self.start_end_button.label = self.end_label
        self.start_end_button.style = ButtonStyle.blurple
        self.start_end_button.callback = self.end_callback
        self.remove_item(self.unsubscribe_button)
        self.remove_item(self.reschedule_button)
        self.remove_item(self.cancel_button)
        self.add_item(self.end_and_forget_button)
        self.add_item(self.unsubscribe_button)


class JoinEventView(View):
    """
    Represents the button offered to a non-participant who pressed one of an event's buttons,
    letting them join the event before pressing it again.

    Attributes
    ----------
    event: :class:`Event`
        The event to join.
    button_label: :class:`str`
        The label of the button the user pressed.
    still_usable: :class:`Optional[Callable[[], bool]]`
        Whether the pressed button is still usable, the event may have moved on since the prompt was sent.
    verb: :class:`str`
        How the user used it, e.g. "press" for a button or "use" for a command or dropdown.
    finished: :class:`bool`
        Whether the event ended or was cancelled, for its Schedule Again buttons. Its messages aren't updated then.
    join_button: :class:`Button`
        The Join Event button.
    """

    def __init__(self, event: Event, button_label: str, still_usable: Optional[Callable[[], bool]] = None,
                 verb: str = "press", finished: bool = False) -> None:
        super().__init__(timeout=None)
        self.event = event
        self.button_label = button_label
        self.still_usable = still_usable
        self.verb = verb
        self.finished = finished
        self.join_button = Button(label="Join Event", style=ButtonStyle.green)
        self.join_button.callback = self.join_button_callback
        self.add_item(self.join_button)

    async def join_button_callback(self, interaction: Interaction) -> None:
        if not self.finished and await respond_if_cancelled(self.event, interaction):
            return
        # Blocked since the prompt was sent
        if self.event.is_blocked(interaction.user):
            await interaction.response.edit_message(content=f"You're blocked from interacting with {self.event}. Try again later.",
                                                    view=None)
            return
        if self.event.is_participant(interaction.user):
            content = f"You're already a participant of {self.event}."
        # Lost access to the event's text channel since the prompt was sent
        elif not can_see_channel(self.event.text_channel, interaction.user):
            await interaction.response.edit_message(content=f"You can't see {self.event}'s channel, so you can't join it.",
                                                    view=None)
            return
        else:
            logger.info(f'[{self.event}] {interaction.user} joined to press {self.button_label}')
            self.event.add_user_as_participant(interaction.user)
            content = f"You joined {self.event}."
        if self.still_usable is None or self.still_usable():
            content += f" {self.verb.capitalize()} {self.button_label} again."
        else:
            content += f" {self.button_label[0].upper()}{self.button_label[1:]} can't be used anymore."
        self.stop()
        await interaction.response.edit_message(content=content, view=None)
        if self.finished:
            return
        if self.event.created:
            await self.event.update_event_buttons_message()
        else:
            await self.event.update_availability_message()


class ScheduleAgainButtons:
    """
    The Schedule Again and Forget buttons of a finished event, shared by the classic buttons on its ended message
    and the ones laid out with its Components V2 cancellation message.
    Subclasses define attach_button, which puts a button on the message, and view_without_buttons,
    what the message shows once the buttons are gone.

    Attributes
    ----------
    event: :class:`Event`
        The event that the buttons will reference.
    schedule_again_button: :class:`Button`
        A button that allows for scheduling of an event mimicking the provided event.
    forget_button: :class:`Button`
        A button that removes these buttons.
    expires_at: :class:`datetime`
        When the buttons remove themselves.
    message: :class:`Optional[Message]`
        The message the buttons are attached to.
    """

    def __init__(self, event, expires_at: Optional[datetime] = None):
        super().__init__(timeout=None)
        self.event = event
        self.schedule_again_label = "Schedule Again"
        self.forget_label = "Forget"
        self.schedule_again_button = self.add_schedule_again_button()
        self.forget_button = self.add_forget_button()
        self.expires_at = expires_at or now() + SCHEDULE_AGAIN_TIMEOUT
        self.message = None
        # Held while a Schedule Again form is submitted, since several people can have it open
        self.schedule_again_lock: asyncio.Lock = asyncio.Lock()
        client.schedule_again_events.append(self)

    @classmethod
    async def from_dict(cls, data: dict):
        """
        Rebuilds saved schedule again buttons and re-enables them on their message.
        The event is rebuilt with only what Schedule Again needs, it is not added to the client events list.

        Arguments
        ---------
        data: :class:`dict`
            The saved schedule again event data.

        Returns
        -------
        after_buttons: :class:`AfterButtons`
            The restored buttons.
        """
        guild = client.get_guild(data["guild_id"])
        if not guild:
            raise Exception("Could not find guild")
        text_channel = guild.get_channel(data["text_channel_id"])
        if not text_channel:
            raise Exception("Could not find text channel")
        location = data.get("location") or None
        voice_channel = None
        if location is None:
            voice_channel = guild.get_channel(data["voice_channel_id"])
            # Scheduling again uses the server's first voice channel instead
            if not voice_channel:
                location = DELETED_VOICE_CHANNEL_LOCATION
        participants = [Participant.from_dict(guild, participant_data) for participant_data in data["participants"]]
        participants = [participant for participant in participants if participant.member is not None]
        if not data["after_buttons_message_id"]:
            raise Exception("No message to attach to")
        message = await fetch_event_message(guild, text_channel, data.get("thread_id"), data["after_buttons_message_id"])
        event = Event(event_id=data.get("id"),
                      name=data["name"],
                      voice_channel=voice_channel,
                      location=location,
                      guild=guild,
                      text_channel=text_channel,
                      image_url=data["image_url"] or None,
                      description=data.get("description") or None,
                      participants=participants,
                      duration=timedelta(minutes=data["duration"]),
                      multi_event=data["multi_event"],
                      thread_id=data.get("thread_id") if isinstance(data.get("thread_id"), int) else None,
                      thread_member_ids=get_saved_thread_member_ids(data))
        if "schedule_again_expires_at" in data:
            expires_at = datetime.fromisoformat(data["schedule_again_expires_at"])
        else:
            # Saved before timeouts were deadlines, the counter was decremented every UPDATE_INTERVAL seconds
            expires_at = now() + timedelta(seconds=data["schedule_again_timeout"] * UPDATE_INTERVAL)
        cancel_message = data.get("cancel_message")
        if isinstance(cancel_message, dict):
            after_buttons = LayoutAfterButtons(event,
                                               expires_at=expires_at,
                                               content=str(cancel_message.get("content") or ""),
                                               reason=str(cancel_message.get("reason") or ""),
                                               canceller=str(cancel_message.get("canceller") or ""))
        else:
            after_buttons = AfterButtons(event, expires_at=expires_at)
        event.after_buttons = after_buttons
        try:
            after_buttons.message = await message.edit(view=after_buttons)
        except Exception:
            client.schedule_again_events.remove(after_buttons)
            raise
        return after_buttons

    def to_dict(self) -> dict:
        """
        Packs the event into a dict for saving, along with the message to restore the buttons on
        and when they time out.

        Returns
        -------
        data: :class:`dict`
            The schedule again event data dict.
        """
        try:
            message_id = self.message.id
        except Exception:
            message_id = 0
        data = self.event.to_dict()
        data['after_buttons_message_id'] = message_id
        data['schedule_again_expires_at'] = self.expires_at.isoformat()
        return data

    async def disable(self) -> None:
        """Disables the buttons on their message while the bot is offline."""
        self.schedule_again_button.disabled = True
        self.forget_button.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception as e:
                logger.error(f"[{self.event}] Error disabling schedule again buttons: {e}")

    async def update(self):
        if now() >= self.expires_at:
            logger.info(f"[{self.event}] schedule again timed out, forgetting")
            await self.remove()

    def add_schedule_again_button(self):
        """
        Sets up and gets the Schedule Again button.

        Returns
        -------
        button: :class:`Button`
            The Schedule Again button.
        """
        button = Button(label=self.schedule_again_label, style=ButtonStyle.blurple)

        async def schedule_again_button_callback(interaction: Interaction):
            if await respond_if_not_participant(self.event, interaction, self.schedule_again_label,
                                                lambda: self in client.schedule_again_events, finished=True):
                return
            logger.info(f"[{self.event}] scheduled again by {interaction.user.name}")
            await interaction.response.send_modal(ScheduleAgainModal(event=self.event,
                                                                     after_buttons=self,
                                                                     title="Schedule Event Again"))
        button.callback = schedule_again_button_callback
        self.attach_button(button)
        return button

    def add_forget_button(self):
        """
        Sets up and gets the Forget button.

        Returns
        -------
        button: :class:`Button`
            The Forget button.
        """
        button = Button(label=self.forget_label, style=ButtonStyle.red)

        async def forget_button_callback(interaction: Interaction):
            # Like Cancel, non-participants are blocked rather than offered to join
            if await respond_if_not_participant(self.event, interaction, finished=True):
                return
            logger.info(f"[{self.event}] forget button pressed by {interaction.user.name}")
            await interaction.response.send_message(content=f"{self.event} forgotten.",
                                                    silent=True,
                                                    ephemeral=True,
                                                    delete_after=3)
            await self.remove()
        button.callback = forget_button_callback
        self.attach_button(button)
        return button

    async def remove(self):
        # Already removed, e.g. Forget pressed by two people at once, or forgotten while being scheduled again
        if self not in client.schedule_again_events:
            return
        logger.info(f"[{self.event}] schedule again buttons forgotten")
        client.schedule_again_events.remove(self)
        self.schedule_again_button.disabled = True
        self.forget_button.disabled = True
        self.clear_items()
        self.stop()
        if self.message:
            await unpin_legacy_message(self.message)
            try:
                await self.event.edit_message(self.message, view=self.view_without_buttons())
            except Exception as e:
                logger.error(f"[{self}] Error in AfterButtons remove while editing message: {e}")
        # The event's image was kept for these buttons
        if self.event not in client.events:
            self.event.delete_image_file()
        # The event's thread was left open for these buttons, unless it was scheduled again into it
        if self.event not in client.events and not any(event.thread_id == self.event.thread_id for event in client.events):
            await self.event.archive_thread()


class AfterButtons(ScheduleAgainButtons, View):
    """The Schedule Again and Forget buttons on an event's ended message, which stays classic to keep its event card."""

    def attach_button(self, button: Button) -> None:
        self.add_item(button)

    def view_without_buttons(self) -> Optional[View]:
        return None


class LayoutAfterButtons(ScheduleAgainButtons, LayoutView):
    """
    The Schedule Again and Forget buttons laid out with an event's Components V2 cancellation message.
    What the message says is kept, so that it can be laid out again without them, or after a restart.

    Attributes
    ----------
    content: :class:`str`
        The mentions above the message.
    reason: :class:`str`
        The reason for the cancellation.
    canceller: :class:`str`
        The name of the canceller.
    """

    def __init__(self, event, expires_at: Optional[datetime] = None, content: str = "", reason: str = "", canceller: str = ""):
        self.content = content
        self.reason = reason
        self.canceller = canceller
        super().__init__(event, expires_at=expires_at)
        lay_out_message(self, content=self.content, embeds=self.get_embeds(),
                        button_rows=[[self.schedule_again_button, self.forget_button]])

    def get_embeds(self) -> list[Embed]:
        return [self.event.get_cancel_embed(self.reason, self.canceller)]

    def attach_button(self, button: Button) -> None:
        # Placed in the layout once both buttons exist
        pass

    def view_without_buttons(self) -> Optional[View]:
        return laid_out(self.content, self.get_embeds())

    def to_dict(self) -> dict:
        data = super().to_dict()
        data['cancel_message'] = {'content': self.content, 'reason': self.reason, 'canceller': self.canceller}
        return data


class VoiceChannelPrompt(View):
    """
    Represents the buttons on the message asking participants to choose a new voice channel
    for an event whose voice channel was deleted, or to cancel the event.

    Attributes
    ----------
    event: :class:`Event`
        The event that needs a new voice channel.
    channel_select: :class:`Optional[ChannelSelect]`
        The dropdown of the guild's voice and stage channels, left out when it has none.
    cancel_button: :class:`Button`
        The Cancel Event button.
    message: :class:`Optional[Message]`
        The message the prompt is attached to.
    """

    def __init__(self, event: Event) -> None:
        super().__init__(timeout=None)
        self.event = event
        self.message = None
        self.channel_select = None
        # Discord lists the channels and lets users search them, so it isn't limited to 25 like other dropdowns
        if get_voice_channels(event.guild):
            self.channel_select = ChannelSelect(channel_types=[ChannelType.voice, ChannelType.stage_voice],
                                                placeholder="Select a new voice channel",
                                                min_values=1,
                                                max_values=1)
            self.channel_select.callback = self.channel_select_callback
            self.add_item(self.channel_select)
        self.cancel_button = Button(label="Cancel Event", style=ButtonStyle.red)
        self.cancel_button.callback = self.cancel_button_callback
        self.add_item(self.cancel_button)

    async def channel_select_callback(self, interaction: Interaction) -> None:
        if await respond_if_refused(self.event, interaction, "the voice channel dropdown",
                                    lambda: self.event.voice_channel_missing, verb="use"):
            return
        voice_channel = utils.get(get_voice_channels(self.event.guild), id=self.channel_select.values[0].id)
        if voice_channel is None:
            await interaction.response.send_message(content="That voice channel could not be found.", ephemeral=True)
            return
        if not self.event.voice_channel_missing:
            await interaction.response.send_message(content=f"{self.event} already has a location.", ephemeral=True)
            return
        conflict = self.event.get_voice_channel_conflict(voice_channel) if self.event.created else None
        if conflict is not None:
            await interaction.response.send_message(content=f"{conflict} is in {voice_channel.mention} at the same time. Select another voice channel.",
                                                    ephemeral=True)
            return
        await interaction.response.defer()
        mover = interaction.user.nick if getattr(interaction.user, "nick", None) else interaction.user.name
        await self.event.move_to_voice_channel(voice_channel, mover)

    async def cancel_button_callback(self, interaction: Interaction) -> None:
        if await respond_if_refused(self.event, interaction):
            return
        await interaction.response.send_modal(CancelModal(event=self.event,
                                                          title=f"Cancel {self.event.get_limited_name(38)}"))

    async def disable(self) -> None:
        """Disables the prompt on its message while the bot is offline."""
        if self.channel_select is not None:
            self.channel_select.disabled = True
        self.cancel_button.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception as e:
                logger.error(f"[{self.event}] Error disabling voice channel prompt: {e}")


def get_limited_text(text: str, length: int) -> str:
    """Shortens text to fit a length, ending it with an ellipsis if it was cut."""
    return text if len(text) <= length else f"{text[:length - 3]}..."


# Discord's limit on the text of all of a Components V2 message's text displays together
MAX_LAYOUT_TEXT_LENGTH: int = 4000


def get_embed_heading(embed: Embed) -> str:
    """An embed's title as a heading, followed by its description."""
    lines = []
    if embed.title:
        lines.append(f"## {embed.title}")
    if embed.description:
        lines.append(embed.description)
    return "\n".join(lines)


def get_embed_field_texts(embed: Embed) -> list[str]:
    """An embed's fields, each as its bold name followed by its value."""
    blocks = []
    for field in embed.fields:
        lines = [f"**{field.name}**"] if field.name else []
        # Trimmed, since a trailing line break would leave a gap before the next field
        if field.value and field.value.strip():
            lines.append(field.value.strip())
        if lines:
            blocks.append("\n".join(lines))
    return blocks


def get_embed_fields_text(embed: Embed) -> str:
    """An embed's fields one after another, which the bold names set apart without blank lines between them."""
    return "\n".join(get_embed_field_texts(embed))


def fit_layout_texts(texts: list[str], limit: int = MAX_LAYOUT_TEXT_LENGTH) -> list[str]:
    """Shortens the longest of a message's texts until they fit Discord's limit on their total length."""
    texts = list(texts)
    while (excess := sum(len(text) for text in texts) - limit) > 0:
        longest = max(range(len(texts)), key=lambda i: len(texts[i]))
        texts[longest] = get_limited_text(texts[longest], max(len(texts[longest]) - excess, 3))
    return texts


def get_layout_overhead(field_texts: list[list[str]], footer: str, spaced: bool) -> int:
    """
    How many characters a layout adds to its texts: the footer's small text marker,
    and the line breaks between fields that run together.
    """
    overhead = len("-# ") if footer else 0
    if not spaced:
        overhead += sum(len(fields) - 1 for fields in field_texts if fields)
    return overhead


def lay_out_message(view: LayoutView, content: str, embeds: list[Embed], button_rows: list[list[Item]],
                    spaced: bool = True, large_first_divider: bool = False) -> None:
    """
    Lays out a Components V2 message from what used to be its content and embeds, around its buttons.
    The content, which holds its mentions, stays above a container colored like the first embed.
    The embeds follow one another in the container, each heading beside its thumbnail, then the buttons,
    then the embeds' footers in small text.

    Arguments
    ---------
    spaced: :class:`bool`
        Whether each field is its own text display, which Discord puts a small gap between, instead of the fields
        running together. They run together anyway if spacing them would take more components than Discord allows.
    large_first_divider: :class:`bool`
        Whether the divider after the first embed is larger, such as below a list's title.
    """
    if spaced:
        try:
            _lay_out(view, content, embeds, button_rows, spaced=True, large_first_divider=large_first_divider)
            return
        except ValueError:
            logger.info("Too many fields to space out in a message, laying them out together instead")
    _lay_out(view, content, embeds, button_rows, spaced=False, large_first_divider=large_first_divider)


def _lay_out(view: LayoutView, content: str, embeds: list[Embed], button_rows: list[list[Item]],
             spaced: bool, large_first_divider: bool) -> None:
    """Lays out the message for lay_out_message, raising ValueError if it takes more components than Discord allows."""
    view.clear_items()
    content = content.strip()
    # Fitted all at once, since the limit is on their total
    field_texts = [get_embed_field_texts(embed) for embed in embeds]
    texts = [content]
    for embed, fields in zip(embeds, field_texts):
        texts += [get_embed_heading(embed)] + fields
    footer = " · ".join(embed.footer.text for embed in embeds if embed.footer.text)
    texts.append(footer)
    # What the layout adds to the texts counts toward Discord's limit too
    texts = fit_layout_texts(texts, MAX_LAYOUT_TEXT_LENGTH - get_layout_overhead(field_texts, footer, spaced))
    content, footer = texts[0], texts[-1]
    if content:
        view.add_item(TextDisplay(content))
    container = Container(accent_color=embeds[0].color if embeds else None)
    position = 1
    for i, (embed, fields) in enumerate(zip(embeds, field_texts)):
        heading = texts[position]
        fitted_fields = [text for text in texts[position + 1:position + 1 + len(fields)] if text]
        position += 1 + len(fields)
        if i > 0:
            large = large_first_divider and i == 1
            container.add_item(Separator(spacing=SeparatorSpacing.large if large else SeparatorSpacing.small))
        if heading and embed.thumbnail.url:
            # Only the heading goes beside the thumbnail: Discord packs text beside it tighter than the fields below,
            # so fields there would be spaced unevenly
            container.add_item(Section(TextDisplay(heading), accessory=Thumbnail(embed.thumbnail.url)))
        elif heading:
            container.add_item(TextDisplay(heading))
        if spaced:
            for text in fitted_fields:
                container.add_item(TextDisplay(text))
        elif fitted_fields:
            container.add_item(TextDisplay("\n".join(fitted_fields)))
    if button_rows:
        container.add_item(Separator())
        for row in button_rows:
            container.add_item(ActionRow(*row))
    if footer:
        container.add_item(TextDisplay(f"-# {footer}"))
    view.add_item(container)


def laid_out(content: str, embeds: list[Embed], **kwargs) -> LayoutView:
    """Lays out a Components V2 message without buttons, from what used to be its content and embeds."""
    view = LayoutView(timeout=None)
    lay_out_message(view, content=content, embeds=embeds, button_rows=[], **kwargs)
    return view


def laid_out_list(title: str, embeds: list[Embed]) -> LayoutView:
    """
    Lays out a Components V2 message listing embeds under a title, such as events.
    Discord allows 40 components in a message, so the ones that don't fit are left out and counted instead.
    """
    shown = len(embeds)
    while True:
        heading = Embed(title=title, color=Color.blue())
        if shown < len(embeds):
            heading.description = f"Showing the first {shown} of {len(embeds)}, there are too many to show at once."
        try:
            # Events' fields run together, so more fit, with a larger divider below the title
            view = LayoutView(timeout=None)
            _lay_out(view, "", [heading] + embeds[:shown], [], spaced=False, large_first_divider=True)
            return view
        except ValueError:
            if shown == 0:
                raise
            shown -= 1


def is_layout_message(message: Message) -> bool:
    """Indicates whether the message was sent with Components V2, which a message sent without can't be edited into."""
    flags = getattr(message, "flags", None)
    return bool(getattr(flags, "components_v2", False))


class CopyFromEventSelect(Select):
    """
    Represents a dropdown to allow a user to copy something of theirs from another event.
    The events are looked up again when one is chosen, since they can change while the dropdown is open.
    Subclasses set what is copied and how.
    """

    # What is copied, for messages
    copied = ""

    def __init__(self, event: Event, source_events: list[Event], descriptions: list[str]):
        # The event that is copied to, while source_event_names hold the events it can come from
        self.event = event
        # Event IDs and names, so a source event that ended while the dropdown was open can still be named
        self.source_event_names = {source_event.id: str(source_event) for source_event in source_events[:25]}
        options = [SelectOption(label=source_event.get_limited_name(99),
                                value=source_event.id,
                                description=get_limited_text(description, 100))
                   for source_event, description in zip(source_events[:25], descriptions)]
        super().__init__(placeholder=f"Choose an event to copy your {self.copied} from", options=options)

    def copy(self, participant: Participant, source_event: Event) -> bool:
        """Copies from the source event, returning False if there was nothing to copy."""
        raise NotImplementedError

    def get_nothing_to_copy_message(self, source_event: Event) -> str:
        """The message for when the source event no longer has anything to copy."""
        raise NotImplementedError

    async def callback(self, interaction: Interaction):
        if await respond_if_cancelled(self.event, interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if self.event.created:
            await interaction.followup.send(content=f"{self.event} has already been created.",
                                            ephemeral=True)
            return
        participant = self.event.get_participant(interaction.user.id)
        if participant is None:
            await interaction.followup.send(content=f"You're no longer a participant of {self.event}.",
                                            ephemeral=True)
            return
        source_event_id = self.values[0]
        source_event_name = self.source_event_names[source_event_id]
        source_event = next((other_event for other_event in client.events if other_event.id == source_event_id), None)
        if source_event is None:
            await interaction.followup.send(content=f"{source_event_name} has ended or been cancelled, so its {self.copied} can't be copied.",
                                            ephemeral=True)
            return
        if not self.copy(participant, source_event):
            await interaction.followup.send(content=self.get_nothing_to_copy_message(source_event),
                                            ephemeral=True)
            return
        logger.info(f'{interaction.user.name} reused {self.copied} from {source_event}')
        await self.event.handle_input_received(exclude=[participant])


class ExistingAvailabilitiesSelect(CopyFromEventSelect):
    """
    Represents a dropdown to allow a user to copy their availability from another event.
    Options show each event's channel and server.
    """

    copied = "availability"

    def __init__(self, event: Event, source_events: list[Event]):
        super().__init__(event, source_events,
                         [f"#{source_event.text_channel.name} in {source_event.guild.name}" for source_event in source_events])

    def copy(self, participant: Participant, source_event: Event) -> bool:
        return self.event.copy_availability(participant, source_event)

    def get_nothing_to_copy_message(self, source_event: Event) -> str:
        return f"You no longer have availability in {source_event}."


class ExistingNotesSelect(CopyFromEventSelect):
    """
    Represents a dropdown to allow a user to copy their note from another event.
    Options show the note in each event.
    """

    copied = "note"

    def __init__(self, event: Event, source_events: list[Event], user_id: int):
        super().__init__(event, source_events,
                         [source_event.find_participant(user_id).note for source_event in source_events])

    def copy(self, participant: Participant, source_event: Event) -> bool:
        return self.event.copy_note(participant, source_event)

    def get_nothing_to_copy_message(self, source_event: Event) -> str:
        return f"You no longer have a note in {source_event}."


class ExistingAvailabilitiesSelectView(View):
    """
    Represents a view to house the existing availability and note dropdowns.
    Each dropdown is only added if it has events to choose from.
    """

    def __init__(self, event: Event, source_events: list[Event], note_source_events: list[Event], user_id: int):
        super().__init__()
        if source_events:
            self.add_item(ExistingAvailabilitiesSelect(event, source_events))
        if note_source_events:
            self.add_item(ExistingNotesSelect(event, note_source_events, user_id))


class ParticipantsSelectView(View):
    """
    Represents a view to house dropdowns of the users and roles to include or exclude from an event.
    Choosing from either dropdown makes the selection, since roles take priority over users.
    Channels with more users or roles than a dropdown can list get a searchable dropdown instead.
    """

    def __init__(self, include_exclude: INCLUDE_EXCLUDE, members: list[Member], roles: list[Role]):
        super().__init__(timeout=300)
        # The ids of the selected users or roles, or None until a selection is made
        self.user_ids: Optional[list[str]] = None
        self.role_ids: Optional[list[str]] = None
        action = 'include' if include_exclude == INCLUDE else 'exclude'
        if len(members) <= 25:
            options = [SelectOption(label=get_limited_text(member.display_name, 100),
                                    value=str(member.id),
                                    description=get_limited_text(member.name, 100))
                       for member in members]
            self.users_select = Select(placeholder=f"Choose the users to {action}", min_values=1, max_values=len(options), options=options)
        else:
            self.users_select = UserSelect(placeholder=f"Choose the users to {action}", min_values=1, max_values=25)
        self.users_select.callback = self.users_select_callback
        self.add_item(self.users_select)
        if not roles:
            return
        if len(roles) <= 25:
            options = [SelectOption(label=get_limited_text(role.name, 100), value=str(role.id)) for role in roles]
            self.roles_select = Select(placeholder=f"Or choose the roles to {action}", min_values=1, max_values=len(options), options=options)
        else:
            self.roles_select = RoleSelect(placeholder=f"Or choose the roles to {action}", min_values=1, max_values=25)
        self.roles_select.callback = self.roles_select_callback
        self.add_item(self.roles_select)

    @staticmethod
    def get_ids(values: list) -> list[str]:
        return [value if isinstance(value, str) else str(value.id) for value in values]

    async def users_select_callback(self, interaction: Interaction):
        await self.finish(interaction, user_ids=self.get_ids(self.users_select.values))

    async def roles_select_callback(self, interaction: Interaction):
        await self.finish(interaction, role_ids=self.get_ids(self.roles_select.values))

    async def finish(self, interaction: Interaction, user_ids: Optional[list[str]] = None, role_ids: Optional[list[str]] = None):
        # Only the first selection counts, so one made in the other dropdown before the message is deleted,
        # or after the view timed out, is ignored. The view stops before awaiting so no other selection can slip in.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.user_ids = user_ids
        self.role_ids = role_ids
        self.stop()
        await interaction.response.defer()
        await interaction.delete_original_response()


async def prompt_for_participants(interaction: Interaction, include_exclude: INCLUDE_EXCLUDE) -> Optional[tuple[Optional[str], Optional[str]]]:
    """
    Sends dropdowns of the channel's members, excluding bots and the command user, and of their roles,
    to choose who to include or exclude.
    Returns the selected (user ids, role ids) as comma separated strings, or None if no selection was made in time.
    """
    members = [member for member in get_text_channel(interaction.channel).members
               if not member.bot and member.id != interaction.user.id]
    if not members:
        return None, None
    roles = {role.id: role for member in members for role in member.roles
             if not role.is_default() and not role.managed}
    roles = sorted(roles.values(), key=lambda role: role.position, reverse=True)
    view = ParticipantsSelectView(include_exclude, members, roles)
    message = await interaction.followup.send(view=view, ephemeral=True, wait=True)
    if await view.wait():
        await message.delete()
        return None
    return (",".join(view.user_ids) if view.user_ids else None,
            ",".join(view.role_ids) if view.role_ids else None)


def is_this_bot(member: Member) -> bool:
    """Indicates whether the member is this bot, which never takes part in events."""
    return client.user is not None and member.id == client.user.id


def get_saved_thread_member_ids(data: dict) -> set[int]:
    """Gets who the bot added to a saved event's thread, missing from data saved before it added people."""
    ids = data.get("thread_member_ids")
    if not isinstance(ids, list):
        return set()
    return {user_id for user_id in ids if isinstance(user_id, int)}


async def fetch_event_message(guild: Guild, text_channel: TextChannel, thread_id: Optional[int], message_id: int) -> Message:
    """
    Fetches one of an event's saved messages from its thread, or from its text channel,
    where messages were sent before they went in the thread.

    Raises
    ------
    NotFound:
        If it's in neither.
    """
    if isinstance(thread_id, int):
        try:
            thread = guild.get_thread(thread_id) or await guild.fetch_channel(thread_id)
            return await thread.fetch_message(message_id)
        except NotFound:
            pass
    return await text_channel.fetch_message(message_id)


def get_text_channel(channel):
    """
    Gets the text channel a command was used in, the thread's channel for commands used in a thread,
    such as an event's thread, since events belong to text channels.
    """
    if isinstance(channel, Thread) and channel.parent is not None:
        return channel.parent
    return channel


def can_see_channel(channel: TextChannel, member: Member) -> bool:
    """
    Indicates whether the member can see the channel.
    Members missing from the member cache aren't in channel.members, so their permissions are checked instead.
    """
    return member in channel.members or channel.permissions_for(member).view_channel


def strip_names(names: list) -> list[str]:
    """Strips a list of names or ids, which may be numbers, and drops the blank ones."""
    names = [(str(name) if isinstance(name, int) else name).strip() for name in names]
    return [name for name in names if name]


def get_participants_from_interaction(event_name: str,
                                      interaction: Interaction,
                                      include_exclude: Optional[INCLUDE_EXCLUDE] = None,
                                      usernames: Optional[str] = None,
                                      roles: Optional[str] or Optional[list[str]] = None) -> list[Participant]:
    """
    Wrapper function for getting participants from a channel of an interaction.
    """
    return get_participants_from_channel(event_name=event_name,
                                         guild=interaction.guild,
                                         channel=get_text_channel(interaction.channel),
                                         user=interaction.user,
                                         include_exclude=include_exclude,
                                         usernames=usernames,
                                         roles=roles)


def get_participants_from_channel(event_name: str,
                                  guild: Guild,
                                  channel: TextChannel,
                                  user: Optional[User] = None,
                                  include_exclude: Optional[INCLUDE_EXCLUDE] = INCLUDE,
                                  usernames: Optional[str] or Optional[list[str | int]] or Optional[int] = None,
                                  roles: Optional[str] or Optional[list[str | int]] or Optional[int] = None):
    """
    Gets participants for an event from a channel using the included guidelines.

    Arguments
    ---------
    event_name: :class:`str`
        The name of the event for logging purposes.
    guild: :class:`Guild`
        The guild that the event is ocurring in.
    channel: :class:`TextChannel`
        The text channel that the event is occurring in.
    user: :class:`Optional[User]` or :class:`Optional[Member]`
        The user that is scheduling the event.
    include_exclude: :class:`Optional[INCLUDE_EXCLUDE]`
        Whether to include or exclude the provided usernames/ids/roles, in any case.
        Default: INCLUDE, also used when None
        REQUIRES usernames or roles.
    usernames: :class:`Optional[str]` or :class:`Optional[list[str | int]]` or :class:`Optional[int]`
        The comma separated usernames or ids, a list of them, or a single id, to include/exclude.
        Blank or empty usernames with INCLUDE add only the scheduler, or everyone when the scheduler
        is a bot or can't see the channel.
        With roles, the usernames are always added and the roles include/exclude everyone else.
        Bots are only added when included by name, never as the scheduler, and never this bot itself.
        A person scheduler is added, but the scheduler isn't otherwise treated differently from anyone else.
    roles: :class:`Optional[str]` or :class:`Optional[list[str | int]]` or :class:`Optional[int]`
        The comma separated role names or ids, a list of them, or a single id, to include/exclude.

    Returns
    -------
    participants: :class:`list[Participant]`
        The list of participants for the event.
    """
    # Json packets may send a lowercase or null include_exclude
    if include_exclude is None:
        include_exclude = INCLUDE
    elif isinstance(include_exclude, str):
        include_exclude = include_exclude.upper()
    if include_exclude not in (INCLUDE, EXCLUDE):
        raise Exception(f'[{event_name}] include_exclude must be {INCLUDE} or {EXCLUDE}, not {include_exclude}')

    participants = []

    def add(member: Member) -> None:
        """Adds the member as a participant unless they already are one."""
        if member.id not in {participant.member.id for participant in participants}:
            participants.append(Participant(member=member))

    # A person scheduling the event takes part in it, but a bot scheduler (e.g. one sending a json packet)
    # doesn't unless it's included by name
    scheduler_added = False
    if user is not None:
        # The user may be missing from the member cache
        member = guild.get_member(user.id) or user
        if not member.bot and can_see_channel(channel, member):
            scheduler_added = True
            add(member)

    # Json packets may send a single id as a number
    if isinstance(roles, int):
        roles = [roles]
    if isinstance(usernames, int):
        usernames = [usernames]

    if type(usernames) is str:
        usernames = usernames.split(',')
    if usernames is not None and type(usernames) is not list:
        raise Exception(f'[{event_name}] Received incompatible usernames variable type: {type(usernames)}')
    if usernames is not None:
        try:
            usernames = strip_names(usernames)
        except Exception as e:
            raise Exception(f'[{event_name}] Failed to parse username(s): {e}')

    # Add users meeting role criteria
    if roles and roles != '':
        try:
            if type(roles) is str:
                roles = roles.split(',')
            role_names = strip_names(roles)
            roles = [utils.find(lambda r: r.name.lower() == role_name.lower() or str(r.id) == role_name, guild.roles) for role_name in role_names]
        except Exception as e:
            raise Exception(f'[{event_name}] Failed to parse role(s): {e}')
        if not role_names:
            raise Exception(f'[{event_name}] No role names were given')
        missing_role_names = [role_name for role_name, role in zip(role_names, roles) if role is None]
        if missing_role_names:
            raise Exception(f'[{event_name}] Role(s) not found: {", ".join(missing_role_names)}')
        # Usernames sent with roles, e.g. the person who started scheduling through another bot, are always added
        if usernames:
            for member in channel.members:
                if not is_this_bot(member) and (member.name in usernames or str(member.id) in usernames):
                    add(member)
        for member in channel.members:
            if member.bot:
                continue
            found_role = any(role in member.roles for role in roles)
            if (include_exclude == INCLUDE) == found_role:
                add(member)
        return participants

    # Add users meeting username criteria
    # Including no one leaves just the scheduler, but a scheduler who isn't a participant
    # (e.g. another bot sending a json packet) gets everyone
    if usernames == [] and include_exclude == INCLUDE and scheduler_added:
        return participants
    if usernames:
        for member in channel.members:
            if is_this_bot(member):
                continue
            named = member.name in usernames or str(member.id) in usernames
            # Bots are only included by name
            if include_exclude == INCLUDE and named:
                add(member)
            elif include_exclude == EXCLUDE and not named and not member.bot:
                add(member)
        return participants

    # Add all users in the channel
    for member in channel.members:
        if not member.bot:
            add(member)
    return participants


async def get_participants_and_scheduler(event_name: str,
                                         guild: Guild,
                                         text_channel: TextChannel,
                                         scheduler_id: Optional[int],
                                         include_exclude: Optional[INCLUDE_EXCLUDE],
                                         usernames,
                                         roles) -> tuple[list[Participant], Optional[Participant]]:
    """
    Gets the participants and scheduler of an event being created or scheduled.

    Arguments
    ---------
    usernames: :class:`Optional[str]` or :class:`Optional[int]` or :class:`Optional[list[str | int]]` or :class:`list[Participant]`
        The usernames or ids to include/exclude, or the participants themselves, e.g. from Schedule Again.
    Other arguments are as in create() and schedule().

    Returns
    -------
    participants, scheduler: :class:`tuple[list[Participant], Optional[Participant]]`
        The participants, and the scheduler, who is only shown on the event if they aren't a participant,
        e.g. a bot sending a json packet. The scheduler is None without one.

    Raises
    ------
    Exception
        No one, or only bots, would be invited, or the usernames or roles are invalid.
    """
    scheduler_user = None
    if scheduler_id:
        try:
            scheduler_user = await find_member(guild, scheduler_id)
        except NotFound:
            pass

    if isinstance(usernames, list) and usernames and all(isinstance(un, Participant) for un in usernames):
        participants = usernames
    elif usernames is None or isinstance(usernames, (str, int)) or \
            (isinstance(usernames, list) and all(isinstance(un, (str, int)) for un in usernames)):
        try:
            participants = get_participants_from_channel(event_name=event_name,
                                                         guild=guild,
                                                         channel=text_channel,
                                                         user=scheduler_user,
                                                         include_exclude=include_exclude,
                                                         usernames=usernames,
                                                         roles=roles)
        except Exception as e:
            logger.error(f"[{event_name}] Error getting participants: {e}")
            raise Exception(f"Failed to generate participants list: {e}")
    else:
        logger.error(f"[{event_name}] Invalid usernames type: {type(usernames)}")
        raise Exception(f"This is a code error, please inform the developer!\nInvalid usernames type: {type(usernames)}")

    if not participants:
        raise Exception("No one was found to invite to the event.")
    if all(participant.is_bot for participant in participants):
        raise Exception("An event needs at least one person, not just bots.")

    scheduler = None
    for participant in participants:
        if scheduler_user is not None and participant.member.id == scheduler_user.id:
            scheduler = participant
    if scheduler is None and scheduler_user is not None:
        scheduler = Participant(member=scheduler_user)
    return participants, scheduler


async def edit_guild_events(event: Event, what: str, get_changes: Callable[[datetime], dict]) -> str:
    """
    Makes an /edit change to each of a created event's guild events, carrying on past ones that can't be changed,
    e.g. one that just ended, so the rest of the edit still happens.

    Arguments
    ---------
    what: :class:`str`
        What's changed, for the note.
    get_changes: :class:`Callable[[datetime], dict]`
        The changes to make to the guild event of a start time.

    Returns
    -------
    note: :class:`str`
        A note for the edit's reply if a guild event couldn't be changed, empty otherwise.
    """
    if not event.created:
        return ""
    failed = False
    for scheduled_event, start_time in zip(list(event.scheduled_events), list(event.current_start_times)):
        try:
            event.remember_guild_event(await scheduled_event.edit(**get_changes(start_time)))
        except Exception as e:
            logger.error(f"[{event}] Error changing the {what} of guild event {scheduled_event.id}: {e}")
            failed = True
    return f"\nThe Discord event couldn't be updated, so it may still show the old {what}." if failed else ""


async def edit_event(event: Event,
                     name: Optional[str] = None,
                     voice_channel: Optional[VoiceChannel] = None,
                     image_url: Optional[str] = None,
                     duration: Optional[int] = None,
                     multi_event: Optional[bool] = None,
                     timeout_days: Optional[int] = None,
                     location: Optional[str] = None,
                     description: Optional[str] = None) -> None:
    validate_event_options(event_name=name, duration=duration, timeout_days=timeout_days, description=description)
    embed = Embed(title=f"{event} Edited",
                  description=f"{event} has been edited.",
                  color=Color.orange())
    # Waits for the event to finish being created, otherwise it would still look uncreated
    # and a duration could be extended past what's allowed. Multi event is left out, since it creates the event itself.
    async with event.create_lock:
        # Name
        if name is not None:
            old_name = event.name
            if old_name == name:
                embed.add_field(name="Name (Unchanged)",
                                value="The new name is the same as the old name",
                                inline=False)
            else:
                # Renamed first, so that the edit changes nothing if the thread can't be
                await event.rename_thread(name, required=True)
                # Restore under the old name before renaming, then re-remove under the new name
                for other_event in client.events:
                    if other_event is not event:
                        other_event.restore_availabilities(event)
                event.name = name
                remove_times_from_availabilities_for_events()
                note = await edit_guild_events(event, "name", lambda start_time: {"name": event.name})
                if event.started:
                    await event.update_voice_channel_status("Event renamed with /edit.")
                embed.add_field(name="Name",
                                value=f"{old_name[:20]} -> {event.get_limited_name(20)}{note}",
                                inline=False)
        # Location: an external location takes priority over a voice channel
        if location is not None or voice_channel is not None:
            old_location = event.location_string
            conflict = event.get_voice_channel_conflict(voice_channel) if event.created and not location else None
            if get_location_key(voice_channel, location) == event.location_key:
                embed.add_field(name="Location (Unchanged)",
                                value=f"Location is already {old_location}",
                                inline=False)
            elif conflict is not None:
                embed.add_field(name="Location (Unchanged)",
                                value=f"{conflict} is in {voice_channel.mention} at the same time",
                                inline=False)
            else:
                event.location = location or None
                event.voice_channel = voice_channel if event.location is None else None
                note = await edit_guild_events(event, "location", lambda start_time: {"entity_type": event.entity_type,
                                                                                       **event.get_location_kwargs(start_time)})
                if event.started:
                    await event.update_voice_channel_status("Event moved with /edit.")
                embed.add_field(name="Location",
                                value=f"{old_location} -> {event.location_string}{note}",
                                inline=False)
        # Description, CLEAR_DESCRIPTION or a blank one removes it
        if description is not None:
            if description.strip().lower() == CLEAR_DESCRIPTION:
                description = ""
            new_description = clean_description(description)
            if new_description == event.description:
                embed.add_field(name="Description (Unchanged)",
                                value="The new description is the same as the old description" if new_description
                                else "The event has no description",
                                inline=False)
            else:
                event.description = new_description
                note = await edit_guild_events(event, "description", lambda start_time: {"description": event.description})
                embed.add_field(name="Description",
                                value=("Removed" if event.description is None else event.description) + note,
                                inline=False)
        # Image URL
        if image_url is not None:
            old_image_url = event.image_url
            if image_url == old_image_url:
                embed.add_field(name="Image (Unchanged)",
                                value=f"image is already {event.image_url}",
                                inline=False)
            else:
                event.image_url = image_url
                # Clears image_url and keeps the old image's file if the image can't be downloaded
                await event.save_image_to_file()
                if event.image_url:
                    note = ""
                    if event.has_image_saved:
                        note = await edit_guild_events(event, "image", lambda start_time: {"image": event.get_image()})
                    embed.add_field(name="Image",
                                    value=f"{old_image_url} -> {event.image_url}{note}",
                                    inline=False)
                else:
                    event.image_url = old_image_url
                    embed.add_field(name="Image (Unchanged)",
                                    value="The new image could not be downloaded",
                                    inline=False)
        # Duration
        if duration is not None:
            old_duration = event.duration
            new_duration = timedelta(minutes=duration)
            note = ""
            blocked = ""
            if event.created and duration != 0 and new_duration > event.scheduled_duration:
                # Extending stops at the end of the common availability and at the next event in the same voice channel
                requested = get_time_str_from_minutes(duration)
                reschedule_tip = "" if event.started else (f" To make the event duration {requested}, you will need to press Reschedule Event, "
                                                           "then set the duration again to find a time that fits it.")
                shared_limit, shared_event_name = event.get_shared_participant_duration_limit()
                availability_limit = event.get_availability_duration_limit()
                channel_limit, limiting_event = event.get_voice_channel_duration_limit()
                # Checked first, so it's reported when a participant's availability ends because of that event
                if shared_limit is not None and new_duration > shared_limit:
                    new_duration = timedelta(minutes=int(shared_limit.total_seconds() // 60))
                    note = (f"\nLimited to {get_time_str_from_minutes(new_duration.total_seconds() // 60)} "
                            f"so it ends before {shared_event_name} starts, which shares participants with it.")
                    when = "right after" if new_duration == event.scheduled_duration else "before"
                    blocked = (f"The duration cannot be extended because {shared_event_name}, which shares participants "
                               f"with this event, starts {when} it ends")
                if availability_limit is not None and new_duration > availability_limit:
                    new_duration = timedelta(minutes=int(availability_limit.total_seconds() // 60))
                    note = (f"\nLimited to {get_time_str_from_minutes(new_duration.total_seconds() // 60)} because "
                            f"{requested} is longer than the participants' common availability.{reschedule_tip}")
                    when = "when" if new_duration == event.scheduled_duration else "before"
                    blocked = (f"The duration cannot be extended because the participants' common availability "
                               f"ends {when} this event ends.{reschedule_tip}")
                if channel_limit is not None and new_duration > channel_limit:
                    new_duration = timedelta(minutes=int(channel_limit.total_seconds() // 60))
                    note = (f"\nLimited to {get_time_str_from_minutes(new_duration.total_seconds() // 60)} "
                            f"so it ends before {limiting_event} starts in the same voice channel.")
                    when = "right after" if new_duration == event.scheduled_duration else "before"
                    blocked = (f"The duration cannot be extended because {limiting_event} "
                               f"starts {when} this event ends in the same voice channel")
            if blocked and new_duration <= event.scheduled_duration:
                embed.add_field(name="Duration (Unchanged)",
                                value=blocked,
                                inline=False)
            elif old_duration == new_duration:
                embed.add_field(name="Duration (Unchanged)",
                                value="The new duration is the same as the old duration",
                                inline=False)
            elif event.created and duration == 0:
                embed.add_field(name="Duration (Unchanged)",
                                value="The duration of a created event cannot be made automatic",
                                inline=False)
            else:
                event.duration = new_duration
                if event.created:
                    failed = False
                    for scheduled_event, start_time in zip(event.scheduled_events, event.current_start_times):
                        # Discord can't end a guild event in the past, the bot ends it instead
                        if start_time + event.scheduled_duration <= now():
                            continue
                        try:
                            await scheduled_event.edit(end_time=start_time + event.scheduled_duration)
                        except Exception as e:
                            logger.error(f"[{event}] Error changing guild event end time: {e}")
                            failed = True
                    if failed:
                        note += "\nThe Discord event couldn't be updated, so it may still show the old end time."
                if event.started and now() >= event.current_start_time + event.scheduled_duration:
                    if event.is_external:
                        note += "\nIt has already run longer than that, so it will end now."
                    else:
                        note += "\nIt has already run longer than that, so it will end once everyone leaves the voice channel."
                remove_times_from_availabilities_for_events()
                embed.add_field(name="Duration",
                                value=f"{get_time_str_from_minutes(old_duration.total_seconds() // 60)}"
                                f" -> {get_time_str_from_minutes(event.duration.total_seconds() // 60)}{note}",
                                inline=False)
    # Multi event
    if multi_event is not None:
        if event.started:
            embed.add_field(name="Multi Event (Unchanged)",
                            value="Multi Event cannot be changed after starting the event",
                            inline=False)
        elif event.created and event.multi_event and not multi_event:
            embed.add_field(name="Multi Event (Unchanged)",
                            value="Multi Event cannot be turned off after creating the event",
                            inline=False)
        else:
            old_multi_event = event.multi_event
            event.multi_event = multi_event
            if old_multi_event == event.multi_event:
                embed.add_field(name="Multi Event (Unchanged)",
                                value=f"Multi Event already {event.multi_event}",
                                inline=False)
            else:
                embed.add_field(name="Multi Event",
                                value=f"{old_multi_event} -> {event.multi_event}",
                                inline=False)
                if event.multi_event and event.created:
                    await event.reschedule()
                    await event.create_if_possible()

    # Timeout
    if timeout_days is not None:
        timeout_minutes = int(timedelta(days=timeout_days).total_seconds() // 60)
        old_timeout_minutes = event.timeout_minutes
        if old_timeout_minutes == timeout_minutes:
            embed.add_field(name="Timeout (Unchanged)",
                            value="The new timeout is the same as the old timeout",
                            inline=False)
        else:
            event.timeout_at = now() + timedelta(days=timeout_days)
            embed.add_field(name="Timeout",
                            value=f"{get_time_str_from_minutes(old_timeout_minutes)}"
                            f" -> {get_time_str_from_minutes(timeout_minutes)}",
                            inline=False)

    if event.image_url:
        embed.set_thumbnail(url=event.image_url)
    return embed


@client.event
async def on_ready():
    await client.change_presence(activity=Activity(type=ActivityType.watching, state="Loading", name="a loading screen"), status=Status.offline)
    logger.info('Connected to Discord')
    # Discord reconnecting during loading calls this again, which waits for the loading to finish
    # instead of starting the update loop on part of the events
    async with startup_lock:
        await client.retrieve_events()
        if not client.server_is_running:
            await client.start_server()
        if not update.is_running():
            update.start()
    logger.info('Ready!')
    await client.change_presence(activity=Activity(type=ActivityType.watching, state="Online", name="for event scheduling commands"), status=Status.online)


@client.event
async def on_guild_remove(guild: Guild):
    # The guild was deleted or the bot was removed from it
    for event in client.events.copy():
        if event.guild.id == guild.id:
            try:
                await event.discard(reason="The bot is no longer in its server.")
            except Exception as e:
                logger.exception(f"[{event}] Error cancelling event of removed guild: {e}")
    for after_buttons in client.schedule_again_events.copy():
        if after_buttons.event.guild.id == guild.id:
            client.schedule_again_events.remove(after_buttons)
            logger.info(f"[{after_buttons.event}] Forgot schedule again buttons of removed guild")
    prune_users()
    announcer_lib.forget_guild(guild.id)
    stage_notification_guilds.discard(guild.id)


@client.event
async def on_raw_member_remove(payload):
    # A member left, was kicked, or was banned from a guild
    prune_users([payload.user.id])


@client.event
async def on_guild_channel_delete(channel):
    announcer_lib.set_channel_engine(channel.guild.id, channel.id, None)
    for event in client.events.copy():
        if event.guild.id != channel.guild.id:
            continue
        try:
            if event.text_channel.id == channel.id:
                await event.discard(reason="Its text channel was deleted.")
            elif event.voice_channel is not None and event.voice_channel.id == channel.id:
                await event.handle_voice_channel_deleted()
        except Exception as e:
            logger.exception(f"[{event}] Error handling deleted channel: {e}")
    for after_buttons in client.schedule_again_events.copy():
        if after_buttons.event.text_channel.id == channel.id:
            client.schedule_again_events.remove(after_buttons)
            logger.info(f"[{after_buttons.event}] Forgot schedule again buttons of deleted text channel")


@client.event
async def on_scheduled_event_update(before: ScheduledEvent, after: ScheduledEvent):
    # The bot manages its events' guild events, so changes made to them in Discord are undone
    for event in client.events:
        if any(scheduled_event.id == after.id for scheduled_event in event.scheduled_events):
            event.queue_guild_event_restore(after.id)
            return


@client.event
async def on_scheduled_event_user_add(guild_event: ScheduledEvent, user: User):
    # Marking a bot event's guild event as interested joins the event, for those who can see its channels
    for event in client.events:
        if any(scheduled_event.id == guild_event.id for scheduled_event in event.scheduled_events):
            event.interested_user_ids.add(user.id)
            await event.add_interested_user(user)
            return


@client.event
async def on_scheduled_event_user_remove(guild_event: ScheduledEvent, user: User):
    # Unmarking a bot event's guild event as interested unsubscribes from the event,
    # unless the guild event is over or being deleted, which Discord may report as everyone's interest going
    if not is_open_guild_event(guild_event):
        return
    for event in client.events:
        if guild_event.id in event.bot_deleted_guild_event_ids:
            return
        if any(scheduled_event.id == guild_event.id for scheduled_event in event.scheduled_events):
            await event.unsubscribe_uninterested_user(user, guild_event.id)
            return


@client.event
async def on_raw_thread_delete(payload):
    # A deleted event thread takes the event's messages with it, so they're sent again in a new thread
    for event in client.events:
        if event.thread_id == payload.thread_id:
            logger.info(f"[{event}] Its thread was deleted")
            event.forget_messages_in(payload.thread_id)
            event.thread_id = None
            await event.update_messages()
            break
    for after_buttons in client.schedule_again_events.copy():
        if after_buttons.message is not None and after_buttons.message.channel.id == payload.thread_id:
            client.schedule_again_events.remove(after_buttons)
            logger.info(f"[{after_buttons.event}] Forgot schedule again buttons of deleted thread")


@client.event
async def on_scheduled_event_delete(guild_event: ScheduledEvent):
    # The bot manages its events' guild events, so ones deleted in Discord are recreated
    for event in client.events:
        # Deleted by the bot, which usually stops tracking it before Discord says it's gone
        if guild_event.id in event.bot_deleted_guild_event_ids:
            event.bot_deleted_guild_event_ids.discard(guild_event.id)
            return
        if any(scheduled_event.id == guild_event.id for scheduled_event in event.scheduled_events):
            event.queue_guild_event_recreate(guild_event.id)
            return


@client.event
async def on_message(message: Message):
    # Owner commands are only accepted in DMs
    if message.guild is not None or message.author.id != OWNER_ID:
        return

    # Owner requests to see all events
    if message.author.id == OWNER_ID and 'scheduler: events' in message.content:
        logger.info(f"User {message.author.name} listed all events")
        embed = Embed(title="All events", color=Color.blue())
        for event in client.events:
            eventStatus = event.scheduling_status
            embed.add_field(name=event.get_limited_name(25), value=eventStatus, inline=True)
        await message.channel.send(embed=embed, reference=message)

    # Owner toggles debug
    if message.author.id == OWNER_ID and 'scheduler: debug' in message.content:
        if logger.isEnabledFor(logging.DEBUG):
            logger.setLevel(logging.INFO)
            await message.channel.send(content="Debugging disabled.", reference=message)
        else:
            logger.setLevel(logging.DEBUG)
            await message.channel.send(content="Debugging enabled.", reference=message)


@client.tree.command(name='create', description='Create an event.')
@app_commands.describe(event_name='Name for the event.')
@app_commands.describe(location='Voice channel for the event, or type a location such as an address.')
@app_commands.describe(start_time='Start time (in Eastern Time or ISO format) for the event.')
@app_commands.describe(description='Description for the Discord event.')
@app_commands.describe(image_url='URL to an image for the event.')
@app_commands.describe(include_exclude='Just you, for others to join with Interested, or choose users or roles to include/exclude.')
@app_commands.describe(duration=f'Event duration in minutes ({DEFAULT_EVENT_DURATION} minutes default).')
@app_commands.choices(include_exclude=PARTICIPANT_CHOICES)
async def create_command(interaction: Interaction,
                         event_name: EventName,
                         location: Location,
                         start_time: str,
                         description: Optional[Description] = None,
                         image_url: Optional[str] = None,
                         include_exclude: Optional[str] = None,
                         duration: Optional[CreateDuration] = DEFAULT_EVENT_DURATION):
    await interaction.response.defer(ephemeral=True)
    logger.info(f"[{event_name}] Received event creation request from {interaction.user.name}")
    try:
        voice_channel, location = resolve_location(interaction.guild, location)
        users, roles = None, None
        if include_exclude == JUST_ME:
            # Including no one leaves just the user
            include_exclude, users = INCLUDE, ""
        elif include_exclude:
            selection = await prompt_for_participants(interaction, include_exclude)
            if selection is None:
                await interaction.followup.send(content=f"No users or roles were chosen in time, so {event_name} wasn't created.",
                                                ephemeral=True)
                return
            users, roles = selection
        participants = get_participants_from_interaction(event_name=event_name,
                                                         interaction=interaction,
                                                         include_exclude=include_exclude or INCLUDE,
                                                         usernames=users,
                                                         roles=roles)
        await create(event_name=event_name,
                     guild=interaction.guild,
                     text_channel=get_text_channel(interaction.channel),
                     voice_channel=voice_channel,
                     location=location,
                     start_time=start_time,
                     scheduler_id=interaction.user.id,
                     image_url=image_url,
                     description=description,
                     include_exclude=include_exclude or INCLUDE,
                     usernames=participants,
                     roles=roles,
                     duration=duration)
    except Exception as e:
        await interaction.followup.send(content=f"Error creating event: {e}",
                                        ephemeral=True)
        return
    followup = await interaction.followup.send(content=f"Created event {event_name}.",
                                               silent=True,
                                               ephemeral=True)
    await followup.delete(delay=3)


create_command.autocomplete('location')(location_autocomplete)


async def create(event_name: str,
                 guild: Guild,
                 text_channel: TextChannel,
                 voice_channel: Optional[VoiceChannel],
                 start_time: datetime or str,
                 scheduler_id: Optional[int] = None,
                 image_url: Optional[str] = None,
                 description: Optional[str] = None,
                 include_exclude: Optional[INCLUDE_EXCLUDE] = INCLUDE,
                 usernames: Optional[str] or Optional[list[str]] or Optional[list[int]] or Optional[list[Participant]] = None,
                 roles: Optional[str] or Optional[list[str]] = None,
                 duration: Optional[int] = DEFAULT_EVENT_DURATION,
                 multi_event: Optional[bool] = False,
                 location: Optional[str] = None,
                 thread_id: Optional[int] = None,
                 thread_member_ids: Optional[set[int]] = None,
                 image_path: Optional[str] = None):
    """
    Creates an event with a specified start time.

    Arguments
    ---------
    event_name: :class:`str`
        The name of the event.
    guild: :class:`Guild`
        The guild that the event is occurring in.
    text_channel: :class:`TextChannel`
        The text channel that the event sends messages in.
    voice_channel: :class:`Optional[VoiceChannel]`
        The voice channel that the event occurs in.
        Default: the guild's first voice channel, unless a location is provided.
    start_time: :class:`datetime` or :class:`str`
        The start time for the event.
    scheduler_id: :class:`Optional[int]`
        The ID of the member who scheduled the event. Optional, e.g. for a bot scheduling events
        that nobody in particular asked for. A scheduler who can't see the text channel isn't invited.
    image_url: :class:`Optional[str]`
        The URL for the image.
    description: :class:`Optional[str]`
        The description for the Discord event, left out if blank.
    include_exclude: :class:`Optional[INCLUDE_EXCLUDE]`
        Whether to include or exclude the usernames/ids/roles.
        Default: INCLUDE
        REQUIRES usernames or roles.
    usernames: :class:`Optional[str]`
        Comma separated list of usernames or ids to include/exclude.
    roles: :class:`Optional[str]` or :class:`Optional[list[str]]`
        Comma separated list of role names or ids, or a list of them, to include/exclude.
    duration: :class:`Optional[int]`
        The duration of the event in minutes.
        Default: 30
    multi_event: :class:`Optional[bool]`
        Whether or not the event is a multi event.
        Default: False
    location: :class:`Optional[str]`
        An external location (e.g. a physical address) to use instead of a voice channel.
    thread_id: :class:`Optional[int]`
        A thread to send the event's messages in, such as the one of the event it's scheduled again from.
    thread_member_ids: :class:`Optional[set[int]]`
        Who the bot already added to that thread.
    image_path: :class:`Optional[str]`
        An already saved copy of the image to use instead of downloading it.

    Returns
    -------
    event: :class:`Event`
        The event object created for scheduling.

    Exceptions
    -----------
    Exception: :class:`Exception`
        A string message describing the error.
     """
    validate_event_options(event_name=event_name, duration=duration, min_duration=1, description=description)
    # Location
    if location is None and voice_channel is None and not get_voice_channels(guild):
        logger.info(f"[{event_name}] Scheduling cancelled due to no location and no voice channel in guild")
        raise Exception("The server must have at least one voice or stage channel to schedule an event without a location.")

    # Event name
    if event_name in [event.name for event in client.events]:
        raise Exception(f"Sorry, I already have an event called \"{event_name}\". Please choose a different name.")

    # Start time
    if isinstance(start_time, datetime):
        start_time_obj = start_time
        if start_time_obj <= now():
            raise Exception("Start time must be in the future.")
    elif isinstance(start_time, str):
        try:
            start_time_obj = parse_start_time(start_time)
        except Exception as e:
            raise Exception(f"Error while creating event: {e}")
    else:
        raise Exception(f"This is a code error, please inform the developer!\nInvalid start_time type: {type(start_time)}")

    participants, scheduler = await get_participants_and_scheduler(event_name=event_name,
                                                                   guild=guild,
                                                                   text_channel=text_channel,
                                                                   scheduler_id=scheduler_id,
                                                                   include_exclude=include_exclude,
                                                                   usernames=usernames,
                                                                   roles=roles)
    # Created events don't collect availability
    for participant in participants:
        participant.answered = True

    # Image URL
    if image_url == "":
        image_url = None

    # Check event won't overlap with another event in the same voice channel
    # or another event with a shared participant
    for other_event in client.events:
        if not other_event.created:
            continue
        for other_participant in other_event.participants:
            for participant in participants:
                if other_participant.member.id == participant.member.id:
                    participant.remove_availability_for_event(event_name=other_event.name,
                                                              event_timeblocks=other_event.timeblocks)
                    break
            else:
                continue
            break
    duration = timedelta(minutes=duration)
    start_times = [start_time_obj]
    # Without a location or voice channel, the event falls back to the first voice channel
    if location is None and voice_channel is None:
        voice_channel = get_voice_channels(guild)[0]
    location_key = get_location_key(voice_channel, location)
    for start_time in start_times:
        timeblock = TimeBlock(start_time=start_time, end_time=start_time + duration)
        for other_event in client.events:
            if not other_event.created:
                continue
            for other_start_time in other_event.current_start_times:
                other_timeblock = TimeBlock(start_time=other_start_time,
                                            end_time=other_start_time + other_event.duration)
                # Events at the same external location can overlap
                if location is None and other_event.location_key == location_key:
                    if timeblock.overlaps_with(other_timeblock):
                        content = f"**Specified time overlaps with** ***{other_event}*** **in the same voice channel.**"
                        raise Exception(content)
                for other_participant in other_event.participants:
                    if other_participant.member.id in [participant.member.id for participant in participants]:
                        for other_participant_removed_time in other_participant.removed_times:
                            if timeblock.overlaps_with(other_participant_removed_time):
                                content = f"**Specified time overlaps with an event that** ***{other_participant}*** **is in.**"
                                raise Exception(content)

    # Make event
    event = Event(name=event_name,
                  voice_channel=voice_channel,
                  location=location,
                  scheduler=scheduler,
                  participants=participants,
                  guild=guild,
                  text_channel=text_channel,
                  image_url=image_url,
                  description=description,
                  duration=duration,
                  start_times=start_times,
                  thread_id=thread_id,
                  thread_member_ids=thread_member_ids)
    if image_path is not None:
        event.copy_image_file(image_path)
    await event.make_scheduled_events()
    availability_states = get_availability_states()
    client.events.append(event)

    remove_times_from_availabilities_for_events()
    await event.update_event_buttons_message()
    await update_changed_availability_messages(availability_states)
    return event


@client.tree.command(name='schedule', description='Schedule an event.')
@app_commands.describe(event_name='Name for the event.')
@app_commands.describe(location='Voice channel for the event, or type a location such as an address.')
@app_commands.describe(description='Description for the Discord event.')
@app_commands.describe(image_url="URL to an image for the event.")
@app_commands.describe(include_exclude='Just you, for others to join with Interested, or choose users or roles to include/exclude.')
@app_commands.describe(duration='Event duration in minutes (0 minutes default, duration calculated based on participant availability).')
@app_commands.describe(multi_event='Create an event on each date that everyone is available.')
@app_commands.describe(timeout=f'Number of days that the event should wait for responses ({DEFAULT_EVENT_TIMEOUT_DAYS} days default).')
@app_commands.choices(include_exclude=PARTICIPANT_CHOICES)
async def schedule_command(interaction: Interaction,
                           event_name: EventName,
                           location: Location,
                           description: Optional[Description] = None,
                           image_url: Optional[str] = None,
                           include_exclude: Optional[str] = None,
                           duration: Optional[Duration] = 0,
                           multi_event: Optional[bool] = False,
                           timeout: Optional[TimeoutDays] = DEFAULT_EVENT_TIMEOUT_DAYS):
    await interaction.response.defer(ephemeral=True)
    logger.info(f'[{event_name}] Received event schedule request from {interaction.user.name}')
    try:
        voice_channel, location = resolve_location(interaction.guild, location)
        users, roles = None, None
        if include_exclude == JUST_ME:
            # Including no one leaves just the user
            include_exclude, users = INCLUDE, ""
        elif include_exclude:
            selection = await prompt_for_participants(interaction, include_exclude)
            if selection is None:
                await interaction.followup.send(content=f"No users or roles were chosen in time, so scheduling wasn't started for {event_name}.",
                                                ephemeral=True)
                return
            users, roles = selection
        await schedule(event_name=event_name,
                       guild=interaction.guild,
                       text_channel=get_text_channel(interaction.channel),
                       voice_channel=voice_channel,
                       location=location,
                       scheduler_id=interaction.user.id,
                       image_url=image_url,
                       description=description,
                       include_exclude=include_exclude or INCLUDE,
                       usernames=users,
                       roles=roles,
                       duration=duration,
                       multi_event=multi_event,
                       timeout_days=timeout)
        followup = await interaction.followup.send(content=f"Scheduling started for {event_name}.",
                                                   silent=True,
                                                   ephemeral=True)
        await followup.delete()
    except Exception as e:
        content = f"[{event_name}] Failed to schedule event: {e}"
        logger.error(content)
        await interaction.followup.send(content=content, ephemeral=True)


schedule_command.autocomplete('location')(location_autocomplete)


async def schedule(event_name: str,
                   guild: Guild,
                   text_channel: TextChannel,
                   voice_channel: Optional[VoiceChannel],
                   scheduler_id: Optional[int] = None,
                   image_url: Optional[str] = None,
                   description: Optional[str] = None,
                   include_exclude: Optional[INCLUDE_EXCLUDE] = INCLUDE,
                   usernames: Optional[str] = None,
                   roles: Optional[str] or Optional[list[str]] = None,
                   duration: Optional[int] = 0,
                   multi_event: Optional[bool] = False,
                   timeout_days: Optional[int] = DEFAULT_EVENT_TIMEOUT_DAYS,
                   location: Optional[str] = None,
                   thread_id: Optional[int] = None,
                   thread_member_ids: Optional[set[int]] = None,
                   image_path: Optional[str] = None):
    """
    Starts the scheduling of an event.

    Arguments
    ---------
    event_name: :class:`str`
        The name of the event.
    guild: :class:`Guild`
        The guild that the event is occurring in.
    text_channel: :class:`TextChannel`
        The text channel that the event sends messages in.
    voice_channel: :class:`Optional[VoiceChannel]`
        The voice channel that the event occurs in.
        Default: the guild's first voice channel, unless a location is provided.
    scheduler_id: :class:`Optional[int]`
        The ID of the member who scheduled the event. Optional, e.g. for a bot scheduling events
        that nobody in particular asked for. A scheduler who can't see the text channel isn't invited.
    image_url: :class:`Optional[str]`
        The URL for the image.
    description: :class:`Optional[str]`
        The description for the Discord event, left out if blank.
    include_exclude: :class:`Optional[INCLUDE_EXCLUDE]`
        Whether to include or exclude the usernames/ids/roles.
        Default: INCLUDE
        REQUIRES usernames or roles.
    usernames: :class:`Optional[str]` or :class:`Optional[list[str]]` or :class:`Optional[list[int]]` or :class:`Optional[list[Participant]]`
        Comma separated list of usernames or ids to include/exclude.
    roles: :class:`Optional[str]` or :class:`Optional[list[str]]`
        Comma separated list of role names or ids, or a list of them, to include/exclude.
    duration: :class:`Optional[int]`
        The duration of the event in minutes.
        Default: 0
    multi_event: :class:`Optional[bool]`
        Whether or not the event is a multi event.
        Default: False
    timeout_days: :class:'Optional[int]'
        The number of days to make the event's timeout.
        Default: DEFAULT_EVENT_TIMEOUT_DAYS
    location: :class:`Optional[str]`
        An external location (e.g. a physical address) to use instead of a voice channel.
    thread_id: :class:`Optional[int]`
        A thread to send the event's messages in, such as the one of the event it's scheduled again from.
    thread_member_ids: :class:`Optional[set[int]]`
        Who the bot already added to that thread.
    image_path: :class:`Optional[str]`
        An already saved copy of the image to use instead of downloading it.

    Returns
    -------
    event: :class:`Event`
        The event object created for scheduling.

    Exceptions
    -----------
    Exception: :class:`Exception`
        A string message describing the error.
    """
    validate_event_options(event_name=event_name, duration=duration, timeout_days=timeout_days, description=description)
    # Location
    if location is None and voice_channel is None and not get_voice_channels(guild):
        logger.info(f"[{event_name}] Scheduling cancelled due to no location and no voice channel in guild")
        raise Exception("The server must have at least one voice or stage channel to schedule an event without a location.")

    # Event name
    if event_name in [event.name for event in client.events]:
        logger.info(f"[{event_name}] Scheduling cancelled due to existing name")
        raise Exception(f"Sorry, I already have an event called {event_name}. Please choose a different name.")

    participants, scheduler = await get_participants_and_scheduler(event_name=event_name,
                                                                   guild=guild,
                                                                   text_channel=text_channel,
                                                                   scheduler_id=scheduler_id,
                                                                   include_exclude=include_exclude,
                                                                   usernames=usernames,
                                                                   roles=roles)

    # Image URL
    if image_url == "":
        image_url = None

    # Timeout
    timeout_at = now() + timedelta(days=timeout_days)

    # Make event object
    duration = timedelta(minutes=duration)
    event = Event(name=event_name,
                  voice_channel=voice_channel,
                  location=location,
                  scheduler=scheduler,
                  participants=participants,
                  guild=guild,
                  text_channel=text_channel,
                  image_url=image_url,
                  description=description,
                  duration=duration,
                  multi_event=multi_event,
                  timeout_at=timeout_at,
                  thread_id=thread_id,
                  thread_member_ids=thread_member_ids)
    if image_path is not None:
        event.copy_image_file(image_path)
    # Downloaded now, since Discord's image links can expire before everyone has answered
    if not event.has_image_saved:
        await event.save_image_to_file()
    # Kept if the download failed, so that it's tried again when the event is created
    event.image_url = image_url
    # Another event with the name may have been added during the download
    if event_name in [other_event.name for other_event in client.events]:
        event.delete_image_file()
        logger.info(f"[{event_name}] Scheduling cancelled due to existing name")
        raise Exception(f"Sorry, I already have an event called {event_name}. Please choose a different name.")
    availability_states = get_availability_states()
    client.events.append(event)

    remove_times_from_availabilities_for_events()
    await event.update_messages()
    await update_changed_availability_messages(availability_states)
    return event


@client.tree.command(name='edit', description='Edit an existing event.')
@app_commands.describe(name='Name for the event.')
@app_commands.describe(location='Voice channel for the event, or type a location such as an address.')
@app_commands.describe(description=f'Description for the Discord event. Enter "{CLEAR_DESCRIPTION}" to remove it.')
@app_commands.describe(image_url='URL to an image for the event.')
@app_commands.describe(duration='Event duration in minutes (0 minutes default, duration calculated based on participant availability).')
@app_commands.describe(multi_event='Create an event on each date that everyone is available.')
@app_commands.describe(timeout=f'Number of days that the event should wait for responses ({DEFAULT_EVENT_TIMEOUT_DAYS} days default).')
async def edit_command(interaction: Interaction,
                       name: Optional[EventName] = None,
                       location: Optional[Location] = None,
                       description: Optional[Description] = None,
                       image_url: Optional[str] = None,
                       duration: Optional[Duration] = None,
                       multi_event: Optional[bool] = None,
                       timeout: Optional[TimeoutDays] = None):
    try:
        voice_channel, location = resolve_location(interaction.guild, location)
    except Exception as e:
        await interaction.response.send_message(content=f"Error editing event: {e}", ephemeral=True)
        return
    # Only the events of the channel it's used in
    events = [event for event in client.events if event.text_channel == get_text_channel(interaction.channel)]
    if not events:
        await interaction.response.send_message(content="**No events were found in this channel.**",
                                                ephemeral=True)
        return

    async def edit(interaction: Interaction, event: Event) -> None:
        # Like the event's buttons, only participants can edit it
        if await respond_if_refused(event, interaction, "/edit", verb="use"):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        availability_states = get_availability_states()
        try:
            embed = await edit_event(event=event,
                                     name=name,
                                     voice_channel=voice_channel,
                                     location=location,
                                     description=description,
                                     image_url=image_url,
                                     duration=duration,
                                     multi_event=multi_event,
                                     timeout_days=timeout)
        except Exception as e:
            # Answer anyway, so the command doesn't wait forever
            logger.exception(f"[{event}] Error editing event: {e}")
            await interaction.followup.send(content=f"Error editing event: {e}", ephemeral=True)
            return
        if interaction.user.avatar:
            embed.set_footer(text=f"Edited by {interaction.user}", icon_url=interaction.user.avatar.url)
        else:
            embed.set_footer(text=f"Edited by {interaction.user}")
        remove_times_from_availabilities_for_events()
        await event.update_messages()
        await update_changed_availability_messages(availability_states, exclude=event)
        await interaction.followup.send(embed=embed)

    # Only one event in this text channel/guild, edit it
    if len(events) == 1:
        await edit(interaction, events[0])
    # Multiple events in text channel/guild, select one to edit from a dropdown
    else:
        options = [SelectOption(label=event.get_limited_name(25), value=event.get_limited_name(25)) for event in events]
        select = Select(placeholder="Select an event to edit", options=options)

        async def select_callback(interaction: Interaction):
            for event in events:
                if event.get_limited_name(25) == select.values[0]:
                    await edit(interaction, event)
                    return

        select.callback = select_callback
        view = View()
        view.add_item(select)
        await interaction.response.send_message(view=view, ephemeral=True)


edit_command.autocomplete('location')(location_autocomplete)


async def unpin_legacy_message(message: Message) -> None:
    """Unpins a message that an older version of the bot pinned, since events now have discussion threads instead."""
    if not getattr(message, "pinned", False):
        return
    try:
        await message.unpin()
    except Exception as e:
        logger.warning(f"Failed to unpin message {message.id}: {e}")


def is_open_guild_event(guild_event: ScheduledEvent) -> bool:
    """
    Indicates whether a guild event is scheduled or happening, rather than over.
    The bot ends its guild events rather than deleting them, and the guild's copies of ended ones may linger.
    """
    return guild_event.status in (EventStatus.scheduled, EventStatus.active)


def get_managed_guild_event_ids() -> set[int]:
    """The IDs of the guild events that the bot's events manage."""
    return {scheduled_event.id for event in client.events for scheduled_event in event.scheduled_events}


def get_guild_event_label(guild_event: ScheduledEvent) -> str:
    """A guild event's name and start time in plain text, for an autocomplete suggestion."""
    start = to_local(guild_event.start_time.astimezone()).strftime(" (%a %m/%d %H:%M ET)")
    return get_limited_text(guild_event.name, 100 - len(start)) + start


async def attach_autocomplete(interaction: Interaction, current: str) -> list[app_commands.Choice[str]]:
    """
    Suggests the guild's events that the bot isn't managing yet, soonest first.
    """
    current = current.strip().casefold()
    managed_ids = get_managed_guild_event_ids()
    guild_events = sorted((guild_event for guild_event in interaction.guild.scheduled_events
                           if is_open_guild_event(guild_event)
                           and guild_event.id not in managed_ids and current in guild_event.name.casefold()),
                          key=lambda guild_event: guild_event.start_time)
    return [app_commands.Choice(name=get_guild_event_label(guild_event), value=str(guild_event.id))
            for guild_event in guild_events[:25]]


def get_guild_event_duration(guild_event: ScheduledEvent) -> timedelta:
    """
    Gets a guild event's length from its end time, rounded to whole minutes and kept within the allowed durations.
    Guild events without an end time, which is optional for channel events, get the default duration.
    """
    if guild_event.end_time is None:
        return timedelta(minutes=DEFAULT_EVENT_DURATION)
    minutes = round((guild_event.end_time - guild_event.start_time).total_seconds() / 60)
    return timedelta(minutes=min(max(minutes, 1), MAX_EVENT_DURATION))


def get_attach_target(guild_event: ScheduledEvent) -> Optional[Event]:
    """Gets the bot's event with the guild event's name and location, which attaching it adds it to, if there is one."""
    location_key = get_location_key(*get_guild_event_location(guild_event))
    return next((event for event in client.events
                 if event.name == guild_event.name and event.location_key == location_key), None)


async def attach_guild_event(interaction: Interaction, guild_event: ScheduledEvent) -> Event:
    """
    Has the bot manage a guild event, and every other unmanaged guild event with the same name and location
    as occurrences of it. Joins a bot event with that name and location if there is one, and otherwise makes one,
    with everyone who can see the text channel as participants.
    """
    guild = interaction.guild
    location_key = get_location_key(*get_guild_event_location(guild_event))
    event = get_attach_target(guild_event)
    if event is None:
        participants = get_participants_from_interaction(event_name=guild_event.name, interaction=interaction)
        scheduler = None
        for participant in participants:
            participant.answered = True
            if participant.member.id == interaction.user.id:
                scheduler = participant
        voice_channel, location = get_guild_event_location(guild_event)
        # Start times are filled in from the matching guild events below
        event = Event(name=guild_event.name,
                      duration=get_guild_event_duration(guild_event),
                      voice_channel=voice_channel,
                      location=location,
                      guild=guild,
                      text_channel=get_text_channel(interaction.channel),
                      image_url=guild_event.cover_image.url if guild_event.cover_image is not None else None,
                      description=getattr(guild_event, "description", None),
                      scheduler=scheduler,
                      participants=participants,
                      created=True)
        await event.save_image_to_file()
        client.events.append(event)
    else:
        event.created = True
        # Its thread belongs to the old channel, so a new one is started in this one
        if event.text_channel.id != get_text_channel(interaction.channel).id:
            await event.archive_thread()
            event.thread_id = None
        event.text_channel = get_text_channel(interaction.channel)

    # Keep start_times index-aligned with scheduled_events. Start times past the guild events
    # haven't been created yet, and are dropped if one of the attached guild events is at that time.
    managed_ids = get_managed_guild_event_ids()
    linked = list(zip(event.start_times, event.scheduled_events))
    pending_times = event.start_times[len(event.scheduled_events):]
    new_guild_events = [it_guild_event for it_guild_event in guild.scheduled_events
                        if is_open_guild_event(it_guild_event)
                        and it_guild_event.id not in managed_ids
                        and it_guild_event.name == guild_event.name
                        and get_location_key(*get_guild_event_location(it_guild_event)) == location_key]
    for new_guild_event in new_guild_events:
        linked.append((new_guild_event.start_time.astimezone(), new_guild_event))
        event.remember_guild_event(new_guild_event)
        if new_guild_event.cover_image is None and event.has_image_saved:
            event.remember_guild_event(await new_guild_event.edit(image=event.get_image()))
    linked.sort(key=lambda pair: pair[0])
    linked_times = [start_time for start_time, _ in linked]
    event.start_times = linked_times + [start_time for start_time in pending_times if start_time not in linked_times]
    event.scheduled_events = [scheduled_event for _, scheduled_event in linked]
    logger.info(f"[{event}] {interaction.user.name} attached {len(new_guild_events)} guild event(s)")
    # People already interested in the attached guild events
    await event.add_interested_users()

    availability_states = get_availability_states()
    remove_times_from_availabilities_for_events()
    await event.update_messages()
    await update_changed_availability_messages(availability_states, exclude=event)
    return event


@client.tree.command(name='attach', description='Have the bot manage a Discord event created outside of it.')
@app_commands.describe(event="The Discord event to manage. Suggestions list the server's events the bot isn't managing yet.")
@app_commands.autocomplete(event=attach_autocomplete)
async def attach_command(interaction: Interaction, event: str):
    logger.info(f'Received attach command request from {interaction.user.name}')
    guild_event = interaction.guild.get_scheduled_event(int(event)) if event.isdigit() else None
    if guild_event is None or not is_open_guild_event(guild_event):
        await interaction.response.send_message(content="**Pick an event from the suggestions.**", ephemeral=True)
        return
    if guild_event.id in get_managed_guild_event_ids():
        await interaction.response.send_message(content=f"**The bot is already managing {guild_event.name}.**", ephemeral=True)
        return
    # Adding to an existing event moves it to this text channel, so only its participants can
    target = get_attach_target(guild_event)
    if target is not None and await respond_if_refused(target, interaction, "/attach", verb="use"):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await attach_guild_event(interaction, guild_event)
    # The event's message in the channel shows it's attached
    await interaction.delete_original_response()


@client.tree.context_menu(name='Schedule with...')
@app_commands.guild_only()
async def schedule_with_context_menu(interaction: Interaction, member: Member):
    if is_this_bot(member):
        await interaction.response.send_message(content="The bot can't take part in events.", ephemeral=True)
        return
    text_channel = get_text_channel(interaction.channel)
    if isinstance(text_channel, TextChannel) and not can_see_channel(text_channel, member):
        await interaction.response.send_message(content=f"{member.display_name} can't see this channel, so they can't be invited here.",
                                                ephemeral=True)
        return
    logger.info(f"{interaction.user.name} opened Schedule with... for {member.name}")
    # Only them and the scheduler, who is always invited, so no one else when it's themselves
    usernames = "" if member.id == interaction.user.id else str(member.id)
    await open_context_schedule_modal(interaction, title=f"Schedule with {member.display_name}", usernames=usernames)


@client.tree.context_menu(name='Schedule as Event Name')
@app_commands.guild_only()
async def schedule_as_name_context_menu(interaction: Interaction, message: Message):
    text = get_message_text(message)
    if not text:
        await interaction.response.send_message(content="That message has no text to name an event with.", ephemeral=True)
        return
    logger.info(f"{interaction.user.name} opened Schedule as Event Name")
    # A name is one line
    await open_context_schedule_modal(interaction, title="Schedule Event", name=" ".join(text.splitlines()))


@client.tree.context_menu(name='Schedule as Event Description')
@app_commands.guild_only()
async def schedule_as_description_context_menu(interaction: Interaction, message: Message):
    text = get_message_text(message)
    if not text:
        await interaction.response.send_message(content="That message has no text to describe an event with.", ephemeral=True)
        return
    logger.info(f"{interaction.user.name} opened Schedule as Event Description")
    await open_context_schedule_modal(interaction, title="Schedule Event", description=text)


@client.tree.command(name='listevents', description='List all events in this server.')
async def listevents_command(interaction: Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    # Events in channels the user can't see aren't listed
    embeds = [event.get_general_embed(listed=True) for event in client.events
              if event.guild == interaction.guild and can_see_channel(event.text_channel, interaction.user)]
    if embeds:
        await interaction.followup.send(view=laid_out_list(f"All events in {interaction.guild.name}", embeds), ephemeral=True)
    else:
        content = "**No events found for this server.**"
        await interaction.followup.send(content=content, ephemeral=True)


@client.tree.command(name='listmyevents', description='List all events that you are in.')
async def listmyevents_command(interaction: Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    embeds = [event.get_general_embed(listed=True) for event in client.events
              if interaction.user.id in [p.member.id for p in event.participants]]
    if embeds:
        await interaction.followup.send(view=laid_out_list("All events you are in", embeds), ephemeral=True)
    else:
        content = "**You are not in any events.**"
        await interaction.followup.send(content=content, ephemeral=True)


@client.tree.command(name='availability', description='Show availabilities of an event.')
async def availability_command(interaction: Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    events = []
    for event in client.events:
        if event.text_channel is get_text_channel(interaction.channel):
            events.append(event)
    if len(events) == 0:
        await interaction.followup.send(content="**No events were found using this text channel.**", ephemeral=True)
    elif len(events) == 1:
        await interaction.followup.send(view=laid_out("", [events[0].get_availability_embed()]), ephemeral=True)
    else:
        options = [SelectOption(label=event.get_limited_name(25), value=event.get_limited_name(25)) for event in events]
        select = Select(placeholder="Select an event", options=options)

        async def select_callback(interaction: Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            for event in events:
                if event.get_limited_name(25) == select.values[0]:
                    await interaction.followup.send(view=laid_out("", [event.get_availability_embed()]))
                    return

        select.callback = select_callback
        view = View()
        view.add_item(select)
        await interaction.followup.send(view=view, ephemeral=True)


@client.tree.command(name='cutoff', description='Set how many hours past midnight your Full Availability extends to.')
@app_commands.describe(hours=f'Hours past midnight ({participant_lib.MIN_HOURS_PAST_MIDNIGHT_CUTOFF} to {participant_lib.MAX_HOURS_PAST_MIDNIGHT_CUTOFF}), '
                             f'e.g. -2 is 10 PM. Leave blank to reset to {participant_lib.DEFAULT_HOURS_PAST_MIDNIGHT_CUTOFF}.')
async def cutoff_command(interaction: Interaction,
                         hours: Optional[app_commands.Range[int,
                                                            participant_lib.MIN_HOURS_PAST_MIDNIGHT_CUTOFF,
                                                            participant_lib.MAX_HOURS_PAST_MIDNIGHT_CUTOFF]] = None):
    min_cutoff = participant_lib.MIN_HOURS_PAST_MIDNIGHT_CUTOFF
    max_cutoff = participant_lib.MAX_HOURS_PAST_MIDNIGHT_CUTOFF
    # Discord enforces the range, this is a backstop
    if hours is not None and not min_cutoff <= hours <= max_cutoff:
        await interaction.response.send_message(content=f"The cutoff must be between {min_cutoff} and {max_cutoff} hours.", ephemeral=True)
        return
    if hours is None:
        hours = participant_lib.DEFAULT_HOURS_PAST_MIDNIGHT_CUTOFF
    participant_lib.update_user(interaction.user.id, interaction.user.name, cutoff=hours)
    logger.info(f"{interaction.user.name} set their Full Availability cutoff to {hours}")
    await interaction.response.send_message(content=f"Your Full Availability now extends to {participant_lib.format_cutoff(hours)}.", ephemeral=True)


# Only for the channel scope, goes back to the server's engine
TTS_SERVER_ENGINE = "server"
TTS_SCOPE_GUILD = "guild"
TTS_SCOPE_CHANNEL = "channel"


@client.tree.command(name='tts', description='Set the voice that announces events starting and ending.')
# Discord hides it from members without Manage Server, unless a server's admins allow others under Integrations
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
@app_commands.describe(engine='The text-to-speech engine to read out announcements with, or none to turn them off.',
                       scope="Set the server's voice (default), or a voice for events made in this channel instead.")
# Labeled with each piper slot's language, read when the bot starts
@app_commands.choices(engine=[app_commands.Choice(name=announcer_lib.get_engine_label(engine), value=engine)
                              for engine in announcer_lib.ENGINES]
                      + [app_commands.Choice(name="server's voice (this channel only)", value=TTS_SERVER_ENGINE)],
                      scope=[app_commands.Choice(name="Server", value=TTS_SCOPE_GUILD),
                             app_commands.Choice(name="This channel", value=TTS_SCOPE_CHANNEL)])
async def tts_command(interaction: Interaction, engine: str, scope: str = TTS_SCOPE_GUILD):
    if interaction.guild is None:
        await interaction.response.send_message(content="Announcements can only be set in a server.", ephemeral=True)
        return
    name = interaction.user.display_name
    if scope == TTS_SCOPE_CHANNEL:
        if engine == TTS_SERVER_ENGINE:
            announcer_lib.set_channel_engine(interaction.guild.id, get_text_channel(interaction.channel).id, None)
            logger.info(f"[{interaction.guild.name}] {interaction.user.name} set the text-to-speech engine of "
                        f"#{get_text_channel(interaction.channel).name} back to the server's")
            label = announcer_lib.get_engine_label(announcer_lib.get_engine(interaction.guild.id))
            await interaction.response.send_message(content=f"**{name}** set voice announcements of events made in this channel "
                                                    f"back to the server's voice, **{label}**.")
            return
        where = " made in this channel"
    elif engine == TTS_SERVER_ENGINE:
        await interaction.response.send_message(content="The server's voice can only be picked for a channel. Pick a voice for the server.",
                                                ephemeral=True)
        return
    else:
        where = ""
    missing = announcer_lib.missing_requirements(engine)
    if missing:
        await interaction.response.send_message(content=f"{engine} can't be used, the bot's host is missing {', '.join(missing)}.",
                                                ephemeral=True)
        return
    if scope == TTS_SCOPE_CHANNEL:
        announcer_lib.set_channel_engine(interaction.guild.id, get_text_channel(interaction.channel).id, engine)
        logger.info(f"[{interaction.guild.name}] {interaction.user.name} set the text-to-speech engine of "
                    f"#{get_text_channel(interaction.channel).name} to {engine}")
    else:
        announcer_lib.set_engine(interaction.guild.id, engine)
        logger.info(f"[{interaction.guild.name}] {interaction.user.name} set the text-to-speech engine to {engine}")
    if engine == announcer_lib.NONE:
        content = f"**{name}** turned off voice announcements of events{where} starting and ending."
    else:
        content = f"**{name}** set voice announcements of events{where} starting and ending to **{announcer_lib.get_engine_label(engine)}**."
    await interaction.response.send_message(content=content)


@client.tree.command(name='stagenotify', description='Set whether opening a stage for an event notifies the server.')
# Discord hides it from members without Manage Server, unless a server's admins allow others under Integrations
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
@app_commands.describe(notify="Whether the server's members are notified when the bot opens a stage for an event.")
async def stagenotify_command(interaction: Interaction, notify: bool):
    if interaction.guild is None:
        await interaction.response.send_message(content="Stage notifications can only be set in a server.", ephemeral=True)
        return
    name = interaction.user.display_name
    if notify:
        stage_notification_guilds.add(interaction.guild.id)
        content = f"**{name}** turned on notifying the server's members when the bot opens a stage for an event."
        # Only a hint, since a stage channel's own permissions can differ from the server's
        if not interaction.guild.me.guild_permissions.mention_everyone:
            content += ("\nThe bot needs the **Mention @everyone, @here, and All Roles** permission to notify them."
                        " Until it has it, stages open without notifying.")
    else:
        stage_notification_guilds.discard(interaction.guild.id)
        content = f"**{name}** turned off notifying the server's members when the bot opens a stage for an event."
    logger.info(f"[{interaction.guild.name}] {interaction.user.name} turned stage notifications {'on' if notify else 'off'}")
    await interaction.response.send_message(content=content)


@client.tree.command(name='help', description='Show helpful information.')
@app_commands.describe(topic='What to show help for. Leave blank for an overview of the bot and its topics.')
@app_commands.choices(topic=[app_commands.Choice(name=embed.title, value=key) for key, embed in HELP_TOPICS.items()])
async def help_command(interaction: Interaction, topic: Optional[str] = None):
    await interaction.response.send_message(view=laid_out("", [HELP_TOPICS.get(topic, HELP_TOPICS["overview"])]), ephemeral=True)


def first_start_time(event):
    """
    Gets the first start time of the event.

    Arguments
    ---------
    event: :class:`Event`
        The event to get the start time from.

    Returns
    -------
    time: :class:`datetime`
        The first start time of the event.
    """
    time = None
    try:
        time = event.start_times[0]
    except Exception as e:
        logger.error(f'Failed to access first start time: {e}')
    return time


def get_events_that_share_participants(event: Event) -> list[Event]:
    events = []
    for other_event in client.events:
        if other_event != event:
            for participant in event.participants:
                if participant.member.id in [p.member.id for p in other_event.participants]:
                    events.append(other_event)
    return events


def get_participants_other_events(event: Event, participant: Participant) -> list[Event]:
    events = []
    for other_event in client.events:
        if other_event != event and participant.member.id in [p.member.id for p in other_event.participants]:
            events.append(other_event)
    return events


def get_participants_other_unanswered_events_embed(event: Event, participant: Participant) -> Optional[Embed]:
    valid = False
    embed = Embed(title="Your Other Events",
                  description="Other events that you are in that require your availability.",
                  color=Color.yellow())
    for other_event in get_participants_other_events(event, participant):
        # Created events, e.g. from /create, no longer collect availability
        if other_event.created or other_event.cancelled:
            continue
        for other_participant in other_event.participants:
            if other_participant.member.id == participant.member.id:
                if not other_participant.answered:
                    valid = True
                    embed.add_field(name=other_event.get_limited_name(25),
                                    value=other_event.text_channel.mention,
                                    inline=False)
                break
    return embed if valid else None


def get_availability_states() -> list[tuple[Event, list]]:
    """Gets each event with its availability state, to tell later which events' availability changed."""
    return [(event, event.availability_state) for event in client.events]


async def update_changed_availability_messages(availability_states: list[tuple[Event, list]],
                                               exclude: Optional[Event] = None) -> None:
    """
    Updates the availability messages of events whose availability changed, so that events an action
    didn't affect aren't edited.

    Arguments
    ---------
    availability_states: :class:`list[tuple[Event, list]]`
        Each event with its availability state from before the action, from :func:`get_availability_states`.
    exclude: :class:`Optional[Event]`
        An event whose messages are updated separately.
    """
    for event, availability_state in availability_states:
        if event is exclude or event not in client.events:
            continue
        if event.availability_state != availability_state:
            await event.update_availability_message()


def remove_times_from_availabilities_for_events() -> None:
    """Removes and saves timeblocks from shared participants with other events."""
    for event in client.events:
        if event.created:
            for other_event in client.events:
                if other_event == event:
                    continue
                for shared_participant in event.other_shared_participants(other_event, True):
                    shared_participant.remove_availability_for_event(event_name=event.name,
                                                                     event_timeblocks=event.timeblocks)


@tasks.loop(seconds=UPDATE_INTERVAL)
async def update():
    async with update_lock:
        # Shutting down while this pass waited, the messages are already disabled
        if client.is_closed():
            return
        await update_once()


async def update_once():
    for event in client.events.copy():
        # This looks silly, but it may prevent bugs
        # such as the Forget button being pressed
        # while it is looping through the events.
        if event in client.events:
            try:
                await event.update()
                for participant in event.participants:
                    for removed_time in participant.removed_times.copy():
                        if removed_time.event_name not in [event.name for event in client.events]:
                            participant.restore_availability_for_event(removed_time.event_name)
            except Exception as e:
                logger.exception(f"[{event}] Error during update: {e}")
    for schedule_again_event in client.schedule_again_events.copy():
        # This looks silly, but it may prevent bugs
        # such as the Forget button being pressed
        # while it is looping through the events.
        if schedule_again_event in client.schedule_again_events:
            try:
                await schedule_again_event.update()
            except Exception as e:
                logger.exception(f"[{schedule_again_event.event}] Error during schedule again update: {e}")
    try:
        clean_up_images()
    except Exception as e:
        logger.exception(f"Error cleaning up images: {e}")
    try:
        save()
    except Exception as e:
        logger.exception(f"Error saving: {e}")
    try:
        backups.back_up_if_due()
    except Exception as e:
        logger.exception(f"Error backing up data files: {e}")


client.run(DISCORD_TOKEN)
