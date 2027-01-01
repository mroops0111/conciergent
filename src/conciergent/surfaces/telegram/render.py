import abc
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
# The callback_data of a button that only shows a status, such as the pick a choice ended with.
INERT_CALLBACK_DATA = 'noop'

# Whether a suggestion's buttons take many taps (open) or are consumed by the first (exclusive).
Scope = typing.Literal['exclusive', 'open']

# Telegram caps a message's text at 4096 characters, a photo caption at 1024, and callback_data at 64 bytes.
# It counts the text left once the HTML is parsed, in UTF-16 code units, so an emoji counts twice.
MESSAGE_MAX = 4096
CAPTION_MAX = 1024
CALLBACK_DATA_MAX = 64

_SCOPE_CODES: dict[Scope, str] = {'exclusive': 'e', 'open': 'o'}
_SCOPES_BY_CODE: dict[str, Scope] = {code: scope for scope, code in _SCOPE_CODES.items()}
# The tags Telegram's HTML parse mode knows, the only ones the splitter and the plain-text fallback treat as tags.
# Any other < or > is text, which is what Telegram refuses when the agent forgets to escape it.
_TELEGRAM_TAG = re.compile(
    r'</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|span|tg-spoiler|tg-emoji|blockquote)(?:\s[^<>]*)?>',
    re.IGNORECASE,
)
_TAG_NAME = re.compile(r'</?([a-z-]+)', re.IGNORECASE)
_TOKEN = re.compile(
    rf'(?P<tag>{_TELEGRAM_TAG.pattern})|(?P<entity>&(?:#\d+|#x[0-9a-f]+|[a-z]+);)|(?P<char>[\s\S])', re.IGNORECASE
)
# What sets a carousel's options apart inside its one message.
_OPTION_SEPARATOR = '\n\n──────────\n\n'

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
    """Render the agent's HTML text, split into as many messages as Telegram's length cap needs.

    Only the first part answers the member's message, so a long reply reads as one answer.
    """
    first = {'reply_parameters': reply_parameters(reply_to_message_id)} if reply_to_message_id is not None else {}
    return _text_messages(text, first=first)


def card_messages(card: Card, *, scope: Scope = 'open', destructive: bool = False) -> list[OutgoingMessage]:
    """Render one card to a message, its body as HTML and its links and suggestions as an inline keyboard.

    A card with a hero image goes out as a photo captioned with the body.
    A body too long for a caption follows the photo as its own messages, the last of which carries the keyboard.
    """
    body = card_html(card, destructive=destructive)
    keyboard = inline_keyboard(card, scope=scope, destructive=destructive)
    last: dict[str, typing.Any] = {'reply_markup': keyboard} if keyboard else {}
    if card.hero_image_url is None:
        return _text_messages(body, last=last)
    if visible_length(body) <= CAPTION_MAX:
        return [
            OutgoingMessage(
                'sendPhoto', {'photo': card.hero_image_url, 'caption': body, 'parse_mode': PARSE_MODE, **last}
            )
        ]
    return [OutgoingMessage('sendPhoto', {'photo': card.hero_image_url}), *_text_messages(body, last=last)]


class CarouselLayout(abc.ABC):
    """One way to lay a carousel out in Telegram messages, for the carousels it fits.

    Telegram has no card carousel and a message carries at most one image,
    so no single layout suits every carousel, and each says which ones it takes.
    """

    @abc.abstractmethod
    def fits(self, cards: list[Card]) -> bool:
        """Whether this layout can show these cards without losing any of them."""

    @abc.abstractmethod
    def messages(self, cards: list[Card]) -> list[OutgoingMessage]:
        """The messages the carousel goes out as, every option keeping its buttons beside it."""


class OneMessageCarousel(CarouselLayout):
    """Every option stacked in one message with one keyboard, as Slack and Discord show a carousel.

    The first pick takes the whole keyboard away, so the choice ends with no state kept.
    It fits only options without images, since a message's text cannot carry several images.
    """

    @typing.override
    def fits(self, cards: list[Card]) -> bool:
        return not any(card.hero_image_url for card in cards)

    @typing.override
    def messages(self, cards: list[Card]) -> list[OutgoingMessage]:
        rows = [
            row for card in cards for row in (inline_keyboard(card, scope='exclusive') or {}).get('inline_keyboard', [])
        ]
        body = _OPTION_SEPARATOR.join(card_html(card) for card in cards)
        return _text_messages(body, last={'reply_markup': {'inline_keyboard': rows}} if rows else {})


class MessagePerOptionCarousel(CarouselLayout):
    """Each option as its own card message, its image, body, and buttons together.

    The messages are one choice, so the surface remembers them and a pick in one ends them all.
    """

    @typing.override
    def fits(self, cards: list[Card]) -> bool:
        return True

    @typing.override
    def messages(self, cards: list[Card]) -> list[OutgoingMessage]:
        return [message for card in cards for message in card_messages(card, scope='exclusive')]


# Tried in order, the first that fits lays the carousel out, so a new layout is one more entry.
CAROUSEL_LAYOUTS: tuple[CarouselLayout, ...] = (OneMessageCarousel(), MessagePerOptionCarousel())


def carousel_messages(
    cards: list[Card], layouts: tuple[CarouselLayout, ...] = CAROUSEL_LAYOUTS
) -> list[OutgoingMessage]:
    """Render a carousel with the first layout that fits it."""
    layout = next(layout for layout in layouts if layout.fits(cards))
    return layout.messages(cards)


def status_keyboard(text: str) -> dict[str, typing.Any]:
    """A keyboard of one button that only shows ``text``, such as the pick a choice ended with."""
    return {'inline_keyboard': [[{'text': text, 'callback_data': INERT_CALLBACK_DATA}]]}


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
    """Drop Telegram's HTML tags and decode the entities of text Telegram refused to parse, so it goes out as is.

    Only Telegram's own tags are dropped, so a bare < or > the agent forgot to escape stays in the text.
    """
    return html.unescape(_TELEGRAM_TAG.sub('', text))


def visible_length(text: str) -> int:
    """The length Telegram holds HTML text to, its text once parsed, in UTF-16 code units."""
    return sum(units for kind, _, units in _tokens(text) if kind != 'tag')


def split_html(text: str, limit: int) -> list[str]:
    """Split HTML text into parts whose visible length fits ``limit``, each part valid HTML on its own.

    A part ends at its last line break when it has one, or where the limit falls.
    A tag still open at the cut is closed there and opened again at the start of the next part,
    so a code block or a bold run that spans the cut keeps its formatting on both sides.
    """
    parts: list[str] = []
    current: list[tuple[str, str, int]] = []
    size = 0
    open_tags: list[tuple[str, str]] = []
    # Where the part can end, the index of its last line break with the tags open there.
    line_break: tuple[int, tuple[tuple[str, str], ...]] | None = None
    for token in _tokens(text):
        kind, raw, units = token
        if kind == 'tag':
            _track(open_tags, raw)
            current.append(token)
            continue
        if size + units > limit and size:
            index, open_at = (len(current), tuple(open_tags))
            # A part ending at its line break must still hold some text, or Telegram refuses it as empty.
            if line_break is not None and any(units for _, _, units in current[: line_break[0]]):
                index, open_at = line_break
            head, tail = current[:index], current[index:]
            if tail and tail[0][1] == '\n':
                tail = tail[1:]
            parts.append(''.join(raw for _, raw, _ in head) + ''.join(f'</{name}>' for name, _ in reversed(open_at)))
            current = [('tag', opening, 0) for _, opening in open_at] + tail
            size = sum(units for _, _, units in tail)
            line_break = None
        current.append(token)
        size += units
        if raw == '\n':
            line_break = (len(current) - 1, tuple(open_tags))
    if current or not parts:
        parts.append(''.join(raw for _, raw, _ in current))
    return parts


def without_markup(message: OutgoingMessage) -> OutgoingMessage | None:
    """The message with its HTML dropped, for text Telegram refused to parse, or None when it had none."""
    if not message.payload.get('parse_mode'):
        return None
    payload = {key: value for key, value in message.payload.items() if key != 'parse_mode'}
    for field in ('text', 'caption'):
        if field in payload:
            payload[field] = plain_text(payload[field])
    return OutgoingMessage(message.method, payload)


def without_url_buttons(message: OutgoingMessage) -> OutgoingMessage | None:
    """The message with its link buttons written into its text instead, or None when it has none.

    Telegram refuses a button whose URL it cannot open, such as a private address, and with it the whole message.
    """
    rows = (message.payload.get('reply_markup') or {}).get('inline_keyboard') or []
    links = [button for row in rows for button in row if 'url' in button]
    if not links:
        return None
    payload = dict(message.payload)
    kept = [[button for button in row if 'url' not in button] for row in rows]
    kept = [row for row in kept if row]
    if kept:
        payload['reply_markup'] = {'inline_keyboard': kept}
    else:
        payload.pop('reply_markup')
    field = 'caption' if 'caption' in payload else 'text'
    escape = _escape if payload.get('parse_mode') else str
    lines = '\n'.join(f'{escape(button["text"])}: {escape(button["url"])}' for button in links)
    payload[field] = f'{payload.get(field, "")}\n\n{lines}'.lstrip('\n')
    return OutgoingMessage(message.method, payload)


def without_photo(message: OutgoingMessage) -> OutgoingMessage | None:
    """A card's photo as a plain message of its caption and keyboard, or None when the photo carried only an image.

    Telegram refuses a photo it cannot fetch or read, and with it the card the photo was captioning.
    """
    if message.method != 'sendPhoto' or not message.payload.get('parse_mode'):
        return None
    payload = {key: value for key, value in message.payload.items() if key not in ('photo', 'caption')}
    return OutgoingMessage('sendMessage', {'text': message.payload.get('caption', ''), **payload})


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


def _text_messages(
    text: str, *, first: dict[str, typing.Any] | None = None, last: dict[str, typing.Any] | None = None
) -> list[OutgoingMessage]:
    # The first part may answer a message, the last carries the keyboard, so a reply reads and acts as one.
    parts = split_html(text, MESSAGE_MAX)
    messages: list[OutgoingMessage] = []
    for index, part in enumerate(parts):
        payload: dict[str, typing.Any] = {'text': part, 'parse_mode': PARSE_MODE}
        if index == 0:
            payload |= first or {}
        if index == len(parts) - 1:
            payload |= last or {}
        messages.append(OutgoingMessage('sendMessage', payload))
    return messages


def _tokens(text: str) -> typing.Iterator[tuple[str, str, int]]:
    # Each token is a tag, an entity, or one character, with the UTF-16 units it shows as, a tag showing as none.
    for match in _TOKEN.finditer(text):
        kind = typing.cast(str, match.lastgroup)
        raw = match.group()
        shown = '' if kind == 'tag' else html.unescape(raw) if kind == 'entity' else raw
        yield kind, raw, len(shown.encode('utf-16-le')) // 2


def _track(open_tags: list[tuple[str, str]], tag: str) -> None:
    # Keep the tags open at this point, closing the innermost one a closing tag names.
    name_match = _TAG_NAME.match(tag)
    if name_match is None:
        return
    name = name_match.group(1).lower()
    if not tag.startswith('</'):
        open_tags.append((name, tag))
        return
    for index in range(len(open_tags) - 1, -1, -1):
        if open_tags[index][0] == name:
            del open_tags[index:]
            return
