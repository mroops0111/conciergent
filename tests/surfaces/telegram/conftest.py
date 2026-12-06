import collections.abc
import contextlib
import dataclasses
import typing

import fastapi
import httpx
import pytest

from conciergent.agent.runner import ChatRunner
from conciergent.store.message import MessageStore
from conciergent.surfaces.telegram import webhook
from conciergent.surfaces.telegram.chat import BotIdentity, ChatTarget
from conciergent.surfaces.telegram.surface import TelegramApiError
from conciergent.surfaces.telegram.webhook import TelegramWebhookSettings, build_router
from tests.conftest import StubRunner


BOT_TOKEN = '123:token'
SECRET = 'webhook-secret'
BOT = BotIdentity(id='999', username='ConciergeBot')
USER_ID = 42
GROUP_ID = -1001


@dataclasses.dataclass
class Sent:
    """One Bot API call the surface made, its method and the payload it sent."""

    method: str
    payload: dict[str, typing.Any]


@dataclasses.dataclass
class TelegramHarness:
    client: httpx.AsyncClient
    agent: StubRunner
    message_store: MessageStore
    calls: list[Sent]
    # Raised once by the next send, to simulate a Bot API refusal.
    send_failures: list[TelegramApiError]

    async def post(self, update: dict[str, typing.Any], *, secret: str | None = SECRET) -> httpx.Response:
        headers = {} if secret is None else {'X-Telegram-Bot-Api-Secret-Token': secret}
        return await self.client.post('/telegram/webhook', json=update, headers=headers)

    def sent(self, *methods: str) -> list[Sent]:
        """The calls that put a message in the chat, or only those of the given methods."""
        wanted = methods or ('sendMessage', 'sendPhoto')
        return [call for call in self.calls if call.method in wanted]


BuildHarness = collections.abc.Callable[..., typing.Awaitable[TelegramHarness]]


@pytest.fixture
async def telegram_app(
    monkeypatch: pytest.MonkeyPatch, message_store: MessageStore
) -> typing.AsyncIterator[BuildHarness]:
    async with contextlib.AsyncExitStack() as stack:

        async def build(*, runner: ChatRunner | None = None, **settings_overrides: typing.Any) -> TelegramHarness:
            agent = StubRunner()
            calls: list[Sent] = []
            send_failures: list[TelegramApiError] = []

            class RecordingMessenger:
                def __init__(self, bot_token: str, *, timeout_seconds: float = 30.0) -> None:
                    self.token = bot_token

                async def __aenter__(self) -> 'RecordingMessenger':
                    return self

                async def __aexit__(self, *exc_info: object) -> None:
                    return None

                async def send(self, target: ChatTarget, message: typing.Any) -> None:
                    if send_failures:
                        raise send_failures.pop(0)
                    payload = {'chat_id': target.chat_id, **message.payload}
                    if target.message_thread_id is not None:
                        payload['message_thread_id'] = target.message_thread_id
                    calls.append(Sent(message.method, payload))

                async def send_chat_action(self, target: ChatTarget, action: str = 'typing') -> None:
                    calls.append(Sent('sendChatAction', {'chat_id': target.chat_id, 'action': action}))

                async def answer_callback_query(self, callback_query_id: str, *, text: str | None = None) -> None:
                    calls.append(Sent('answerCallbackQuery', {'callback_query_id': callback_query_id, 'text': text}))

                async def remove_inline_keyboard(self, chat_id: str, message_id: int) -> None:
                    calls.append(Sent('editMessageReplyMarkup', {'chat_id': chat_id, 'message_id': message_id}))

                async def get_me(self) -> BotIdentity:
                    calls.append(Sent('getMe', {}))
                    return BOT

            monkeypatch.setattr(webhook, 'TelegramMessenger', RecordingMessenger)
            app = fastapi.FastAPI()
            settings = TelegramWebhookSettings(bot_token=BOT_TOKEN, webhook_secret=SECRET, **settings_overrides)
            app.include_router(
                build_router(settings=settings, message_store=message_store, runner=runner or agent.as_runner())
            )
            transport = httpx.ASGITransport(app=app)
            client = await stack.enter_async_context(httpx.AsyncClient(transport=transport, base_url='http://test'))
            return TelegramHarness(
                client=client, agent=agent, message_store=message_store, calls=calls, send_failures=send_failures
            )

        yield build


@pytest.fixture
async def harness(telegram_app: BuildHarness) -> TelegramHarness:
    return await telegram_app()


# Update builders, each the shape the Bot API delivers, with a private chat as the default.


def user(user_id: int = USER_ID, *, first_name: str = 'Ada', language_code: str | None = 'en') -> dict[str, typing.Any]:
    sender: dict[str, typing.Any] = {'id': user_id, 'is_bot': False, 'first_name': first_name}
    if language_code is not None:
        sender['language_code'] = language_code
    return sender


def private_chat(user_id: int = USER_ID) -> dict[str, typing.Any]:
    return {'id': user_id, 'type': 'private'}


def group_chat(chat_id: int = GROUP_ID, *, kind: str = 'supergroup') -> dict[str, typing.Any]:
    return {'id': chat_id, 'type': kind, 'title': 'Team'}


def message_update(
    text: str = 'hello',
    *,
    update_id: int = 1,
    message_id: int = 10,
    chat: dict[str, typing.Any] | None = None,
    sender: dict[str, typing.Any] | None = None,
    **fields: typing.Any,
) -> dict[str, typing.Any]:
    return {
        'update_id': update_id,
        'message': {
            'message_id': message_id,
            'from': sender or user(),
            'chat': chat or private_chat(),
            'date': 0,
            'text': text,
            **fields,
        },
    }


def mention(text: str, username: str = BOT.username) -> dict[str, typing.Any]:
    """A mention entity for ``@username`` where it first appears in ``text``, in UTF-16 units."""
    index = text.index(f'@{username}')
    offset = len(text[:index].encode('utf-16-le')) // 2
    return {'type': 'mention', 'offset': offset, 'length': len(username) + 1}


def callback_update(
    data: str,
    *,
    update_id: int = 2,
    query_id: str = 'cq1',
    message_id: int = 20,
    chat: dict[str, typing.Any] | None = None,
    sender: dict[str, typing.Any] | None = None,
) -> dict[str, typing.Any]:
    return {
        'update_id': update_id,
        'callback_query': {
            'id': query_id,
            'from': sender or user(),
            'message': {'message_id': message_id, 'chat': chat or private_chat(), 'date': 0},
            'chat_instance': 'ci',
            'data': data,
        },
    }
