import abc
import logging
import typing
import zoneinfo

import pydantic

from conciergent.capability import AppCapability
from conciergent.chart import ChartCapability, ChartPublisher, ChartRenderer, DefaultChartStyle
from conciergent.defaults import defaults_layer
from conciergent.group_chat import GroupChatPolicy, ReplyTrigger
from conciergent.identity import ChatSurface
from conciergent.reply_format import CardShape
from conciergent.store.chart import ChartStore
from conciergent.surfaces.base import PushSurface, Surface
from conciergent.surfaces.discord.app import Discord
from conciergent.surfaces.line.app import Line
from conciergent.surfaces.slack.app import Slack
from conciergent.surfaces.teams.app import Teams


_logger = logging.getLogger(__name__)


class ServerSettings(pydantic.BaseModel):
    """Where the webhook app listens, the public URL external services reach, and the URL the agent reaches it at."""

    host: str
    port: int
    url: str = ''
    internal_url: str = ''
    control_socket: str = ''

    @pydantic.model_validator(mode='after')
    def _default_url(self) -> typing.Self:
        if not self.url:
            host = 'localhost' if self.host == '0.0.0.0' else self.host
            self.url = f'http://{host}:{self.port}'
        return self

    @pydantic.model_validator(mode='after')
    def _default_internal_url(self) -> typing.Self:
        if not self.internal_url:
            # A wildcard bind accepts loopback connections, so the agent stays off the tunnel or proxy.
            host = {'': '127.0.0.1', '0.0.0.0': '127.0.0.1', '::': '::1'}.get(self.host, self.host)
            if ':' in host:
                host = f'[{host}]'
            self.internal_url = f'http://{host}:{self.port}'
        return self


class AgentSettings(pydantic.BaseModel):
    """The batteries-included agent, a model plus a prompt plus MCP server URLs."""

    model: str
    system_prompt: str
    mcp_servers: list[str] = pydantic.Field(default_factory=list)
    input_token_limit: int | None = None
    mcp_read_timeout_seconds: float
    mcp_probe_timeout_seconds: float
    mcp_probe_retry_seconds: float
    client_name: str

    @pydantic.field_validator('mcp_servers', mode='before')
    @classmethod
    def _empty_when_null(cls, value: typing.Any) -> typing.Any:
        # A bare `mcp_servers:` in YAML parses to None, which means no servers rather than an error.
        return [] if value is None else value


class GroupChatSettings(pydantic.BaseModel):
    """Opt-in group chats for one surface, off by default.

    A group turn runs with no per-user authorization,
    so group chats are served only when every MCP server works without a user's token,
    a public server or a gateway spec with a static ``bearer`` or ``api_key``.
    """

    enabled: bool = False
    reply_trigger: ReplyTrigger = 'mention'

    def policy(self) -> GroupChatPolicy:
        return GroupChatPolicy(enabled=self.enabled, reply_trigger=self.reply_trigger)


class ChatSurfaceSettings(pydantic.BaseModel, abc.ABC):
    """What every chat platform's settings share, with the ``Surface`` class they build.

    A new platform subclasses this with its own credentials, so the checks that span platforms need no change.
    """

    # The Surface class these settings build, which the config asks what the platform can do before building it.
    surface_class: typing.ClassVar[type[Surface]]

    enabled: bool = False
    brand_color: str
    destructive_color: str
    api_timeout_seconds: float
    group_chats: GroupChatSettings = pydantic.Field(default_factory=GroupChatSettings)

    @abc.abstractmethod
    def build(self) -> Surface:
        """Build the platform's surface from these settings."""

    @property
    def group_chats_enabled(self) -> bool:
        return self.enabled and self.group_chats.policy().enabled


class SlackSettings(ChatSurfaceSettings):
    """Slack app credentials, created once in the Slack app dashboard.

    UI text is not configured here, it lives in the locale catalog so it can be translated (see ``locales_dir``).
    """

    surface_class = Slack

    signing_secret: str = ''
    client_id: str = ''
    client_secret: str = ''
    bot_token: str = ''

    @pydantic.model_validator(mode='after')
    def _require_secret_when_enabled(self) -> typing.Self:
        # An empty secret would make every webhook signature forgeable, so an enabled surface must set one.
        if self.enabled and not self.signing_secret:
            raise ValueError('surface.slack.signing_secret is required when slack is enabled')
        return self

    @typing.override
    def build(self) -> Surface:
        return Slack(
            signing_secret=self.signing_secret,
            client_id=self.client_id,
            client_secret=self.client_secret,
            bot_token=self.bot_token,
            brand_color=self.brand_color,
            destructive_color=self.destructive_color,
            api_timeout_seconds=self.api_timeout_seconds,
            group_chat_policy=self.group_chats.policy(),
        )


class TeamsSettings(ChatSurfaceSettings):
    """Microsoft Teams bot credentials, the Entra app registration behind an Azure Bot resource.

    The bot answers over the Bot Connector, so an app id and a client secret are all it needs,
    plus the tenant when the app registration is single-tenant.
    """

    surface_class = Teams

    app_id: str = ''
    app_password: str = ''
    tenant_id: str = ''
    # The bot's access token is sent here with every push, so only an HTTPS endpoint is accepted.
    service_url: typing.Annotated[str, pydantic.Field(pattern=r'^https://\S+$')]

    @pydantic.model_validator(mode='after')
    def _require_credentials_when_enabled(self) -> typing.Self:
        # The app id is the audience every inbound token is checked against,
        # so without it nothing could tell a real activity from a forged one.
        if self.enabled and not (self.app_id and self.app_password):
            raise ValueError('surface.teams app_id and app_password are required when teams is enabled')
        return self

    @typing.override
    def build(self) -> Surface:
        return Teams(
            app_id=self.app_id,
            app_password=self.app_password,
            tenant_id=self.tenant_id,
            service_url=self.service_url,
            brand_color=self.brand_color,
            api_timeout_seconds=self.api_timeout_seconds,
            group_chat_policy=self.group_chats.policy(),
        )


class LineSettings(ChatSurfaceSettings):
    """LINE Messaging API channel credentials, created once in the LINE developers console."""

    surface_class = Line

    channel_secret: str = ''
    channel_access_token: str = ''

    @pydantic.model_validator(mode='after')
    def _require_credentials_when_enabled(self) -> typing.Self:
        if self.enabled and not (self.channel_secret and self.channel_access_token):
            raise ValueError('surface.line channel_secret and channel_access_token are required when line is enabled')
        return self

    @typing.override
    def build(self) -> Surface:
        return Line(
            channel_secret=self.channel_secret,
            channel_access_token=self.channel_access_token,
            brand_color=self.brand_color,
            destructive_color=self.destructive_color,
            api_timeout_seconds=self.api_timeout_seconds,
            group_chat_policy=self.group_chats.policy(),
        )


class DiscordSettings(ChatSurfaceSettings):
    """Discord app credentials, created once in the Discord developer portal.

    The bot connects over the gateway and replies in direct messages, so a single bot token is all it needs.
    """

    surface_class = Discord

    bot_token: str = ''

    @pydantic.model_validator(mode='after')
    def _require_token_when_enabled(self) -> typing.Self:
        if self.enabled and not self.bot_token:
            raise ValueError('surface.discord.bot_token is required when discord is enabled')
        return self

    @typing.override
    def build(self) -> Surface:
        return Discord(
            bot_token=self.bot_token,
            brand_color=self.brand_color,
            destructive_color=self.destructive_color,
            api_timeout_seconds=self.api_timeout_seconds,
            group_chat_policy=self.group_chats.policy(),
        )


class SurfaceSettings(pydantic.BaseModel):
    """The chat surfaces, each turned on by its own ``enabled`` flag, and each field named for its ``ChatSurface``."""

    slack: SlackSettings
    teams: TeamsSettings
    line: LineSettings
    discord: DiscordSettings

    def all_settings(self) -> list[ChatSurfaceSettings]:
        return [self.settings_for(surface) for surface in ChatSurface]

    def settings_for(self, surface: ChatSurface) -> ChatSurfaceSettings:
        return getattr(self, surface.value)

    def enabled_surfaces(self) -> list[Surface]:
        return [settings.build() for settings in self.all_settings() if settings.enabled]

    def group_chats_enabled(self) -> bool:
        return any(settings.group_chats_enabled for settings in self.all_settings())


class StoreSettings(pydantic.BaseModel):
    """Where state lives, split by sensitivity across two backends.

    Message-bearing state, such as history, approvals and the OAuth handoff, goes to the Redis ``messages_url``,
    where it ages out on its own.
    Long-lived credentials, the MCP tokens and clients and the bot tokens, go to the SQL ``credentials_url``,
    where they survive restarts.
    """

    messages_url: typing.Annotated[str, pydantic.Field(min_length=1)]
    credentials_url: typing.Annotated[str, pydantic.Field(min_length=1)]
    max_turns: int


class GatewaySpec(pydantic.BaseModel):
    """One OpenAPI spec exposed as MCP tools through the embedded gateway.

    Fields mirror openapi-mcp-gateway's per-server config, so an embedded spec supports the same auth,
    exposure, policy, per-operation shaping, headers, and instructions as running the gateway standalone.
    The mappings are validated by the gateway itself when it starts, so they follow its documented shapes.
    """

    name: str
    spec: str
    base_url: str | None = None
    path_prefix: str | None = None
    auth: dict[str, typing.Any] | None = None
    policy: dict[str, typing.Any] | None = None
    timeout: float = 90
    # ``{style: static | dynamic, promote_resources: bool}``.
    # A bare ``static`` or ``dynamic`` is shorthand for the style.
    exposure: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    # Per-operation shaping keyed by operationId, for example renaming a tool or fixing a parameter.
    operations: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    # Static headers sent on every upstream call.
    headers: dict[str, str] = pydantic.Field(default_factory=dict)
    # Guidance about the API as a whole, sent to the agent in the MCP initialize result.
    instructions: str | None = None

    @pydantic.field_validator('exposure', mode='before')
    @classmethod
    def _exposure_shorthand(cls, value: typing.Any) -> typing.Any:
        if value is None:
            return {}
        return {'style': value} if isinstance(value, str) else value

    def server_config(self) -> dict[str, typing.Any]:
        """This spec as an openapi-mcp-gateway ``servers`` entry, leaving out what is unset."""
        return self.model_dump(exclude_none=True, exclude_defaults=True) | {'name': self.name, 'spec': self.spec}

    @property
    def needs_user_authorization(self) -> bool:
        """Whether each user must authorize their own account, so the spec's tools cannot serve a group chat.

        A spec with no auth or a static ``bearer`` or ``api_key`` calls the API as one shared identity.
        So does one with an ``oauth2`` client-credentials service token.
        Any other ``oauth2`` flow, including an unset one the gateway detects from the spec, is treated as per-user.
        """
        auth = self.auth or {}
        auth_type = auth.get('type', 'none')
        if auth_type == 'oauth2':
            return auth.get('flow') != 'client_credentials'
        return False


class GatewaySettings(pydantic.BaseModel):
    """Embed openapi-mcp-gateway in process, so a spec file becomes MCP tools without a separate server."""

    enabled: bool = False
    redis_url: str = ''
    specs: list[GatewaySpec] = pydantic.Field(default_factory=list)

    @pydantic.field_validator('specs', mode='before')
    @classmethod
    def _empty_when_null(cls, value: typing.Any) -> typing.Any:
        # A bare `specs:` in YAML parses to None, which means no specs rather than an error.
        return [] if value is None else value

    @pydantic.model_validator(mode='after')
    def _require_redis_when_enabled(self) -> typing.Self:
        # The gateway persists its OAuth client registrations in Redis, so an unset URL would lose them on a restart.
        # It would then reject a client id the agent still holds, so an enabled gateway must name its Redis.
        if self.enabled and not self.redis_url:
            raise ValueError('gateway.redis_url is required when the gateway is enabled')
        return self


class AppCapabilitySettings(pydantic.BaseModel, abc.ABC):
    """What every opt-in agent feature's settings share, with the ``AppCapability`` they build.

    A new feature subclasses this and gets a field on ``CapabilitySettings``, so neither the runner nor the app changes.
    """

    enabled: bool = False

    @abc.abstractmethod
    def build(self, config: 'AppConfig') -> AppCapability:
        """Build the capability, reading whatever else it needs from the whole ``config``."""
        ...


class ChartSettings(AppCapabilitySettings):
    """Charts the agent draws with its ``create_chart`` tool, off by default and needing the ``charts`` extra.

    Each chart is stored in the Redis ``store.messages_url`` and served from ``<server.url>/charts/<id>.png``.
    LINE fetches images over public HTTPS from each device that shows the message and keeps no copy,
    so the chart has to stay reachable for as long as older messages should still show it.
    """

    ttl_seconds: typing.Annotated[int, pydantic.Field(gt=0)]
    max_rows: typing.Annotated[int, pydantic.Field(gt=0)]
    # A CSS font list.
    # A font Vega-Lite cannot find draws no text at all, so keep one that covers the users' scripts.
    font: typing.Annotated[str, pydantic.Field(min_length=1)]
    # A directory of font files to register, for a host whose system fonts lack ``font``.
    font_directory: str | None = None

    @typing.override
    def build(self, config: 'AppConfig') -> AppCapability:
        base_url = config.server.url
        if not base_url.startswith('https://'):
            # LINE refuses an image URL that is not HTTPS, and Slack and Discord cannot reach a private address.
            _logger.warning(
                'Charts are served from %s, which chat platforms cannot fetch unless it is public HTTPS',
                base_url,
            )
        renderer = ChartRenderer(
            DefaultChartStyle(font=self.font), font_directory=self.font_directory, max_rows=self.max_rows
        )
        store = ChartStore.from_url(config.store.messages_url, ttl_seconds=self.ttl_seconds)
        return ChartCapability(ChartPublisher(renderer, store, base_url=base_url))


class CapabilitySettings(pydantic.BaseModel):
    """Opt-in agent features, each off by default and bringing its own tools."""

    chart: ChartSettings

    def all_settings(self) -> list[AppCapabilitySettings]:
        return [value for value in vars(self).values() if isinstance(value, AppCapabilitySettings)]

    def enabled_capabilities(self, config: 'AppConfig') -> list[AppCapability]:
        return [settings.build(config) for settings in self.all_settings() if settings.enabled]


class ConversationSettings(pydantic.BaseModel):
    """How long conversation state lives, matching the reference defaults."""

    approval_ttl_seconds: int
    history_ttl_seconds: int
    oauth_wait_timeout_seconds: float


class PushTargetSettings(pydantic.BaseModel):
    """Where a push's reply goes, a surface and the user or chat id it pushes to.

    Whether the surface can push, and to which ids, is the surface's own answer, checked with the whole config.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    surface: ChatSurface
    to: typing.Annotated[str, pydantic.Field(min_length=1)]


class PushReplySettings(pydantic.BaseModel):
    """The shape a push's reply takes, instead of the agent picking a reply and laying it out itself."""

    model_config = pydantic.ConfigDict(extra='forbid')

    card: CardShape


class PushSettings(pydantic.BaseModel):
    """A prompt the agent runs on demand from ``conciergent push``, sending its reply into a chat nobody spoke in.

    When and how often it runs is up to the caller, such as cron or a Kubernetes CronJob.
    The turn joins the target chat's history, so a follow-up question there has the reply as context.
    """

    # Most keys here switch behavior, so a misspelled one is an error, not a push that silently runs otherwise.
    model_config = pydantic.ConfigDict(extra='forbid')

    name: typing.Annotated[str, pydantic.Field(min_length=1)]
    # An IANA zone name the prompt header gives the start time in, such as Asia/Taipei.
    timezone: str = 'UTC'
    prompt: typing.Annotated[str, pydantic.Field(min_length=1)]
    target: PushTargetSettings
    # Whether the agent may end the turn with skip_reply and send nothing, when the prompt finds nothing to say.
    allow_skip: bool = False
    # Run destructive tools without a confirmation nobody is present to give.
    # Unsafe, so off by default, which leaves those tools out of the turn.
    allow_destructive: bool = False
    # Text pushed as-is when the turn fails, such as when an MCP server is down, so a failure is not silent.
    failure_message: str | None = None
    # A declared card shape the agent fills, so every run lays out the same way.
    # Without it, the agent picks and lays out the reply itself.
    reply: PushReplySettings | None = None

    @pydantic.field_validator('timezone')
    @classmethod
    def _timezone_exists(cls, value: str) -> str:
        try:
            zoneinfo.ZoneInfo(value)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError(f'not a known IANA timezone: {value!r}') from error
        return value


class LoggerSettings(pydantic.BaseModel):
    """How the process logs, applied once at startup by ``conciergent.logger.setup``."""

    level: str
    format: typing.Literal['text', 'json']
    file: str | None = None


class TelemetrySettings(pydantic.BaseModel):
    """Which OpenTelemetry signals go out, one switch each, applied once at startup by ``conciergent.telemetry.setup``.

    The standard ``OTEL_EXPORTER_OTLP_*`` environment variables say where spans and logs go, so no secret sits here.
    """

    # A misspelled or renamed switch fails loudly, rather than leaving a signal off without a word.
    model_config = pydantic.ConfigDict(extra='forbid')

    traces: bool = False
    logs: bool = False
    capture_content: bool = False

    @pydantic.model_validator(mode='after')
    def _content_needs_traces(self) -> typing.Self:
        if self.capture_content and not self.traces:
            raise ValueError('telemetry.capture_content records into spans, so it needs telemetry.traces')
        return self


class AppConfig(pydantic.BaseModel):
    """The whole conciergent configuration, one agent plus surfaces plus a server."""

    server: ServerSettings
    agent: AgentSettings
    surface: SurfaceSettings
    store: StoreSettings
    gateway: GatewaySettings
    capability: CapabilitySettings
    conversation: ConversationSettings
    logger: LoggerSettings
    telemetry: TelemetrySettings
    pushes: list[PushSettings] = pydantic.Field(default_factory=list)
    # A directory of ``{lang}.yml`` files whose keys override the shipped UI text, for rebranding or new languages.
    locales_dir: str | None = None

    @pydantic.field_validator('pushes', mode='before')
    @classmethod
    def _no_pushes_when_null(cls, value: typing.Any) -> typing.Any:
        # A bare `pushes:` in YAML parses to None, which means no pushes rather than an error.
        return [] if value is None else value

    @pydantic.model_validator(mode='after')
    def _mcp_read_timeout_outlasts_oauth_wait(self) -> typing.Self:
        # A missing token runs the OAuth flow inside the MCP connect, so the read timeout must outlast the handoff wait.
        # Otherwise it fires first and a slow or absent authorization reads as a hard MCP error.
        if self.agent.mcp_read_timeout_seconds <= self.conversation.oauth_wait_timeout_seconds:
            raise ValueError(
                'agent.mcp_read_timeout_seconds must exceed conversation.oauth_wait_timeout_seconds, '
                'so an in-chat authorization ends as a clean handoff expiry rather than an MCP timeout'
            )
        return self

    @pydantic.model_validator(mode='after')
    def _unattributed_turns_need_shared_identity_specs(self) -> typing.Self:
        # Group chats and pushes hold no one's authorization, so no per-user spec runs there.
        # Gateway specs are known up front and fail here, other MCP servers are probed when the app starts.
        unattributed = []
        if self.surface.group_chats_enabled():
            unattributed.append('group chats')
        if self.pushes:
            unattributed.append(f'pushes ({", ".join(push.name for push in self.pushes)})')
        per_user = [spec.name for spec in self.gateway.specs if spec.needs_user_authorization]
        if self.gateway.enabled and unattributed and per_user:
            raise ValueError(
                f'{" and ".join(unattributed)} need every tool to work without a per-user authorization, '
                f'but these gateway specs use per-user oauth2: {", ".join(per_user)}'
            )
        return self

    @pydantic.model_validator(mode='after')
    def _pushes_fit_the_app(self) -> typing.Self:
        names = [push.name for push in self.pushes]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f'push names must be unique, repeated: {", ".join(duplicates)}')
        for push in self.pushes:
            target = push.target
            settings = self.surface.settings_for(target.surface)
            if not settings.enabled:
                raise ValueError(f'push {push.name} targets {target.surface}, which is not enabled')
            if not issubclass(settings.surface_class, PushSurface):
                raise ValueError(f'push {push.name} targets {target.surface}, which cannot push messages yet')
            try:
                settings.surface_class.push_conversation(target.to)
            except ValueError as error:
                raise ValueError(f'push {push.name}: {error}') from error
        return self


def build_app_config(*layers: dict[str, typing.Any]) -> AppConfig:
    """Deep-merge the given layers over the shipped defaults, later layers win, then validate the result."""
    merged = defaults_layer()
    for layer in layers:
        merged = _deep_merge(merged, layer)
    return AppConfig.model_validate(merged)


def _deep_merge(base: dict[str, typing.Any], override: dict[str, typing.Any]) -> dict[str, typing.Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
