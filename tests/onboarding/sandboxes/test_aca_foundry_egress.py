from __future__ import annotations

from typing import Any

import pytest

from omnigent.onboarding.sandboxes.aca_foundry_egress import (
    AcaFoundryAccessConfig,
    foundry_egress_rules,
    foundry_identity_settings,
    merge_foundry_egress,
)

_UAMI = (
    "/subscriptions/sub-1/resourceGroups/rg-1/providers/"
    "Microsoft.ManagedIdentity/userAssignedIdentities/sandbox-id"
)


def _transforms(rules: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [
        (rule["match"]["host"], rule["match"]["methods"][0], rule["match"]["path"])
        for rule in rules
        if rule["action"]["type"] == "Transform"
    ]


def test_openai_routes_get_a_system_identity_token_and_other_paths_are_denied() -> None:
    rules = foundry_egress_rules(AcaFoundryAccessConfig(resources=("My-Foundry",)))

    hosts = (
        "my-foundry.openai.azure.com",
        "my-foundry.services.ai.azure.com",
        "my-foundry.cognitiveservices.azure.com",
    )
    assert _transforms(rules) == [
        (host, method, path)
        for host in hosts
        for method, path in (
            ("POST", "/openai/v1/responses"),
            ("POST", "/openai/v1/chat/completions"),
            ("GET", "/openai/v1/models"),
        )
    ]
    first = rules[0]
    assert first["name"] == "omnigent-foundry-1"
    assert first["match"]["scheme"] == "https"
    assert first["action"]["headers"] == [
        {
            "operation": "Set",
            "name": "Authorization",
            "valueRef": {
                "managedIdentityRef": {
                    "resource": "https://cognitiveservices.azure.com",
                    "format": "Bearer {value}",
                    "type": "SystemAssigned",
                }
            },
        },
        {"operation": "Remove", "name": "api-key"},
        {"operation": "Remove", "name": "x-api-key"},
    ]
    # Denies come after every Transform, one per host, with no path or method.
    assert rules[-3:] == [
        {
            "name": f"omnigent-foundry-{10 + index}",
            "match": {"host": host},
            "action": {"type": "Deny"},
        }
        for index, host in enumerate(hosts)
    ]
    assert len({rule["name"] for rule in rules}) == len(rules)


def test_anthropic_route_uses_the_foundry_audience_and_a_user_assigned_identity() -> None:
    config = AcaFoundryAccessConfig(resources=("res",), apis=("anthropic",), identity=_UAMI)
    rules = foundry_egress_rules(config)

    assert _transforms(rules) == [("res.services.ai.azure.com", "POST", "/anthropic/v1/messages")]
    assert rules[0]["action"]["headers"][0]["valueRef"]["managedIdentityRef"] == {
        "resource": "https://ai.azure.com",
        "format": "Bearer {value}",
        "type": "UserAssigned",
        "identityResourceId": _UAMI,
    }
    assert [rule["match"] for rule in rules[1:]] == [{"host": "res.services.ai.azure.com"}]


def test_the_injecting_identity_is_hidden_from_the_sandbox_unless_exposed() -> None:
    assert foundry_identity_settings(AcaFoundryAccessConfig(resources=("res",))) == [
        {"identity": "system", "lifecycle": "none"}
    ]
    assert foundry_identity_settings(
        AcaFoundryAccessConfig(resources=("res",), identity=_UAMI)
    ) == [{"identity": _UAMI, "lifecycle": "none"}]
    exposed = AcaFoundryAccessConfig(resources=("res",), expose_identity=True)
    assert foundry_identity_settings(exposed) is None


def test_merge_keeps_the_configured_policy_after_the_foundry_rules() -> None:
    config = AcaFoundryAccessConfig(resources=("res",), apis=("anthropic",))
    own_rule = {"name": "git", "match": {"host": "github.com"}, "action": {"type": "Allow"}}
    configured = {"defaultAction": "Deny", "rules": [own_rule]}

    merged = merge_foundry_egress(config, configured)

    assert merged["defaultAction"] == "Deny"
    assert merged["rules"] == [*foundry_egress_rules(config), own_rule]
    assert configured == {"defaultAction": "Deny", "rules": [own_rule]}
    # No configured policy: other egress stays open, as without a policy.
    assert merge_foundry_egress(config, None) == {
        "defaultAction": "Allow",
        "trafficInspection": "Full",
        "rules": foundry_egress_rules(config),
    }
    # The structured shape nests HTTP rules under ``http``.
    nested = merge_foundry_egress(config, {"http": {"defaultAction": "Deny"}})
    assert nested == {"http": {"defaultAction": "Deny", "rules": foundry_egress_rules(config)}}


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ({"trafficInspection": "Partial"}, "trafficInspection Full"),
        (
            {"http": {"defaultAction": "Deny", "trafficInspection": "None"}},
            "trafficInspection Full",
        ),
        (
            {"rules": [{"name": "omnigent-foundry-1", "match": {"host": "x.example.com"}}]},
            "reserves",
        ),
    ],
)
def test_merge_rejects_policies_the_rules_cannot_join(
    policy: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        merge_foundry_egress(AcaFoundryAccessConfig(resources=("res",)), policy)


@pytest.mark.parametrize(
    "settings",
    [
        {"resources": ()},
        {"resources": ("res.openai.azure.com",)},
        {"resources": ("res",), "apis": ("bedrock",)},
        {"resources": ("res",), "identity": "11111111-1111-1111-1111-111111111111"},
    ],
)
def test_config_rejects_bad_settings(settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        AcaFoundryAccessConfig(**settings)
