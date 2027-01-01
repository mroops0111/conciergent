import asyncio
import collections.abc
import contextlib
import json
import logging
import re
import typing

import httpx

from conciergent import i18n
from conciergent.defaults import DEFAULTS
from conciergent.i18n.lang import Lang
from conciergent.reply import Card, Link, ReplySurface, Section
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

    @property
    def is_invalid_button_url(self) -> bool:
        """Whether Telegram refused a link button's URL, such as one on a private address."""
        return self.error_code == 400 and 'button_url_invalid' in self.description.lower()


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

    async def send(self, target: ChatTarget, message: render.OutgoingMessage) -> dict[str, typing.Any]:
        """Send a message and return the one Telegram posted, with its message_id."""
        payload = {'chat_id': target.chat_id, **message.payload}
        if target.message_thread_id is not None:
            payload['message_thread_id'] = target.message_thread_id
        return await self.call(message.method, payload)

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

    async def set_keyboard(self, chat_id: str, message_id: int, keyboard: dict[str, typing.Any] | None) -> None:
        """Edit a sent message's buttons, keeping its text, or drop them when ``keyboard`` is None."""
        payload: dict[str, typing.Any] = {'chat_id': chat_id, 'message_id': message_id}
        if keyboard is not None:
            payload['reply_markup'] = keyboard
        await self.call('editMessageReplyMarkup', payload)

    async def get_me(self) -> BotIdentity:
        me = await self.call('getMe')
        return BotIdentity(id=str(me['id']), username=me.get('username') or '')

    async def set_webhook(self, url: str, *, secret_token: str, allowed_updates: list[str]) -> None:
        await self.call('setWebhook', {'url': url, 'secret_token': secret_token, 'allowed_updates': allowed_updates})


class CallbackQuery(typing.NamedTuple):
    """The button-tap context a turn carries when it starts from a suggestion rather than a typed message."""

    id: str
    # The message whose button was tapped, None when Telegram no longer has it.
    message_id: int | None
    scope: render.Scope
    # The tapped button's label, which the ended choice shows.
    label: str | None = None


class ChoiceGroups:
    """Remember which messages' buttons make one choice, so a pick in one of them ends them all.

    A carousel whose options each need their own image goes out as several messages,
    and a tap names only the message it came from.
    """

    def __init__(self, message_store: MessageStore, *, ttl_seconds: int) -> None:
        self._message_store = message_store
        self._ttl_seconds = ttl_seconds

    async def remember(self, chat_id: str, message_ids: collections.abc.Sequence[int]) -> None:
        # A choice in one message needs nothing remembered, since its own keyboard is the whole choice.
        if len(message_ids) < 2:
            return
        group = json.dumps(list(message_ids))
        for message_id in message_ids:
            await self._message_store.remember(_choice_key(chat_id, message_id), group, ttl_seconds=self._ttl_seconds)

    async def others(self, chat_id: str, message_id: int) -> list[int]:
        """The other messages of the choice ``message_id`` belongs to, none once it has expired."""
        group = await self._message_store.recall(_choice_key(chat_id, message_id))
        return [other for other in json.loads(group) if other != message_id] if group else []


class TelegramChatSlot:
    """Send into one chat, keeping its typing indicator alive until the next message goes out.

    The reply surface and the OAuth bridge share a slot, so whichever sends first ends the typing.
    """

    def __init__(self, messenger: TelegramMessenger, target: ChatTarget) -> None:
        self.messenger = messenger
        self.target = target
        self._typing: asyncio.Task[None] | None = None

    async def send(self, message: render.OutgoingMessage) -> dict[str, typing.Any] | None:
        """Send a message, giving up what Telegram refused in it rather than the whole message.

        Each fallback drops one thing, so the retries always end.
        Returns the posted message, or None when nothing was worth sending without what Telegram refused.
        """
        await self.stop_typing()
        while True:
            try:
                return await self.messenger.send(self.target, message)
            except TelegramApiError as error:
                fallback = _fallback(message, error)
                if fallback is None:
                    raise
                logger.warning('Telegram refused a %s (%s), sending what it accepts', message.method, error.description)
                if fallback is _SKIP:
                    return None
                message = fallback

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

    reply_components = render.REPLY_COMPONENTS

    def __init__(
        self,
        slot: TelegramChatSlot,
        *,
        choices: ChoiceGroups | None = None,
        callback_query: CallbackQuery | None = None,
        lang: Lang | None = None,
        brand_color: str = render.BRAND_COLOR,
        reply_to_message_id: int | None = None,
    ) -> None:
        self._slot = slot
        self._choices = choices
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
        scope: render.Scope = 'exclusive' if destructive else 'open'
        for message in render.card_messages(card, scope=scope, destructive=destructive):
            await self._slot.send(message)

    @typing.override
    async def send_carousel(self, cards: list[Card]) -> None:
        # The messages that came out with buttons are one choice, whichever layout the carousel took.
        with_buttons: list[int] = []
        for message in render.carousel_messages(cards):
            posted = await self._slot.send(message)
            if posted is not None and posted.get('reply_markup'):
                with_buttons.append(posted['message_id'])
        if self._choices is not None:
            await self._choices.remember(self._slot.target.chat_id, with_buttons)

    @typing.override
    async def acknowledge_silently(self) -> None:
        # Telegram keeps a tapped button spinning until the tap is answered, so a dropped one is still answered.
        await self._answer_callback()

    @typing.override
    async def show_processing(self) -> None:
        """Answer a tap, end an exclusive choice so it cannot be picked twice, then show typing.

        Each signal is cosmetic and never aborts the turn.
        """
        await self._answer_callback()
        query = self._callback_query
        if query is not None and query.scope == 'exclusive' and query.message_id is not None:
            await self._end_choice(query.message_id, query.label)
        await self._slot.start_typing()

    async def _end_choice(self, message_id: int, label: str | None) -> None:
        # The tapped message shows the pick, as Slack's status line does, and the rest of the choice loses its buttons.
        chat_id = self._slot.target.chat_id
        selected = i18n.t('telegram.interaction.selected', self._lang, label=label) if label else None
        others = await self._choices.others(chat_id, message_id) if self._choices is not None else []
        edits = [
            (message_id, render.status_keyboard(selected) if selected else None),
            *((other, None) for other in others),
        ]
        for target, keyboard in edits:
            try:
                await self._slot.messenger.set_keyboard(chat_id, target, keyboard)
            except Exception:
                logger.debug('Telegram keyboard edit failed', exc_info=True)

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


# Returned by a fallback when the refused message carried nothing worth sending without what Telegram refused.
_SKIP = render.OutgoingMessage('sendMessage', {})


class _Fallback(typing.NamedTuple):
    """What to send instead of a message Telegram refused for one reason."""

    applies: collections.abc.Callable[[render.OutgoingMessage, TelegramApiError], bool]
    # Returns the lesser message, _SKIP for nothing, or None when the message has nothing to give up.
    degrade: collections.abc.Callable[[render.OutgoingMessage], render.OutgoingMessage | None]


# Tried in order, so handling another refusal is one more entry rather than another branch.
_FALLBACKS: tuple[_Fallback, ...] = (
    # The agent's HTML did not parse, so the text goes out without formatting rather than not at all.
    _Fallback(lambda message, error: error.is_unparsable_markup, render.without_markup),
    # A link button Telegram cannot open goes into the text instead.
    _Fallback(lambda message, error: error.is_invalid_button_url, render.without_url_buttons),
    # An image Telegram cannot fetch or read leaves the card without it, as other platforms show a broken one.
    _Fallback(
        lambda message, error: message.method == 'sendPhoto' and error.error_code == 400,
        lambda message: render.without_photo(message) or _SKIP,
    ),
)


def _fallback(message: render.OutgoingMessage, error: TelegramApiError) -> render.OutgoingMessage | None:
    for fallback in _FALLBACKS:
        if fallback.applies(message, error) and (lesser := fallback.degrade(message)) is not None:
            return lesser
    return None


def _choice_key(chat_id: str, message_id: int) -> str:
    return f'telegram:choice:{chat_id}:{message_id}'
