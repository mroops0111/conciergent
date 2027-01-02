import typing

import pydantic
import pytest

from conciergent.reply import Card, Carousel, Fact, Link, Section, Suggestion
from conciergent.reply_components import DEFAULT_REPLY_COMPONENTS, Narrow, ReplyComponents, narrowed, utf8_max_bytes
from conciergent.reply_format import CardReplyFormat, CardShape, FreeReplyFormat
from tests.conftest import card_shape


ShortPrompt = narrowed(Suggestion, prompt=Narrow(utf8_max_bytes(6), note='At most 6 bytes here.'))
ShortHeader = narrowed(Card, header=Narrow(pydantic.Field(max_length=5), note='At most 5 characters here.'))
TwoOptions = narrowed(Carousel, options=Narrow(pydantic.Field(max_length=2), note='At most two here.'))
ShortLabel = narrowed(Fact, label=Narrow(pydantic.Field(max_length=3), note='At most 3 characters here.'))


def _card(**fields: typing.Any) -> dict[str, typing.Any]:
    return {'header': 'H', 'sections': [{'text': 't'}], **fields}


def test_the_default_components_are_the_reply_model_itself():
    for component in (Carousel, Card, Section, Fact, Link, Suggestion):
        assert DEFAULT_REPLY_COMPONENTS.resolve(component) is component


def test_a_narrowed_field_keeps_its_own_limits_and_description_and_adds_the_platforms():
    schema = ShortPrompt.model_json_schema()['properties']['prompt']

    assert schema['maxLength'] == 40
    assert schema['description'].startswith(Suggestion.model_fields['prompt'].description or '')
    assert schema['description'].endswith('At most 6 bytes here.')
    # The base class is untouched.
    assert 'At most 6 bytes' not in (Suggestion.model_fields['prompt'].description or '')
    with pytest.raises(pydantic.ValidationError, match='6 bytes in UTF-8'):
        ShortPrompt(label='x', prompt='顯示詳情')


def test_narrowing_an_inner_component_rebuilds_every_component_that_holds_it():
    components = ReplyComponents(ShortPrompt)

    card = components.resolve(Card)
    carousel = components.resolve(Carousel)

    assert issubclass(card, Card) and card is not Card
    assert issubclass(carousel, Carousel) and carousel is not Carousel
    assert card.model_fields['suggestions'].annotation == list[ShortPrompt]
    assert carousel.model_fields['options'].annotation == list[card]
    assert carousel.model_fields['fallback'].annotation is card
    # A rebuilt field keeps its own limits, such as the three-suggestion cap.
    assert card.model_json_schema()['properties']['suggestions']['maxItems'] == 3
    with pytest.raises(pydantic.ValidationError, match='6 bytes in UTF-8'):
        carousel.model_validate(
            {'options': [_card(suggestions=[{'label': 'x', 'prompt': '顯示詳情'}])], 'fallback': _card()}
        )


def test_components_that_hold_nothing_narrowed_stay_the_same_class():
    components = ReplyComponents(ShortPrompt)

    for component in (Section, Fact, Link):
        assert components.resolve(component) is component


def test_an_inner_and_an_outer_narrowing_combine():
    components = ReplyComponents(ShortHeader, ShortPrompt)

    card = components.resolve(Card)

    assert issubclass(card, ShortHeader)
    assert card.model_fields['suggestions'].annotation == list[ShortPrompt]
    with pytest.raises(pydantic.ValidationError, match='header'):
        card.model_validate(_card(header='Too long'))
    with pytest.raises(pydantic.ValidationError, match='6 bytes in UTF-8'):
        card.model_validate(_card(suggestions=[{'label': 'x', 'prompt': '顯示詳情'}]))


def test_a_narrowed_count_reaches_the_rebuilt_carousel():
    carousel = ReplyComponents(TwoOptions, ShortPrompt).resolve(Carousel)

    assert carousel.model_json_schema()['properties']['options']['maxItems'] == 2
    with pytest.raises(pydantic.ValidationError, match='options'):
        carousel.model_validate({'options': [_card()] * 3, 'fallback': _card()})


def test_resolution_is_cached():
    components = ReplyComponents(ShortPrompt)

    assert components.resolve(Carousel) is components.resolve(Carousel)


def test_a_component_must_narrow_a_reply_component_once():
    class Unrelated(pydantic.BaseModel):
        name: str

    with pytest.raises(ValueError, match='must subclass'):
        ReplyComponents(Unrelated)
    with pytest.raises(ValueError, match='narrowed twice'):
        ReplyComponents(ShortPrompt, narrowed(Suggestion, label=Narrow(note='Again.')))
    with pytest.raises(ValueError, match='no fields'):
        narrowed(Suggestion, missing=Narrow(note='x'))


def test_the_free_format_offers_the_platforms_card_and_carousel():
    components = ReplyComponents(ShortPrompt)

    text, card, carousel = FreeReplyFormat().outputs(components)

    assert text is str
    assert card.output is components.resolve(Card)
    assert carousel.output is components.resolve(Carousel)


def test_a_shaped_card_assembles_from_the_platforms_components():
    reply_format = CardReplyFormat(CardShape.model_validate(card_shape()))
    (tool_output,) = reply_format.outputs(ReplyComponents(ShortLabel))
    output = {'store': 'Taipei', 'totals': {'facts': {'value_1': '42'}}}

    # The shape's fixed label "Orders" breaks the narrowed fact, which the assembly catches as the agent fills it.
    with pytest.raises(pydantic.ValidationError, match='label'):
        tool_output.output.model_validate(output)
    # The same shape on a platform that narrows nothing assembles as before.
    (plain_output,) = reply_format.outputs()
    assert isinstance(reply_format.to_reply(plain_output.output.model_validate(output)), Card)


def test_a_shaped_card_builds_one_output_model_per_platform():
    reply_format = CardReplyFormat(CardShape.model_validate(card_shape()))
    components = ReplyComponents(ShortLabel)

    (first,) = reply_format.outputs(components)
    (again,) = reply_format.outputs(components)
    (other,) = reply_format.outputs(ReplyComponents(ShortLabel))

    assert first.output is again.output
    assert other.output is not first.output
