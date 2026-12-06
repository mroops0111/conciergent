import dataclasses
import html
import re
import typing

from conciergent.defaults import DEFAULTS
from conciergent.reply import Card, Section, Suggestion
from conciergent.reply_components import Narrow, ReplyComponents, narrowed, utf8_max_bytes


BRAND_COLOR = DEFAULTS.surface.telegram.brand_color
DESTRUCTIVE_COLOR = DEFAULTS.surface.telegram.destructive_color

# Telegram parses this HTML subset in a message or caption, which is easier to escape than MarkdownV2.
PARSE_MODE = 'HTML'

# The HTML dialect hint injected into the agent's system prompt for this surface.
TEXT_FORMATTING_INSTRUCTION = (
    'You are replying on Telegram, which renders a small HTML subset and does not parse Markdown. '
    'Use <b>bold</b>, <i>italic</i>, <code>code</code>, <pre>code blocks</pre>, and <a href="url">text</a>, '
    'and no other tags. '
    'Write a literal <, >, or & as &lt;, &gt;, or &amp;. '
    'For lists prefix each item with • or a number like 1., and separate ideas with blank lines.'
)

# The callback_data prefix tagging a suggestion button, so a tap routes back to the agent.
SUGGESTION_CALLBACK_PREFIX = 'sg'

# Whether a suggestion's buttons take many taps (open) or are consumed by the first (exclusive).
Scope = typing.Literal['exclusive', 'open']

# Telegram caps a message's text at 4096 characters, a photo caption at 1024, and callback_data at 64 bytes.
MESSAGE_MAX = 4096
CAPTION_MAX = 1024
CALLBACK_DATA_MAX = 64

_SCOPE_CODES: dict[Scope, str] = {'exclusive': 'e', 'open': 'o'}
_SCOPES_BY_CODE: dict[str, Scope] = {code: scope for scope, code in _SCOPE_CODES.items()}
_TAG = re.compile(r'<[^>]+>')

# A suggestion's button carries its prompt after a prefix such as "sg:o:", so the prompt gets what the prefix leaves.
SUGGESTION_PROMPT_MAX_BYTES = CALLBACK_DATA_MAX - len(f'{SUGGESTION_CALLBACK_PREFIX}:o:'.encode())

# The suggestion Telegram's agent fills, its prompt capped to what a button's callback data holds.
TelegramSuggestion = narrowed(
    Suggestion,
    prompt=Narrow(
        utf8_max_bytes(SUGGESTION_PROMPT_MAX_BYTES),
        note=(
            f'On this platform it must also fit in {SUGGESTION_PROMPT_MAX_BYTES} bytes of UTF-8, '
            'about 15 Chinese or Japanese characters, or about 50 Latin letters.'
        ),
    ),
)
# The reply components on Telegram, every one holding a suggestion rebuilt to hold the narrowed one.
REPLY_COMPONENTS = ReplyComponents(TelegramSuggestion)


@dataclasses.dataclass(frozen=True)
class OutgoingMessage:
    """One Bot API send, the method and its payload, before the chat it goes to is filled in."""

    method: typing.Literal['sendMessage', 'sendPhoto']
    payload: dict[str, typing.Any]


def suggestion_callback_data(scope: Scope, prompt: str) -> str:
    """Carry the prompt itself in the button, as every surface does, which ``TelegramSuggestion`` keeps in bounds."""
    return f'{SUGGESTION_CALLBACK_PREFIX}:{_SCOPE_CODES[scope]}:{prompt}'


def parse_suggestion_callback(data: str) -> tuple[Scope, str] | None:
    """Return the scope and the prompt a suggestion's callback_data carries, or None for any other data.

    The prompt is last and split off with a bounded count, so a prompt that itself holds a colon survives.
    """
    parts = data.split(':', 2)
    if len(parts) != 3 or parts[0] != SUGGESTION_CALLBACK_PREFIX or not parts[2]:
        return None
    scope = _SCOPES_BY_CODE.get(parts[1])
    if scope is None:
        return None
    return scope, parts[2]


def text_messages(text: str, *, reply_to_message_id: int | None = None) -> list[OutgoingMessage]:
    """Render the agent's HTML text, split at line breaks into as many messages as Telegram's length cap needs.

    Only the first part answers the member's message, so a long reply reads as one answer.
    """
    messages: list[OutgoingMessage] = []
    for index, chunk in enumerate(_chunks(text, MESSAGE_MAX)):
        payload: dict[str, typing.Any] = {'text': chunk, 'parse_mode': PARSE_MODE}
        if index == 0 and reply_to_message_id is not None:
            payload['reply_parameters'] = reply_parameters(reply_to_message_id)
        messages.append(OutgoingMessage('sendMessage', payload))
    return messages


def card_messages(card: Card, *, scope: Scope = 'open', destructive: bool = False) -> list[OutgoingMessage]:
    """Render one card to a message, its body as HTML and its links and suggestions as an inline keyboard.

    A card with a hero image goes out as a photo captioned with the body.
    A body too long for a caption follows the photo as its own message, which then carries the keyboard.
    """
    body = card_html(card, destructive=destructive)
    keyboard = inline_keyboard(card, scope=scope, destructive=destructive)
    markup: dict[str, typing.Any] = {'reply_markup': keyboard} if keyboard else {}
    if card.hero_image_url is None:
        return [OutgoingMessage('sendMessage', {'text': body[:MESSAGE_MAX], 'parse_mode': PARSE_MODE, **markup})]
    if len(body) <= CAPTION_MAX:
        return [
            OutgoingMessage(
                'sendPhoto', {'photo': card.hero_image_url, 'caption': body, 'parse_mode': PARSE_MODE, **markup}
            )
        ]
    return [
        OutgoingMessage('sendPhoto', {'photo': card.hero_image_url}),
        OutgoingMessage('sendMessage', {'text': body[:MESSAGE_MAX], 'parse_mode': PARSE_MODE, **markup}),
    ]


def card_html(card: Card, *, destructive: bool = False) -> str:
    """Lay a card out as Telegram HTML, a bold header, an italic subtitle, then each section and the footnote.

    Telegram has no card container or color, so a confirmation is marked by a warning sign on its header.
    """
    header = f'<b>{_escape(card.header)}</b>'
    blocks = [f'⚠️ {header}' if destructive else header]
    if card.subtitle:
        blocks[0] += f'\n<i>{_escape(card.subtitle)}</i>'
    blocks.extend(_section_html(section) for section in card.sections)
    if card.footnote:
        blocks.append(f'<i>{_escape(card.footnote)}</i>')
    return '\n\n'.join(blocks)


def inline_keyboard(card: Card, *, scope: Scope, destructive: bool = False) -> dict[str, typing.Any] | None:
    """Render a card's links as URL buttons and its suggestions as callback buttons, None when it has neither.

    Each button takes its own row so a long label is not cut short,
    except a confirmation's choices, which sit side by side as one decision.
    """
    rows: list[list[dict[str, typing.Any]]] = [[{'text': link.label, 'url': link.url}] for link in card.links]
    buttons = [_suggestion_button(suggestion, scope) for suggestion in card.suggestions]
    if destructive and buttons:
        rows.append(buttons)
    else:
        rows.extend([button] for button in buttons)
    return {'inline_keyboard': rows} if rows else None


def reply_parameters(message_id: int) -> dict[str, typing.Any]:
    # A native reply quotes the member's message, and still posts if that message was deleted meanwhile.
    return {'message_id': message_id, 'allow_sending_without_reply': True}


def plain_text(text: str) -> str:
    """Drop the HTML tags and entities from text Telegram refused to parse, so it can go out unformatted."""
    return html.unescape(_TAG.sub('', text))


def _section_html(section: Section) -> str:
    lines: list[str] = []
    if section.title:
        lines.append(f'<b>{_escape(section.title)}</b>')
    if section.text:
        lines.append(_escape(section.text))
    lines.extend(f'• {_escape(item)}' for item in section.bullets)
    lines.extend(f'{_escape(fact.label)}: <b>{_escape(fact.value)}</b>' for fact in section.facts)
    return '\n'.join(lines)


def _suggestion_button(suggestion: Suggestion, scope: Scope) -> dict[str, typing.Any]:
    return {'text': suggestion.label, 'callback_data': suggestion_callback_data(scope, suggestion.prompt)}


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _chunks(text: str, limit: int) -> list[str]:
    # Break at the last line break before the cap, or hard at the cap when a single line is longer.
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind('\n', 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip('\n')
    if text or not chunks:
        chunks.append(text)
    return chunks
