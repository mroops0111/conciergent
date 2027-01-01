import collections.abc
import contextlib
import dataclasses
import json
import time
import typing
import urllib.parse

import fastapi
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from conciergent.agent.runner import ChatRunner
from conciergent.reply import Suggestion
from conciergent.store.message import MessageStore
from conciergent.surfaces.teams import render
from conciergent.surfaces.teams.auth import (
    BOT_CONNECTOR_ISSUER,
    ActivityAuthenticator,
    BotAccessTokenSource,
    BotConnectorAuthenticator,
    SigningKey,
    SigningKeySource,
)
from conciergent.surfaces.teams.surface import TeamsConnector
from conciergent.surfaces.teams.webhook import (
    ActivityHandler,
    TeamsActivityDispatcher,
    TeamsWebhookSettings,
    build_router,
    default_handlers,
)
from tests.conftest import StubRunner


APP_ID = '11111111-2222-3333-4444-555555555555'
TENANT = 'tenant-1'
SERVICE_URL = 'https://smba.trafficmanager.net/amer/'
KEY_ID = 'key-1'
BOT_ID = '28:bot'
USER_ID = '29:user-1'
USER_AAD_ID = 'aad-user-1'
PERSONAL_CHAT = 'a:personal-1'
GROUP_CHAT = '19:group-1@thread.v2'
CHANNEL = '19:channel-1@thread.tacv2'
ACCESS_TOKEN = 'bot-access-token'
BOT_MENTION = '<at>Bot</at>'


@pytest.fixture(scope='session')
def signing_key() -> rsa.RSAPrivateKey:
    """The key standing in for the Bot Connector's, generated once since making one is slow."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope='session')
def other_key() -> rsa.RSAPrivateKey:
    """A key the Bot Connector never published, for forging with."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def issue_token(
    key: rsa.RSAPrivateKey,
    *,
    key_id: str | None = KEY_ID,
    algorithm: str = 'RS256',
    **claims: typing.Any,
) -> str:
    """A token as the Bot Connector signs one for an activity, which ``claims`` replace claim by claim."""
    now = int(time.time())
    payload: dict[str, typing.Any] = {
        'iss': BOT_CONNECTOR_ISSUER,
        'aud': APP_ID,
        'serviceurl': SERVICE_URL,
        'nbf': now - 10,
        'exp': now + 600,
        **claims,
    }
    headers = {'kid': key_id} if key_id is not None else {}
    return jwt.encode(payload, key, algorithm=algorithm, headers=headers)


class StaticSigningKeys(SigningKeySource):
    """A fixed key set, standing in for the one the Bot Connector publishes."""

    def __init__(self, keys: dict[str, SigningKey]) -> None:
        self._keys = keys

    async def find(self, key_id: str) -> SigningKey | None:
        return self._keys.get(key_id)


class StaticTokenSource(BotAccessTokenSource):
    """Hands out one access token, counting how often it is asked."""

    def __init__(self, token: str = ACCESS_TOKEN) -> None:
        self._token = token
        self.requests = 0

    async def token(self) -> str:
        self.requests += 1
        return self._token


@dataclasses.dataclass(frozen=True)
class SentActivity:
    """One activity the bot posted, with where it went and the token it presented."""

    service_url: str
    conversation_id: str
    authorization: str
    activity: dict[str, typing.Any]


class RecordingConnectorApi:
    """Stands in for the Bot Connector, recording every activity posted to it."""

    def __init__(self) -> None:
        self.sent: list[SentActivity] = []
        # A status other than 200 is what the next posts are answered with.
        self.status_code = 200

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    @property
    def messages(self) -> list[SentActivity]:
        """What reached the chat, leaving out typing indicators."""
        return [sent for sent in self.sent if sent.activity['type'] == 'message']

    def _handle(self, request: httpx.Request) -> httpx.Response:
        service_url, _, rest = str(request.url).partition('v3/conversations/')
        self.sent.append(
            SentActivity(
                service_url=service_url,
                conversation_id=urllib.parse.unquote(rest.removesuffix('/activities')),
                authorization=request.headers.get('Authorization', ''),
                activity=json.loads(request.content),
            )
        )
        return httpx.Response(self.status_code, json={'id': f'sent-{len(self.sent)}'})


@dataclasses.dataclass
class TeamsHarness:
    client: httpx.AsyncClient
    agent: StubRunner
    api: RecordingConnectorApi
    message_store: MessageStore
    signing_key: rsa.RSAPrivateKey

    async def post(self, activity: typing.Any, *, authorization: str | None = None) -> httpx.Response:
        """Deliver an activity to the endpoint, signed by the Bot Connector unless a header is given."""
        if authorization is None:
            authorization = f'Bearer {issue_token(self.signing_key)}'
        return await self.client.post('/teams/messages', json=activity, headers={'Authorization': authorization})

    @property
    def replies(self) -> list[dict[str, typing.Any]]:
        return [sent.activity for sent in self.api.messages]


# A factory fixture's type, so a test can build a harness under its own settings.
BuildHarness = collections.abc.Callable[..., typing.Awaitable[TeamsHarness]]


@pytest.fixture
async def teams_app(message_store: MessageStore, signing_key: rsa.RSAPrivateKey) -> typing.AsyncIterator[BuildHarness]:
    # A factory so a test can serve the endpoint under whatever settings and collaborators it needs.
    async with contextlib.AsyncExitStack() as stack:

        async def build(
            *,
            runner: ChatRunner | None = None,
            authenticator: ActivityAuthenticator | None = None,
            endorsements: collections.abc.Iterable[str] = ('msteams',),
            extra_handlers: collections.abc.Mapping[str, ActivityHandler] | None = None,
            **settings_overrides: typing.Any,
        ) -> TeamsHarness:
            # A test can pass a real ChatRunner to drive the whole turn, the stub serves the rest.
            agent = StubRunner()
            api = RecordingConnectorApi()
            settings = TeamsWebhookSettings(**settings_overrides)
            keys = StaticSigningKeys(
                {KEY_ID: SigningKey(key=signing_key.public_key(), endorsements=frozenset(endorsements))}
            )
            dispatcher = TeamsActivityDispatcher(
                settings=settings,
                connector=TeamsConnector(StaticTokenSource(), transport=api.transport),
                handlers={
                    **default_handlers(
                        settings=settings, message_store=message_store, runner=runner or agent.as_runner()
                    ),
                    **(extra_handlers or {}),
                },
            )
            app = fastapi.FastAPI()
            app.include_router(
                build_router(
                    authenticator=authenticator or BotConnectorAuthenticator(APP_ID, keys),
                    dispatcher=dispatcher,
                    message_store=message_store,
                )
            )
            transport = httpx.ASGITransport(app=app)
            client = await stack.enter_async_context(httpx.AsyncClient(transport=transport, base_url='http://test'))
            return TeamsHarness(
                client=client, agent=agent, api=api, message_store=message_store, signing_key=signing_key
            )

        yield build


@pytest.fixture
async def harness(teams_app: BuildHarness) -> TeamsHarness:
    return await teams_app()


# Activity builders, each the shape Teams delivers, with a one-on-one chat as the default conversation.


def personal_conversation(conversation_id: str = PERSONAL_CHAT) -> dict[str, typing.Any]:
    return {'id': conversation_id, 'conversationType': 'personal', 'tenantId': TENANT}


def group_conversation(conversation_id: str = GROUP_CHAT) -> dict[str, typing.Any]:
    return {'id': conversation_id, 'conversationType': 'groupChat', 'tenantId': TENANT, 'isGroup': True}


def channel_conversation(conversation_id: str = CHANNEL) -> dict[str, typing.Any]:
    return {'id': conversation_id, 'conversationType': 'channel', 'tenantId': TENANT, 'isGroup': True}


def bot_mention(markup: str = BOT_MENTION) -> dict[str, typing.Any]:
    """A mention of the bot itself, with the markup it shows as in the message text."""
    return {'type': 'mention', 'mentioned': {'id': BOT_ID, 'name': 'Bot'}, 'text': markup}


def activity(
    type: str = 'message',
    *,
    activity_id: str | None = 'act-1',
    conversation: dict[str, typing.Any] | None = None,
    sender_name: str | None = 'Amy',
    **fields: typing.Any,
) -> dict[str, typing.Any]:
    """An activity of ``type`` from the default user, with ``fields`` set on it as given."""
    sender: dict[str, typing.Any] = {'id': USER_ID, 'aadObjectId': USER_AAD_ID}
    if sender_name is not None:
        sender['name'] = sender_name
    body: dict[str, typing.Any] = {
        'type': type,
        'channelId': 'msteams',
        'serviceUrl': SERVICE_URL,
        'from': sender,
        'recipient': {'id': BOT_ID, 'name': 'Bot'},
        'conversation': conversation or personal_conversation(),
        'locale': 'en-US',
        **fields,
    }
    if activity_id is not None:
        body['id'] = activity_id
    return body


def message_activity(text: typing.Any = 'hello', **fields: typing.Any) -> dict[str, typing.Any]:
    return activity('message', text=text, **fields)


def suggestion_tap(prompt: str, **fields: typing.Any) -> dict[str, typing.Any]:
    """The message a tapped suggestion button sends, its prompt as the text and in the value."""
    tapped = render.suggestion_action(Suggestion(label='Pick', prompt=prompt))['data']['msteams']
    # Teams unpacks the button's JSON text before it hands the value back.
    return activity('message', text=tapped['text'], value=json.loads(tapped['value']), **fields)


def installation_activity(action: str = 'add', **fields: typing.Any) -> dict[str, typing.Any]:
    return activity('installationUpdate', action=action, **fields)
