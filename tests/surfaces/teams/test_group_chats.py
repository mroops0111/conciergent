import typing

import pytest
from pydantic_ai.models.test import TestModel

from conciergent import i18n
from conciergent.agent.runner import ChatRunner
from conciergent.chat_context import DirectChatContext, GroupChatContext
from conciergent.group_chat import GroupChatPolicy
from conciergent.i18n.lang import Lang
from conciergent.store.credential import CredentialStore
from tests.conftest import destructive_server
from tests.surfaces.teams.conftest import (
    BOT_MENTION,
    CHANNEL,
    GROUP_CHAT,
    BuildHarness,
    TeamsHarness,
    bot_mention,
    channel_conversation,
    group_conversation,
    installation_activity,
    message_activity,
    suggestion_tap,
)


GROUP_CHATS_ON = GroupChatPolicy(enabled=True)
GROUP_CONVERSATION = 'teams:chat:19%3Agroup-1%40thread.v2'
CHANNEL_CONVERSATION = 'teams:chat:19%3Achannel-1%40thread.tacv2'


def _addressed(text: str, *, activity_id: str = 'g1', **fields: typing.Any) -> dict[str, typing.Any]:
    """A group message that opens by mentioning the bot."""
    fields.setdefault('conversation', group_conversation())
    return message_activity(f'{BOT_MENTION} {text}', activity_id=activity_id, entities=[bot_mention()], **fields)


@pytest.fixture
async def group_harness(teams_app: BuildHarness) -> TeamsHarness:
    return await teams_app(group_chat_policy=GROUP_CHATS_ON)


async def test_group_chats_are_off_unless_turned_on(harness: TeamsHarness) -> None:
    await harness.post(_addressed('hello'))
    await harness.post(_addressed('hello', activity_id='c1', conversation=channel_conversation()))

    assert harness.agent.inputs == [] and harness.api.sent == []


async def test_a_mention_runs_a_group_turn_with_the_mention_stripped(group_harness: TeamsHarness) -> None:
    await group_harness.post(_addressed('what is up'))

    assert group_harness.agent.inputs == ['what is up']
    call = group_harness.agent.calls[0]
    assert call['principal'] == 'teams:aad-user-1'
    assert call['speaker'] == 'Amy'
    assert isinstance(call['chat_context'], GroupChatContext)
    assert await group_harness.message_store.load_history(GROUP_CONVERSATION)
    assert group_harness.api.messages[0].conversation_id == GROUP_CHAT


async def test_a_message_that_does_not_mention_the_bot_is_not_for_it(group_harness: TeamsHarness) -> None:
    await group_harness.post(message_activity('just chatting', conversation=group_conversation()))
    someone_else = {'type': 'mention', 'mentioned': {'id': '29:someone'}, 'text': '<at>Bo</at>'}
    await group_harness.post(
        message_activity(
            '<at>Bo</at> lunch?', activity_id='g2', conversation=group_conversation(), entities=[someone_else]
        )
    )

    assert group_harness.agent.inputs == [] and group_harness.api.sent == []


async def test_every_mention_of_the_bot_is_removed_and_other_mentions_stay(group_harness: TeamsHarness) -> None:
    other = {'type': 'mention', 'mentioned': {'id': '29:someone', 'name': 'Bo'}, 'text': '<at>Bo</at>'}
    text = f'{BOT_MENTION} ask <at>Bo</at> too, {BOT_MENTION}'

    await group_harness.post(
        message_activity(text, conversation=group_conversation(), entities=[bot_mention(), other, bot_mention()])
    )

    assert group_harness.agent.inputs == ['ask <at>Bo</at> too,']


async def test_a_mention_alone_starts_no_turn(group_harness: TeamsHarness) -> None:
    await group_harness.post(_addressed(''))

    assert group_harness.agent.inputs == []


async def test_a_mention_without_its_markup_still_reaches_the_bot(group_harness: TeamsHarness) -> None:
    entity = {'type': 'mention', 'mentioned': {'id': '28:bot'}}

    await group_harness.post(message_activity('status please', conversation=group_conversation(), entities=[entity]))

    assert group_harness.agent.inputs == ['status please']


async def test_every_message_mode_answers_without_a_mention(teams_app: BuildHarness) -> None:
    harness = await teams_app(group_chat_policy=GroupChatPolicy(enabled=True, reply_trigger='every_message'))

    await harness.post(message_activity('no mention here', conversation=group_conversation()))
    await harness.post(_addressed('with one', activity_id='g2'))

    assert harness.agent.inputs == ['no mention here', 'with one']


async def test_a_suggestion_tap_needs_no_mention(group_harness: TeamsHarness) -> None:
    await group_harness.post(suggestion_tap('List more tasks', conversation=group_conversation()))

    assert group_harness.agent.inputs == ['List more tasks']


async def test_a_member_without_a_name_keeps_a_stable_label(group_harness: TeamsHarness) -> None:
    await group_harness.post(_addressed('hi', sender_name=None))

    assert group_harness.agent.calls[0]['speaker'] == 'user-er-1'


async def test_a_channel_thread_is_answered_in_place_and_shares_the_channel_history(
    group_harness: TeamsHarness,
) -> None:
    first_thread = f'{CHANNEL};messageid=1700000000001'
    second_thread = f'{CHANNEL};messageid=1700000000002'

    await group_harness.post(_addressed('first', activity_id='c1', conversation=channel_conversation(first_thread)))
    await group_harness.post(_addressed('second', activity_id='c2', conversation=channel_conversation(second_thread)))

    # Each reply lands in the thread it answers.
    assert [sent.conversation_id for sent in group_harness.api.messages] == [first_thread, second_thread]
    # Both turns join the one history a push to the channel joins too.
    contexts = [call['chat_context'].conversation for call in group_harness.agent.calls]
    assert contexts == [CHANNEL_CONVERSATION, CHANNEL_CONVERSATION]
    assert len(group_harness.agent.calls[1]['history']) == 1


async def test_a_direct_chat_stays_direct_when_group_chats_are_on(group_harness: TeamsHarness) -> None:
    await group_harness.post(message_activity('just us'))

    assert isinstance(group_harness.agent.calls[0]['chat_context'], DirectChatContext)


async def test_a_group_turn_is_dropped_when_a_tool_needs_a_user_authorization(group_harness: TeamsHarness) -> None:
    group_harness.agent.credential_free = False

    await group_harness.post(_addressed('hello'))

    assert group_harness.agent.inputs == [] and group_harness.api.sent == []


async def test_adding_the_bot_to_a_group_greets_no_one(group_harness: TeamsHarness) -> None:
    await group_harness.post(installation_activity(conversation=group_conversation()))
    await group_harness.post(installation_activity(activity_id='c1', conversation=channel_conversation()))

    assert group_harness.agent.bootstrapped == [] and group_harness.api.sent == []


async def test_only_the_member_who_asked_can_confirm_a_destructive_tool(
    teams_app: BuildHarness, credential_store: CredentialStore
) -> None:
    calls: list[int] = []
    runner = ChatRunner(
        model=TestModel(call_tools=['delete_it']),
        system_prompt='x',
        mcp_servers=[destructive_server(calls)],
        credential_store=credential_store,
        redirect_uri='https://bot.example.com/oauth/mcp/callback',
    )
    harness = await teams_app(runner=runner, group_chat_policy=GROUP_CHATS_ON)
    confirm = i18n.t('approval.confirm', Lang.EN)
    someone_else = {'from': {'id': '29:user-2', 'aadObjectId': 'aad-user-2', 'name': 'Bo'}}

    await harness.post(_addressed('delete it'))
    [approval] = harness.replies
    assert approval['attachments'][0]['content']['actions'][0]['style'] == 'destructive'

    # Another member's tap on the card resolves nothing and is dropped without a word.
    await harness.post(suggestion_tap(confirm, activity_id='g2', conversation=group_conversation(), **someone_else))
    assert calls == [] and len(harness.replies) == 1

    await harness.post(suggestion_tap(confirm, activity_id='g3', conversation=group_conversation()))
    assert calls != []
