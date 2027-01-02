from conciergent import i18n
from conciergent.reply import Card, Carousel, Section, Suggestion
from conciergent.runtime import PendingApproval
from conciergent.surfaces.telegram import render
from tests.surfaces.telegram.conftest import FIRST_MESSAGE_ID, TelegramHarness, callback_update, message_update


PROMPT = '顯示 NDA-Acme 的詳細資料與目前狀態'


def _card(*prompts: str) -> Card:
    return Card(
        header='Tasks',
        sections=[Section(text='Two open tasks')],
        suggestions=[Suggestion(label=f'Pick {index}', prompt=prompt) for index, prompt in enumerate(prompts)],
    )


def _buttons(harness: TelegramHarness) -> list[dict]:
    return [
        button for call in harness.sent() for row in call.payload['reply_markup']['inline_keyboard'] for button in row
    ]


async def test_a_suggestion_tap_feeds_its_prompt_back_to_the_agent(harness: TelegramHarness):
    harness.agent.output = _card(PROMPT)
    await harness.post(message_update('what is open?'))
    [button] = _buttons(harness)
    harness.agent.output = None

    await harness.post(callback_update(button['callback_data']))

    assert harness.agent.inputs == ['what is open?', PROMPT]
    assert [call.payload['callback_query_id'] for call in harness.sent('answerCallbackQuery')] == ['cq1']
    # An open suggestion keeps its buttons, so the card can be picked from again.
    assert harness.sent('editMessageReplyMarkup') == []


async def test_a_confirmation_tap_shows_the_pick_in_place_of_the_buttons(harness: TelegramHarness):
    confirm, cancel = i18n.t('approval.confirm', None), i18n.t('approval.cancel', None)
    harness.agent.output = PendingApproval(
        card=Card(
            header='Confirm',
            sections=[Section(text='Delete?')],
            suggestions=[Suggestion(label=confirm, prompt=confirm), Suggestion(label=cancel, prompt=cancel)],
        ),
        state={'parked': True},
    )
    await harness.post(message_update('delete it'))
    [card] = harness.sent()
    assert card.payload['text'].startswith('⚠️')
    keyboard = card.payload['reply_markup']
    harness.agent.output = None

    await harness.post(
        callback_update(keyboard['inline_keyboard'][0][0]['callback_data'], message_id=55, keyboard=keyboard)
    )

    assert harness.agent.inputs[-1] == confirm
    assert harness.agent.calls[-1]['pending_approval'] == {'parked': True}
    [edit] = harness.sent('editMessageReplyMarkup')
    assert edit.payload['message_id'] == 55
    assert edit.payload['reply_markup'] == render.status_keyboard(
        i18n.t('telegram.interaction.selected', None, label=confirm)
    )


async def test_the_status_button_of_an_ended_choice_does_nothing(harness: TelegramHarness):
    await harness.post(callback_update(render.INERT_CALLBACK_DATA))

    assert harness.agent.inputs == []
    assert [call.payload['text'] for call in harness.sent('answerCallbackQuery')] == [None]


async def test_a_carousel_without_images_is_one_message_whose_pick_ends_the_choice(harness: TelegramHarness):
    harness.agent.output = Carousel(options=[_card('First'), _card('Second')], fallback=_card('Neither'))
    await harness.post(message_update())
    [carousel] = harness.sent()
    keyboard = carousel.payload['reply_markup']
    harness.agent.output = None

    await harness.post(
        callback_update(
            keyboard['inline_keyboard'][1][0]['callback_data'], message_id=FIRST_MESSAGE_ID, keyboard=keyboard
        )
    )

    assert harness.agent.inputs[-1] == 'Second'
    [edit] = harness.sent('editMessageReplyMarkup')
    assert edit.payload['message_id'] == FIRST_MESSAGE_ID
    assert edit.payload['reply_markup'] == render.status_keyboard(
        i18n.t('telegram.interaction.selected', None, label='Pick 0')
    )


async def test_a_carousel_with_images_keeps_each_option_whole_and_a_pick_ends_them_all(harness: TelegramHarness):
    options = [
        Card(
            header=f'Template {index}',
            hero_image_url=f'https://example.com/{index}.png',
            sections=[Section(text='t')],
            suggestions=[Suggestion(label=f'Use {index}', prompt=f'Use {index}')],
        )
        for index in range(2)
    ]
    harness.agent.output = Carousel(options=options, fallback=_card('None of these'))
    await harness.post(message_update())
    sent = harness.sent()
    # Each option's image, body, and buttons stay in one message.
    assert [call.method for call in sent] == ['sendPhoto', 'sendPhoto', 'sendMessage']
    assert all('reply_markup' in call.payload for call in sent)
    keyboard = sent[1].payload['reply_markup']
    harness.agent.output = None

    await harness.post(
        callback_update(
            keyboard['inline_keyboard'][0][0]['callback_data'], message_id=FIRST_MESSAGE_ID + 1, keyboard=keyboard
        )
    )

    assert harness.agent.inputs[-1] == 'Use 1'
    edits = {
        call.payload['message_id']: call.payload['reply_markup'] for call in harness.sent('editMessageReplyMarkup')
    }
    assert edits == {
        FIRST_MESSAGE_ID + 1: render.status_keyboard(i18n.t('telegram.interaction.selected', None, label='Use 1')),
        FIRST_MESSAGE_ID: None,
        FIRST_MESSAGE_ID + 2: None,
    }


async def test_a_foreign_callback_is_answered_silently(harness: TelegramHarness):
    await harness.post(callback_update('something-else'))

    assert harness.agent.inputs == []
    assert [call.payload['text'] for call in harness.sent('answerCallbackQuery')] == [None]


async def test_a_redelivered_tap_runs_once(harness: TelegramHarness):
    harness.agent.output = _card('Again')
    await harness.post(message_update())
    [button] = _buttons(harness)
    tap = callback_update(button['callback_data'], update_id=90)

    await harness.post(tap)
    await harness.post(tap)

    assert harness.agent.inputs.count('Again') == 1
