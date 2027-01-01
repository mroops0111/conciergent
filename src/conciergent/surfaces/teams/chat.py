import abc
import collections.abc
import dataclasses
import typing
import urllib.parse

from conciergent.chat_context import ChatContext, DirectChatContext, GroupChatContext
from conciergent.group_chat import GroupChatPolicy, ReplyTrigger, without_spans
from conciergent.identity import ChatSurface, make_principal
from conciergent.surfaces.teams import render
from conciergent.surfaces.teams.activity import TeamsActivity


# A one-on-one chat with the bot has an id starting with a:, and a group chat or a channel one starting with 19:.
_CONVERSATION_ID_PREFIXES = ('a:', '19:')
# A channel thread's id is the channel's id with the thread's root message appended.
_THREAD_MARKER = ';messageid='


@dataclasses.dataclass(frozen=True)
class TeamsChatAddress:
    """A Teams conversation by id, which names where a message goes and which conversation the chat keeps."""

    id: str

    @classmethod
    def parse(cls, id: str) -> 'TeamsChatAddress':
        """Accept the id of a one-on-one chat, a group chat, a channel, or a thread in a channel.

        Raises ``ValueError`` for any other id.
        """
        if not id.startswith(_CONVERSATION_ID_PREFIXES) or any(character.isspace() for character in id):
            raise ValueError(f'a Teams chat id is a conversation id starting with a: or 19:, got {id!r}')
        return cls(id)

    @property
    def conversation(self) -> str:
        """The history scope, the same whether the chat's own message or a push reaches it.

        Every thread of a channel shares the channel's history,
        so a reply under a pushed post, which starts a thread of its own, still has that post as context.
        """
        chat_id = self.id.partition(_THREAD_MARKER)[0]
        # A Teams id is full of colons, which a principal's segments cannot hold.
        return make_principal(ChatSurface.teams, 'chat', urllib.parse.quote(chat_id, safe=''))


def teams_principal(activity: TeamsActivity) -> str:
    """The user an activity came from, by their Entra object id wherever Teams gives one.

    The channel's own user id is the fallback, which is stable for this bot but differs for another.
    """
    sender = activity.sender
    return make_principal(ChatSurface.teams, sender.aad_object_id or urllib.parse.quote(sender.id, safe=''))


@dataclasses.dataclass(frozen=True)
class TeamsChat(abc.ABC):
    """The Teams chat an activity came from, which decides how the bot reads it and whose turn it starts.

    A one-on-one chat and a shared chat differ in what counts as talking to the bot,
    whether the bot introduces itself there, and whether the turn is shared,
    so each kind answers those questions itself.
    """

    address: TeamsChatAddress

    def turn_input(self, activity: TeamsActivity) -> str:
        """Return the text a message or a suggestion tap feeds the agent, or empty when it starts no turn.

        A suggestion tap is always addressed to the bot, so only a typed message is checked by ``_typed_input``.
        """
        return render.parse_suggestion(activity.value) or self._typed_input(activity)

    @abc.abstractmethod
    def _typed_input(self, activity: TeamsActivity) -> str:
        """The part of a typed message meant for the bot, or empty when it is not talking to the bot."""

    @property
    @abc.abstractmethod
    def welcomes_installer(self) -> bool:
        """Whether installing the bot here is one person starting to use it, who is greeted and asked to authorize."""

    @abc.abstractmethod
    def resolve_chat_context(self, activity: TeamsActivity) -> ChatContext:
        """The chat context the activity's turn runs in."""


@dataclasses.dataclass(frozen=True)
class TeamsPersonalChat(TeamsChat):
    """A one-on-one chat with the bot, where every message is for the bot."""

    @typing.override
    def _typed_input(self, activity: TeamsActivity) -> str:
        return activity.text.strip()

    @property
    @typing.override
    def welcomes_installer(self) -> bool:
        return True

    @typing.override
    def resolve_chat_context(self, activity: TeamsActivity) -> ChatContext:
        return DirectChatContext(conversation=self.address.conversation)


@dataclasses.dataclass(frozen=True)
class TeamsSharedChat(TeamsChat):
    """A group chat or a channel, shared by its members, where a reply lands in the thread it answers."""

    reply_trigger: ReplyTrigger

    @typing.override
    def _typed_input(self, activity: TeamsActivity) -> str:
        mentions = activity.mention_texts(activity.recipient.id)
        if self.reply_trigger == 'mention' and not mentions:
            return ''
        # The mention is markup the agent has no use for, so it is removed in either mode.
        return without_spans(activity.text, _occurrences(activity.text, mentions))

    @property
    @typing.override
    def welcomes_installer(self) -> bool:
        # Adding the bot to a team or a group chat is not any one member asking for it.
        return False

    @typing.override
    def resolve_chat_context(self, activity: TeamsActivity) -> ChatContext:
        return GroupChatContext(
            conversation=self.address.conversation,
            # A member Teams gives no name for still needs a stable label, so members stay distinct.
            speaker=activity.sender.name or f'user-{teams_principal(activity)[-4:]}',
        )


def _occurrences(text: str, needles: collections.abc.Iterable[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for needle in {needle for needle in needles if needle}:
        start = text.find(needle)
        while start != -1:
            spans.append((start, start + len(needle)))
            start = text.find(needle, start + len(needle))
    return spans


_ChatFactory = collections.abc.Callable[[TeamsChatAddress, GroupChatPolicy], TeamsChat | None]


def _personal_chat(address: TeamsChatAddress, group_chat_policy: GroupChatPolicy) -> TeamsChat | None:
    return TeamsPersonalChat(address)


def _shared_chat(address: TeamsChatAddress, group_chat_policy: GroupChatPolicy) -> TeamsChat | None:
    if not group_chat_policy.enabled:
        return None
    return TeamsSharedChat(address, reply_trigger=group_chat_policy.reply_trigger)


# The kinds of conversation Teams names, each with the chat that serves it.
# A kind Teams adds later is one more entry here.
_CHAT_FACTORIES: collections.abc.Mapping[str, _ChatFactory] = {
    'personal': _personal_chat,
    'groupChat': _shared_chat,
    'channel': _shared_chat,
}


def teams_chat_from_activity(activity: TeamsActivity, group_chat_policy: GroupChatPolicy) -> TeamsChat | None:
    """The chat an activity came from, or None when the bot does not answer there."""
    factory = _CHAT_FACTORIES.get(activity.conversation.conversation_type)
    if factory is None or not activity.sender.id:
        return None
    try:
        address = TeamsChatAddress.parse(activity.conversation.id)
    except ValueError:
        return None
    return factory(address, group_chat_policy)
