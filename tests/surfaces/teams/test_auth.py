import time
import typing
import urllib.parse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from conciergent.surfaces.teams.auth import (
    ActivityAuthenticationError,
    BotConnectorAuthenticator,
    ClientCredentialsTokenSource,
    OpenIdSigningKeySource,
    SigningKey,
    SigningKeysUnavailableError,
)
from tests.surfaces.teams.conftest import APP_ID, KEY_ID, SERVICE_URL, StaticSigningKeys, issue_token


METADATA_URL = 'https://login.example.com/openidconfiguration'
JWKS_URL = 'https://login.example.com/keys'


def _jwk(key: rsa.RSAPrivateKey, key_id: str, *, endorsements: list[str] | None = None) -> dict[str, typing.Any]:
    """A public key as the Bot Connector publishes it, endorsed for Teams unless told otherwise."""
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {**jwk, 'kid': key_id, 'endorsements': ['msteams'] if endorsements is None else endorsements}


def _authenticator(
    key: rsa.RSAPrivateKey, *, endorsements: frozenset[str] = frozenset({'msteams'})
) -> BotConnectorAuthenticator:
    keys = StaticSigningKeys({KEY_ID: SigningKey(key=key.public_key(), endorsements=endorsements)})
    return BotConnectorAuthenticator(APP_ID, keys)


async def _authenticate(authenticator: BotConnectorAuthenticator, token: str, **overrides: str) -> None:
    activity = {'service_url': SERVICE_URL, 'channel_id': 'msteams', **overrides}
    await authenticator.authenticate(f'Bearer {token}', **activity)


async def test_a_token_the_bot_connector_signed_for_this_bot_passes(signing_key: rsa.RSAPrivateKey):
    await _authenticate(_authenticator(signing_key), issue_token(signing_key))


def test_an_authenticator_without_an_app_id_cannot_be_built(signing_key: rsa.RSAPrivateKey):
    with pytest.raises(ValueError, match='needs the app id'):
        BotConnectorAuthenticator('', StaticSigningKeys({}))


@pytest.mark.parametrize('authorization', [None, '', 'Bearer', 'Bearer  ', 'Basic abc', 'Bearer not-a-jwt'])
async def test_a_request_without_a_well_formed_bearer_token_is_refused(
    signing_key: rsa.RSAPrivateKey, authorization: str | None
):
    with pytest.raises(ActivityAuthenticationError):
        await _authenticator(signing_key).authenticate(authorization, service_url=SERVICE_URL, channel_id='msteams')


@pytest.mark.parametrize(
    ('claims', 'message'),
    [
        ({'aud': 'another-bot'}, 'failed verification'),
        ({'iss': 'https://evil.example.com'}, 'failed verification'),
        ({'exp': int(time.time()) - 3600}, 'failed verification'),
        ({'nbf': int(time.time()) + 3600}, 'failed verification'),
        ({'serviceurl': 'https://evil.example.com/'}, 'not bound to the service URL'),
    ],
    ids=['audience', 'issuer', 'expired', 'not-yet-valid', 'service-url'],
)
async def test_a_token_with_a_wrong_claim_is_refused(
    signing_key: rsa.RSAPrivateKey, claims: dict[str, typing.Any], message: str
):
    with pytest.raises(ActivityAuthenticationError, match=message):
        await _authenticate(_authenticator(signing_key), issue_token(signing_key, **claims))


async def test_a_token_missing_a_required_claim_is_refused(signing_key: rsa.RSAPrivateKey):
    token = jwt.encode(
        {'iss': 'https://api.botframework.com', 'aud': APP_ID, 'serviceurl': SERVICE_URL},
        signing_key,
        algorithm='RS256',
        headers={'kid': KEY_ID},
    )

    with pytest.raises(ActivityAuthenticationError, match='failed verification'):
        await _authenticate(_authenticator(signing_key), token)


async def test_a_token_is_bound_to_the_service_url_of_its_activity(signing_key: rsa.RSAPrivateKey):
    """Replies carry the bot's access token to the activity's service URL, so a token cannot vouch for another."""
    with pytest.raises(ActivityAuthenticationError, match='not bound to the service URL'):
        await _authenticate(
            _authenticator(signing_key), issue_token(signing_key), service_url='https://evil.example.com/'
        )
    with pytest.raises(ActivityAuthenticationError, match='not bound to the service URL'):
        token = issue_token(signing_key, serviceurl='')
        await _authenticate(_authenticator(signing_key), token, service_url='')


async def test_a_token_signed_with_another_key_is_refused(signing_key: rsa.RSAPrivateKey, other_key: rsa.RSAPrivateKey):
    with pytest.raises(ActivityAuthenticationError, match='failed verification'):
        await _authenticate(_authenticator(signing_key), issue_token(other_key))


async def test_a_token_naming_an_unknown_key_is_refused(signing_key: rsa.RSAPrivateKey):
    with pytest.raises(ActivityAuthenticationError, match='unknown key'):
        await _authenticate(_authenticator(signing_key), issue_token(signing_key, key_id='rolled-away'))


async def test_a_token_naming_no_key_is_refused(signing_key: rsa.RSAPrivateKey):
    with pytest.raises(ActivityAuthenticationError, match='no supported algorithm or no key'):
        await _authenticate(_authenticator(signing_key), issue_token(signing_key, key_id=None))


async def test_a_token_signed_with_a_shared_secret_is_refused(signing_key: rsa.RSAPrivateKey):
    """Only the Bot Connector's RSA signatures count, so a token cannot pick a weaker algorithm for itself."""
    forged = jwt.encode(
        {'iss': 'https://api.botframework.com', 'aud': APP_ID, 'serviceurl': SERVICE_URL, 'exp': time.time() + 60},
        'a-secret-the-attacker-chose-32-bytes-long',
        algorithm='HS256',
        headers={'kid': KEY_ID},
    )

    with pytest.raises(ActivityAuthenticationError, match='no supported algorithm'):
        await _authenticate(_authenticator(signing_key), forged)


async def test_a_key_must_be_endorsed_for_the_channel_of_the_activity(signing_key: rsa.RSAPrivateKey):
    authenticator = _authenticator(signing_key, endorsements=frozenset({'webchat'}))

    with pytest.raises(ActivityAuthenticationError, match='not endorsed for the channel'):
        await _authenticate(authenticator, issue_token(signing_key))
    # The channel id is the sender's own claim, so it never reaches the message that is logged.
    with pytest.raises(ActivityAuthenticationError) as raised:
        await _authenticate(authenticator, issue_token(signing_key), channel_id='x\nforged log line')
    assert 'forged' not in str(raised.value)


class PublishedKeys:
    """Stands in for the Bot Connector's OpenID metadata and key set, counting how often the keys are fetched."""

    def __init__(self, *keys: typing.Any, jwks_uri: str = JWKS_URL) -> None:
        self.keys = list(keys)
        self.jwks_uri = jwks_uri
        self.fetches = 0
        self.down = False

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        if str(request.url) == METADATA_URL:
            return httpx.Response(200, json={'jwks_uri': self.jwks_uri})
        self.fetches += 1
        return httpx.Response(200, json={'keys': self.keys})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _key_source(published: PublishedKeys, clock: Clock) -> OpenIdSigningKeySource:
    return OpenIdSigningKeySource(metadata_url=METADATA_URL, transport=published.transport, clock=clock)


async def test_published_keys_verify_a_token_end_to_end(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    authenticator = BotConnectorAuthenticator(APP_ID, _key_source(published, Clock()))

    await _authenticate(authenticator, issue_token(signing_key))
    await _authenticate(authenticator, issue_token(signing_key))

    assert published.fetches == 1, 'the key set is cached between requests'


async def test_published_keys_carry_their_endorsements(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID, endorsements=['msteams', 'webchat']))

    key = await _key_source(published, Clock()).find(KEY_ID)

    assert key is not None and key.endorsements == {'msteams', 'webchat'}


async def test_an_unknown_key_refetches_the_set_but_not_on_every_request(
    signing_key: rsa.RSAPrivateKey, other_key: rsa.RSAPrivateKey
):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    clock = Clock()
    source = _key_source(published, clock)
    assert await source.find(KEY_ID) is not None

    # A flood of forged key ids right after a fetch costs no request to Microsoft.
    assert await source.find('rolled') is None
    assert await source.find('rolled') is None
    assert published.fetches == 1

    # Once the key really is published, the next lookup after the pause picks it up.
    published.keys.append(_jwk(other_key, 'rolled'))
    clock.now += 301
    assert await source.find('rolled') is not None
    assert published.fetches == 2


async def test_a_day_old_key_set_is_fetched_again(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    clock = Clock()
    source = _key_source(published, clock)
    await source.find(KEY_ID)

    published.keys.clear()
    published.keys.append(_jwk(signing_key, 'replacement'))
    clock.now += 86400

    assert await source.find(KEY_ID) is None, 'a key the Bot Connector retired no longer verifies'
    assert await source.find('replacement') is not None


async def test_a_failed_refresh_keeps_the_cached_keys(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    clock = Clock()
    source = _key_source(published, clock)
    await source.find(KEY_ID)

    published.down = True
    clock.now += 86400

    assert await source.find(KEY_ID) is not None


async def test_keys_that_were_never_fetched_are_reported_unavailable(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    published.down = True

    with pytest.raises(SigningKeysUnavailableError):
        await _key_source(published, Clock()).find(KEY_ID)


async def test_an_outage_before_the_first_fetch_is_not_retried_on_every_request(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys(_jwk(signing_key, KEY_ID))
    published.down = True
    requests = 0
    original = published._handle

    def counting(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return original(request)

    clock = Clock()
    source = OpenIdSigningKeySource(metadata_url=METADATA_URL, transport=httpx.MockTransport(counting), clock=clock)

    for _ in range(3):
        with pytest.raises(SigningKeysUnavailableError):
            await source.find(KEY_ID)
    assert requests == 1, 'a flood of requests during the outage costs one fetch, not one each'

    # After the pause the keys are tried again, and the recovered endpoint serves them.
    published.down = False
    clock.now += 30
    assert await source.find(KEY_ID) is not None


@pytest.mark.parametrize(
    'published',
    [
        PublishedKeys({'kty': 'RSA', 'kid': KEY_ID}, jwks_uri='http://login.example.com/keys'),
        PublishedKeys(),
        PublishedKeys({'kty': 'RSA', 'kid': KEY_ID}, 'not-a-key', {'kty': 'RSA'}),
    ],
    ids=['plain-http-jwks', 'empty-set', 'no-usable-key'],
)
async def test_a_key_set_that_cannot_be_trusted_is_reported_unavailable(published: PublishedKeys):
    with pytest.raises(SigningKeysUnavailableError):
        await _key_source(published, Clock()).find(KEY_ID)


async def test_an_unusable_entry_does_not_cost_the_rest_of_the_set(signing_key: rsa.RSAPrivateKey):
    published = PublishedKeys({'kty': 'RSA', 'kid': 'broken'}, 'not-a-key', _jwk(signing_key, KEY_ID))
    source = _key_source(published, Clock())

    assert await source.find(KEY_ID) is not None
    assert await source.find('broken') is None


class TokenEndpoint:
    """Stands in for Microsoft Entra's token endpoint, recording each exchange."""

    def __init__(self, *, expires_in: int = 3600) -> None:
        self.expires_in = expires_in
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.response: httpx.Response | None = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        form = dict(urllib.parse.parse_qsl(request.content.decode()))
        self.requests.append((str(request.url), form))
        if self.response is not None:
            return self.response
        return httpx.Response(200, json={'access_token': f'token-{len(self.requests)}', 'expires_in': self.expires_in})


def _token_source(endpoint: TokenEndpoint, clock: Clock, *, tenant_id: str = '') -> ClientCredentialsTokenSource:
    return ClientCredentialsTokenSource(
        app_id=APP_ID, app_password='s3cret', tenant_id=tenant_id, transport=endpoint.transport, clock=clock
    )


@pytest.mark.parametrize(
    ('tenant_id', 'authority'), [('', 'botframework.com'), ('tenant-1', 'tenant-1')], ids=['multi-tenant', 'single']
)
async def test_the_bot_exchanges_its_credentials_at_its_own_authority(tenant_id: str, authority: str):
    endpoint = TokenEndpoint()

    token = await _token_source(endpoint, Clock(), tenant_id=tenant_id).token()

    assert token == 'token-1'
    [(url, form)] = endpoint.requests
    assert url == f'https://login.microsoftonline.com/{authority}/oauth2/v2.0/token'
    assert form == {
        'grant_type': 'client_credentials',
        'client_id': APP_ID,
        'client_secret': 's3cret',
        'scope': 'https://api.botframework.com/.default',
    }


async def test_an_access_token_is_reused_until_shortly_before_it_expires():
    endpoint = TokenEndpoint(expires_in=3600)
    clock = Clock()
    source = _token_source(endpoint, clock)

    assert await source.token() == 'token-1'
    clock.now += 3000
    assert await source.token() == 'token-1'
    # Inside the last five minutes the token is replaced, so one handed out never lapses mid-request.
    clock.now += 301
    assert await source.token() == 'token-2'
    assert len(endpoint.requests) == 2


async def test_a_refused_exchange_explains_itself_without_the_secret():
    endpoint = TokenEndpoint()
    endpoint.response = httpx.Response(401, json={'error': 'invalid_client', 'error_description': 'AADSTS7000215'})

    with pytest.raises(RuntimeError, match='AADSTS7000215') as raised:
        await _token_source(endpoint, Clock()).token()

    assert 's3cret' not in str(raised.value)


async def test_an_exchange_that_returns_no_token_fails():
    endpoint = TokenEndpoint()
    endpoint.response = httpx.Response(200, json={'expires_in': 3600})

    with pytest.raises(RuntimeError, match='no access token'):
        await _token_source(endpoint, Clock()).token()
