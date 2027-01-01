import typing

import pytest

from conciergent import i18n
from conciergent.i18n.lang import Lang
from conciergent.reply import Suggestion
from conciergent.runtime import OAuthHandoffExpiredError, PendingApproval
from conciergent.surfaces.teams.activity import TeamsActivity
from conciergent.surfaces.teams.auth import ActivityAuthenticator, SigningKeysUnavailableError
from conciergent.surfaces.teams.chat import TeamsChat
from conciergent.surfaces.teams.surface import TeamsConversation, TeamsOAuthBridge
from conciergent.surfaces.teams.webhook import ActivityHandler
from tests.conftest import make_card, tasks_card
from tests.surfaces.teams.conftest import (
    ACCESS_TOKEN,
    PERSONAL_CHAT,
    SERVICE_URL,
    TENANT,
    USER_AAD_ID,
    BuildHarness,
    TeamsHarness,
    activity,
    installation_activity,
    issue_token,
    message_activity,
    personal_conversation,
    suggestion_tap,
)


PRINCIPAL = f'teams:{USER_AAD_ID}'
CONVERSATION = 'teams:chat:a%3Apersonal-1'


async def test_a_message_runs_a_turn_and_replies_into_its_conversation(harness: TeamsHarness) -> None:
    response = await harness.post(message_activity('hi there'))

    assert response.status_code == 200
    assert harness.agent.inputs == ['hi there']
    assert harness.agent.calls[0]['principal'] == PRINCIPAL
    typing_indicator, reply = harness.api.sent
    assert typing_indicator.activity == {'type': 'typing'}
    assert reply.activity == {'type': 'message', 'text': 'echo hi there', 'textFormat': 'markdown'}
    # The reply goes back to the endpoint the activity named, presenting the bot's own token.
    assert (reply.service_url, reply.conversation_id) == (SERVICE_URL, PERSONAL_CHAT)
    assert reply.authorization == f'Bearer {ACCESS_TOKEN}'
    assert await harness.message_store.load_history(CONVERSATION)


async def test_a_card_reply_goes_out_as_an_adaptive_card(harness: TeamsHarness) -> None:
    harness.agent.output = tasks_card()

    await harness.post(message_activity())

    [reply] = harness.replies
    assert reply['summary'] == 'Tasks'
    assert reply['attachments'][0]['contentType'] == 'application/vnd.microsoft.card.adaptive'


async def test_a_parked_approval_goes_out_as_a_destructive_card(harness: TeamsHarness) -> None:
    card = make_card(suggestions=[Suggestion(label='Confirm', prompt='Confirm')])
    harness.agent.output = PendingApproval(card=card, state={'parked': True})

    await harness.post(message_activity('delete it'))

    [reply] = harness.replies
    assert reply['attachments'][0]['content']['actions'][0]['style'] == 'destructive'
    assert await harness.message_store.take_approval(CONVERSATION) == {'parked': True}


async def test_a_suggestion_tap_feeds_its_prompt_back(harness: TeamsHarness) -> None:
    await harness.post(suggestion_tap('List more tasks'))

    assert harness.agent.inputs == ['List more tasks']


async def test_the_reply_language_follows_the_sender_locale(harness: TeamsHarness) -> None:
    await harness.post(message_activity(locale='zh-TW'))
    await harness.post(message_activity(activity_id='act-2', locale='xx-YY'))

    first, second = (call['chat_context'] for call in harness.agent.calls)
    assert first.conversation == second.conversation == CONVERSATION
    # The language reaches the turn through the surface, which the stub runner does not keep, so ask the bridge.
    bridges = [typing.cast(TeamsOAuthBridge, call['bridge']) for call in harness.agent.calls]
    assert [bridge._lang for bridge in bridges] == [Lang.ZH_TW, None]


@pytest.mark.parametrize(
    'authorization', ['', 'Bearer forged', 'Basic abc'], ids=['missing', 'not-a-jwt', 'wrong-scheme']
)
async def test_a_request_the_bot_connector_did_not_sign_is_rejected(harness: TeamsHarness, authorization: str) -> None:
    response = await harness.post(message_activity(), authorization=authorization)

    assert response.status_code == 401
    assert harness.agent.inputs == [] and harness.api.sent == []


async def test_a_token_cannot_vouch_for_another_service_url(harness: TeamsHarness) -> None:
    """The bot's access token goes to the activity's service URL, so a forged one must never be believed."""
    response = await harness.post(message_activity(serviceUrl='https://evil.example.com/'))

    assert response.status_code == 401
    assert harness.api.sent == []


async def test_a_token_for_another_bot_is_rejected(harness: TeamsHarness) -> None:
    token = issue_token(harness.signing_key, aud='another-bot')

    response = await harness.post(message_activity(), authorization=f'Bearer {token}')

    assert response.status_code == 401


@pytest.mark.parametrize(
    'body', ['[]', '"text"', 'not json', '{"text": 5}'], ids=['list', 'string', 'garbage', 'typed']
)
async def test_a_body_that_is_no_activity_is_refused(harness: TeamsHarness, body: str) -> None:
    response = await harness.client.post(
        '/teams/messages', content=body, headers={'Authorization': f'Bearer {issue_token(harness.signing_key)}'}
    )

    assert response.status_code == 400


async def test_unreachable_signing_keys_ask_the_bot_connector_to_deliver_again(teams_app: BuildHarness) -> None:
    class Unavailable(ActivityAuthenticator):
        async def authenticate(self, authorization: str | None, *, service_url: str, channel_id: str) -> None:
            raise SigningKeysUnavailableError('down')

    harness = await teams_app(authenticator=Unavailable())

    response = await harness.post(message_activity())

    assert response.status_code == 503
    assert harness.agent.inputs == []
    # Nothing was marked as seen, so the redelivery is not mistaken for a duplicate.
    assert not await harness.message_store.dedupe(f'teams:activity:{PERSONAL_CHAT}:act-1', ttl_seconds=60)


async def test_a_redelivered_activity_runs_once(harness: TeamsHarness) -> None:
    await harness.post(message_activity())
    await harness.post(message_activity())

    assert harness.agent.inputs == ['hello']


async def test_activity_ids_are_told_apart_by_their_conversation(harness: TeamsHarness) -> None:
    await harness.post(message_activity('one', conversation=personal_conversation('a:first')))
    await harness.post(message_activity('two', conversation=personal_conversation('a:second')))

    assert harness.agent.inputs == ['one', 'two']


async def test_id_less_activities_each_dispatch(harness: TeamsHarness) -> None:
    # Without an id there is nothing to dedupe on, so both deliveries run.
    await harness.post(message_activity('no id', activity_id=None))
    await harness.post(message_activity('no id', activity_id=None))

    assert harness.agent.inputs == ['no id', 'no id']


@pytest.mark.parametrize(
    'ignored',
    [
        message_activity(text=''),
        message_activity(text='   '),
        message_activity(text=None),
        message_activity(conversation={'id': PERSONAL_CHAT, 'conversationType': 'meeting'}),
        message_activity(conversation={'id': 'not-a-teams-id', 'conversationType': 'personal'}),
        message_activity(**{'from': {'id': ''}}),
        activity('conversationUpdate', membersAdded=[{'id': '28:bot'}]),
        activity('messageReaction', reactionsAdded=[{'type': 'like'}]),
        activity('invoke', name='adaptiveCard/action'),
    ],
    ids=[
        'empty',
        'blank',
        'null-text',
        'unknown-chat-kind',
        'malformed-chat-id',
        'no-sender',
        'conversation-update',
        'reaction',
        'invoke',
    ],
)
async def test_what_starts_no_turn_is_acknowledged_and_ignored(
    harness: TeamsHarness, ignored: dict[str, typing.Any]
) -> None:
    response = await harness.post(ignored)

    assert response.status_code == 200
    assert harness.agent.inputs == [] and harness.api.sent == []


async def test_another_channel_of_the_bot_connector_is_not_served(teams_app: BuildHarness) -> None:
    """The Bot Connector can route other channels to the same endpoint, which the Teams renderers do not serve."""
    harness = await teams_app(endorsements=['msteams', 'webchat'])

    response = await harness.post(message_activity(channelId='webchat'))

    assert response.status_code == 200
    assert harness.agent.inputs == [] and harness.api.sent == []


async def test_a_single_tenant_bot_ignores_other_tenants(teams_app: BuildHarness) -> None:
    harness = await teams_app(tenant_id=TENANT)

    await harness.post(message_activity('ours'))
    await harness.post(
        message_activity('theirs', activity_id='act-2', conversation={**personal_conversation(), 'tenantId': 'other'})
    )
    # Teams also names the tenant in the channel data, which counts when the conversation does not say.
    unnamed = {'id': PERSONAL_CHAT, 'conversationType': 'personal'}
    await harness.post(
        message_activity('ours too', activity_id='act-3', conversation=unnamed, channelData={'tenant': {'id': TENANT}})
    )
    await harness.post(message_activity('nobody', activity_id='act-4', conversation=unnamed))

    assert harness.agent.inputs == ['ours', 'ours too']


async def test_a_multi_tenant_bot_answers_any_tenant(harness: TeamsHarness) -> None:
    await harness.post(message_activity(conversation={**personal_conversation(), 'tenantId': 'other'}))

    assert harness.agent.inputs == ['hello']


async def test_a_sender_without_an_entra_id_is_known_by_the_channel_id(harness: TeamsHarness) -> None:
    await harness.post(message_activity(**{'from': {'id': '29:user-1'}}))

    assert harness.agent.calls[0]['principal'] == 'teams:29%3Auser-1'


async def test_installing_the_bot_bootstraps_and_greets_a_returning_user(harness: TeamsHarness) -> None:
    await harness.post(installation_activity())

    assert harness.agent.inputs == []
    assert harness.agent.bootstrapped == [PRINCIPAL]
    [greeting] = harness.api.sent
    assert greeting.activity['text'] == i18n.t('greeting.welcome_back', Lang.EN)
    assert greeting.conversation_id == PERSONAL_CHAT


async def test_installing_greets_ready_after_a_fresh_authorization(harness: TeamsHarness) -> None:
    harness.agent.bootstrap_result = True

    await harness.post(installation_activity(locale='zh-TW'))

    assert harness.replies[0]['text'] == i18n.t('greeting.ready', Lang.ZH_TW)


@pytest.mark.parametrize('action', ['add-upgrade', 'remove', 'remove-upgrade', ''])
async def test_only_a_fresh_installation_is_greeted(harness: TeamsHarness, action: str) -> None:
    await harness.post(installation_activity(action))

    assert harness.agent.bootstrapped == [] and harness.api.sent == []


async def test_an_abandoned_installation_authorization_sends_no_greeting(
    harness: TeamsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def expire(principal: str, *, bridge: typing.Any = None) -> bool:
        raise OAuthHandoffExpiredError

    monkeypatch.setattr(harness.agent, 'bootstrap', expire)

    response = await harness.post(installation_activity())

    assert response.status_code == 200
    assert harness.api.sent == []


async def test_the_authorize_prompt_is_a_card_with_a_link_button(
    harness: TeamsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def authorize(principal: str, *, bridge: TeamsOAuthBridge) -> bool:
        await bridge._render_authorization_ui('https://idp.example.com/authorize?state=s1')
        return True

    monkeypatch.setattr(harness.agent, 'bootstrap', authorize)

    await harness.post(installation_activity())

    prompt, greeting = harness.replies
    content = prompt['attachments'][0]['content']
    assert prompt['summary'] == i18n.t('teams.oauth.header', Lang.EN)
    assert content['body'][1]['items'][0]['text'] == i18n.t('teams.oauth.welcome_body', Lang.EN)
    assert content['actions'] == [
        {
            'type': 'Action.OpenUrl',
            'title': i18n.t('teams.oauth.button', Lang.EN),
            'url': 'https://idp.example.com/authorize?state=s1',
            'style': 'positive',
        }
    ]
    assert greeting['text'] == i18n.t('greeting.ready', Lang.EN)


async def test_a_failed_turn_is_contained(harness: TeamsHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        raise RuntimeError('boom')

    monkeypatch.setattr(harness.agent, 'run', fail)

    response = await harness.post(message_activity())

    assert response.status_code == 200


async def test_a_failed_typing_indicator_does_not_stop_the_reply(teams_app: BuildHarness) -> None:
    harness = await teams_app()
    original = harness.api._handle

    def refuse_typing(request: typing.Any) -> typing.Any:
        response = original(request)
        if harness.api.sent[-1].activity['type'] == 'typing':
            response.status_code = 429
        return response

    harness.api._handle = refuse_typing  # type: ignore[method-assign]

    await harness.post(message_activity('still here'))

    assert [reply['text'] for reply in harness.replies] == ['echo still here']


async def test_a_new_activity_type_is_one_more_handler(teams_app: BuildHarness) -> None:
    """The dispatcher knows activities only as handlers, so answering a new type changes nothing that exists."""

    class ReactionHandler(ActivityHandler):
        def wants(self, activity: TeamsActivity, chat: TeamsChat) -> bool:
            return True

        async def handle(self, activity: TeamsActivity, chat: TeamsChat, conversation: TeamsConversation) -> None:
            await conversation.send({'type': 'message', 'text': 'thanks'})

    harness = await teams_app(extra_handlers={'messageReaction': ReactionHandler()})

    await harness.post(activity('messageReaction', reactionsAdded=[{'type': 'like'}]))
    await harness.post(message_activity('and a turn', activity_id='act-2'))

    assert [reply['text'] for reply in harness.replies] == ['thanks', 'echo and a turn']
