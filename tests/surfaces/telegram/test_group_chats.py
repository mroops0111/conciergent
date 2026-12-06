import pytest

from conciergent.group_chat import GroupChatPolicy
from tests.surfaces.telegram.conftest import (
    BOT,
    BuildHarness,
    TelegramHarness,
    group_chat,
    mention,
    message_update,
    user,
)


@pytest.fixture
async def group(telegram_app: BuildHarness) -> TelegramHarness:
    return await telegram_app(group_chat_policy=GroupChatPolicy(enabled=True))


async def test_groups_are_ignored_unless_enabled(harness: TelegramHarness):
    text = f'@{BOT.username} hi'
    await harness.post(message_update(text, chat=group_chat(), entities=[mention(text)]))

    assert harness.agent.inputs == []


async def test_a_mention_is_answered_with_the_mention_removed_as_a_native_reply(group: TelegramHarness):
    text = f'🙂 @{BOT.username} what is open?'

    await group.post(message_update(text, chat=group_chat(), message_id=31, entities=[mention(text)]))

    assert group.agent.inputs == ['🙂 what is open?']
    call = group.agent.calls[0]
    assert call['speaker'] == 'Ada'
    assert call['principal'] == 'telegram:42'
    assert call['chat_context'].conversation == 'telegram:group:-1001'
    [reply] = group.sent()
    assert reply.payload['chat_id'] == '-1001'
    assert reply.payload['reply_parameters'] == {'message_id': 31, 'allow_sending_without_reply': True}


async def test_the_bot_is_looked_up_once(group: TelegramHarness):
    text = f'@{BOT.username} hi'
    await group.post(message_update(text, update_id=1, chat=group_chat(), entities=[mention(text)]))
    await group.post(message_update(text, update_id=2, chat=group_chat(), entities=[mention(text)]))

    assert len(group.sent('getMe')) == 1


async def test_chatter_and_other_mentions_are_ignored(group: TelegramHarness):
    other = '@someone_else hi'
    await group.post(message_update('just chatting', update_id=1, chat=group_chat()))
    await group.post(message_update(other, update_id=2, chat=group_chat(), entities=[mention(other, 'someone_else')]))

    assert group.agent.inputs == []


async def test_a_reply_to_the_bot_is_for_the_bot(group: TelegramHarness):
    replied = {'message_id': 5, 'from': {'id': int(BOT.id), 'is_bot': True, 'first_name': 'Bot'}}

    await group.post(message_update('and tomorrow?', chat=group_chat(), reply_to_message=replied))

    assert group.agent.inputs == ['and tomorrow?']


async def test_a_text_mention_of_the_bot_is_for_the_bot(group: TelegramHarness):
    entity = {'type': 'text_mention', 'offset': 0, 'length': 3, 'user': {'id': int(BOT.id), 'is_bot': True}}

    await group.post(message_update('Bot status?', chat=group_chat(), entities=[entity]))

    assert group.agent.inputs == ['status?']


async def test_every_message_mode_answers_all_without_a_lookup(telegram_app: BuildHarness):
    harness = await telegram_app(group_chat_policy=GroupChatPolicy(enabled=True, reply_trigger='every_message'))

    await harness.post(message_update('anyone?', chat=group_chat(kind='group')))

    assert harness.agent.inputs == ['anyone?']
    assert harness.sent('getMe') == []


async def test_a_forum_topic_keeps_its_own_conversation_and_replies_inside_it(group: TelegramHarness):
    text = f'@{BOT.username} hi'

    await group.post(
        message_update(
            text,
            chat=group_chat(),
            entities=[mention(text)],
            message_thread_id=8,
            is_topic_message=True,
            sender=user(first_name='Grace'),
        )
    )

    assert group.agent.calls[0]['chat_context'].conversation == 'telegram:group:-1001:topic:8'
    assert group.sent()[0].payload['message_thread_id'] == 8
