import collections.abc
import contextlib
import typing

import fastapi

from conciergent.defaults import DEFAULTS
from conciergent.group_chat import GroupChatPolicy
from conciergent.identity import ChatSurface
from conciergent.surfaces.base import PushSurface, PushTarget, SurfaceContext
from conciergent.surfaces.teams.auth import (
    ActivityAuthenticator,
    BotConnectorAuthenticator,
    ClientCredentialsTokenSource,
    OpenIdSigningKeySource,
)
from conciergent.surfaces.teams.chat import TeamsChatAddress
from conciergent.surfaces.teams.surface import TeamsConnector, TeamsConversation, TeamsReplySurface
from conciergent.surfaces.teams.webhook import (
    TeamsActivityDispatcher,
    TeamsWebhookSettings,
    build_router,
    default_handlers,
)


# The Bot Connector endpoint of the public cloud, which reaches a conversation in any of its regions.
DEFAULT_SERVICE_URL = 'https://smba.trafficmanager.net/teams/'


class Teams(PushSurface):
    """The Microsoft Teams platform, one Bot Connector endpoint serving chats with the bot, group chats, and channels.

    Every inbound activity is checked by ``authenticator``, and everything sent goes out through ``connector``.
    Both default to what a Teams bot registered with Azure uses, built from the app's credentials,
    and either can be replaced, such as by a connector whose token source signs with a certificate.
    """

    name = ChatSurface.teams

    def __init__(
        self,
        *,
        app_id: str,
        app_password: str = '',
        tenant_id: str = '',
        service_url: str = DEFAULT_SERVICE_URL,
        brand_color: str = DEFAULTS.surface.teams.brand_color,
        api_timeout_seconds: float = DEFAULTS.surface.teams.api_timeout_seconds,
        group_chat_policy: GroupChatPolicy = GroupChatPolicy(),
        authenticator: ActivityAuthenticator | None = None,
        connector: TeamsConnector | None = None,
    ) -> None:
        super().__init__(group_chat_policy=group_chat_policy)
        self._tenant_id = tenant_id
        self._service_url = service_url
        self._brand_color = brand_color
        self._authenticator = authenticator or BotConnectorAuthenticator(
            app_id, OpenIdSigningKeySource(timeout_seconds=api_timeout_seconds)
        )
        # One connector serves the webhook and every push, so they share one access token.
        self._connector = connector or TeamsConnector(
            ClientCredentialsTokenSource(
                app_id=app_id, app_password=app_password, tenant_id=tenant_id, timeout_seconds=api_timeout_seconds
            ),
            timeout_seconds=api_timeout_seconds,
        )

    @typing.override
    def build_routers(self, context: SurfaceContext) -> list[fastapi.APIRouter]:
        settings = TeamsWebhookSettings(
            tenant_id=self._tenant_id,
            approval_ttl_seconds=context.approval_ttl_seconds,
            history_ttl_seconds=context.history_ttl_seconds,
            oauth_wait_timeout_seconds=context.oauth_wait_timeout_seconds,
            brand_color=self._brand_color,
            group_chat_policy=self.group_chat_policy,
        )
        dispatcher = TeamsActivityDispatcher(
            settings=settings,
            connector=self._connector,
            handlers=default_handlers(
                settings=settings,
                message_store=context.message_store,
                runner=context.runner,
                compactor=context.compactor,
            ),
        )
        return [
            build_router(authenticator=self._authenticator, dispatcher=dispatcher, message_store=context.message_store)
        ]

    @classmethod
    @typing.override
    def push_conversation(cls, to: str) -> str:
        return TeamsChatAddress.parse(to).conversation

    @typing.override
    @contextlib.asynccontextmanager
    async def push_target(self, to: str) -> collections.abc.AsyncIterator[PushTarget]:
        address = TeamsChatAddress.parse(to)
        # A push answers no activity, so nothing names a service URL and the configured one is used.
        async with self._connector.messenger(self._service_url) as messenger:
            conversation = TeamsConversation(messenger, address.id, shows_typing=False)
            surface = TeamsReplySurface(conversation, brand_color=self._brand_color)
            yield PushTarget(conversation=address.conversation, surface=surface)
