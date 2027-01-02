"""
Keyless Microsoft Foundry access for Azure Container Apps sandboxes.

Builds the ``egressPolicy`` rules behind ``sandbox.aca.foundry_access``. ACA's
egress proxy adds the sandbox group's managed-identity token to requests on a
short list of Foundry inference routes and denies every other path on the
resource's hosts, so no model key is stored in the sandbox. A harness in the
sandbox sends a placeholder credential, which the proxy replaces.

The group identity needs a data-plane role on the Foundry resource:
``Cognitive Services OpenAI User`` for the ``openai`` routes and
``Cognitive Services User`` for the ``anthropic`` route. Unless
``expose_identity`` is set, the sandbox is also created with that identity
unavailable inside it, so code in the sandbox cannot mint the token itself; the
egress proxy still can.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

FoundryApi = Literal["openai", "anthropic"]

SYSTEM_IDENTITY: str = "system"
"""``foundry_access.identity`` value that selects the group's system-assigned identity."""

RULE_NAME_PREFIX: str = "omnigent-foundry-"
"""Prefix of every generated rule name; a user rule may not reuse it."""

PLACEHOLDER_HEADERS: tuple[str, ...] = ("api-key", "x-api-key")
"""Key headers a client may send with its placeholder; removed so only the token reaches Azure."""


@dataclass(frozen=True)
class _Route:
    method: str
    path: str


@dataclass(frozen=True)
class _ApiRoutes:
    audience: str
    host_suffixes: tuple[str, ...]
    routes: tuple[_Route, ...]


# Each Foundry API family: the token audience, the resource hosts that serve
# it, and the only routes that get a token.
_APIS: dict[str, _ApiRoutes] = {
    "openai": _ApiRoutes(
        audience="https://cognitiveservices.azure.com",
        host_suffixes=(
            "openai.azure.com",
            "services.ai.azure.com",
            "cognitiveservices.azure.com",
        ),
        routes=(
            _Route("POST", "/openai/v1/responses"),
            _Route("POST", "/openai/v1/chat/completions"),
            _Route("GET", "/openai/v1/models"),
        ),
    ),
    "anthropic": _ApiRoutes(
        audience="https://ai.azure.com",
        host_suffixes=("services.ai.azure.com",),
        routes=(_Route("POST", "/anthropic/v1/messages"),),
    ),
}

# A Foundry (Azure AI Services) resource name, the custom subdomain of its hosts.
_ResourceName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?$")
]
# "system", or the ARM resource id of a user-assigned identity on the sandbox group.
_IdentityRef = Annotated[
    str,
    StringConstraints(
        pattern=(
            r"^(system|/subscriptions/[^/]+/resourceGroups/[^/]+/providers/"
            r"Microsoft\.ManagedIdentity/userAssignedIdentities/[^/]+)$"
        )
    ),
]


class AcaFoundryAccessConfig(BaseModel):
    """
    The ``sandbox.aca.foundry_access`` block.

    :param resources: Foundry resource names, e.g. ``["my-foundry"]``.
    :param apis: API families whose inference routes get a token; ``openai``
        (Responses, Chat Completions, Models on ``/openai/v1``) by default.
    :param identity: ``"system"`` for the sandbox group's system-assigned
        identity, or the ARM resource id of a user-assigned identity on the group.
    :param expose_identity: Leave the identity available inside the sandbox,
        for code there that signs in with it directly.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    resources: tuple[_ResourceName, ...] = Field(min_length=1)
    apis: tuple[FoundryApi, ...] = Field(default=("openai",), min_length=1)
    identity: _IdentityRef = SYSTEM_IDENTITY
    expose_identity: bool = False


def _identity_ref(config: AcaFoundryAccessConfig, audience: str) -> dict[str, str]:
    ref = {"resource": audience, "format": "Bearer {value}"}
    if config.identity == SYSTEM_IDENTITY:
        return {**ref, "type": "SystemAssigned"}
    return {**ref, "type": "UserAssigned", "identityResourceId": config.identity}


def _hosts(config: AcaFoundryAccessConfig) -> list[str]:
    suffixes = dict.fromkeys(suffix for api in config.apis for suffix in _APIS[api].host_suffixes)
    return [
        f"{resource.lower()}.{suffix}"
        for resource in dict.fromkeys(config.resources)
        for suffix in suffixes
    ]


def foundry_egress_rules(config: AcaFoundryAccessConfig) -> list[dict[str, Any]]:
    """
    Build the ordered egress rules for keyless Foundry access.

    One Transform rule per (host, route) sets ``Authorization`` to a
    managed-identity token and drops placeholder key headers. A Deny rule per
    host follows, so any other path on a Foundry host is refused.

    :param config: The ``foundry_access`` settings.
    :returns: Rules in ACA wire format, to go first in the policy's rule list.
    """
    rules: list[dict[str, Any]] = []
    hosts = _hosts(config)
    for api_name in dict.fromkeys(config.apis):
        api = _APIS[api_name]
        headers = [
            {
                "operation": "Set",
                "name": "Authorization",
                "valueRef": {"managedIdentityRef": _identity_ref(config, api.audience)},
            },
            *({"operation": "Remove", "name": name} for name in PLACEHOLDER_HEADERS),
        ]
        for host in hosts:
            if not host.endswith(api.host_suffixes):
                continue
            for route in api.routes:
                rules.append(
                    {
                        "match": {
                            "host": host,
                            "path": route.path,
                            "methods": [route.method],
                            "scheme": "https",
                        },
                        "action": {"type": "Transform", "headers": copy.deepcopy(headers)},
                    }
                )
    rules.extend({"match": {"host": host}, "action": {"type": "Deny"}} for host in hosts)
    return [{"name": f"{RULE_NAME_PREFIX}{index}", **rule} for index, rule in enumerate(rules, 1)]


def foundry_identity_settings(config: AcaFoundryAccessConfig) -> list[dict[str, str]] | None:
    """
    Build the sandbox ``identitySettings`` that hide the injecting identity.

    :param config: The ``foundry_access`` settings.
    :returns: A setting that makes the identity unavailable inside the sandbox,
        or ``None`` when ``expose_identity`` keeps the platform default.
    """
    if config.expose_identity:
        return None
    return [{"identity": config.identity, "lifecycle": "none"}]


def merge_foundry_egress(
    config: AcaFoundryAccessConfig, egress_policy: dict[str, Any] | None
) -> dict[str, Any]:
    """
    Put the Foundry rules ahead of a configured ``egress_policy``.

    Without a configured policy the result allows all other egress, as a
    sandbox with no policy does. A configured policy keeps its default action
    and rules; the Foundry rules go first because the first match wins.

    :param config: The ``foundry_access`` settings.
    :param egress_policy: The raw ``sandbox.aca.egress_policy``, or ``None``.
    :returns: The ``egressPolicy`` to send at sandbox create.
    :raises ValueError: If the policy turns off the inspection that path rules
        need, or a rule reuses the generated rule-name prefix.
    """
    generated = foundry_egress_rules(config)
    if egress_policy is None:
        return {"defaultAction": "Allow", "trafficInspection": "Full", "rules": generated}
    policy = copy.deepcopy(egress_policy)
    # The structured shape nests HTTP rules under ``http``; the flat shape keeps them on top.
    section = policy["http"] if isinstance(policy.get("http"), dict) else policy
    for scope in (policy, section):
        inspection = scope.get("trafficInspection")
        if inspection is not None and inspection != "Full":
            raise ValueError(
                "sandbox.aca.foundry_access matches request paths, which needs "
                f"trafficInspection Full; egress_policy sets {inspection!r}."
            )
    existing = section.get("rules") or []
    if not isinstance(existing, list):
        raise ValueError("sandbox.aca.egress_policy rules must be a list.")
    for rule in existing:
        name = rule.get("name") if isinstance(rule, dict) else None
        if isinstance(name, str) and name.startswith(RULE_NAME_PREFIX):
            raise ValueError(
                f"egress_policy rule {name!r} uses the {RULE_NAME_PREFIX!r} prefix, "
                "which sandbox.aca.foundry_access reserves; rename it."
            )
    section["rules"] = [*generated, *existing]
    return policy
