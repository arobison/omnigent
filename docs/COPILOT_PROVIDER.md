# GitHub Copilot as an AI provider

A `kind: copilot` provider lets the Claude and Codex harnesses use a GitHub
Copilot subscription for inference. The runner starts a loopback proxy that
exposes Anthropic (`/v1/messages`) and OpenAI Responses (`/v1/responses`)
endpoints and forwards them to the Copilot API with your GitHub token. The
harness only sees a throwaway key; the GitHub token stays in the runner.

## Configure

In the host's `~/.omnigent/config.yaml`:

```yaml
providers:
  copilot:
    kind: copilot
    default: "true"
    github_token_ref: env:COPILOT_GITHUB_TOKEN
    models:
      default: claude-sonnet-5.5 # Claude harness model
    # openai_model: gpt-5.3-codex # Codex harness model
```

The GitHub token is resolved in this order: `github_token_ref` / `github_token`,
then `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`, then the `copilot:`
config block, then `gh auth token`. A fine-grained PAT needs the "Copilot
Requests" permission.

The host forwards the environment variable named by `github_token_ref` to its
runners, so it must be set in the host's environment.

## Managed sandboxes

Set the same entry under `sandbox.host_config.providers` in the server config.
The sandbox image must include this provider support.

Each sandbox uses its session owner's own GitHub token, so every user is billed
to their own Copilot seat. The owner connects GitHub once, through the GitHub
App or with their own token (see [GITHUB_USER_TOKENS.md](GITHUB_USER_TOKENS.md)),
and the host fetches the token from the server's credential broker at startup.
A pasted token must be a fine-grained PAT with the "Copilot Requests" account
permission, or a `gh auth token` (`gho_`); classic `ghp_` PATs are rejected by
Copilot.

A shared token is only a fallback for owners who have not connected GitHub. To
require per-user tokens, leave it out. To allow it, list the token variable in
the provider's `env:` so the server injects it into the sandbox.

## Notes

- Claude model ids are mapped to Copilot ids (dashed to dotted, no date or
  `[1m]` suffix). Use ids from your account's Copilot model list.
- `count_tokens` is not supported by the proxy.
