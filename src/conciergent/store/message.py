import collections.abc
import json
import typing
import uuid

import redis.asyncio
from mcp.shared.auth import AuthorizationCodeResult

from conciergent.defaults import DEFAULTS


DEFAULT_MAX_TURNS = DEFAULTS.store.max_turns

_INDEX_TTL_SECONDS = 30 * 86400
_OAUTH_CODE_TTL_SECONDS = 300
_PREFIX = 'conciergent'


class MessageStore:
    """Redis-backed store for a conversation's expiring, message-bearing state.

    Holds everything that carries user content and ages out on its own,
    such as history, parked approvals, dedupe keys and the in-chat OAuth handoff.
    Durable credentials live in ``CredentialStore``.

    History keeps one key per turn with its own expiry plus an index list,
    so old turns age out without a read-time cutoff.
    The OAuth handoff rides a blocking list pop, which bridges processes.
    Requires a Redis server of 6.2 or newer for GETDEL.
    """

    def __init__(self, client: redis.asyncio.Redis, *, max_turns: int = DEFAULT_MAX_TURNS) -> None:
        self._redis = client
        self._max_turns = max_turns

    @classmethod
    def from_url(cls, url: str, *, max_turns: int = DEFAULT_MAX_TURNS) -> 'MessageStore':
        # redis-py 8 defaults socket_timeout to five seconds,
        # which fires on the socket read before a long BLPOP returns, so the OAuth handoff wait dies early.
        # socket_timeout=None lets the BLPOP's own timeout own the wait.
        return cls(redis.asyncio.Redis.from_url(url, socket_timeout=None), max_turns=max_turns)

    async def ping(self) -> None:
        """Check the Redis connection at startup, so an unreachable store fails fast like the credential store."""
        await self._redis.ping()

    async def load_history(self, conversation: str) -> list[typing.Any]:
        turn_ids = [_text(raw) for raw in await self._redis.lrange(self._index_key(conversation), 0, -1)]
        if not turn_ids:
            return []
        payloads = await self._redis.mget([self._turn_key(conversation, turn_id) for turn_id in turn_ids])
        messages: list[typing.Any] = []
        for payload in payloads:
            # Expired turn keys come back as None and their index entries are trimmed on the next append.
            if payload is not None:
                messages.extend(json.loads(payload))
        return messages

    async def append_history(self, conversation: str, messages: list[typing.Any], *, ttl_seconds: int) -> None:
        turn_id = uuid.uuid4().hex
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.set(self._turn_key(conversation, turn_id), json.dumps(messages), ex=ttl_seconds)
        pipeline.rpush(self._index_key(conversation), turn_id)
        pipeline.ltrim(self._index_key(conversation), -self._max_turns, -1)
        pipeline.expire(self._index_key(conversation), _INDEX_TTL_SECONDS)
        await pipeline.execute()

    async def replace_history(self, conversation: str, messages: list[typing.Any], *, ttl_seconds: int) -> None:
        turn_ids = [_text(raw) for raw in await self._redis.lrange(self._index_key(conversation), 0, -1)]
        turn_id = uuid.uuid4().hex
        pipeline = self._redis.pipeline(transaction=True)
        if turn_ids:
            pipeline.delete(*[self._turn_key(conversation, old) for old in turn_ids])
        pipeline.delete(self._index_key(conversation))
        pipeline.set(self._turn_key(conversation, turn_id), json.dumps(messages), ex=ttl_seconds)
        pipeline.rpush(self._index_key(conversation), turn_id)
        pipeline.expire(self._index_key(conversation), _INDEX_TTL_SECONDS)
        await pipeline.execute()

    async def clear_history(self, conversation: str) -> None:
        turn_ids = [_text(raw) for raw in await self._redis.lrange(self._index_key(conversation), 0, -1)]
        pipeline = self._redis.pipeline(transaction=True)
        if turn_ids:
            pipeline.delete(*[self._turn_key(conversation, turn_id) for turn_id in turn_ids])
        pipeline.delete(self._index_key(conversation))
        await pipeline.execute()

    async def dedupe(self, key: str, *, ttl_seconds: int) -> bool:
        recorded = await self._redis.set(f'{_PREFIX}:dedupe:{key}', '1', nx=True, ex=ttl_seconds)
        return recorded is None

    async def remember(self, key: str, value: str, *, ttl_seconds: int) -> None:
        """Keep a short value under ``key`` until it expires, for a payload a platform's button cannot carry itself.

        Telegram caps a button's callback data at 64 bytes, for example, so it carries a key to the prompt instead.
        """
        await self._redis.set(f'{_PREFIX}:memo:{key}', value, ex=ttl_seconds)

    async def recall(self, key: str) -> str | None:
        """Return the value remembered under ``key``, or None once it has expired.

        A read leaves the value in place, so a button that can be tapped again still resolves.
        """
        value = await self._redis.get(f'{_PREFIX}:memo:{key}')
        return _text(value) if value is not None else None

    async def park_approval(
        self,
        conversation: str,
        state: collections.abc.Mapping[str, typing.Any],
        *,
        ttl_seconds: int,
        owner: str | None = None,
    ) -> None:
        """Park a pending approval, owned by one member when ``owner`` is set, as in a group chat."""
        await self._redis.set(self._approval_key(conversation, owner), json.dumps(dict(state)), ex=ttl_seconds)

    async def take_approval(self, conversation: str, *, owner: str | None = None) -> dict[str, typing.Any] | None:
        """Take the approval parked for ``owner``, so another member's message never confirms or drops it."""
        payload = await self._redis.getdel(self._approval_key(conversation, owner))
        return json.loads(payload) if payload is not None else None

    async def deliver_oauth_code(self, state: str, code: str, iss: str | None = None) -> None:
        # The payload carries the state alongside the code so the waiter returns the state the callback received,
        # which the MCP SDK checks against the one it put in the authorize URL.
        # It also carries the RFC 9207 iss, which the SDK requires when the authorization server advertises it.
        payload = json.dumps({'code': code, 'state': state, 'iss': iss})
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.rpush(f'{_PREFIX}:oauth-code:{state}', payload)
        # A stranded payload with no waiter is garbage collected by the expiry.
        pipeline.expire(f'{_PREFIX}:oauth-code:{state}', _OAUTH_CODE_TTL_SECONDS)
        await pipeline.execute()

    async def await_oauth_code(self, state: str, *, timeout_seconds: float) -> AuthorizationCodeResult | None:
        key = f'{_PREFIX}:oauth-code:{state}'
        if timeout_seconds <= 0:
            # BLPOP treats a zero timeout as block-forever, so a non-positive wait checks once instead.
            popped_now = await self._redis.lpop(key)
            return _decode_handoff(popped_now)
        popped = await self._redis.blpop([key], timeout=timeout_seconds)
        return _decode_handoff(popped[1]) if popped is not None else None

    def _approval_key(self, conversation: str, owner: str | None) -> str:
        key = f'{_PREFIX}:approval:{conversation}'
        return f'{key}:owner:{owner}' if owner is not None else key

    def _index_key(self, conversation: str) -> str:
        return f'{_PREFIX}:history:{conversation}:index'

    def _turn_key(self, conversation: str, turn_id: str) -> str:
        return f'{_PREFIX}:history:{conversation}:turn:{turn_id}'


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _decode_handoff(payload: typing.Any) -> AuthorizationCodeResult | None:
    if not isinstance(payload, bytes | str):
        return None
    return AuthorizationCodeResult.model_validate_json(payload)
