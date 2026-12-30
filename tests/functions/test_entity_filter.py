"""Tests for function entity access filtering."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import probatio as vol
import pytest

from custom_components.extended_openai_conversation.exceptions import EntityAccessDenied
from custom_components.extended_openai_conversation.functions.entity_filter import (
    EntityFilter,
    validate_entity_filter_config,
)
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er


@pytest.fixture
def condition_hass(hass):
    """Use actual HA state/template evaluators without needing registry storage."""
    hass.data[er.DATA_REGISTRY] = MagicMock()
    return hass


async def test_exclude_mode_denies_listed_entities(hass) -> None:
    """Exclude mode denies only explicitly listed entities."""
    entity_filter = EntityFilter.from_config(
        {"mode": "exclude", "entities": ["lock.front_door"]}
    )

    assert await entity_filter.async_is_allowed(hass, "light.living_room")
    assert not await entity_filter.async_is_allowed(hass, "lock.front_door")


async def test_include_mode_allows_only_listed_entities(hass) -> None:
    """Include mode allows only explicitly listed entities."""
    entity_filter = EntityFilter.from_config(
        {"mode": "include", "entities": ["light.living_room"]}
    )

    assert await entity_filter.async_is_allowed(hass, "light.living_room")
    assert not await entity_filter.async_is_allowed(hass, "light.bedroom")


async def test_deny_pattern_is_independent_of_include_mode(hass) -> None:
    """The deny regex overrides an exact-list allow."""
    entity_filter = EntityFilter.from_config(
        {
            "mode": "include",
            "entities": ["light.protected_room"],
            "deny_pattern": ".*protected.*",
        }
    )

    with pytest.raises(EntityAccessDenied):
        await entity_filter.async_validate(hass, ["light.protected_room"])


@pytest.mark.parametrize(
    "config",
    [
        {"mode": "invalid"},
        {"deny_pattern": "["},
        {"regex_timeout": 0},
        {"regex_timeout": True},
    ],
)
def test_invalid_entity_filter_config(config: dict[str, object]) -> None:
    """Invalid policy values are rejected during function validation."""
    with pytest.raises(vol.Invalid):
        validate_entity_filter_config(config)


@pytest.mark.parametrize("global_mode", ["include", "exclude"])
@pytest.mark.parametrize("entity_mode", [None, "include", "exclude"])
@pytest.mark.parametrize("flag", ["on", "off"])
async def test_conditions_use_global_default_or_entity_override(
    condition_hass, global_mode, entity_mode, flag
):
    """A rule requires true conditions and can override either global mode."""
    condition_hass.states.get.return_value = State("input_boolean.block", flag)
    rule = {
        "conditions": [
            {"condition": "state", "entity_id": "input_boolean.block", "state": "on"}
        ]
    }
    if entity_mode:
        rule["mode"] = entity_mode
    entity_filter = EntityFilter.from_config(
        {"mode": global_mode, "entities": [{"lock.front_door": rule}]}
    )
    matched = flag == "on"
    expected = matched if (entity_mode or global_mode) == "include" else not matched
    assert (
        await entity_filter.async_is_allowed(condition_hass, "lock.front_door")
        is expected
    )
    assert await entity_filter.async_is_allowed(condition_hass, "light.unlisted") is (
        global_mode == "exclude"
    )


@pytest.mark.parametrize(
    "text,flag,denied",
    [
        ("abc", "off", True),
        ("xyz", "on", True),
        ("xyz", "off", False),
        ("other", "on", False),
    ],
)
async def test_nested_or_and_conditions_use_home_assistant(
    condition_hass, text, flag, denied
):
    """Evaluate abc OR (xyz AND on) using HA's own nested condition engine."""
    states = {
        "input_text.example": State("input_text.example", text),
        "input_boolean.example": State("input_boolean.example", flag),
    }
    condition_hass.states.get.side_effect = states.get
    entity_filter = EntityFilter.from_config(
        {
            "entities": [
                {
                    "lock.front_door": {
                        "conditions": [
                            {
                                "condition": "or",
                                "conditions": [
                                    {
                                        "condition": "state",
                                        "entity_id": "input_text.example",
                                        "state": "abc",
                                    },
                                    {
                                        "condition": "and",
                                        "conditions": [
                                            {
                                                "condition": "state",
                                                "entity_id": "input_text.example",
                                                "state": "xyz",
                                            },
                                            {
                                                "condition": "state",
                                                "entity_id": "input_boolean.example",
                                                "state": "on",
                                            },
                                        ],
                                    },
                                ],
                            }
                        ]
                    }
                }
            ]
        }
    )
    assert (
        await entity_filter.async_is_allowed(condition_hass, "lock.front_door")
        is not denied
    )


async def test_template_conditions_recheck_live_state_and_multiple_conditions(
    condition_hass,
):
    """Templates see the target entity_id; rule condition lists are ANDed."""
    states = {"input_boolean.allow": State("input_boolean.allow", "on")}
    condition_hass.states.get.side_effect = states.get
    config = {
        "entities": [
            {
                "switch.heater": {
                    "mode": "include",
                    "conditions": [
                        {
                            "condition": "template",
                            "value_template": "{{ entity_id == 'switch.heater' }}",
                        },
                        {
                            "condition": "template",
                            "value_template": "{{ is_state('input_boolean.allow', 'on') }}",
                        },
                    ],
                }
            }
        ]
    }
    # Runtime validation also accepts the already validated function config.
    entity_filter = EntityFilter.from_config(validate_entity_filter_config(config))
    assert await entity_filter.async_is_allowed(condition_hass, "switch.heater")
    states["input_boolean.allow"] = State("input_boolean.allow", "off")
    assert not await entity_filter.async_is_allowed(condition_hass, "switch.heater")


@pytest.mark.parametrize("mode", ["include", "exclude"])
@pytest.mark.parametrize(
    "condition_config",
    [
        {"condition": "template", "value_template": "{{ 1 / 0 }}"},
        {"condition": "state", "entity_id": "input_boolean.missing", "state": "on"},
    ],
)
async def test_condition_errors_deny_in_both_modes(
    condition_hass, mode, condition_config, caplog
):
    """An evaluation error never becomes permission through exclude inversion."""
    condition_hass.states.get.return_value = None
    entity_filter = EntityFilter.from_config(
        {
            "entities": [
                {"lock.front_door": {"mode": mode, "conditions": [condition_config]}}
            ]
        }
    )
    with pytest.raises(EntityAccessDenied):
        await entity_filter.async_validate(condition_hass, ["lock.front_door"])
    assert "denying access" in caplog.text


async def test_regex_deny_precedes_conditional_allow(condition_hass):
    """A hard regex deny neither runs nor can be overridden by conditions."""
    entity_filter = EntityFilter.from_config(
        {
            "deny_pattern": "lock\\..*",
            "entities": [
                {
                    "lock.front_door": {
                        "mode": "include",
                        "conditions": [
                            {"condition": "template", "value_template": "{{ true }}"}
                        ],
                    }
                }
            ],
        }
    )
    with patch(
        "custom_components.extended_openai_conversation.functions.entity_filter.condition.async_from_config",
        new_callable=AsyncMock,
    ) as compile_condition:
        assert not await entity_filter.async_is_allowed(
            condition_hass, "lock.front_door"
        )
    compile_condition.assert_not_awaited()


@pytest.mark.parametrize(
    "bad_entities",
    [
        ["not_an_entity"],
        ["lock.front_door", "lock.front_door"],
        [{"lock.front_door": {}, "lock.back_door": {}}],
        [{"lock.front_door": {"mode": "invalid"}}],
        [{"lock.front_door": {"conditions": [{"condition": "state"}]}}],
        [{"lock.front_door": None}],
        [123],
    ],
)
def test_invalid_conditional_rules_rejected(bad_entities):
    """Reject malformed or duplicate entity rules rather than picking a winner."""
    with pytest.raises(vol.Invalid):
        validate_entity_filter_config({"entities": bad_entities})


@pytest.mark.parametrize("fails", [False, True])
async def test_condition_checker_resources_are_released(condition_hass, fails):
    """Modern HA checker resources are unloaded even if evaluation raises."""
    checker = SimpleNamespace(
        async_check=MagicMock(return_value=True), async_unload=MagicMock()
    )
    checker.async_check.return_value = True
    if fails:
        checker.async_check.side_effect = RuntimeError("condition failure")
    entity_filter = EntityFilter.from_config(
        {
            "entities": [
                {
                    "switch.heater": {
                        "mode": "include",
                        "conditions": [
                            {"condition": "template", "value_template": "{{ true }}"}
                        ],
                    }
                }
            ]
        }
    )
    with patch(
        "custom_components.extended_openai_conversation.functions.entity_filter.condition.async_from_config",
        new=AsyncMock(return_value=checker),
    ):
        assert (
            await entity_filter.async_is_allowed(condition_hass, "switch.heater")
            is not fails
        )
    checker.async_unload.assert_called_once_with()


async def test_legacy_home_assistant_checker_api(condition_hass):
    """HA versions returning a checker function use the same rule semantics."""

    def checker(hass, variables):
        assert hass is condition_hass
        return variables["entity_id"] == "switch.heater"

    entity_filter = EntityFilter.from_config(
        {
            "entities": [
                {
                    "switch.heater": {
                        "mode": "include",
                        "conditions": [
                            {"condition": "template", "value_template": "{{ true }}"}
                        ],
                    }
                }
            ]
        }
    )
    with patch(
        "custom_components.extended_openai_conversation.functions.entity_filter.condition.async_from_config",
        new=AsyncMock(return_value=checker),
    ):
        assert await entity_filter.async_is_allowed(condition_hass, "switch.heater")
