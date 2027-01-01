import typing

import pydantic

from conciergent.i18n.lang import Lang


class _Wire(pydantic.BaseModel):
    """A read-only view of a Bot Framework object, keeping only the fields the surface reads."""

    model_config = pydantic.ConfigDict(frozen=True, extra='ignore', populate_by_name=True)

    @pydantic.model_validator(mode='before')
    @classmethod
    def _unset_nulls(cls, data: typing.Any) -> typing.Any:
        # The Bot Connector writes an absent value as null as often as it leaves the key out.
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data


class ChannelAccount(_Wire):
    """A user or the bot, as the channel names it."""

    id: str = ''
    name: str = ''
    # The user's Microsoft Entra object id, the same in every chat and for every bot, unlike the channel's own id.
    aad_object_id: str = pydantic.Field(default='', alias='aadObjectId')


class ConversationAccount(_Wire):
    """The chat an activity belongs to."""

    id: str = ''
    # personal, groupChat, or channel.
    conversation_type: str = pydantic.Field(default='', alias='conversationType')
    tenant_id: str = pydantic.Field(default='', alias='tenantId')


class TeamsActivity(_Wire):
    """One activity the Bot Connector delivered, such as a message, a button tap, or an installation."""

    type: str = ''
    id: str = ''
    channel_id: str = pydantic.Field(default='', alias='channelId')
    service_url: str = pydantic.Field(default='', alias='serviceUrl')
    sender: ChannelAccount = pydantic.Field(default_factory=ChannelAccount, alias='from')
    recipient: ChannelAccount = pydantic.Field(default_factory=ChannelAccount)
    conversation: ConversationAccount = pydantic.Field(default_factory=ConversationAccount)
    text: str = ''
    # What a tapped button carries, whose shape is the button's own.
    value: typing.Any = None
    entities: list[dict[str, typing.Any]] = pydantic.Field(default_factory=list)
    locale: str = ''
    # What an installationUpdate did, such as add or remove.
    action: str = ''
    channel_data: dict[str, typing.Any] = pydantic.Field(default_factory=dict, alias='channelData')

    @property
    def tenant_id(self) -> str:
        """The Entra tenant the chat lives in, which Teams names on the conversation or in its channel data."""
        if self.conversation.tenant_id:
            return self.conversation.tenant_id
        tenant = self.channel_data.get('tenant')
        tenant_id = tenant.get('id') if isinstance(tenant, dict) else None
        return tenant_id if isinstance(tenant_id, str) else ''

    @property
    def lang(self) -> Lang | None:
        """The sender's UI language from their Teams client locale, or None when it is unset or not shipped."""
        try:
            return Lang(self.locale) if self.locale else None
        except ValueError:
            return None

    def mention_texts(self, account_id: str) -> list[str]:
        """The markup of every mention of ``account_id`` as it appears in the text, such as ``<at>Bot</at>``.

        A mention whose markup is unknown still counts, as an empty string.
        """
        texts: list[str] = []
        for entity in self.entities:
            mentioned = entity.get('mentioned')
            if entity.get('type') != 'mention' or not isinstance(mentioned, dict):
                continue
            if mentioned.get('id') != account_id:
                continue
            markup = entity.get('text')
            texts.append(markup if isinstance(markup, str) else '')
        return texts
