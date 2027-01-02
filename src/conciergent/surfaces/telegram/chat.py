import abc
import dataclasses
import typing

from conciergent.chat_context import ChatContext, DirectChatContext, GroupChatContext
from conciergent.group_chat import GroupChatPolicy, ReplyTrigger, utf16_span, without_spans
from conciergent.identity import ChatSurface, make_principal


# The command Telegram sends when a user opens a chat with the bot.
_START_COMMAND = '/start'


class BotIdentity(typing.NamedTuple):
    """The bot's own user id and username, learned from getMe, to tell whether a group message addresses it."""

    id: str
    username: str


class ChatTarget(typing.NamedTuple):
    """Where a message goes, a chat and, in a forum supergroup, the topic inside it."""

    chat_id: str
    message_thread_id: int | None = None


@dataclasses.dataclass(frozen=True)
class TelegramChat(abc.ABC):
    """The Telegram chat a message or button tap came from, which decides how the bot reads it and replies there.

    A private chat and a group differ in what counts as talking to the bot,
    how a reply points at the message it answers, and whether the turn is shared,
    so each kind answers those questions itself.
    """

    user_id: str
    chat_id: str

    @property
    def principal(self) -> str:
        return make_principal(ChatSurface.telegram, self.user_id)

    @property
    def target(self) -> ChatTarget:
        return ChatTarget(self.chat_id)

    @property
    def needs_bot_identity(self) -> bool:
        """Whether telling a message meant for the bot apart needs the bot's own id and username."""
        return False

    def is_start(self, message: dict[str, typing.Any]) -> bool:
        """Whether the message is the /start a user sends on opening the bot, which greets rather than runs a turn."""
        return False

    @abc.abstractmethod
    def turn_input(self, message: dict[str, typing.Any], *, bot: BotIdentity | None) -> str:
        """The part of a typed message meant for the bot, or empty when it is not talking to the bot."""

    @abc.abstractmethod
    def reply_to(self, message_id: int | None) -> int | None:
        """The message a text reply answers as a native reply, or None to post a plain message."""

    @abc.abstractmethod
    def resolve_chat_context(self) -> ChatContext:
        """The chat context this message or tap runs in."""


@dataclasses.dataclass(frozen=True)
class TelegramPrivateChat(TelegramChat):
    """A private chat with the bot, one conversation per user, where every message is for the bot."""

    @typing.override
    def is_start(self, message: dict[str, typing.Any]) -> bool:
        # A deep link appends a payload, as in "/start ref", and a client may name the bot, as in "/start@bot".
        command = (message.get('text') or '').split(maxsplit=1)[:1]
        return bool(command) and command[0].split('@', 1)[0] == _START_COMMAND

    @typing.override
    def turn_input(self, message: dict[str, typing.Any], *, bot: BotIdentity | None) -> str:
        return message.get('text') or ''

    @typing.override
    def reply_to(self, message_id: int | None) -> int | None:
        return None

    @typing.override
    def resolve_chat_context(self) -> ChatContext:
        return DirectChatContext(conversation=self.principal)


@dataclasses.dataclass(frozen=True)
class TelegramGroupChat(TelegramChat):
    """A group or supergroup shared by its members, where a reply points at the message it answers.

    A forum supergroup keeps one conversation per topic, and replies stay in the topic they came from.
    """

    speaker: str
    reply_trigger: ReplyTrigger
    message_thread_id: int | None = None

    @property
    @typing.override
    def target(self) -> ChatTarget:
        return ChatTarget(self.chat_id, self.message_thread_id)

    @property
    @typing.override
    def needs_bot_identity(self) -> bool:
        return self.reply_trigger == 'mention'

    @typing.override
    def turn_input(self, message: dict[str, typing.Any], *, bot: BotIdentity | None) -> str:
        text = message.get('text') or ''
        if self.reply_trigger == 'every_message' or not text:
            return text
        if bot is None:
            return ''
        # A message is for the bot when it mentions the bot, with the mention removed,
        # or when it replies to one of the bot's own messages.
        spans = [
            utf16_span(text, entity.get('offset', 0), entity.get('length', 0))
            for entity in message.get('entities') or []
            if _mentions(entity, text, bot)
        ]
        if spans:
            return without_spans(text, spans)
        replied_to = (message.get('reply_to_message') or {}).get('from') or {}
        return text if str(replied_to.get('id', '')) == bot.id else ''

    @typing.override
    def reply_to(self, message_id: int | None) -> int | None:
        return message_id

    @typing.override
    def resolve_chat_context(self) -> ChatContext:
        parts = ['group', self.chat_id]
        if self.message_thread_id is not None:
            parts += ['topic', str(self.message_thread_id)]
        return GroupChatContext(conversation=make_principal(ChatSurface.telegram, *parts), speaker=self.speaker)


def telegram_chat_from_message(
    message: dict[str, typing.Any], group_chat_policy: GroupChatPolicy
) -> TelegramChat | None:
    """The chat a message came from, or None when it is not a human message the bot answers there."""
    return _chat(message.get('from') or {}, message, group_chat_policy)


def telegram_chat_from_callback(
    callback_query: dict[str, typing.Any], group_chat_policy: GroupChatPolicy
) -> TelegramChat | None:
    """The chat a button tap came from, which is the chat of the message that carried the button."""
    return _chat(callback_query.get('from') or {}, callback_query.get('message') or {}, group_chat_policy)


def _chat(
    user: dict[str, typing.Any], message: dict[str, typing.Any], group_chat_policy: GroupChatPolicy
) -> TelegramChat | None:
    chat = message.get('chat') or {}
    user_id = user.get('id')
    chat_id = chat.get('id')
    # Other bots, and posts in a channel, which carry no sender, are dropped.
    if user.get('is_bot') or user_id is None or chat_id is None:
        return None
    match chat.get('type'):
        case 'private':
            return TelegramPrivateChat(str(user_id), str(chat_id))
        case 'group' | 'supergroup' if group_chat_policy.enabled:
            return TelegramGroupChat(
                str(user_id),
                str(chat_id),
                speaker=_display_name(user),
                reply_trigger=group_chat_policy.reply_trigger,
                # Only a forum topic's message keeps its thread, a reply thread in a plain group is not a topic.
                message_thread_id=message.get('message_thread_id') if message.get('is_topic_message') else None,
            )
        case _:
            return None


def _mentions(entity: dict[str, typing.Any], text: str, bot: BotIdentity) -> bool:
    match entity.get('type'):
        case 'mention':
            # A username mention names the bot as "@username", in any letter case.
            start, end = utf16_span(text, entity.get('offset', 0), entity.get('length', 0))
            return text[start:end].lower() == f'@{bot.username}'.lower()
        case 'text_mention':
            # A mention of a user without a username carries the user itself.
            return str((entity.get('user') or {}).get('id', '')) == bot.id
        case _:
            return False


def _display_name(user: dict[str, typing.Any]) -> str:
    name = ' '.join(part for part in (user.get('first_name'), user.get('last_name')) if part)
    return name or user.get('username') or str(user.get('id', ''))
