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
    assert all(len(message.payload['text']) <= render.MESSAGE_MAX for message in messages)
    assert messages[0].payload['reply_parameters']['message_id'] == 7
    assert 'reply_parameters' not in messages[1].payload
    assert '\n'.join(message.payload['text'] for message in messages) == text


def test_plain_text_drops_tags_and_entities():
    assert render.plain_text('<b>a</b> &amp; <i>b') == 'a & b'
