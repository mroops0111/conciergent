import abc
import asyncio
import collections.abc
import dataclasses
import logging
import time
import typing

import httpx
import jwt

from conciergent.defaults import DEFAULTS


logger = logging.getLogger(__name__)

# Who signs the token the Bot Connector sends with every activity, and where it publishes its signing keys.
BOT_CONNECTOR_ISSUER = 'https://api.botframework.com'
_OPENID_METADATA_URL = 'https://login.botframework.com/v1/.well-known/openidconfiguration'
# The Bot Connector signs with RSA only, so a token naming any other algorithm is refused before its key is read.
_SIGNING_ALGORITHMS = ('RS256', 'RS384', 'RS512')
# Microsoft's own tolerance for clocks that disagree.
_CLOCK_SKEW_SECONDS = 300
# Signing keys roll, so a day-old set is fetched again, and a key id nobody knows triggers an early fetch.
# The early fetch is rate limited, or a flood of forged key ids would turn into a flood of requests to Microsoft.
_KEYS_MAX_AGE_SECONDS = 86400
_KEYS_MIN_REFRESH_SECONDS = 300
# While no key has ever been fetched, a failed fetch is tried again after this long, and refused outright until then.
# Otherwise every request during an outage, forged ones included, would queue up behind its own slow fetch.
_KEYS_RETRY_SECONDS = 30

# What the bot's own access token is asked for, and the authority a multi-tenant bot asks.
_BOT_CONNECTOR_SCOPE = 'https://api.botframework.com/.default'
_MULTI_TENANT_AUTHORITY = 'botframework.com'
_LOGIN_BASE_URL = 'https://login.microsoftonline.com'
# A token is renewed this long before it expires, so one handed out is never about to lapse mid-request.
_TOKEN_RENEWAL_MARGIN_SECONDS = 300

Clock = collections.abc.Callable[[], float]


class ActivityAuthenticationError(Exception):
    """An inbound request did not prove it came from the Bot Connector for this bot."""


class SigningKeysUnavailableError(Exception):
    """The Bot Connector's signing keys could not be fetched, so no request can be checked right now."""


@dataclasses.dataclass(frozen=True)
class SigningKey:
    """One public key the Bot Connector signs with, and the channels it is endorsed to speak for."""

    key: typing.Any
    endorsements: frozenset[str]


class SigningKeySource(abc.ABC):
    """Where the Bot Connector's current signing keys come from."""

    @abc.abstractmethod
    async def find(self, key_id: str) -> SigningKey | None:
        """Return the key called ``key_id``, or None when the Bot Connector publishes no such key.

        Raises ``SigningKeysUnavailableError`` when the keys cannot be fetched and none are cached.
        """


class OpenIdSigningKeySource(SigningKeySource):
    """The keys the Bot Connector publishes through its OpenID metadata, cached between requests."""

    def __init__(
        self,
        *,
        metadata_url: str = _OPENID_METADATA_URL,
        timeout_seconds: float = DEFAULTS.surface.teams.api_timeout_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock = time.monotonic,
    ) -> None:
        self._metadata_url = metadata_url
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._clock = clock
        self._keys: dict[str, SigningKey] = {}
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    @typing.override
    async def find(self, key_id: str) -> SigningKey | None:
        async with self._lock:
            if self._is_due(key_id):
                await self._refresh()
            if not self._keys:
                raise SigningKeysUnavailableError('the Bot Connector signing keys could not be fetched')
            return self._keys.get(key_id)

    def _is_due(self, key_id: str) -> bool:
        if self._fetched_at is None:
            return True
        age = self._clock() - self._fetched_at
        if not self._keys:
            return age >= _KEYS_RETRY_SECONDS
        if age >= _KEYS_MAX_AGE_SECONDS:
            return True
        # An unknown key id may be a key published since the last fetch.
        return key_id not in self._keys and age >= _KEYS_MIN_REFRESH_SECONDS

    async def _refresh(self) -> None:
        try:
            keys = await self._fetch()
        except (httpx.HTTPError, ValueError) as error:
            # The attempt still counts as a fetch, so an outage is not retried on every request.
            self._fetched_at = self._clock()
            if self._keys:
                logger.warning('Bot Connector signing keys could not be refreshed, keeping the cached ones: %s', error)
                return
            raise SigningKeysUnavailableError('the Bot Connector signing keys could not be fetched') from error
        self._keys = keys
        self._fetched_at = self._clock()

    async def _fetch(self) -> dict[str, SigningKey]:
        async with httpx.AsyncClient(timeout=self._timeout_seconds, transport=self._transport) as client:
            metadata = await client.get(self._metadata_url)
            metadata.raise_for_status()
            jwks_uri = metadata.json().get('jwks_uri')
            if not isinstance(jwks_uri, str) or not jwks_uri.startswith('https://'):
                raise ValueError('the OpenID metadata names no HTTPS jwks_uri')
            response = await client.get(jwks_uri)
            response.raise_for_status()
            published = response.json().get('keys')
        if not isinstance(published, list) or not published:
            raise ValueError('the key set is empty')
        keys: dict[str, SigningKey] = {}
        for entry in published:
            key = _signing_key(entry)
            if key is not None:
                keys[entry['kid']] = key
        if not keys:
            raise ValueError('the key set holds no usable key')
        return keys


def _signing_key(entry: typing.Any) -> SigningKey | None:
    # One malformed or unsupported entry must not cost the rest of the set.
    if not isinstance(entry, dict) or not isinstance(entry.get('kid'), str):
        return None
    try:
        key = jwt.PyJWK.from_dict(entry).key
    except jwt.PyJWTError:
        return None
    endorsements = entry.get('endorsements')
    names = endorsements if isinstance(endorsements, list) else []
    return SigningKey(key=key, endorsements=frozenset(name for name in names if isinstance(name, str)))


class ActivityAuthenticator(abc.ABC):
    """Decide whether an inbound activity really came from the platform, before anything acts on it."""

    @abc.abstractmethod
    async def authenticate(self, authorization: str | None, *, service_url: str, channel_id: str) -> None:
        """Check the request's ``Authorization`` header against the activity it carries.

        ``service_url`` and ``channel_id`` are the activity's own, the endpoint replies will be sent to
        and the channel it claims to come from.
        Raises ``ActivityAuthenticationError`` when the request is not proven,
        and ``SigningKeysUnavailableError`` when it cannot be checked right now.
        """


class BotConnectorAuthenticator(ActivityAuthenticator):
    """Verify the signed token the Bot Connector attaches to every activity it delivers.

    The token must be signed by a current Bot Connector key that is endorsed for the activity's channel,
    issued by the Bot Connector for this bot's app id, still valid, and bound to the activity's service URL.
    The last check matters most, since replies carry the bot's own access token to that URL.
    """

    def __init__(self, app_id: str, signing_keys: SigningKeySource) -> None:
        if not app_id:
            # The app id is the audience every token is checked against, so without one no token could be told apart.
            raise ValueError('a Bot Connector authenticator needs the app id its tokens are issued for')
        self._app_id = app_id
        self._signing_keys = signing_keys

    @typing.override
    async def authenticate(self, authorization: str | None, *, service_url: str, channel_id: str) -> None:
        token = _bearer_token(authorization)
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise ActivityAuthenticationError('the token is not a well-formed JWT') from error
        key_id = header.get('kid')
        if header.get('alg') not in _SIGNING_ALGORITHMS or not isinstance(key_id, str):
            raise ActivityAuthenticationError('the token names no supported algorithm or no key')
        signing_key = await self._signing_keys.find(key_id)
        if signing_key is None:
            raise ActivityAuthenticationError('the token is signed with an unknown key')
        if channel_id not in signing_key.endorsements:
            # The channel id comes from a body nothing has vouched for yet, so it stays out of the message that is logged.
            raise ActivityAuthenticationError('the signing key is not endorsed for the channel of the activity')
        try:
            claims = jwt.decode(
                token,
                key=signing_key.key,
                algorithms=list(_SIGNING_ALGORITHMS),
                audience=self._app_id,
                issuer=BOT_CONNECTOR_ISSUER,
                leeway=_CLOCK_SKEW_SECONDS,
                options={'require': ['exp', 'iss', 'aud']},
            )
        except jwt.PyJWTError as error:
            raise ActivityAuthenticationError(f'the token failed verification: {error}') from error
        if not service_url or claims.get('serviceurl') != service_url:
            raise ActivityAuthenticationError('the token is not bound to the service URL of the activity')


def _bearer_token(authorization: str | None) -> str:
    scheme, _, token = (authorization or '').partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        raise ActivityAuthenticationError('the request carries no bearer token')
    return token.strip()


class BotAccessTokenSource(abc.ABC):
    """Where the access token the bot presents to the Bot Connector comes from."""

    @abc.abstractmethod
    async def token(self) -> str:
        """Return an access token that is valid now."""


class ClientCredentialsTokenSource(BotAccessTokenSource):
    """Exchange the bot's app id and client secret for an access token, reused until shortly before it expires.

    A single-tenant bot asks its own tenant, and a multi-tenant bot asks the shared Bot Framework tenant.
    """

    def __init__(
        self,
        *,
        app_id: str,
        app_password: str,
        tenant_id: str = '',
        timeout_seconds: float = DEFAULTS.surface.teams.api_timeout_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock = time.monotonic,
    ) -> None:
        self._app_id = app_id
        self._app_password = app_password
        self._token_url = f'{_LOGIN_BASE_URL}/{tenant_id or _MULTI_TENANT_AUTHORITY}/oauth2/v2.0/token'
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._clock = clock
        self._token = ''
        self._renew_at = 0.0
        self._lock = asyncio.Lock()

    @typing.override
    async def token(self) -> str:
        # The lock makes concurrent turns share one exchange instead of each starting its own.
        async with self._lock:
            if not self._token or self._clock() >= self._renew_at:
                self._token, lifetime = await self._exchange()
                self._renew_at = self._clock() + max(lifetime - _TOKEN_RENEWAL_MARGIN_SECONDS, 0)
            return self._token

    async def _exchange(self) -> tuple[str, float]:
        async with httpx.AsyncClient(timeout=self._timeout_seconds, transport=self._transport) as client:
            response = await client.post(
                self._token_url,
                data={
                    'grant_type': 'client_credentials',
                    'client_id': self._app_id,
                    'client_secret': self._app_password,
                    'scope': _BOT_CONNECTOR_SCOPE,
                },
            )
        if response.is_error:
            # Entra explains a refusal in the body, such as a wrong tenant or an expired secret.
            # The request body holds the secret, so only the response is quoted.
            raise RuntimeError(
                f'Microsoft Entra refused the Teams bot credentials ({response.status_code}): {response.text[:500]}'
            )
        payload = response.json()
        token = payload.get('access_token')
        if not isinstance(token, str) or not token:
            raise RuntimeError('Microsoft Entra returned no access token for the Teams bot')
        return token, float(payload.get('expires_in', 0))
