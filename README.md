# AI Provider Wrapper Installer

A dependency-free Python 3 installer for isolated Kimi, Z.ai and DeepSeek
profiles in Codex and Claude Code on macOS and Linux.

> **Kimi and Z.ai pay-as-you-go are untested.** Neither has been run with a real
> key; the Coding Plans and DeepSeek have been checked against the live APIs.

It prompts for:

- Kimi, Z.ai, DeepSeek, or any combination;
- Coding Plan versus pay-as-you-go API usage (DeepSeek is pay-as-you-go only);
- an API key without echoing it to the terminal;
- whether to add the `codex-*` and `claude-*` commands to your shell rc file.

It uses the current shell when available; otherwise it defaults to `~/.zshrc`
on macOS and `~/.bashrc` on Linux. It does not add keys to either rc file.

## Run

```bash
python3 install_ai_provider_wrappers.py
```

Use an explicit shell file or skip shell configuration:

```bash
python3 install_ai_provider_wrappers.py --shell-rc ~/.zshrc
python3 install_ai_provider_wrappers.py --no-shell-rc
```

To test without touching your real configuration, point `HOME` at a disposable
directory. Every destination, including those in generated files, is under
`$HOME`:

```bash
test_home=$(mktemp -d)
HOME="$test_home" python3 install_ai_provider_wrappers.py

# Later, test a generated sync wrapper against the same disposable home:
HOME="$test_home" bash -c '. "$HOME/.config/ai-providers/wrappers.sh"; claude-kimi-sync'
```

## What it writes

- `~/.config/ai-providers/kimi.env` / `zai.env` / `deepseek.env` — owner-only API keys, each
  loaded only inside that provider's `codex-*` and `claude-*`, never into your
  shell
- `~/.config/ai-providers/wrappers.sh` — `codex-kimi`, `claude-kimi`,
  `codex-zai`, `claude-zai`, `codex-deepseek`, and `claude-deepseek`
- `~/.codex/<provider>.config.toml` and model catalogs
- isolated Claude state in `~/.claude-<provider>`

The Claude state copy deliberately excludes credentials, sessions, history,
caches, and daemon state.

## Overwriting

All questions come before any write. Existing files that would change are listed
with a diff (never for the `.env` key files) and need one confirmation; **No** is the
default. Each is backed up as `<name>.bak.<UTC time>`. Identical files are left
alone.

- Installing one provider leaves the other's key file and wrappers in place.
- Extra tables in a Codex profile, such as `[tui]` and `[hooks.state]`, are kept.
  Other hand edits are replaced and show up in the diff.

## Claude state

For a new isolated state directory the installer either copies your `~/.claude`
setup or starts empty. An existing directory is left untouched until you run
`claude-<provider>-sync`.

Sync never deletes destination-only files, but **it does overwrite matching
ones**, including `settings.json`. Symlinks are copied as symlinks. Credentials,
sessions, history, caches and daemon state are excluded. `~/.claude.json` is
merged into the provider's `.claude.json` (previous version kept as
`.claude.json.bak`) without `oauthAccount` or `primaryApiKey`.

## Provider notes

Kimi Coding Plan and Kimi Platform both support the endpoints used by Codex and
Claude Code. The installer lists the models your key can use (`GET
/v1/models`). The Codex catalog takes its context windows from that response,
because Coding Plan limits depend on the membership tier; Platform (pay-as-you-go)
profiles also take image support from it, include every listed model and ask
which one is the default. Claude's lighter slots use `kimi-k3`, and the Fable
slot `kimi-k3.1-pro-highspeed`, when listed; otherwise the default. The Claude
context limit is the smallest among the slot models, up to 256K.

For Coding Plans and Z.ai, a model list does not show what your plan may use, so
the installer offers to send each model a tiny request on both endpoints (this
uses a little quota). A model refused on either endpoint is left out of both
tools, and a Claude slot that pointed to it falls back to your default model. Rate limits and other errors only warn.

All endpoints are the global ones (`api.kimi.ai`, `api.moonshot.ai`,
`api.z.ai`), not the mainland China ones.

Z.ai supports the Responses and Anthropic endpoints required by the wrappers.

DeepSeek bills a prepaid balance; its docs describe no subscription. Both
profiles are built from `GET /models`, with `deepseek-flash` as the suggested
default and the Fable slot on `deepseek-v4-pro`. DeepSeek ignores Codex's
server-side web search for `deepseek-flash`, so the installer asks whether to
enable its standalone Codex search (default **No**: it is
[billed per request](https://api-docs.deepseek.com/quick_start/pricing/), needs
Codex 0.164+ and uses a Codex feature still marked unstable). Claude Code's web
search needs no setting.

## API keys

Create the key that matches your account type:

| Account | Create a key at |
|---|---|
| Kimi Code (Coding Plan) | <https://www.kimi.ai/code/console> |
| Kimi Platform (pay-as-you-go) | <https://platform.kimi.ai/console/api-keys> |
| Z.ai Coding Plan | <https://z.ai/manage-apikey/coding-plan/personal/my-plan> |
| Z.ai pay-as-you-go | <https://z.ai/manage-apikey/apikey-list> |
| DeepSeek (pay-as-you-go) | <https://platform.deepseek.com/api_keys> |

For the Z.ai Coding Plan, use the first Z.ai link, not **Standard API Key**.

## Documentation

- Kimi Code: [Codex](https://www.kimi.com/code/docs/en/third-party-tools/codex),
  [Claude Code](https://www.kimi.com/code/docs/en/third-party-tools/claude-code)
- Kimi Platform: [Codex](https://platform.kimi.ai/docs/guide/codex-kimi),
  [Claude Code](https://platform.kimi.ai/docs/guide/claude-code-kimi),
  [models](https://platform.kimi.ai/docs/models),
  [list models API](https://platform.kimi.ai/docs/api/list-models)
- Z.ai: [Codex](https://docs.z.ai/devpack/tool/codex),
  [Claude Code](https://docs.z.ai/devpack/tool/claude),
  [Coding Plan quick start](https://docs.z.ai/devpack/quick-start),
  [API quick start](https://docs.z.ai/guides/overview/quick-start)
- DeepSeek: [Codex](https://api-docs.deepseek.com/quick_start/agent_integrations/codex/),
  [Claude Code](https://api-docs.deepseek.com/quick_start/agent_integrations/claude_code/),
  [pricing](https://api-docs.deepseek.com/quick_start/pricing/),
  [list models API](https://api-docs.deepseek.com/api/list-models/)
- Codex: [`wire_api = "chat"` deprecation](https://github.com/openai/codex/discussions/7782)
