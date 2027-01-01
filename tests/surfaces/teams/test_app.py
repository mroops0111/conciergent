import typing

import fastapi
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from conciergent.config import build_app_config
from conciergent.group_chat import GroupChatPolicy
from conciergent.identity import ChatSurface
from conciergent.store.credential import CredentialStore
from conciergent.store.message import MessageStore
from conciergent.surfaces.base import PushSurface, SurfaceContext
from conciergent.surfaces.teams.app import DEFAULT_SERVICE_URL, Teams
from conciergent.surfaces.teams.auth import BotConnectorAuthenticator, SigningKey
from conciergent.surfaces.teams.surface import TeamsConnector, TeamsConversation, TeamsMessenger, TeamsReplySurface
from tests.conftest import StubRunner, tasks_card
from tests.surfaces.teams.conftest import (
    ACCESS_TOKEN,
    APP_ID,
    CHANNEL,
    GROUP_CHAT,
    KEY_ID,
    PERSONAL_CHAT,
    RecordingConnectorApi,
    StaticSigningKeys,
    StaticTokenSource,
    issue_token,
    message_activity,
)


_STORE = {'messages_url': 'redis://localhost:6379/0', 'credentials_url': 'postgresql+asyncpg://localhost/db'}
_MINIMAL_CONFIG = {'agent': {'model': 'gpt-4o-mini', 'system_prompt': 'be helpful'}, 'store': _STORE}
_CREDENTIALS = {'enabled': True, 'app_id': APP_ID, 'app_password': 's3cret'}


def _config(teams: dict[str, typing.Any], **sections: typing.Any) -> dict[str, typing.Any]:
    return {**_MINIMAL_CONFIG, 'surface': {'teams': teams}, **sections}


def _push(to: str) -> dict[str, typing.Any]:
    return {'name': 'daily-digest', 'prompt': 'Summarize today.', 'target': {'surface': 'teams', 'to': to}}


def _teams(api: RecordingConnectorApi, **overrides: typing.Any) -> Teams:
    connector = TeamsConnector(StaticTokenSource(), transport=api.transport)
    return Teams(app_id=APP_ID, connector=connector, **overrides)


def test_teams_is_off_by_default_and_needs_no_credentials_until_enabled():
    config = build_app_config(_MINIMAL_CONFIG)

    assert config.surface.teams.enabled is False
    assert config.surface.teams.service_url == DEFAULT_SERVICE_URL


@pytest.mark.parametrize(
    ('teams', 'message'),
    [
        ({'app_id': APP_ID}, 'app_id and app_password are required'),
        ({'app_password': 's3cret'}, 'app_id and app_password are required'),
        ({**_CREDENTIALS, 'service_url': 'http://smba.example.com/'}, 'String should match pattern'),
        ({**_CREDENTIALS, 'service_url': ''}, 'String should match pattern'),
    ],
    ids=['no-secret', 'no-app-id', 'plain-http-service-url', 'empty-service-url'],
)
def test_an_enabled_teams_needs_its_credentials_and_an_https_service_url(teams: dict[str, typing.Any], message: str):
    with pytest.raises(ValueError, match=message):
        build_app_config(_config({'enabled': True, **teams}))


def test_teams_builds_its_surface_with_the_group_chat_policy():
    group_chats = {'enabled': True, 'reply_trigger': 'every_message'}
    config = build_app_config(_config({**_CREDENTIALS, 'tenant_id': 'tenant-1', 'group_chats': group_chats}))

    [surface] = config.surface.enabled_surfaces()

    assert isinstance(surface, Teams)
    assert surface.name is ChatSurface.teams
    assert surface.group_chat_policy == GroupChatPolicy(enabled=True, reply_trigger='every_message')
    assert config.surface.group_chats_enabled()


@pytest.mark.parametrize('to', [PERSONAL_CHAT, GROUP_CHAT, CHANNEL, f'{CHANNEL};messageid=1700000000001'])
def test_a_push_can_target_any_teams_conversation(to: str):
    (push,) = build_app_config(_config(_CREDENTIALS, pushes=[_push(to)])).pushes

    assert push.target.surface is ChatSurface.teams


@pytest.mark.parametrize('to', ['C1', '29:a-user-id', 'someone@example.com', '19:with space@thread.v2'])
def test_a_push_to_anything_but_a_conversation_id_fails_the_config(to: str):
    with pytest.raises(
        ValueError, match='push daily-digest: a Teams chat id is a conversation id starting with a: or 19:'
    ):
        build_app_config(_config(_CREDENTIALS, pushes=[_push(to)]))


def test_a_push_cannot_target_a_disabled_teams():
    with pytest.raises(ValueError, match='targets teams, which is not enabled'):
        build_app_config(_config({'enabled': False}, pushes=[_push(PERSONAL_CHAT)]))


def test_teams_can_push():
    assert issubclass(Teams, PushSurface)


@pytest.mark.parametrize(
    ('to', 'conversation'),
    [
        (PERSONAL_CHAT, 'teams:chat:a%3Apersonal-1'),
        (GROUP_CHAT, 'teams:chat:19%3Agroup-1%40thread.v2'),
        (CHANNEL, 'teams:chat:19%3Achannel-1%40thread.tacv2'),
        (f'{CHANNEL};messageid=1700000000001', 'teams:chat:19%3Achannel-1%40thread.tacv2'),
    ],
    ids=['personal', 'group', 'channel', 'thread'],
)
def test_a_push_joins_the_history_the_chat_itself_uses(to: str, conversation: str):
    assert Teams.push_conversation(to) == conversation


async def test_a_push_is_sent_through_the_configured_service_url_without_a_typing_indicator():
    api = RecordingConnectorApi()
    teams = _teams(api, service_url='https://smba.example.com/teams', brand_color='#123456')
    thread = f'{CHANNEL};messageid=1700000000001'

    async with teams.push_target(thread) as target:
        await target.surface.show_processing()
        await target.surface.send_card(tasks_card())

    assert target.conversation == Teams.push_conversation(CHANNEL)
    assert target.surface.brand_color == '#123456'
    [sent] = api.sent
    assert sent.activity['summary'] == 'Tasks'
    assert (sent.service_url, sent.conversation_id) == ('https://smba.example.com/teams/', thread)
    assert sent.authorization == f'Bearer {ACCESS_TOKEN}'


async def test_a_push_the_bot_connector_refuses_fails_loudly():
    api = RecordingConnectorApi()
    api.status_code = 403

    with pytest.raises(httpx.HTTPStatusError):
        async with _teams(api).push_target(PERSONAL_CHAT) as target:
            await target.surface.send_text('hello')


async def test_the_webhook_and_pushes_share_one_access_token(
    message_store: MessageStore, signing_key: rsa.RSAPrivateKey
):
    api = RecordingConnectorApi()
    tokens = StaticTokenSource()
    keys = StaticSigningKeys({KEY_ID: SigningKey(key=signing_key.public_key(), endorsements=frozenset({'msteams'}))})
    teams = Teams(
        app_id=APP_ID,
        authenticator=BotConnectorAuthenticator(APP_ID, keys),
        connector=TeamsConnector(tokens, transport=api.transport),
    )
    context = SurfaceContext(
        message_store=message_store,
        credential_store=typing.cast(CredentialStore, None),
        runner=StubRunner().as_runner(),
        compactor=None,
        base_url='https://bot.example.com',
    )
    app = fastapi.FastAPI()
    for router in teams.build_routers(context):
        app.include_router(router)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        headers = {'Authorization': f'Bearer {issue_token(signing_key)}'}
        response = await client.post('/teams/messages', json=message_activity('hi'), headers=headers)
    async with teams.push_target(PERSONAL_CHAT) as target:
        await target.surface.send_text('pushed')

    assert response.status_code == 200
    assert [sent.activity.get('text') for sent in api.messages] == ['echo hi', 'pushed']
    assert {sent.authorization for sent in api.sent} == {f'Bearer {ACCESS_TOKEN}'}
    assert tokens.requests == len(api.sent)


def test_the_reply_surface_exposes_the_color_charts_are_tinted_in():
    """Reading the brand color sends nothing, so the surface needs no working conversation."""
    surface = TeamsReplySurface(typing.cast(TeamsConversation, None), brand_color='#123456')

    assert surface.brand_color == '#123456'
    assert 'Microsoft Teams' in surface.text_formatting_instruction


async def test_a_conversation_id_is_escaped_as_one_path_segment():
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handle)
    async with TeamsMessenger('https://smba.example.com/teams/', StaticTokenSource(), transport=transport) as messenger:
        await messenger.send(f'{CHANNEL};messageid=17/../x', {'type': 'message', 'text': 'hi'})

    assert seen == ['/teams/v3/conversations/19%3Achannel-1%40thread.tacv2%3Bmessageid%3D17%2F..%2Fx/activities']
