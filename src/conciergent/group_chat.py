import collections.abc
import re
import typing


# What makes the bot answer in a group chat: a message that mentions it, or every message.
ReplyTrigger = typing.Literal['mention', 'every_message']


class GroupChatPolicy(typing.NamedTuple):
    """The operator's choice of whether a surface answers in group chats, and which of their messages it answers.

    This is separate from whether the app can serve group chats at all,
    which ``ChatRunner.works_without_user_credentials`` decides from the MCP servers.
    Once enabled, the bot answers in any group chat it is added to, the same openness as its direct messages.
    """

    enabled: bool = False
    reply_trigger: ReplyTrigger = 'mention'


def without_spans(text: str, spans: collections.abc.Iterable[tuple[int, int]]) -> str:
    """Remove ``(start, end)`` code-point spans from ``text``, such as the mentions of the bot, and tidy the spacing."""
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + text[end:]
    # Collapse the run of spaces a removed span leaves behind, keeping the message's own line breaks.
    return re.sub(r'[ \t]{2,}', ' ', text).strip()


def utf16_span(text: str, offset: int, length: int) -> tuple[int, int]:
    """Convert a span counted in UTF-16 code units, as LINE and Telegram count entity offsets, to code points.

    An emoji outside the Basic Multilingual Plane takes two UTF-16 units but one Python character,
    so a mention after one would otherwise land on the wrong characters.
    """
    return _code_point_offset(text, offset), _code_point_offset(text, offset + length)


def _code_point_offset(text: str, utf16_offset: int) -> int:
    units = 0
    for position, character in enumerate(text):
        if units >= utf16_offset:
            return position
        units += 2 if ord(character) > 0xFFFF else 1
    return len(text)
