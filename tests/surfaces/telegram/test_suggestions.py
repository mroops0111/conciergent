from conciergent import i18n
from conciergent.reply import Card, Carousel, Section, Suggestion
from conciergent.runtime import PendingApproval
from conciergent.surfaces.telegram import render
from tests.surfaces.telegram.conftest import TelegramHarness, callback_update, message_update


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


async def test_a_confirmation_tap_drops_the_cards_buttons(harness: TelegramHarness):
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
    confirm_button = card.payload['reply_markup']['inline_keyboard'][0][0]
    harness.agent.output = None

    await harness.post(callback_update(confirm_button['callback_data'], message_id=55))

    assert harness.agent.inputs[-1] == confirm
    assert harness.agent.calls[-1]['pending_approval'] == {'parked': True}
    assert [call.payload for call in harness.sent('editMessageReplyMarkup')] == [{'chat_id': '42', 'message_id': 55}]


async def test_a_carousel_sends_each_option_as_its_own_card(harness: TelegramHarness):
    harness.agent.output = Carousel(options=[_card('First'), _card('Second')], fallback=_card('Neither'))

    await harness.post(message_update())

    sent = harness.sent()
    assert len(sent) == 3
    scopes = {render.parse_suggestion_callback(button['callback_data']) or ('none', '') for button in _buttons(harness)}
    assert {scope for scope, _ in scopes} == {'exclusive'}


async def test_an_expired_suggestion_answers_the_tap_and_runs_nothing(harness: TelegramHarness):
    await harness.post(callback_update(render.suggestion_callback_data('open', 'never stashed')))

    assert harness.agent.inputs == []
    [answer] = harness.sent('answerCallbackQuery')
    assert answer.payload['text'] == i18n.t('telegram.interaction.expired', None)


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
