import logging
import typing

import fastapi

from conciergent.defaults import DEFAULTS
from conciergent.group_chat import GroupChatPolicy
from conciergent.identity import ChatSurface
from conciergent.surfaces.base import Surface, SurfaceContext
from conciergent.surfaces.telegram.surface import TelegramMessenger
from conciergent.surfaces.telegram.webhook import (
    ALLOWED_UPDATES,
    WEBHOOK_PATH,
    TelegramWebhookSettings,
    build_router,
)


logger = logging.getLogger(__name__)


class Telegram(Surface):
    """The Telegram platform, one webhook route serving private chats, opt-in groups, and button taps."""

    name = ChatSurface.telegram

    def __init__(
        self,
        *,
        bot_token: str,
        webhook_secret: str,
        register_webhook: bool = True,
        brand_color: str = DEFAULTS.surface.telegram.brand_color,
        api_timeout_seconds: float = DEFAULTS.surface.telegram.api_timeout_seconds,
        group_chat_policy: GroupChatPolicy = GroupChatPolicy(),
    ) -> None:
        super().__init__(group_chat_policy=group_chat_policy)
        self._bot_token = bot_token
        self._webhook_secret = webhook_secret
        self._register_webhook = register_webhook
        self._brand_color = brand_color
        self._api_timeout_seconds = api_timeout_seconds

    @typing.override
    def build_routers(self, context: SurfaceContext) -> list[fastapi.APIRouter]:
        return [
            build_router(
                settings=TelegramWebhookSettings(
                    bot_token=self._bot_token,
                    webhook_secret=self._webhook_secret,
                    approval_ttl_seconds=context.approval_ttl_seconds,
                    history_ttl_seconds=context.history_ttl_seconds,
                    oauth_wait_timeout_seconds=context.oauth_wait_timeout_seconds,
                    api_timeout_seconds=self._api_timeout_seconds,
                    brand_color=self._brand_color,
                    group_chat_policy=self.group_chat_policy,
                ),
                message_store=context.message_store,
                runner=context.runner,
                compactor=context.compactor,
            )
        ]

    @typing.override
    async def run_connection(self, context: SurfaceContext) -> None:
        """Point the bot's webhook at this app once at startup, instead of holding a connection.

        Telegram takes its webhook URL and secret through the Bot API rather than a console,
        so the app registers them itself, and a failure is logged without stopping the app.
        """
        if not self._register_webhook:
            return
        url = f'{context.base_url.rstrip("/")}{WEBHOOK_PATH}'
        if not url.startswith('https://'):
            logger.warning('Telegram webhooks need public HTTPS, so %s was not registered; set server.url', url)
            return
        try:
            async with TelegramMessenger(self._bot_token, timeout_seconds=self._api_timeout_seconds) as messenger:
                await messenger.set_webhook(url, secret_token=self._webhook_secret, allowed_updates=ALLOWED_UPDATES)
        except Exception:
            logger.exception('Telegram setWebhook failed for %s', url)
            return
        logger.info('Telegram webhook registered at %s', url)
