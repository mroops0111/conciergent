import asyncio
import collections.abc
import contextlib
import logging
import re
import typing

import httpx

from conciergent import i18n
from conciergent.defaults import DEFAULTS
from conciergent.i18n.lang import Lang
from conciergent.reply import Card, Link, ReplySurface, Section, Suggestion
from conciergent.runtime import StatefulOAuthBridge
from conciergent.store.message import MessageStore
from conciergent.surfaces.telegram import render
from conciergent.surfaces.telegram.chat import BotIdentity, ChatTarget


logger = logging.getLogger(__name__)

_API_BASE_URL = 'https://api.telegram.org'
# Telegram clears a chat action after five seconds or at the next message, so it is renewed a little sooner.
_TYPING_RENEW_SECONDS = 4.5
# The bot token sits in every Bot API URL, and httpx logs each request's URL.
_BOT_TOKEN_IN_URL = re.compile(r'/bot[^/\s]+/')


class _RedactBotToken(logging.Filter):
    """Mask the bot token in the request URLs httpx logs, so it never reaches a log line."""

    @typing.override
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if '/bot' in message:
            record.msg = _BOT_TOKEN_IN_URL.sub('/bot<redacted>/', message)
            record.args = None
        return True


logging.getLogger('httpx').addFilter(_RedactBotToken())


class TelegramApiError(Exception):
    """The Bot API answered ``ok: false``, with its own error code and description."""

    def __init__(self, method: str, error_code: int | None, description: str) -> None:
        # The message names the method, never the URL, which carries the bot token.
        super().__init__(f'Telegram {method} failed ({error_code}): {description}')
        self.error_code = error_code
        self.description = description

    @property
    def is_unparsable_markup(self) -> bool:
        """Whether Telegram refused the text's HTML, which the agent wrote and may have gotten wrong."""
        return self.error_code == 400 and "can't parse entities" in self.description.lower()


class TelegramMessenger:
    """A thin async client for the handful of Bot API calls the surface needs."""

    def __init__(
        self, bot_token: str, *, timeout_seconds: float = DEFAULTS.surface.telegram.api_timeout_seconds
    ) -> None:
        self._client = httpx.AsyncClient(base_url=f'{_API_BASE_URL}/bot{bot_token}/', timeout=timeout_seconds)

    async def __aenter__(self) -> 'TelegramMessenger':
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.aclose()

    async def call(self, method: str, payload: dict[str, typing.Any] | None = None) -> typing.Any:
        """Call a Bot API method and return its result, raising ``TelegramApiError`` when it fails."""
        response = await self._client.post(method, json=payload or {})
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not data.get('ok'):
            raise TelegramApiError(method, data.get('error_code', response.status_code), data.get('description', ''))
        return data.get('result')

    async def send(self, target: ChatTarget, message: render.OutgoingMessage) -> None:
        payload = {'chat_id': target.chat_id, **message.payload}
        if target.message_thread_id is not None:
            payload['message_thread_id'] = target.message_thread_id
        await self.call(message.method, payload)

    async def send_chat_action(self, target: ChatTarget, action: str = 'typing') -> None:
        payload: dict[str, typing.Any] = {'chat_id': target.chat_id, 'action': action}
        if target.message_thread_id is not None:
            payload['message_thread_id'] = target.message_thread_id
        await self.call('sendChatAction', payload)

    async def answer_callback_query(self, callback_query_id: str, *, text: str | None = None) -> None:
        payload: dict[str, typing.Any] = {'callback_query_id': callback_query_id}
        if text is not None:
            payload['text'] = text
        await self.call('answerCallbackQuery', payload)

    async def remove_inline_keyboard(self, chat_id: str, message_id: int) -> None:
        """Edit a sent message to drop its buttons, keeping its text."""
        await self.call('editMessageReplyMarkup', {'chat_id': chat_id, 'message_id': message_id})

    async def get_me(self) -> BotIdentity:
        me = await self.call('getMe')
        return BotIdentity(id=str(me['id']), username=me.get('username') or '')

    async def set_webhook(self, url: str, *, secret_token: str, allowed_updates: list[str]) -> None:
        await self.call('setWebhook', {'url': url, 'secret_token': secret_token, 'allowed_updates': allowed_updates})


class SuggestionCallbacks:
    """Keep each suggestion's prompt where its button's callback data can find it again.

    Telegram caps callback data at 64 bytes, which a 40-character prompt in a non-Latin script overflows,
    so a button carries the prompt's key and the prompt itself waits in the message store.
    """

    def __init__(self, message_store: MessageStore, *, ttl_seconds: int) -> None:
        self._message_store = message_store
        self._ttl_seconds = ttl_seconds

    async def remember(self, suggestions: collections.abc.Iterable[Suggestion]) -> None:
        for suggestion in suggestions:
            await self._message_store.remember(
                _memo_key(render.suggestion_key(suggestion.prompt)), suggestion.prompt, ttl_seconds=self._ttl_seconds
            )

    async def recall(self, key: str) -> str | None:
        return await self._message_store.recall(_memo_key(key))


class CallbackQuery(typing.NamedTuple):
    """The button-tap context a turn carries when it starts from a suggestion rather than a typed message."""

    id: str
    # The message whose button was tapped, None when Telegram no longer has it.
    message_id: int | None
    scope: render.Scope


class TelegramChatSlot:
    """Send into one chat, keeping its typing indicator alive until the next message goes out.

    The reply surface and the OAuth bridge share a slot, so whichever sends first ends the typing.
    """

    def __init__(self, messenger: TelegramMessenger, target: ChatTarget) -> None:
        self.messenger = messenger
        self.target = target
        self._typing: asyncio.Task[None] | None = None

    async def send(self, message: render.OutgoingMessage) -> None:
        await self.stop_typing()
        try:
            await self.messenger.send(self.target, message)
        except TelegramApiError as error:
            if not error.is_unparsable_markup:
                raise
            # The agent's HTML did not parse, so the text goes out without formatting rather than not at all.
            logger.warning('Telegram refused the reply markup, sending it as plain text')
            await self.messenger.send(self.target, _without_markup(message))

    async def start_typing(self) -> None:
        """Show typing now, then renew it in the background until the next message goes out."""
        if self._typing is not None:
            return
        await self._show_typing()
        self._typing = asyncio.create_task(self._keep_typing())

    async def stop_typing(self) -> None:
        typing_task, self._typing = self._typing, None
        if typing_task is not None:
            typing_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await typing_task

    async def __aenter__(self) -> 'TelegramChatSlot':
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop_typing()

    async def _keep_typing(self) -> None:
        while True:
            await asyncio.sleep(_TYPING_RENEW_SECONDS)
            await self._show_typing()

    async def _show_typing(self) -> None:
        # The indicator is cosmetic, so a failed call is logged at debug and never aborts the turn.
        try:
            await self.messenger.send_chat_action(self.target)
        except Exception:
            logger.debug('Telegram typing indicator failed', exc_info=True)


class TelegramReplySurface(ReplySurface):
    """Render replies as Telegram messages, HTML text with inline keyboards, in the chat the turn came from."""

    def __init__(
        self,
        slot: TelegramChatSlot,
        callbacks: SuggestionCallbacks,
        *,
        callback_query: CallbackQuery | None = None,
        lang: Lang | None = None,
        brand_color: str = render.BRAND_COLOR,
        reply_to_message_id: int | None = None,
    ) -> None:
        self._slot = slot
        self._callbacks = callbacks
        self._callback_query = callback_query
        self._lang = lang
        self._brand_color = brand_color
        # The group message a text reply answers, as a native reply.
        # Cards are left unmarked.
        self._reply_to_message_id = reply_to_message_id
        self._callback_answered = False

    @property
    @typing.override
    def text_formatting_instruction(self) -> str:
        return render.TEXT_FORMATTING_INSTRUCTION

    @property
    @typing.override
    def lang(self) -> Lang | None:
        return self._lang

    @property
    @typing.override
    def brand_color(self) -> str | None:
        # Telegram draws no colors of its own, so this only keeps charts in the configured brand color.
        return self._brand_color

    @typing.override
    async def send_text(self, text: str) -> None:
        for message in render.text_messages(text, reply_to_message_id=self._reply_to_message_id):
            await self._slot.send(message)

    @typing.override
    async def send_card(self, card: Card, *, destructive: bool = False) -> None:
        await self._callbacks.remember(card.suggestions)
        scope: render.Scope = 'exclusive' if destructive else 'open'
        for message in render.card_messages(card, scope=scope, destructive=destructive):
            await self._slot.send(message)

    @typing.override
    async def send_carousel(self, cards: list[Card]) -> None:
        # Telegram has no card carousel, so each option goes out as its own card, one pick consuming its buttons.
        for card in cards:
            await self._callbacks.remember(card.suggestions)
            for message in render.card_messages(card, scope='exclusive'):
                await self._slot.send(message)

    @typing.override
    async def acknowledge_silently(self) -> None:
        # Telegram keeps a tapped button spinning until the tap is answered, so a dropped one is still answered.
        await self._answer_callback()

    @typing.override
    async def show_processing(self) -> None:
        """Answer a tap, dropping an exclusive choice's buttons so it cannot be picked twice, then show typing.

        Each signal is cosmetic and never aborts the turn.
        """
        await self._answer_callback()
        query = self._callback_query
        if query is not None and query.scope == 'exclusive' and query.message_id is not None:
            try:
                await self._slot.messenger.remove_inline_keyboard(self._slot.target.chat_id, query.message_id)
            except Exception:
                logger.debug('Telegram keyboard removal failed', exc_info=True)
        await self._slot.start_typing()

    async def _answer_callback(self) -> None:
        if self._callback_query is None or self._callback_answered:
            return
        self._callback_answered = True
        try:
            await self._slot.messenger.answer_callback_query(self._callback_query.id)
        except Exception:
            logger.debug('Telegram callback answer failed', exc_info=True)


class TelegramOAuthBridge(StatefulOAuthBridge):
    """Post the authorize URL into the conversation as a card with a link button."""

    def __init__(
        self,
        message_store: MessageStore,
        slot: TelegramChatSlot,
        *,
        lang: Lang | None = None,
        wait_timeout_seconds: float | None = None,
        body_key: str = 'telegram.oauth.body',
    ) -> None:
        if wait_timeout_seconds is not None:
            super().__init__(message_store, wait_timeout_seconds=wait_timeout_seconds)
        else:
            super().__init__(message_store)
        self._slot = slot
        self._lang = lang
        # Which body copy the auth card shows.
        # The /start greeting swaps in the welcome-flavored variant.
        self._body_key = body_key

    @typing.override
    async def _render_authorization_ui(self, authorize_url: str) -> None:
        card = Card(
            header=i18n.t('telegram.oauth.header', self._lang),
            sections=[Section(text=i18n.t(self._body_key, self._lang))],
            links=[Link(label=i18n.t('telegram.oauth.button', self._lang), url=authorize_url)],
        )
        for message in render.card_messages(card):
            await self._slot.send(message)


def _memo_key(key: str) -> str:
    return f'telegram:suggestion:{key}'


def _without_markup(message: render.OutgoingMessage) -> render.OutgoingMessage:
    payload = {key: value for key, value in message.payload.items() if key != 'parse_mode'}
    for field in ('text', 'caption'):
        if field in payload:
            payload[field] = render.plain_text(payload[field])
    return render.OutgoingMessage(message.method, payload)
