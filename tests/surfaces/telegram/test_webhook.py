from conciergent import i18n
from conciergent.i18n.lang import Lang
from conciergent.surfaces.telegram.surface import TelegramApiError
from tests.surfaces.telegram.conftest import TelegramHarness, message_update, user


async def test_a_text_message_runs_a_turn_and_replies_as_html(harness: TelegramHarness):
    response = await harness.post(message_update('hi there'))

    assert response.status_code == 200
    assert harness.agent.inputs == ['hi there']
    assert harness.agent.calls[0]['principal'] == 'telegram:42'
    assert harness.agent.calls[0]['chat_context'].conversation == 'telegram:42'
    [reply] = harness.sent()
    assert reply.payload == {'chat_id': '42', 'text': 'echo hi there', 'parse_mode': 'HTML'}


async def test_typing_shows_while_the_turn_runs(harness: TelegramHarness):
    await harness.post(message_update())

    methods = [call.method for call in harness.calls]
    assert methods.index('sendChatAction') < methods.index('sendMessage')


async def test_a_missing_or_wrong_secret_is_rejected(harness: TelegramHarness):
    assert (await harness.post(message_update(), secret=None)).status_code == 401
    assert (await harness.post(message_update(), secret='forged')).status_code == 401
    assert harness.agent.inputs == []


async def test_a_redelivered_update_is_dropped(harness: TelegramHarness):
    update = message_update(update_id=77)

    await harness.post(update)
    await harness.post(update)

    assert harness.agent.inputs == ['hello']


async def test_non_text_messages_and_other_bots_are_ignored(harness: TelegramHarness):
    sticker = message_update(update_id=3)
    del sticker['message']['text']
    await harness.post(sticker)
    await harness.post(message_update(update_id=4, sender={**user(), 'is_bot': True}))

    assert harness.agent.inputs == []


async def test_start_bootstraps_and_greets_instead_of_running_a_turn(harness: TelegramHarness):
    await harness.post(message_update('/start'))

    assert harness.agent.inputs == []
    assert harness.agent.bootstrapped == ['telegram:42']
    assert harness.sent()[0].payload['text'] == i18n.t('greeting.welcome_back', None)


async def test_start_greets_in_the_users_telegram_language(harness: TelegramHarness):
    harness.agent.bootstrap_result = True

    await harness.post(message_update('/start ref-1', sender=user(language_code='zh-hant')))

    assert harness.sent()[0].payload['text'] == i18n.t('greeting.ready', Lang.ZH_TW)


async def test_html_telegram_refuses_goes_out_as_plain_text(harness: TelegramHarness):
    harness.agent.output = '<b>unclosed & broken'
    harness.send_failures.append(TelegramApiError('sendMessage', 400, "Bad Request: can't parse entities"))

    await harness.post(message_update())

    [reply] = harness.sent()
    assert reply.payload == {'chat_id': '42', 'text': 'unclosed & broken'}


async def test_any_other_refusal_fails_the_turn_without_a_resend(harness: TelegramHarness):
    harness.send_failures.append(TelegramApiError('sendMessage', 403, 'Forbidden: bot was blocked by the user'))

    await harness.post(message_update())

    assert harness.sent() == []
