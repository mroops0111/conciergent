import hmac
import logging
import typing

import fastapi

from conciergent import i18n
from conciergent.agent.compactor import HistorySummarizer
from conciergent.agent.runner import ChatRunner
from conciergent.defaults import DEFAULTS
from conciergent.group_chat import GroupChatPolicy
from conciergent.i18n.lang import Lang
from conciergent.runtime import is_handoff_expiry
from conciergent.store.message import MessageStore
from conciergent.surfaces.telegram import render
from conciergent.surfaces.telegram.chat import (
    BotIdentity,
    TelegramChat,
    telegram_chat_from_callback,
    telegram_chat_from_message,
)
from conciergent.surfaces.telegram.surface import (
    CallbackQuery,
    ChoiceGroups,
    TelegramChatSlot,
    TelegramMessenger,
    TelegramOAuthBridge,
    TelegramReplySurface,
)
from conciergent.turn import run_turn


logger = logging.getLogger(__name__)

WEBHOOK_PATH = '/telegram/webhook'
# The only updates the bot acts on, which setWebhook asks Telegram to limit itself to.
ALLOWED_UPDATES = ['message', 'callback_query']
_SECRET_HEADER = 'X-Telegram-Bot-Api-Secret-Token'  # noqa: S105, a header name, not a secret
_DEDUPE_TTL_SECONDS = 86400


class TelegramWebhookSettings(typing.NamedTuple):
    """The Telegram bot credentials the webhook route needs."""

    bot_token: str
    webhook_secret: str
    approval_ttl_seconds: int = DEFAULTS.conversation.approval_ttl_seconds
    history_ttl_seconds: int = DEFAULTS.conversation.history_ttl_seconds
    oauth_wait_timeout_seconds: float = DEFAULTS.conversation.oauth_wait_timeout_seconds
    api_timeout_seconds: float = DEFAULTS.surface.telegram.api_timeout_seconds
    brand_color: str = render.BRAND_COLOR
    group_chat_policy: GroupChatPolicy = GroupChatPolicy()


def build_router(
    *,
    settings: TelegramWebhookSettings,
    message_store: MessageStore,
    runner: ChatRunner,
    compactor: HistorySummarizer | None = None,
) -> fastapi.APIRouter:
    """Build the Telegram webhook route, acknowledging immediately and replying in the background."""
    router = fastapi.APIRouter()
    dispatcher = TelegramUpdateDispatcher(
        settings=settings, message_store=message_store, runner=runner, compactor=compactor
    )

    async def verified(request: fastapi.Request) -> None:
        # setWebhook registers the secret, and Telegram echoes it on every delivery, so a forged update lacks it.
        secret = request.headers.get(_SECRET_HEADER) or ''
        if not hmac.compare_digest(secret.encode(), settings.webhook_secret.encode()):
            raise fastapi.HTTPException(status_code=401, detail='invalid Telegram secret token')

    @router.post(WEBHOOK_PATH, dependencies=[fastapi.Depends(verified)])
    async def updates(request: fastapi.Request, background: fastapi.BackgroundTasks) -> dict[str, typing.Any]:
        update = await request.json()
        if not isinstance(update, dict):
            return {}
        update_id = update.get('update_id')
        # Telegram redelivers an update it saw no 200 for, under the same id.
        if update_id is not None and await message_store.dedupe(
            f'telegram:update:{update_id}', ttl_seconds=_DEDUPE_TTL_SECONDS
        ):
            return {}
        background.add_task(dispatcher.dispatch, update)
        return {}

    return router


class TelegramUpdateDispatcher:
    """Turn a webhook update, a typed message or a button tap, into a turn in the chat it came from.

    It learns the bot's own identity once, on the first group message that needs it to spot a mention.
    """

    def __init__(
        self,
        *,
        settings: TelegramWebhookSettings,
        message_store: MessageStore,
        runner: ChatRunner,
        compactor: HistorySummarizer | None = None,
    ) -> None:
        self._settings = settings
        self._message_store = message_store
        self._runner = runner
        self._compactor = compactor
        self._bot: BotIdentity | None = None
        self._choices = ChoiceGroups(message_store, ttl_seconds=settings.history_ttl_seconds)

    async def dispatch(self, update: dict[str, typing.Any]) -> None:
        if 'message' in update:
            await self._dispatch_message(update['message'] or {})
        elif 'callback_query' in update:
            await self._dispatch_callback(update['callback_query'] or {})

    async def _dispatch_message(self, message: dict[str, typing.Any]) -> None:
        chat = telegram_chat_from_message(message, self._settings.group_chat_policy)
        if chat is None:
            return
        lang = _parse_lang((message.get('from') or {}).get('language_code'))
        async with self._messenger() as messenger:
            if chat.is_start(message):
                await self._greet(chat, messenger, lang=lang)
                return
            user_text = chat.turn_input(message, bot=await self._bot_identity(chat, messenger))
            if not user_text:
                return
            await self._run_turn(
                chat,
                messenger,
                user_text=user_text,
                lang=lang,
                reply_to_message_id=chat.reply_to(message.get('message_id')),
            )

    async def _dispatch_callback(self, query: dict[str, typing.Any]) -> None:
        query_id = query.get('id')
        if not query_id:
            return
        parsed = render.parse_suggestion_callback(query.get('data') or '')
        chat = telegram_chat_from_callback(query, self._settings.group_chat_policy)
        async with self._messenger() as messenger:
            if chat is None or parsed is None:
                # Every tap is answered, or its button keeps spinning.
                await _answer_quietly(messenger, query_id)
                return
            scope, prompt = parsed
            await self._run_turn(
                chat,
                messenger,
                user_text=prompt,
                lang=_parse_lang((query.get('from') or {}).get('language_code')),
                callback_query=CallbackQuery(
                    id=query_id,
                    message_id=(query.get('message') or {}).get('message_id'),
                    scope=scope,
                    label=_tapped_label(query),
                ),
            )

    async def _run_turn(
        self,
        chat: TelegramChat,
        messenger: TelegramMessenger,
        *,
        user_text: str,
        lang: Lang | None,
        callback_query: CallbackQuery | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        principal = chat.principal
        async with TelegramChatSlot(messenger, chat.target) as slot:
            surface = TelegramReplySurface(
                slot,
                choices=self._choices,
                callback_query=callback_query,
                lang=lang,
                brand_color=self._settings.brand_color,
                reply_to_message_id=reply_to_message_id,
            )
            try:
                await run_turn(
                    user_text,
                    principal=principal,
                    chat_context=chat.resolve_chat_context(),
                    runner=self._runner,
                    surface=surface,
                    message_store=self._message_store,
                    bridge=self._bridge(slot, lang),
                    compactor=self._compactor,
                    approval_ttl_seconds=self._settings.approval_ttl_seconds,
                    history_ttl_seconds=self._settings.history_ttl_seconds,
                )
            except Exception as error:
                # An unfinished authorization is an expected ending, anything else is a real failure.
                if not is_handoff_expiry(error):
                    logger.exception('Telegram turn failed for %s', principal)

    async def _greet(self, chat: TelegramChat, messenger: TelegramMessenger, *, lang: Lang | None) -> None:
        """Fire any pending OAuth when a user opens the bot with /start, and greet according to what happened."""
        principal = chat.principal
        async with TelegramChatSlot(messenger, chat.target) as slot:
            bridge = self._bridge(slot, lang, body_key='telegram.oauth.welcome_body')
            try:
                just_authorized = await self._runner.bootstrap(principal, bridge=bridge)
            except Exception as error:
                # The user got the authorization link but walked away, greeting can wait for their message.
                if not is_handoff_expiry(error):
                    logger.exception('Telegram start bootstrap failed for %s', principal)
                return
            text = i18n.t('greeting.ready' if just_authorized else 'greeting.welcome_back', lang)
            await slot.send(render.OutgoingMessage('sendMessage', {'text': text}))

    def _bridge(self, slot: TelegramChatSlot, lang: Lang | None, **kwargs: typing.Any) -> TelegramOAuthBridge:
        return TelegramOAuthBridge(
            self._message_store,
            slot,
            lang=lang,
            wait_timeout_seconds=self._settings.oauth_wait_timeout_seconds,
            **kwargs,
        )

    async def _bot_identity(self, chat: TelegramChat, messenger: TelegramMessenger) -> BotIdentity | None:
        # Only a group answering mentions needs to know who the bot is, so a private chat never asks.
        if self._bot is not None or not chat.needs_bot_identity:
            return self._bot
        try:
            self._bot = await messenger.get_me()
        except Exception:
            logger.warning('Telegram getMe failed, so group mentions cannot be recognized yet', exc_info=True)
        return self._bot

    def _messenger(self) -> TelegramMessenger:
        return TelegramMessenger(self._settings.bot_token, timeout_seconds=self._settings.api_timeout_seconds)


async def _answer_quietly(messenger: TelegramMessenger, query_id: str) -> None:
    try:
        await messenger.answer_callback_query(query_id)
    except Exception:
        logger.debug('Telegram callback answer failed', exc_info=True)


def _tapped_label(query: dict[str, typing.Any]) -> str | None:
    # A tap carries only its callback data, so its label is read off the keyboard of the message it came from.
    rows = ((query.get('message') or {}).get('reply_markup') or {}).get('inline_keyboard') or []
    data = query.get('data')
    return next((button.get('text') for row in rows for button in row if button.get('callback_data') == data), None)


def _parse_lang(language_code: str | None) -> Lang | None:
    if not language_code:
        return None
    try:
        return Lang(language_code)
    except ValueError:
        return None
