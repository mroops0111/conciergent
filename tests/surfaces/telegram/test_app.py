import typing

import httpx
import pytest

from conciergent.agent.runner import ChatRunner
from conciergent.store.credential import CredentialStore
from conciergent.store.message import MessageStore
from conciergent.surfaces.base import SurfaceContext
from conciergent.surfaces.telegram import app
from conciergent.surfaces.telegram.app import Telegram
from conciergent.surfaces.telegram.surface import TelegramApiError, TelegramMessenger


class RecordingMessenger:
    registered: typing.ClassVar[list[dict[str, typing.Any]]] = []
    failure: typing.ClassVar[Exception | None] = None

    def __init__(self, bot_token: str, *, timeout_seconds: float = 30.0) -> None:
        pass

    async def __aenter__(self) -> 'RecordingMessenger':
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def set_webhook(self, url: str, *, secret_token: str, allowed_updates: list[str]) -> None:
        if self.failure is not None:
            raise self.failure
        self.registered.append({'url': url, 'secret_token': secret_token, 'allowed_updates': allowed_updates})


@pytest.fixture(autouse=True)
def messenger(monkeypatch: pytest.MonkeyPatch) -> type[RecordingMessenger]:
    RecordingMessenger.registered = []
    RecordingMessenger.failure = None
    monkeypatch.setattr(app, 'TelegramMessenger', RecordingMessenger)
    return RecordingMessenger


def _context(base_url: str) -> SurfaceContext:
    return SurfaceContext(
        message_store=typing.cast(MessageStore, None),
        credential_store=typing.cast(CredentialStore, None),
        runner=typing.cast(ChatRunner, None),
        compactor=None,
        base_url=base_url,
    )


async def test_startup_points_the_webhook_at_the_public_url(messenger: type[RecordingMessenger]):
    await Telegram(bot_token='1:t', webhook_secret='s').run_connection(_context('https://bot.example.com/'))

    assert messenger.registered == [
        {
            'url': 'https://bot.example.com/telegram/webhook',
            'secret_token': 's',
            'allowed_updates': ['message', 'callback_query'],
        }
    ]


async def test_a_url_telegram_cannot_reach_is_not_registered(messenger: type[RecordingMessenger]):
    await Telegram(bot_token='1:t', webhook_secret='s').run_connection(_context('http://localhost:8000'))

    assert messenger.registered == []


async def test_registration_can_be_left_to_the_operator(messenger: type[RecordingMessenger]):
    surface = Telegram(bot_token='1:t', webhook_secret='s', register_webhook=False)

    await surface.run_connection(_context('https://bot.example.com'))

    assert messenger.registered == []


async def test_a_failed_registration_does_not_stop_the_app(messenger: type[RecordingMessenger]):
    messenger.failure = TelegramApiError('setWebhook', 401, 'Unauthorized')

    await Telegram(bot_token='1:t', webhook_secret='s').run_connection(_context('https://bot.example.com'))


async def test_api_errors_and_logged_urls_never_carry_the_bot_token(caplog: pytest.LogCaptureFixture):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={'ok': False, 'error_code': 401, 'description': 'Unauthorized'})

    messenger = TelegramMessenger('123:secret-token')
    messenger._client = httpx.AsyncClient(
        base_url='https://api.telegram.org/bot123:secret-token/', transport=httpx.MockTransport(refuse)
    )
    caplog.set_level('INFO', logger='httpx')

    with pytest.raises(TelegramApiError) as raised:
        async with messenger:
            await messenger.call('getMe')

    assert 'secret-token' not in str(raised.value)
    assert 'secret-token' not in caplog.text
    assert '/bot<redacted>/getMe' in caplog.text
