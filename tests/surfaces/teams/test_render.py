import json
import typing

import pytest

from conciergent.reply import Suggestion
from conciergent.surfaces.teams import render
from tests.conftest import digest_card, make_card, tasks_card


def _content(activity: dict[str, typing.Any], index: int = 0) -> dict[str, typing.Any]:
    attachment = activity['attachments'][index]
    assert attachment['contentType'] == 'application/vnd.microsoft.card.adaptive'
    return attachment['content']


def _texts(element: typing.Any) -> list[str]:
    """Every text an Adaptive Card element shows, in reading order."""
    if isinstance(element, list):
        return [text for item in element for text in _texts(item)]
    if not isinstance(element, dict):
        return []
    own = [element['text']] if element.get('type') == 'TextBlock' else []
    return own + _texts(element.get('items')) + _texts(element.get('body'))


def test_text_goes_out_as_a_markdown_message():
    assert render.build_text_activity('**hi**') == {'type': 'message', 'text': '**hi**', 'textFormat': 'markdown'}


def test_a_card_is_one_adaptive_card_with_its_header_as_the_notification_text():
    activity = render.build_card_activity(tasks_card())

    assert activity['type'] == 'message'
    assert activity['summary'] == 'Tasks'
    assert 'attachmentLayout' not in activity
    content = _content(activity)
    assert (content['type'], content['version']) == ('AdaptiveCard', '1.4')
    assert _texts(content) == ['Tasks', 'You have two tasks.', '• Review NDA', '• Sign lease', 'Active only']


def test_a_card_header_is_a_band_in_the_theme_accent():
    header = _content(render.build_card_activity(digest_card()))['body'][0]

    assert (header['type'], header['style'], header['bleed']) == ('Container', 'accent', True)
    assert _texts(header) == ['Daily digest', 'Yesterday']


def test_sections_keep_their_order_with_a_separator_between_them():
    first, second = _content(render.build_card_activity(digest_card()))['body'][1:]

    assert 'separator' not in first
    assert second['separator'] is True
    assert first['items'][0]['text'] == 'Totals'
    assert first['items'][1] == {
        'type': 'FactSet',
        'facts': [{'title': 'Orders', 'value': '42'}, {'title': 'Revenue', 'value': '$12,300'}],
    }
    assert _texts(second) == ['Anomalies', '• #A1023 is negative']


def test_a_hero_image_sits_above_the_header():
    body = _content(render.build_card_activity(make_card(hero_image_url='https://example.com/a.png')))['body']

    assert body[0] == {'type': 'Image', 'url': 'https://example.com/a.png', 'size': 'Stretch', 'altText': 'Tasks'}
    assert body[1]['type'] == 'Container'


def test_links_come_before_suggestions_with_the_first_link_emphasized():
    actions = _content(render.build_card_activity(tasks_card()))['actions']

    assert [(action['type'], action['title']) for action in actions] == [
        ('Action.OpenUrl', 'Open'),
        ('Action.OpenUrl', 'Docs'),
        ('Action.Submit', 'More'),
    ]
    assert actions[0] == {
        'type': 'Action.OpenUrl',
        'title': 'Open',
        'url': 'https://example.com/tasks',
        'style': 'positive',
    }
    assert 'style' not in actions[1]
    assert 'style' not in actions[2]


def test_a_card_without_buttons_has_no_actions():
    assert 'actions' not in _content(render.build_card_activity(make_card()))


def test_a_confirmation_marks_its_header_and_its_first_choice_destructive():
    card = make_card(
        suggestions=[Suggestion(label='Confirm', prompt='Confirm'), Suggestion(label='Cancel', prompt='Cancel')]
    )

    content = _content(render.build_card_activity(card, destructive=True))

    assert content['body'][0]['style'] == 'attention'
    confirm, cancel = content['actions']
    assert confirm['style'] == 'destructive'
    assert 'style' not in cancel


def test_a_carousel_is_one_message_of_cards_each_keeping_its_own_buttons():
    cards = [
        make_card(header='A', suggestions=[Suggestion(label='Pick A', prompt='Choose A')]),
        make_card(header='B', suggestions=[Suggestion(label='Pick B', prompt='Choose B')]),
    ]

    activity = render.build_carousel_activity(cards)

    assert activity['attachmentLayout'] == 'carousel'
    assert activity['summary'] == 'A'
    assert [_content(activity, index)['actions'][0]['title'] for index in range(2)] == ['Pick A', 'Pick B']


def test_a_suggestion_tap_posts_its_prompt_and_is_read_back_as_a_tap():
    suggestion = Suggestion(label='詳情', prompt='顯示 NDA-Acme 的詳情')

    action = render.suggestion_action(suggestion)

    tapped = action['data']['msteams']
    assert action['title'] == '詳情'
    assert (tapped['type'], tapped['text'], tapped['displayText']) == (
        'messageBack',
        suggestion.prompt,
        suggestion.prompt,
    )
    # Teams hands the value back unpacked, and a client that does not leaves it as the JSON text it was sent as.
    assert render.parse_suggestion(json.loads(tapped['value'])) == suggestion.prompt
    assert render.parse_suggestion(tapped['value']) == suggestion.prompt


@pytest.mark.parametrize(
    'value',
    [
        None,
        '',
        'plain text',
        '[1, 2]',
        42,
        [],
        {},
        {'other': 'x'},
        {'conciergent_suggestion': ''},
        {'conciergent_suggestion': 7},
    ],
)
def test_anything_but_a_suggestion_tap_carries_no_prompt(value: typing.Any):
    assert render.parse_suggestion(value) is None


def test_typing_is_its_own_activity():
    assert render.build_typing_activity() == {'type': 'typing'}
