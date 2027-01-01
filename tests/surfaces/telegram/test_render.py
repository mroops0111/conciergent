import re

import pydantic
import pytest

from conciergent import i18n
from conciergent.i18n.lang import Lang
from conciergent.reply import Card, Carousel, Fact, Link, Section, Suggestion
from conciergent.surfaces.telegram import render


def test_a_card_lays_out_as_escaped_html_in_section_order():
    card = Card(
        header='Q&A <Report>',
        subtitle='Yesterday',
        sections=[
            Section(title='Totals', facts=[Fact(label='Orders', value='42')]),
            Section(text='a < b', bullets=['one', 'two']),
        ],
        footnote='Active only',
    )

    assert render.card_html(card) == (
        '<b>Q&amp;A &lt;Report&gt;</b>\n<i>Yesterday</i>\n\n'
        '<b>Totals</b>\nOrders: <b>42</b>\n\n'
        'a &lt; b\n• one\n• two\n\n'
        '<i>Active only</i>'
    )


def test_a_confirmation_is_marked_by_a_warning_sign():
    card = Card(header='Confirm', sections=[Section(text='Delete it?')])

    assert render.card_html(card, destructive=True).startswith('⚠️ <b>Confirm</b>')


def test_links_and_suggestions_become_an_inline_keyboard_one_button_per_row():
    card = Card(
        header='Task',
        sections=[Section(text='body')],
        links=[Link(label='Open', url='https://example.com')],
        suggestions=[Suggestion(label='More', prompt='Show more'), Suggestion(label='Less', prompt='Show less')],
    )

    keyboard = render.inline_keyboard(card, scope='open')

    assert keyboard == {
        'inline_keyboard': [
            [{'text': 'Open', 'url': 'https://example.com'}],
            [{'text': 'More', 'callback_data': render.suggestion_callback_data('open', 'Show more')}],
            [{'text': 'Less', 'callback_data': render.suggestion_callback_data('open', 'Show less')}],
        ]
    }


def test_a_confirmations_choices_sit_side_by_side():
    card = Card(
        header='Confirm',
        sections=[Section(text='Sure?')],
        suggestions=[Suggestion(label='Confirm', prompt='Confirm'), Suggestion(label='Cancel', prompt='Cancel')],
    )

    keyboard = render.inline_keyboard(card, scope='exclusive', destructive=True)

    assert keyboard is not None
    assert [len(row) for row in keyboard['inline_keyboard']] == [2]


def test_a_card_without_buttons_has_no_keyboard():
    assert render.inline_keyboard(Card(header='H', sections=[Section(text='t')]), scope='open') is None


def test_callback_data_carries_the_prompt_itself():
    data = render.suggestion_callback_data('exclusive', 'Show a: b')

    assert render.parse_suggestion_callback(data) == ('exclusive', 'Show a: b')


def test_the_longest_prompt_telegrams_suggestion_allows_fits_the_callback_cap():
    prompt = '顯' * (render.SUGGESTION_PROMPT_MAX_BYTES // 3)

    suggestion = render.TelegramSuggestion(label='Pick', prompt=prompt)

    assert len(render.suggestion_callback_data('exclusive', suggestion.prompt).encode()) <= render.CALLBACK_DATA_MAX


def test_telegrams_suggestion_refuses_a_prompt_its_button_cannot_carry():
    with pytest.raises(pydantic.ValidationError, match='bytes in UTF-8'):
        render.TelegramSuggestion(label='Pick', prompt='顯' * (render.SUGGESTION_PROMPT_MAX_BYTES // 3 + 1))


@pytest.mark.parametrize('lang', [None, *Lang])
def test_the_confirmation_choices_fit_a_button(lang: Lang | None):
    # The runner builds the approval card itself, so its prompts never pass through the narrowed suggestion.
    for key in ('approval.confirm', 'approval.cancel'):
        render.TelegramSuggestion(label='x', prompt=i18n.t(key, lang))


def test_telegram_rebuilds_the_card_and_carousel_around_its_suggestion():
    card = render.REPLY_COMPONENTS.resolve(Card)
    carousel = render.REPLY_COMPONENTS.resolve(Carousel)

    assert issubclass(card, Card)
    assert issubclass(carousel, Carousel)
    assert card.model_fields['suggestions'].annotation == list[render.TelegramSuggestion]
    assert carousel.model_fields['fallback'].annotation is card


def test_other_callback_data_is_not_a_suggestion():
    assert render.parse_suggestion_callback('other:e:abc') is None
    assert render.parse_suggestion_callback('sg:x:abc') is None
    assert render.parse_suggestion_callback('sg:o:') is None


def test_a_hero_card_goes_out_as_a_captioned_photo():
    card = Card(header='Chart', hero_image_url='https://example.com/c.png', sections=[Section(text='t')])

    [message] = render.card_messages(card)

    assert message.method == 'sendPhoto'
    assert message.payload['photo'] == 'https://example.com/c.png'
    assert message.payload['caption'].startswith('<b>Chart</b>')


def test_a_body_too_long_for_a_caption_follows_the_photo_with_the_keyboard():
    card = Card(
        header='Chart',
        hero_image_url='https://example.com/c.png',
        sections=[Section(bullets=['x' * 150] * 10)],
        suggestions=[Suggestion(label='More', prompt='More')],
    )

    photo, body = render.card_messages(card)

    assert photo == render.OutgoingMessage('sendPhoto', {'photo': 'https://example.com/c.png'})
    assert body.method == 'sendMessage'
    assert 'reply_markup' in body.payload


def test_long_text_splits_at_line_breaks_and_only_the_first_part_replies():
    text = '\n'.join(['y' * 1000] * 6)

    messages = render.text_messages(text, reply_to_message_id=7)

    assert len(messages) == 2
    assert all(render.visible_length(message.payload['text']) <= render.MESSAGE_MAX for message in messages)
    assert messages[0].payload['reply_parameters']['message_id'] == 7
    assert 'reply_parameters' not in messages[1].payload
    assert '\n'.join(message.payload['text'] for message in messages) == text


def _balanced(part: str) -> bool:
    """Whether every Telegram tag opened in the part is closed in it, in order."""
    stack: list[str] = []
    for match in re.finditer(r'<(/?)([a-z-]+)[^>]*>', part):
        closing, name = match.groups()
        if not closing:
            stack.append(name)
        elif not stack or stack.pop() != name:
            return False
    return not stack


def test_a_tag_spanning_the_cut_is_closed_and_reopened_around_it():
    code = '\n'.join(f'line {index}' for index in range(40))
    text = f'intro\n<pre><code class="language-python">{code}</code></pre>\nafter'

    parts = render.split_html(text, 100)

    assert len(parts) > 2
    assert all(_balanced(part) for part in parts)
    assert all(render.visible_length(part) <= 100 for part in parts)
    assert all(part.count('<pre>') == 1 for part in parts[1:-1])
    assert parts[1].startswith('<pre><code class="language-python">')
    # Only the line breaks at the cuts are gone, so the text reads the same.
    assert ''.join(render.plain_text(part) for part in parts).replace('\n', '') == render.plain_text(text).replace(
        '\n', ''
    )


def test_a_hard_cut_never_splits_a_tag_or_an_entity():
    text = '<b>' + 'a&amp;b ' * 40 + '</b>'

    parts = render.split_html(text, 50)

    assert all(_balanced(part) for part in parts)
    # Once whole entities are taken out, no stray & of a broken one is left in any part.
    assert all('&' not in re.sub(r'&[a-z]+;', '', part) for part in parts)
    assert all(re.sub(r'</?b>', '', part).count('<') == 0 for part in parts)
    assert ''.join(render.plain_text(part) for part in parts) == render.plain_text(text)


def test_length_is_counted_in_utf16_units_as_telegram_counts_it():
    text = '😀' * 3000

    parts = render.split_html(text, render.MESSAGE_MAX)

    assert render.visible_length(text) == 6000
    assert [render.visible_length(part) for part in parts] == [4096, 1904]


def test_tags_do_not_count_toward_the_length():
    assert render.visible_length('<b>ab</b> &amp; <a href="https://x">c</a>') == 6


def test_the_plain_text_fallback_keeps_a_bare_angle_bracket():
    assert render.plain_text('<b>a</b> &amp; <i>b') == 'a & b'
    assert render.plain_text('qty < 10 and price > 5') == 'qty < 10 and price > 5'


def test_a_card_too_long_for_one_message_splits_with_the_keyboard_on_the_last_part():
    card = Card(
        header='Long',
        sections=[Section(title=f'Part {index}', bullets=['z' * 100] * 10) for index in range(6)],
        suggestions=[Suggestion(label='More', prompt='More')],
    )

    messages = render.card_messages(card)

    assert len(messages) == 2
    assert all(_balanced(message.payload['text']) for message in messages)
    assert 'reply_markup' not in messages[0].payload
    assert 'reply_markup' in messages[1].payload


def test_a_carousel_is_one_message_whose_first_pick_takes_every_option():
    options = [
        Card(
            header=f'Option {index}',
            sections=[Section(text='t')],
            suggestions=[Suggestion(label=f'Use {index}', prompt=f'Use {index}')],
        )
        for index in range(3)
    ]

    [message] = render.carousel_messages(options)

    assert message.method == 'sendMessage'
    assert all(f'<b>Option {index}</b>' in message.payload['text'] for index in range(3))
    rows = message.payload['reply_markup']['inline_keyboard']
    assert [render.parse_suggestion_callback(row[0]['callback_data']) for row in rows] == [
        ('exclusive', f'Use {index}') for index in range(3)
    ]


def test_a_carousel_with_images_sends_each_option_whole():
    def option(index: int, image: bool) -> Card:
        url = f'https://example.com/{index}.png' if image else None
        suggestions = [Suggestion(label=f'Use {index}', prompt=f'Use {index}')]
        return Card(header=f'O{index}', hero_image_url=url, sections=[Section(text='t')], suggestions=suggestions)

    messages = render.carousel_messages([option(0, True), option(1, False)])

    assert [message.method for message in messages] == ['sendPhoto', 'sendMessage']
    assert messages[0].payload['photo'] == 'https://example.com/0.png'
    assert all(
        render.parse_suggestion_callback(message.payload['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        == ('exclusive', f'Use {index}')
        for index, message in enumerate(messages)
    )


def test_a_carousel_takes_the_first_layout_that_fits():
    class EveryCarousel(render.CarouselLayout):
        def fits(self, cards: list[Card]) -> bool:
            return True

        def messages(self, cards: list[Card]) -> list[render.OutgoingMessage]:
            return [render.OutgoingMessage('sendMessage', {'text': f'{len(cards)} options'})]

    cards = [Card(header='H', sections=[Section(text='t')])]

    assert render.carousel_messages(cards, layouts=(EveryCarousel(), *render.CAROUSEL_LAYOUTS)) == [
        render.OutgoingMessage('sendMessage', {'text': '1 options'})
    ]


def test_a_refused_link_button_is_written_into_the_text():
    card = Card(
        header='Authorize',
        sections=[Section(text='Tap below')],
        links=[Link(label='Sign in', url='http://localhost:8000/auth?a=1&b=2')],
        suggestions=[Suggestion(label='Later', prompt='Later')],
    )
    [message] = render.card_messages(card)

    fallback = render.without_url_buttons(message)

    assert fallback is not None
    assert fallback.payload['text'].endswith('Sign in: http://localhost:8000/auth?a=1&amp;b=2')
    assert fallback.payload['reply_markup']['inline_keyboard'] == [
        [message.payload['reply_markup']['inline_keyboard'][1][0]]
    ]
    assert render.without_url_buttons(render.text_messages('no links')[0]) is None


def test_a_refused_photo_leaves_its_caption_and_keyboard_or_nothing():
    card = Card(
        header='Chart',
        hero_image_url='https://example.com/c.png',
        sections=[Section(text='t')],
        suggestions=[Suggestion(label='More', prompt='More')],
    )
    [photo] = render.card_messages(card)

    fallback = render.without_photo(photo)

    assert fallback is not None
    assert fallback.method == 'sendMessage'
    assert fallback.payload['text'] == photo.payload['caption']
    assert fallback.payload['reply_markup'] == photo.payload['reply_markup']
    assert render.without_photo(render.OutgoingMessage('sendPhoto', {'photo': 'https://example.com/c.png'})) is None
