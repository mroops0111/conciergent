import logging
import typing
import urllib.parse

import httpx

from conciergent import i18n
from conciergent.defaults import DEFAULTS
from conciergent.i18n.lang import Lang
from conciergent.reply import Card, Link, ReplySurface, Section
from conciergent.runtime import StatefulOAuthBridge
from conciergent.store.message import MessageStore
from conciergent.surfaces.teams import render
from conciergent.surfaces.teams.auth import BotAccessTokenSource


logger = logging.getLogger(__name__)


class TeamsMessenger:
    """A thin async client for the Bot Connector calls the surface needs, against one service URL.

    Teams names the service URL on every activity it delivers, and a reply goes back to that same endpoint.
    """

    def __init__(
        self,
        service_url: str,
        token_source: BotAccessTokenSource,
        *,
        timeout_seconds: float = DEFAULTS.surface.teams.api_timeout_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = service_url.rstrip('/')
        self._token_source = token_source
        self._client = httpx.AsyncClient(timeout=timeout_seconds, transport=transport)

    async def __aenter__(self) -> 'TeamsMessenger':
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.aclose()

    async def send(self, conversation_id: str, activity: dict[str, typing.Any]) -> None:
        """Post an activity into a conversation, a thread's id landing it in that thread."""
        # A conversation id holds colons, semicolons, and an at sign, so it is escaped whole as one path segment.
        path = f'/v3/conversations/{urllib.parse.quote(conversation_id, safe="")}/activities'
        response = await self._client.post(
            f'{self._base_url}{path}',
            json=activity,
            headers={'Authorization': f'Bearer {await self._token_source.token()}'},
        )
        response.raise_for_status()


class TeamsConnector:
    """Open messengers that all present the bot's one access token, whichever service URL they talk to.

    The webhook and a push share one connector, so the token is exchanged once for both.
    """

    def __init__(
        self,
        token_source: BotAccessTokenSource,
        *,
        timeout_seconds: float = DEFAULTS.surface.teams.api_timeout_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token_source = token_source
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def messenger(self, service_url: str) -> TeamsMessenger:
        return TeamsMessenger(
            service_url, self._token_source, timeout_seconds=self._timeout_seconds, transport=self._transport
        )


class TeamsConversation:
    """One Teams conversation a turn sends into, through the messenger for its service URL."""

    def __init__(self, messenger: TeamsMessenger, conversation_id: str, *, shows_typing: bool = True) -> None:
        self._messenger = messenger
        self._conversation_id = conversation_id
        # Nobody waits on a push, so it shows no typing indicator.
        self._shows_typing = shows_typing

    async def send(self, activity: dict[str, typing.Any]) -> None:
        await self._messenger.send(self._conversation_id, activity)

    async def show_typing(self) -> None:
        if not self._shows_typing:
            return
        # The typing indicator is cosmetic, so a failed ping is logged at debug and never aborts the turn.
        try:
            await self._messenger.send(self._conversation_id, render.build_typing_activity())
        except Exception:
            logger.debug('Teams typing indicator failed', exc_info=True)


class TeamsReplySurface(ReplySurface):
    """Render replies as Teams messages and Adaptive Cards into one conversation."""

    def __init__(
        self,
        conversation: TeamsConversation,
        *,
        lang: Lang | None = None,
        brand_color: str = render.BRAND_COLOR,
    ) -> None:
        self._conversation = conversation
        self._lang = lang
        self._brand_color = brand_color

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
        # Teams draws cards in its own theme, so this color is only for what is drawn elsewhere, such as a chart.
        return self._brand_color

    @typing.override
    async def send_text(self, text: str) -> None:
        await self._conversation.send(render.build_text_activity(text))

    @typing.override
    async def send_card(self, card: Card, *, destructive: bool = False) -> None:
        await self._conversation.send(render.build_card_activity(card, destructive=destructive))

    @typing.override
    async def send_carousel(self, cards: list[Card]) -> None:
        await self._conversation.send(render.build_carousel_activity(cards))

    @typing.override
    async def show_processing(self) -> None:
        await self._conversation.show_typing()


class TeamsOAuthBridge(StatefulOAuthBridge):
    """Send the authorize URL into the conversation as a card with a link button."""

    def __init__(
        self,
        message_store: MessageStore,
        conversation: TeamsConversation,
        *,
        lang: Lang | None = None,
        wait_timeout_seconds: float = DEFAULTS.conversation.oauth_wait_timeout_seconds,
        body_key: str = 'teams.oauth.body',
    ) -> None:
        super().__init__(message_store, wait_timeout_seconds=wait_timeout_seconds)
        self._conversation = conversation
        self._lang = lang
        # Which body copy the card shows.
        # The installation greeting swaps in the welcome-flavored variant.
        self._body_key = body_key

    @typing.override
    async def _render_authorization_ui(self, authorize_url: str) -> None:
        card = Card(
            header=i18n.t('teams.oauth.header', self._lang),
            sections=[Section(text=i18n.t(self._body_key, self._lang))],
            links=[Link(label=i18n.t('teams.oauth.button', self._lang), url=authorize_url)],
        )
        await self._conversation.send(render.build_card_activity(card))
