#!/usr/bin/env python3
"""
End-to-end happy path for keyless Foundry access from ACA sandboxes.

Creates one sandbox with ``sandbox.aca.foundry_access`` rules, then calls the
Foundry resource from inside it with a placeholder key. It needs a sandbox
group whose system-assigned identity holds ``Cognitive Services OpenAI User``
on the resource, a chat model deployment on that resource, and the ``aca``
extra (``uv sync --extra aca``):

    OMNIGENT_ACA_SUBSCRIPTION_ID=... OMNIGENT_ACA_RESOURCE_GROUP=... \\
    OMNIGENT_ACA_SANDBOX_GROUP=... OMNIGENT_ACA_REGION=westus3 \\
      python -m tests.e2e.integrations.deploy.aca.e2e_foundry_access \\
        --resource my-foundry --deployment gpt-4.1-mini

Each step asserts and exits non-zero on failure:

  1. create a sandbox with the Foundry access rules
  2. a chat completion with a placeholder key succeeds and answers
  3. listing models succeeds
  4. a route outside the allowed list is refused
  5. code in the sandbox cannot get the identity's token itself
  6. delete the sandbox

This is a manual driver (``e2e_*``, not ``test_*``): it needs a live
subscription and never runs in CI.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys

from omnigent.onboarding.sandboxes.aca_sandbox import AcaSandboxConfig, AcaSandboxLauncher
from omnigent.server.feature_flags import Feature, FeatureFlags, serve_feature_flags

_PLACEHOLDER_KEY = "placeholder-replaced-by-egress"


def log(msg: str) -> None:
    print(msg, flush=True)


def call(
    launcher: AcaSandboxLauncher,
    sandbox_id: str,
    method: str,
    url: str,
    body: dict[str, object] | None = None,
) -> tuple[int, str]:
    """Call *url* from inside the sandbox with only a placeholder key."""
    command = (
        f"curl -sS -o /tmp/foundry-out -w '%{{http_code}}' -X {method} "
        f"-H {shlex.quote('api-key: ' + _PLACEHOLDER_KEY)} "
        "-H 'content-type: application/json' "
    )
    if body is not None:
        command += f"--data {shlex.quote(json.dumps(body))} "
    command += f"{shlex.quote(url)}; echo; cat /tmp/foundry-out"
    result = launcher.run(sandbox_id, command)
    status, _, text = result.stdout.partition("\n")
    return int(status.strip() or 0), text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True, help="Foundry resource name")
    parser.add_argument("--deployment", required=True, help="Chat model deployment name")
    parser.add_argument("--keep", action="store_true", help="Leave the sandbox running")
    args = parser.parse_args()
    base = f"https://{args.resource}.openai.azure.com/openai"
    # The driver launches outside a server, so it turns the provider's gate on itself.
    enabled = FeatureFlags(frozenset({Feature.ACA_SANDBOXES}))
    serve_feature_flags(lambda: enabled)

    launcher = AcaSandboxLauncher(
        config=AcaSandboxConfig(foundry_access={"resources": [args.resource]})
    )
    log("[1/6] creating a sandbox with Foundry access rules")
    launcher.prepare()
    sandbox_id = launcher.provision("foundry-access-e2e")
    try:
        log("[2/6] chat completion with a placeholder key")
        status, text = call(
            launcher,
            sandbox_id,
            "POST",
            f"{base}/v1/chat/completions",
            {
                "model": args.deployment,
                "messages": [{"role": "user", "content": "What is 2 + 2? Reply with the number."}],
            },
        )
        if status != 200:
            raise SystemExit(f"chat completion failed: HTTP {status}: {text[:600]}")
        reply = json.loads(text)["choices"][0]["message"]["content"]
        if "4" not in reply:
            raise SystemExit(f"reply {reply!r} does not contain '4'")
        log(f"      ✓ HTTP 200, reply {reply.strip()!r}")

        log("[3/6] list models")
        status, text = call(launcher, sandbox_id, "GET", f"{base}/v1/models")
        if status != 200:
            raise SystemExit(f"model list failed: HTTP {status}: {text[:600]}")
        log("      ✓ HTTP 200")

        log("[4/6] a route outside the allowed list")
        status, text = call(
            launcher, sandbox_id, "GET", f"{base}/deployments?api-version=2024-10-21"
        )
        if 200 <= status < 300:
            raise SystemExit(f"unlisted route was allowed: HTTP {status}: {text[:600]}")
        log(f"      ✓ refused (HTTP {status})")

        log("[5/6] the sandbox's own identity endpoint")
        result = launcher.run(
            sandbox_id,
            'curl -sS -o /dev/null -w "%{http_code}" -H "X-IDENTITY-HEADER: $IDENTITY_HEADER" '
            '"$IDENTITY_ENDPOINT?resource=https://cognitiveservices.azure.com'
            '&api-version=2019-08-01"',
            check=False,
        )
        if result.stdout.strip() == "200":
            raise SystemExit("code in the sandbox can still get the identity's token")
        log(f"      ✓ refused (HTTP {result.stdout.strip() or result.returncode})")
    finally:
        if args.keep:
            log(f"[6/6] --keep: leaving sandbox {sandbox_id}")
        else:
            log(f"[6/6] deleting sandbox {sandbox_id}")
            launcher.terminate(sandbox_id)
    log("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
