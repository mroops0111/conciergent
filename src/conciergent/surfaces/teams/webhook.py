import abc
import collections.abc
import json
import logging
import typing

import fastapi
import pydantic

from conciergent import i18n
from conciergent.agent.compactor import HistorySummarizer
from conciergent.agent.runner import ChatRunner
from conciergent.defaults import DEFAULTS
from conciergent.group_chat import GroupChatPolicy
from conciergent.runtime import is_handoff_expiry
from conciergent.store.message import MessageStore
from conciergent.surfaces.teams import render
from conciergent.surfaces.teams.activity import TeamsActivity
from conciergent.surfaces.teams.auth import (
    ActivityAuthenticationError,
    ActivityAuthenticator,
    SigningKeysUnavailableError,
)
from conciergent.surfaces.teams.chat import TeamsChat, teams_chat_from_activity, teams_principal
from conciergent.surfaces.teams.surface import TeamsConnector, TeamsConversation, TeamsOAuthBridge, TeamsReplySurface
from conciergent.turn import run_turn


logger = logging.getLogger(__name__)

# The Bot Connector serves many channels from one endpoint, and this surface renders for Teams alone.
TEAMS_CHANNEL_ID = 'msteams'
_DEDUPE_TTL_SECONDS = 86400


class TeamsWebhookSettings(typing.NamedTuple):
    """What the Teams messaging endpoint needs beyond its collaborators."""

    # The one tenant whose chats are answered, or empty to answer in any tenant that installs the bot.
    tenant_id: str = ''
    approval_ttl_seconds: int = DEFAULTS.conversation.approval_ttl_seconds
    history_ttl_seconds: int = DEFAULTS.conversation.history_ttl_seconds
    oauth_wait_timeout_seconds: float = DEFAULTS.conversation.oauth_wait_timeout_seconds
    brand_color: str = render.BRAND_COLOR
    group_chat_policy: GroupChatPolicy = GroupChatPolicy()


class ActivityHandler(abc.ABC):
    """What the bot does with one type of activity.

    The dispatcher knows activities only through this interface,
    so a type the bot starts answering is one more handler, with no change to the dispatcher or the other handlers.
    """

    @abc.abstractmethod
    def wants(self, activity: TeamsActivity, chat: TeamsChat) -> bool:
        """Whether the activity calls for anything at all, decided without a network call.

        Most of what a group chat delivers is not for the bot, so this keeps that chatter free.
        """

    @abc.abstractmethod
    async def handle(self, activity: TeamsActivity, chat: TeamsChat, conversation: TeamsConversation) -> None:
        """Act on an activity this handler wants, sending whatever it says into ``conversation``."""


class MessageHandler(ActivityHandler):
    """Run a turn for a typed message or a suggestion tap, and send the agent's reply."""

    def __init__(
        self,
        *,
        settings: TeamsWebhookSettings,
        message_store: MessageStore,
        runner: ChatRunner,
        compactor: HistorySummarizer | None = None,
    ) -> None:
        self._settings = settings
        self._message_store = message_store
        self._runner = runner
        self._compactor = compactor

    @typing.override
    def wants(self, activity: TeamsActivity, chat: TeamsChat) -> bool:
        return bool(chat.turn_input(activity))

    @typing.override
    async def handle(self, activity: TeamsActivity, chat: TeamsChat, conversation: TeamsConversation) -> None:
        principal = teams_principal(activity)
        # The activity's own locale serves the reply, the approval card, and the OAuth prompt alike.
        lang = activity.lang
        surface = TeamsReplySurface(conversation, lang=lang, brand_color=self._settings.brand_color)
        bridge = TeamsOAuthBridge(
            self._message_store,
            conversation,
            lang=lang,
            wait_timeout_seconds=self._settings.oauth_wait_timeout_seconds,
        )
        try:
            await run_turn(
                chat.turn_input(activity),
                principal=principal,
                chat_context=chat.resolve_chat_context(activity),
                runner=self._runner,
                surface=surface,
                message_store=self._message_store,
                bridge=bridge,
                compactor=self._compactor,
                approval_ttl_seconds=self._settings.approval_ttl_seconds,
                history_ttl_seconds=self._settings.history_ttl_seconds,
            )
        except Exception as error:
            # An unfinished authorization is an expected ending, anything else is a real failure.
            if not is_handoff_expiry(error):
                logger.exception('Teams turn failed for %s', principal)


class InstallationHandler(ActivityHandler):
    """Greet the person who installs the bot for themselves, running any pending authorization first."""

    def __init__(self, *, settings: TeamsWebhookSettings, message_store: MessageStore, runner: ChatRunner) -> None:
        self._settings = settings
        self._message_store = message_store
        self._runner = runner

    @typing.override
    def wants(self, activity: TeamsActivity, chat: TeamsChat) -> bool:
        # An upgrade or a removal is not a first meeting.
        return activity.action == 'add' and chat.welcomes_installer

    @typing.override
    async def handle(self, activity: TeamsActivity, chat: TeamsChat, conversation: TeamsConversation) -> None:
        principal = teams_principal(activity)
        lang = activity.lang
        # A push to this person needs the chat's id, which Teams shows nowhere in its own UI.
        logger.info('Teams bot installed by %s in conversation %s', principal, chat.address.id)
        bridge = TeamsOAuthBridge(
            self._message_store,
            conversation,
            lang=lang,
            wait_timeout_seconds=self._settings.oauth_wait_timeout_seconds,
            body_key='teams.oauth.welcome_body',
        )
        try:
            just_authorized = await self._runner.bootstrap(principal, bridge=bridge)
        except Exception as error:
            # The user got the authorization link but walked away, greeting can wait for their message.
            if not is_handoff_expiry(error):
                logger.exception('Teams installation bootstrap failed for %s', principal)
            return
        text = i18n.t('greeting.ready' if just_authorized else 'greeting.welcome_back', lang)
        await conversation.send(render.build_text_activity(text))


class TeamsActivityDispatcher:
    """Route an authenticated activity to the handler for its type, in the chat it came from."""

    def __init__(
        self,
        *,
        settings: TeamsWebhookSettings,
        connector: TeamsConnector,
        handlers: collections.abc.Mapping[str, ActivityHandler],
    ) -> None:
        self._settings = settings
        self._connector = connector
        self._handlers = handlers

    def handles(self, activity: TeamsActivity) -> bool:
        """Whether any handler is registered for the activity's type."""
        return activity.type in self._handlers

    async def dispatch(self, activity: TeamsActivity) -> None:
        handler = self._handlers.get(activity.type)
        if handler is None:
            return
        if self._settings.tenant_id and activity.tenant_id != self._settings.tenant_id:
            logger.warning(
                'Ignoring a Teams activity from tenant %s, which is not the configured tenant', activity.tenant_id
            )
            return
        chat = teams_chat_from_activity(activity, self._settings.group_chat_policy)
        if chat is None or not handler.wants(activity, chat):
            return
        async with self._connector.messenger(activity.service_url) as messenger:
            await handler.handle(activity, chat, TeamsConversation(messenger, chat.address.id))


def default_handlers(
    *,
    settings: TeamsWebhookSettings,
    message_store: MessageStore,
    runner: ChatRunner,
    compactor: HistorySummarizer | None = None,
) -> dict[str, ActivityHandler]:
    """The handlers the surface ships, keyed by the activity type each one answers."""
    return {
        'message': MessageHandler(settings=settings, message_store=message_store, runner=runner, compactor=compactor),
        'installationUpdate': InstallationHandler(settings=settings, message_store=message_store, runner=runner),
    }


def build_router(
    *,
    authenticator: ActivityAuthenticator,
    dispatcher: TeamsActivityDispatcher,
    message_store: MessageStore,
) -> fastapi.APIRouter:
    """Build the Teams messaging endpoint, acknowledging immediately and replying in the background."""
    router = fastapi.APIRouter()

    async def authenticated_activity(request: fastapi.Request) -> TeamsActivity:
        # The token is bound to the activity's service URL, so the body is read before the request can be checked.
        # Nothing acts on it until the check has passed.
        try:
            activity = TeamsActivity.model_validate(json.loads(await request.body()))
        except (ValueError, pydantic.ValidationError) as error:
            raise fastapi.HTTPException(status_code=400, detail='not a Bot Framework activity') from error
        try:
            await authenticator.authenticate(
                request.headers.get('Authorization'),
                service_url=activity.service_url,
                channel_id=activity.channel_id,
            )
        except ActivityAuthenticationError as error:
            logger.warning('Rejected a Teams activity: %s', error)
            raise fastapi.HTTPException(status_code=401, detail='invalid Bot Connector token') from error
        except SigningKeysUnavailableError as error:
            # The Bot Connector delivers again after a failure, by which time the keys may be reachable.
            logger.error('Could not check a Teams activity: %s', error)
            raise fastapi.HTTPException(status_code=503, detail='signing keys unavailable') from error
        return activity

    @router.post('/teams/messages')
    async def messages(
        background: fastapi.BackgroundTasks, activity: TeamsActivity = fastapi.Depends(authenticated_activity)
    ) -> dict[str, typing.Any]:
        if activity.channel_id != TEAMS_CHANNEL_ID or not dispatcher.handles(activity):
            return {}
        # The Bot Connector delivers again when an acknowledgement is slow.
        # An id is unique only within its conversation, and without one there is nothing to deduplicate on.
        dedupe_key = f'teams:activity:{activity.conversation.id}:{activity.id}'
        if activity.id and await message_store.dedupe(dedupe_key, ttl_seconds=_DEDUPE_TTL_SECONDS):
            return {}
        background.add_task(dispatcher.dispatch, activity)
        return {}

    return router
