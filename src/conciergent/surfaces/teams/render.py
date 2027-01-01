import json
import typing

from conciergent.defaults import DEFAULTS
from conciergent.reply import Card, Link, Section, Suggestion


BRAND_COLOR = DEFAULTS.surface.teams.brand_color

# The markdown dialect hint injected into the agent's system prompt for this surface.
TEXT_FORMATTING_INSTRUCTION = (
    'You are replying on Microsoft Teams, which renders a subset of Markdown. '
    'Use **bold**, _italic_, `code`, ```code blocks```, [text](url) links, and "- " or "1. " for lists. '
    'Do not use # headers or tables, which Teams does not render.'
)

ADAPTIVE_CARD_CONTENT_TYPE = 'application/vnd.microsoft.card.adaptive'
_ADAPTIVE_CARD_SCHEMA = 'http://adaptivecards.io/schemas/adaptive-card.json'
# The newest schema every Teams client renders, desktop and mobile alike.
_ADAPTIVE_CARD_VERSION = '1.4'

# The key a suggestion button files its prompt under, so a tap is told apart from a typed message.
_SUGGESTION_KEY = 'conciergent_suggestion'

# Teams draws a card in its own light or dark theme and takes no custom colors,
# so the header band and the buttons use the theme's named styles instead of the brand color.
_HEADER_STYLE = 'accent'
_DESTRUCTIVE_HEADER_STYLE = 'attention'
_PRIMARY_ACTION_STYLE = 'positive'
_DESTRUCTIVE_ACTION_STYLE = 'destructive'


def build_text_activity(text: str) -> dict[str, typing.Any]:
    return {'type': 'message', 'text': text, 'textFormat': 'markdown'}


def build_card_activity(card: Card, *, destructive: bool = False) -> dict[str, typing.Any]:
    """Render a single card to a message activity holding one Adaptive Card."""
    return _card_message([card], destructive=destructive)


def build_carousel_activity(cards: list[Card]) -> dict[str, typing.Any]:
    """Render carousel cards to one message the user swipes through, each card keeping its own buttons."""
    return {**_card_message(cards, destructive=False), 'attachmentLayout': 'carousel'}


def build_typing_activity() -> dict[str, typing.Any]:
    return {'type': 'typing'}


def build_adaptive_card(card: Card, *, destructive: bool = False) -> dict[str, typing.Any]:
    """Render one card to an Adaptive Card, a header band over the body with links and suggestions as its actions."""
    body: list[dict[str, typing.Any]] = []
    if card.hero_image_url:
        body.append({'type': 'Image', 'url': card.hero_image_url, 'size': 'Stretch', 'altText': card.header})
    body.append(_build_header(card, destructive=destructive))
    for index, section in enumerate(card.sections):
        body.append(_build_section(section, separated=index > 0))
    if card.footnote:
        body.append(
            {
                'type': 'TextBlock',
                'text': card.footnote,
                'size': 'Small',
                'isSubtle': True,
                'wrap': True,
                'separator': True,
            }
        )
    adaptive_card: dict[str, typing.Any] = {
        'type': 'AdaptiveCard',
        '$schema': _ADAPTIVE_CARD_SCHEMA,
        'version': _ADAPTIVE_CARD_VERSION,
        'body': body,
    }
    actions = _build_actions(card.links, card.suggestions, destructive=destructive)
    if actions:
        adaptive_card['actions'] = actions
    return adaptive_card


def suggestion_action(suggestion: Suggestion, *, destructive: bool = False) -> dict[str, typing.Any]:
    """Render a suggestion as a button whose tap reaches the bot as a message carrying the prompt.

    The tap also posts the prompt to the chat as the user's own message, so everyone in a group sees who chose what.
    The prompt rides in the tap's value as well, which marks it as a tap, so it needs no mention to reach the bot.
    """
    action: dict[str, typing.Any] = {
        'type': 'Action.Submit',
        'title': suggestion.label,
        'data': {
            'msteams': {
                'type': 'messageBack',
                'text': suggestion.prompt,
                'displayText': suggestion.prompt,
                # Teams documents this value as JSON text inside an Adaptive Card, and hands it back as an object.
                'value': json.dumps({_SUGGESTION_KEY: suggestion.prompt}, ensure_ascii=False),
            }
        },
    }
    if destructive:
        action['style'] = _DESTRUCTIVE_ACTION_STYLE
    return action


def parse_suggestion(value: typing.Any) -> str | None:
    """Return the prompt a suggestion tap carries in its activity value, or None for anything else."""
    if isinstance(value, str):
        # A client that does not unpack the JSON text hands it back as it was sent.
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    prompt = value.get(_SUGGESTION_KEY)
    return prompt if isinstance(prompt, str) and prompt else None


def _card_message(cards: list[Card], *, destructive: bool) -> dict[str, typing.Any]:
    return {
        'type': 'message',
        # A card has no text of its own, so the header is what a notification and the chat list preview show.
        'summary': cards[0].header,
        'attachments': [
            {'contentType': ADAPTIVE_CARD_CONTENT_TYPE, 'content': build_adaptive_card(card, destructive=destructive)}
            for card in cards
        ],
    }


def _build_header(card: Card, *, destructive: bool) -> dict[str, typing.Any]:
    items: list[dict[str, typing.Any]] = [
        {'type': 'TextBlock', 'text': card.header, 'size': 'Large', 'weight': 'Bolder', 'wrap': True}
    ]
    if card.subtitle:
        items.append({'type': 'TextBlock', 'text': card.subtitle, 'size': 'Small', 'spacing': 'None', 'wrap': True})
    return {
        'type': 'Container',
        'style': _DESTRUCTIVE_HEADER_STYLE if destructive else _HEADER_STYLE,
        # Bleed runs the band to the card's edges, as the header band does on the other surfaces.
        'bleed': True,
        'items': items,
    }


def _build_section(section: Section, *, separated: bool) -> dict[str, typing.Any]:
    items: list[dict[str, typing.Any]] = []
    if section.title:
        items.append({'type': 'TextBlock', 'text': section.title, 'weight': 'Bolder', 'wrap': True})
    if section.text:
        items.append({'type': 'TextBlock', 'text': section.text, 'wrap': True})
    # Each bullet is its own block with a literal marker, so a long item wraps under itself
    # and nothing depends on how a client reads Markdown lists.
    items.extend(
        {'type': 'TextBlock', 'text': f'• {item}', 'spacing': 'Small', 'wrap': True} for item in section.bullets
    )
    if section.facts:
        items.append(
            {'type': 'FactSet', 'facts': [{'title': fact.label, 'value': fact.value} for fact in section.facts]}
        )
    container: dict[str, typing.Any] = {'type': 'Container', 'items': items}
    if separated:
        container['separator'] = True
        container['spacing'] = 'Medium'
    return container


def _build_actions(
    links: list[Link], suggestions: list[Suggestion], *, destructive: bool
) -> list[dict[str, typing.Any]]:
    actions: list[dict[str, typing.Any]] = []
    for index, link in enumerate(links):
        action: dict[str, typing.Any] = {'type': 'Action.OpenUrl', 'title': link.label, 'url': link.url}
        if index == 0:
            action['style'] = _PRIMARY_ACTION_STYLE
        actions.append(action)
    for index, suggestion in enumerate(suggestions):
        # On a confirmation the first suggestion is the one that runs the destructive tool.
        actions.append(suggestion_action(suggestion, destructive=destructive and index == 0))
    return actions
