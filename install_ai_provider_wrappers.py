#!/usr/bin/env python3
"""Interactive macOS/Linux installer for Kimi, Z.ai and DeepSeek Codex/Claude wrappers.

No third-party Python packages are required.  The installer intentionally keeps
API keys out of shell rc files: they live in ~/.config/ai-providers/<provider>.env
with owner-only permissions.

Every destination is under $HOME: set HOME to a disposable directory to test
without touching the real one.
"""

from __future__ import annotations

import argparse
import difflib
import getpass
import json
import os
import platform
import re
import shlex
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


APP_DIR_NAME = "ai-providers"
PROVIDERS = ("kimi", "zai", "deepseek")
MARKER_START = "# >>> ai-providers wrappers >>>"
MARKER_END = "# <<< ai-providers wrappers <<<"
KIMI_MODELS_URL = "https://api.moonshot.ai/v1/models"
KIMI_CODE_MODELS_URL = "https://api.kimi.ai/coding/v1/models"
# Used only if the key's model list is unavailable: the limits every plan has.
KIMI_CODE_CONTEXTS = {
    "k3-256k": 262144,
    "k3.1-pro": 262144,
    "k3.1-pro-highspeed": 262144,
    "kimi-for-coding": 1048576,
}
# provider -> (Codex Responses URL, Claude Messages URL, models in its profiles)
ACCESS_CHECKS = {
    "kimi": (
        "https://api.kimi.ai/coding/v1/responses",
        "https://api.kimi.ai/coding/v1/messages",
        ("k3-256k", "k3.1-pro", "k3.1-pro-highspeed", "kimi-for-coding"),
    ),
    "zai": (
        "https://api.z.ai/api/v1/responses",
        "https://api.z.ai/api/anthropic/v1/messages",
        ("glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx"),
    ),
}
# How a refusal of one model reads. Anything else (rate limit, outage) proves nothing.
NO_ACCESS = r"(?i)permission_denied|include access|\b1311\b|model_not_found|not found the model|(no|not have) access"
# Claude slot -> Platform models that suit it, best first; else the default model.
# The K2 series is left out: Moonshot is retiring it.
KIMI_PLATFORM_SLOTS = {
    "ANTHROPIC_DEFAULT_FABLE_MODEL": ("kimi-k3.1-pro-highspeed",),
    "ANTHROPIC_DEFAULT_SONNET_MODEL": ("kimi-k3",),
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": ("kimi-k3",),
    "CLAUDE_CODE_SUBAGENT_MODEL": ("kimi-k3",),
}
# Platform model -> (name, description, Claude model it behaves as)
KIMI_PLATFORM_MODELS = {
    "kimi-k3.1-pro": ("Kimi K3.1 Pro", "Flagship model.", "claude-opus-4-6"),
    "kimi-k3.1-pro-highspeed": ("Kimi K3.1 Pro Highspeed", "Faster flagship.", "claude-opus-4-6"),
    "kimi-k3": ("Kimi K3", "Previous flagship.", "claude-sonnet-4-6"),
}
DEEPSEEK_MODELS_URL = "https://api.deepseek.com/models"
# Used only if the key's model list is unavailable.
DEEPSEEK_FALLBACK = (
    ("deepseek-flash", 1048576, ("text", "image")),
    ("deepseek-v4-pro", 1048576, ("text",)),
)
DEEPSEEK_SLOTS = {
    "ANTHROPIC_DEFAULT_FABLE_MODEL": ("deepseek-v4-pro",),
    "ANTHROPIC_DEFAULT_SONNET_MODEL": ("deepseek-flash",),
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": ("deepseek-flash",),
    "CLAUDE_CODE_SUBAGENT_MODEL": ("deepseek-flash",),
}
DEEPSEEK_MODELS = {
    "deepseek-flash": ("DeepSeek V4.1 Flash", "Everyday coding, multimodal.", "claude-sonnet-4-6"),
    "deepseek-v4-pro": ("DeepSeek V4 Pro", "Flagship model.", "claude-opus-4-6"),
}
CLAUDE_COPY_EXCLUDES = {
    ".credentials.json",
    "history.jsonl",
    "sessions",
    "session-env",
    "cache",
    "daemon",
    "daemon.log",
    "daemon-auth-cooldown",
    "daemon-auth-status.json",
    "debug",
    "downloads",
    "file-history",
    "paste-cache",
    "jobs",
    "tasks",
    "telemetry",
    "stats-cache.json",
    ".last-cleanup",
    ".last-update-result.json",
}


@dataclass(frozen=True)
class Installation:
    provider: str
    billing: str
    api_key: str
    model: str
    context: int = 131072  # of the default model
    contexts: Tuple[Tuple[str, int], ...] = ()  # Coding Plan limits per model
    listed: Tuple[Tuple[str, int, Tuple[str, ...]], ...] = ()  # pay-as-you-go models
    no_codex: Tuple[str, ...] = ()  # models this key cannot use, per tool
    no_claude: Tuple[str, ...] = ()
    search: bool = False  # DeepSeek's standalone Codex web search


def die(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(1)


def write_file(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically replace a file; it is never readable by others on the way."""
    path = Path(os.path.realpath(path))  # keep symlinked dotfiles symlinked
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def back_up(path: Path) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    shutil.copy2(path, backup)
    print(f"Backed up {path} to {backup}")


def same_content(path: Path, old: str, new: str) -> bool:
    if path.suffix == ".json":
        try:
            return json.loads(old) == json.loads(new)
        except ValueError:
            return False
    return old == new


def describe_change(path: Path, old: str, new: str) -> str:
    """Diff of an overwrite, with anything that looks like a secret masked."""
    if path.suffix == ".json":
        try:
            old = json.dumps(json.loads(old), indent=2) + "\n"
        except ValueError:
            pass
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), "current", "new", n=0, lineterm="")
    secret = r'(?i)((?:api_key|token|secret|password)\w*"?\s*[:=]\s*")[^"$][^"]{15,}"'
    return "\n".join("    " + re.sub(secret, r'\1<redacted>"', line) for line in diff)


def prompt_choice(question: str, choices: Dict[str, str], default: str) -> str:
    rendered = ", ".join(f"{key}={label}" for key, label in choices.items())
    while True:
        answer = input(f"{question} ({rendered}) [{default}]: ").strip().lower()
        answer = answer or default
        if answer in choices:
            return answer
        print(f"Choose one of: {', '.join(choices)}")


def prompt_yes_no(question: str, default: bool = True) -> bool:
    suffix = "Y/n" if default else "y/N"
    while True:
        answer = input(f"{question} [{suffix}]: ").strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer yes or no.")


def prompt_model(question: str, default: str) -> str:
    while True:
        answer = input(f"{question} [{default}]: ").strip() or default
        if re.fullmatch(r"[A-Za-z0-9._:/-]+", answer):
            return answer
        print("Model IDs may only contain letters, digits and . _ : / -")


def prompt_key(label: str, url: str) -> str:
    print(f"\nGet a {label} here:\n  {url}")
    while True:
        value = getpass.getpass(f"Paste {label} (input is hidden): ").strip()
        if value:
            return value
        print("The key cannot be empty.")


def fetch_models(url: str, api_key: str) -> Dict[str, dict]:
    """Models this key can use, or {} if they could not be listed."""
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "User-Agent": APP_DIR_NAME})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.load(response)["data"]
        return {entry["id"]: entry for entry in data}
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Warning: could not list models from {url}: {error}")
        return {}


def choose_listed_model(question: str, default: str, available: Dict[str, dict]) -> str:
    if available:
        print("Models available to this key:\n  " + "\n  ".join(sorted(available)))
        if default not in available:
            default = sorted(available)[0]
    while True:
        model = prompt_model(question, default)
        if not available or model in available:
            break
        if prompt_yes_no(f"{model} is not in that list. Use it anyway?", default=False):
            break
    return model


def choose_kimi_coding(key: str) -> Installation:
    available = fetch_models(KIMI_CODE_MODELS_URL, key)
    model = choose_listed_model("Kimi Coding Plan model", "k3.1-pro", available)
    contexts = tuple(
        (slug, available.get(slug, {}).get("context_length") or fallback)
        for slug, fallback in KIMI_CODE_CONTEXTS.items()
    )
    return Installation("kimi", "coding", key, model, contexts=contexts)


def choose_kimi_api(key: str) -> Installation:
    available = fetch_models(KIMI_MODELS_URL, key)
    model = choose_listed_model("Default Kimi Platform model", "kimi-k3.1-pro", available)

    def limits(slug: str) -> Tuple[str, int, Tuple[str, ...]]:
        info = available.get(slug, {})
        modalities = ("text", "image") if info.get("supports_image_in") else ("text",)
        return slug, info.get("context_length") or 131072, modalities

    listed = tuple(limits(slug) for slug in [model] + sorted(set(available) - {model}))
    return Installation("kimi", "api", key, model, context=listed[0][1], listed=listed)


def choose_deepseek(key: str) -> Installation:
    available = fetch_models(DEEPSEEK_MODELS_URL, key)
    model = choose_listed_model("Default DeepSeek model", "deepseek-flash", available)
    known = {slug: (context, modalities) for slug, context, modalities in DEEPSEEK_FALLBACK}

    def limits(slug: str) -> Tuple[str, int, Tuple[str, ...]]:
        context, modalities = known.get(slug, (131072, ("text",)))
        info = available.get(slug, {})
        return slug, info.get("context_window") or context, tuple(info.get("input_modalities") or modalities)

    others = sorted(set(available or known) - {model})
    listed = tuple(limits(slug) for slug in [model] + others)
    search = prompt_yes_no("Enable web search in Codex? (DeepSeek bills it per request; Codex 0.164+)", default=False)
    return Installation("deepseek", "api", key, model, context=listed[0][1], listed=listed, search=search)


def probe_model(url: str, api_key: str, model: str) -> Optional[bool]:
    """Send a minimal request. True: usable, False: refused, None: cannot tell."""
    message = [{"role": "user", "content": "ok"}]
    headers = {"Content-Type": "application/json", "User-Agent": APP_DIR_NAME}
    if url.endswith("/messages"):
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        body = {"model": model, "max_tokens": 1, "messages": message}
    else:
        headers["Authorization"] = f"Bearer {api_key}"
        body = {"model": model, "max_output_tokens": 16, "input": message}
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=90):
            return True
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        if error.code != 401 and re.search(NO_ACCESS, detail):
            return False
        print(f"Warning: could not check {model}: HTTP {error.code} {detail}")
    except OSError as error:
        print(f"Warning: could not check {model}: {error}")
    return None


def check_access(item: Installation) -> Installation:
    """Find out which profile models the key can use, and pick a usable default."""
    if item.listed:
        return item  # pay-as-you-go, already built from the key's own model list
    codex_url, claude_url, models = ACCESS_CHECKS[item.provider]
    # Without a check: FlashX is not on the Coding Plan's Responses endpoint.
    no_codex = ("glm-5.3-flashx",) if item.provider == "zai" and item.billing == "coding" else ()
    no_claude: Tuple[str, ...] = ()
    question = f"Check which models your {item.provider} key can use? (sends tiny requests, uses a little quota)"
    if prompt_yes_no(question):
        models = tuple(dict.fromkeys(models + (item.model,)))
        # Plans are per subscription, but not every endpoint enforces them, so a
        # refusal on either one drops the model from both tools.
        refused = tuple(
            m for m in models if any(probe_model(url, item.api_key, m) is False for url in (codex_url, claude_url))
        )
        no_codex = no_claude = refused
        if refused:
            print(f"Not available to this key, leaving out: {', '.join(refused)}")
    model = item.model
    while model in no_codex + no_claude:
        usable = [m for m in models if m not in no_codex + no_claude]
        if not usable:
            die(f"This {item.provider} key cannot use any of: {', '.join(models)}")
        model = prompt_model(f"{model} is not available. Default model", usable[0])
    return replace(item, model=model, no_codex=no_codex, no_claude=no_claude)


def prompt_providers() -> List[str]:
    while True:
        answer = input(f"Install wrappers for (all, or any of {', '.join(PROVIDERS)}) [all]: ").strip().lower()
        names = set(re.split(r"[\s,+]+", answer or "all"))
        if "all" in names:
            return list(PROVIDERS)
        if names <= set(PROVIDERS):
            return [name for name in PROVIDERS if name in names]
        print(f"Choose all, or any of: {', '.join(PROVIDERS)}")


def choose_installations() -> List[Installation]:
    selected = prompt_providers()
    result: List[Installation] = []

    if "kimi" in selected:
        billing = prompt_choice(
            "Kimi account type",
            {"coding": "Kimi Coding Plan", "api": "Kimi Platform pay-as-you-go API"},
            "coding",
        )
        if billing == "coding":
            key = prompt_key("Kimi Coding Plan API key", "https://www.kimi.ai/code/console")
            result.append(choose_kimi_coding(key))
        else:
            result.append(choose_kimi_api(prompt_key("Kimi Platform API key", "https://platform.kimi.ai/console/api-keys")))

    if "zai" in selected:
        billing = prompt_choice(
            "Z.ai account type",
            {"coding": "GLM Coding Plan", "api": "Standard API / pay-as-you-go"},
            "coding",
        )
        key_label = "Z.ai Coding Plan API key" if billing == "coding" else "Z.ai Standard API key"
        key_url = (
            "https://z.ai/manage-apikey/coding-plan/personal/my-plan"
            if billing == "coding"
            else "https://z.ai/manage-apikey/apikey-list"
        )
        key = prompt_key(key_label, key_url)
        model = prompt_model("Default Z.ai model", "glm-5.4")
        result.append(Installation("zai", billing, key, model))

    if "deepseek" in selected:
        result.append(choose_deepseek(prompt_key("DeepSeek API key", "https://platform.deepseek.com/api_keys")))

    return [check_access(item) for item in result]


def model_entry(
    slug: str,
    display_name: str,
    description: str,
    context_window: int,
    modalities: Iterable[str],
    priority: int = 0,
    effective_percent: int = 95,
) -> dict:
    return {
        "slug": slug,
        "display_name": display_name,
        "description": description,
        "default_reasoning_level": "high",
        "supported_reasoning_levels": [
            {"effort": "low", "description": "Light reasoning"},
            {"effort": "high", "description": "Enhanced reasoning"},
            {"effort": "max", "description": "Deep reasoning"},
        ],
        "shell_type": "shell_command",
        "apply_patch_tool_type": "freeform",
        "visibility": "list",
        "supported_in_api": True,
        "priority": priority,
        "base_instructions": "",
        "supports_reasoning_summaries": True,
        "default_reasoning_summary": "none",
        "support_verbosity": False,
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "context_window": context_window,
        "max_context_window": context_window,
        "effective_context_window_percent": effective_percent,
        "supports_parallel_tool_calls": True,
        "experimental_supported_tools": [],
        "input_modalities": list(modalities),
    }


def kimi_platform_model(slug: str) -> Tuple[str, str, str]:
    return KIMI_PLATFORM_MODELS.get(slug, (slug, "Kimi model.", "claude-sonnet-4-6"))


def deepseek_model(slug: str) -> Tuple[str, str, str]:
    return DEEPSEEK_MODELS.get(slug, (slug, "DeepSeek model.", "claude-sonnet-4-6"))


def listed_catalog(installation: Installation, describe) -> dict:
    return {
        "models": [
            model_entry(slug, *describe(slug)[:2], context, modalities, priority)
            for priority, (slug, context, modalities) in enumerate(installation.listed)
        ]
    }


def without_unavailable(catalog: dict, installation: Installation) -> dict:
    return {"models": [m for m in catalog["models"] if m["slug"] not in installation.no_codex]}


def codex_config(provider: str, installation: Installation) -> tuple[str, dict]:
    if provider == "kimi":
        if installation.billing == "coding":
            base_url = "https://api.kimi.ai/coding/v1"
            env_key = "KIMI_CODE_API_KEY"
            provider_name = "Kimi Code"
        else:
            base_url = "https://api.moonshot.ai/v1"
            env_key = "KIMI_API_KEY"
            provider_name = "Kimi Pay-as-you-go"
        toml = f'''# {provider_name} profile; launch with: codex --profile kimi
model_provider = "kimi"
model = "{installation.model}"
web_search = "live"
model_catalog_json = "~/.codex/kimi.models.json"
model_reasoning_effort = "high"
service_tier = "default"  # these providers have no priority tier

[model_providers.kimi]
name = "{provider_name}"
base_url = "{base_url}"
env_key = "{env_key}"
wire_api = "responses"
requires_openai_auth = false

[desktop]
enabled-reasoning-efforts = ["low", "high", "max"]
'''
        if installation.billing == "coding":
            context = {**KIMI_CODE_CONTEXTS, **dict(installation.contexts)}
            catalog = {
                "models": [
                    model_entry("k3-256k", "Kimi K3 256K", "Everyday coding, 256K context.", context["k3-256k"], ["text", "image"], 0),
                    model_entry("k3.1-pro", "Kimi K3.1 Pro", "Flagship model.", context["k3.1-pro"], ["text", "image"], 1),
                    model_entry("k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed", "Faster flagship, about 2x quota.", context["k3.1-pro-highspeed"], ["text", "image"], 2),
                    model_entry("kimi-for-coding", "Kimi K2.8", "Light tasks.", context["kimi-for-coding"], ["text", "image"], 3),
                ]
            }
        else:
            catalog = listed_catalog(installation, kimi_platform_model)
        return toml, without_unavailable(catalog, installation)

    if provider == "deepseek":
        # As in DeepSeek's Codex guide; without it only their server-side search
        # works, and only on Pro.
        warning = "suppress_unstable_features_warning = true\n" if installation.search else ""
        features = "[features]\nstandalone_web_search = true\n\n" if installation.search else ""
        supports = "supports_standalone_web_search = true\n" if installation.search else ""
        toml = f'''# DeepSeek Pay-as-you-go profile; launch with: codex --profile deepseek
model_provider = "deepseek"
model = "{installation.model}"
model_catalog_json = "~/.codex/deepseek.models.json"
model_reasoning_effort = "high"
service_tier = "default"  # these providers have no priority tier
{warning}
{features}[model_providers.deepseek]
name = "DeepSeek Pay-as-you-go"
base_url = "https://api.deepseek.com"
env_key = "DEEPSEEK_API_KEY"
wire_api = "responses"
requires_openai_auth = false
{supports}
[desktop]
enabled-reasoning-efforts = ["low", "high", "max"]
'''
        return toml, listed_catalog(installation, deepseek_model)

    zai_name = "Z.ai Coding Plan" if installation.billing == "coding" else "Z.ai Pay-as-you-go"
    toml = f'''# {zai_name} profile; launch with: codex --profile zai
model_provider = "zai"
model = "{installation.model}"
model_catalog_json = "~/.codex/zai.models.json"
model_reasoning_effort = "high"
service_tier = "default"  # these providers have no priority tier

[model_providers.zai]
name = "{zai_name}"
base_url = "https://api.z.ai/api/v1"
env_key = "{zai_env_key(installation)}"
wire_api = "responses"
requires_openai_auth = false

[desktop]
enabled-reasoning-efforts = ["low", "high", "max"]
'''
    catalog = {
        "models": [
            model_entry("glm-5.4", "GLM-5.4", "Flagship model.", 1048576, ["text", "image"], 0, effective_percent=50),
            model_entry("glm-5.3", "GLM-5.3", "Previous flagship.", 1048576, ["text"], 1),
            model_entry("glm-5.3-flash", "GLM-5.3 Flash", "Everyday coding, multimodal.", 1048576, ["text", "image"], 2),
            model_entry("glm-5.3-flashx", "GLM-5.3 FlashX", "Fastest Flash.", 1048576, ["text", "image"], 3),
        ]
    }
    return toml, without_unavailable(catalog, installation)


def zai_env_key(installation: Installation) -> str:
    return "ZAI_CODING_PLAN_API_KEY" if installation.billing == "coding" else "ZAI_API_KEY"


def keep_extra_tables(provider: str, generated: str, existing: str) -> str:
    """Carry over tables Codex or the user added ([tui], [hooks.state], ...)."""
    ours = {f"[model_providers.{provider}]", "[desktop]"}
    kept: List[str] = []
    features: List[str] = []  # DeepSeek only: [features] is partly ours
    table = ""
    for line in existing.splitlines():
        header = line.strip()
        if header.startswith("[") and header.endswith("]"):
            table = header
            if provider == "deepseek" and table == "[features]":
                continue
        if provider == "deepseek" and table == "[features]":
            if header and not header.startswith("standalone_web_search"):
                features.append(line)
        elif table and table not in ours:
            kept.append(line)
    if features:
        extra = "\n".join(features)
        if "[features]\n" in generated:
            generated = generated.replace("[features]\n", f"[features]\n{extra}\n")
        else:
            kept = ["[features]", *features, ""] + kept
    if not kept:
        return generated
    return generated + "\n" + "\n".join(kept).rstrip() + "\n"


def claude_profile(provider: str, installation: Installation) -> dict:
    """The full profile, minus models this key cannot use."""
    profile = full_claude_profile(provider, installation)
    missing = installation.no_claude
    picker = profile["modelPicker"]
    picker["options"] = [o for o in picker["options"] if o["model"] not in missing]
    env = profile["env"]
    for key, value in env.items():
        if value in missing:
            env[key] = installation.model  # an unusable slot would only fail
    return profile


def listed_claude_profile(
    installation: Installation,
    base_url: str,
    preferred_slots: Dict[str, Tuple[str, ...]],
    describe,
    max_context: int,
    max_compact: int,
) -> dict:
    contexts = {slug: context for slug, context, _ in installation.listed}
    slots = {
        slot: next((m for m in preferred if m in contexts), installation.model)
        for slot, preferred in preferred_slots.items()
    }
    # One limit covers every slot, so the smallest of their models sets it.
    limit = min([installation.context, max_context] + [contexts.get(m, installation.context) for m in slots.values()])
    return {
        "modelPicker": {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": slug, "label": name, "description": description, "behavesAs": behaves_as}
                for slug, _, _ in installation.listed
                for name, description, behaves_as in [describe(slug)]
            ],
        },
        "env": {
            "ENABLE_TOOL_SEARCH": "false",
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_MODEL": installation.model,
            "ANTHROPIC_DEFAULT_FABLE_MODEL": slots["ANTHROPIC_DEFAULT_FABLE_MODEL"],
            "ANTHROPIC_DEFAULT_OPUS_MODEL": installation.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": slots["ANTHROPIC_DEFAULT_SONNET_MODEL"],
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": slots["ANTHROPIC_DEFAULT_HAIKU_MODEL"],
            "CLAUDE_CODE_SUBAGENT_MODEL": slots["CLAUDE_CODE_SUBAGENT_MODEL"],
            "CLAUDE_CODE_EFFORT_LEVEL": "high",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(min(limit, max_compact)),
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(limit),
        },
    }


def full_claude_profile(provider: str, installation: Installation) -> dict:
    if provider == "kimi":
        if installation.billing == "api":
            return listed_claude_profile(
                installation,
                "https://api.moonshot.ai/anthropic",
                KIMI_PLATFORM_SLOTS,
                kimi_platform_model,
                max_context=262144,
                max_compact=200000,
            )
        return {
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [
                    {"model": "k3-256k", "label": "Kimi K3 256K", "description": "Everyday coding, 256K context.", "behavesAs": "claude-sonnet-4-6"},
                    {"model": "k3.1-pro", "label": "Kimi K3.1 Pro", "description": "Flagship model.", "behavesAs": "claude-opus-4-6"},
                    {"model": "k3.1-pro-highspeed", "label": "Kimi K3.1 Pro Highspeed", "description": "Faster flagship, about 2x quota.", "behavesAs": "claude-opus-4-6"},
                    {"model": "kimi-for-coding", "label": "Kimi K2.8", "description": "Light tasks.", "behavesAs": "claude-sonnet-4-6"},
                ],
            },
            "env": {
                "ENABLE_TOOL_SEARCH": "false",
                "ANTHROPIC_BASE_URL": "https://api.kimi.ai/coding/",
                "ANTHROPIC_MODEL": installation.model,
                "ANTHROPIC_DEFAULT_FABLE_MODEL": "k3.1-pro-highspeed",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": installation.model,
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "k3-256k",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "kimi-for-coding",
                "CLAUDE_CODE_SUBAGENT_MODEL": "k3-256k",
                "CLAUDE_CODE_EFFORT_LEVEL": "high",
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "262144",
                "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "262144",
            },
        }

    if provider == "deepseek":
        return listed_claude_profile(
            installation,
            "https://api.deepseek.com/anthropic",
            DEEPSEEK_SLOTS,
            deepseek_model,
            max_context=1048576,
            max_compact=786432,
        )

    return {
        "modelPicker": {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": "glm-5.4", "label": "GLM-5.4", "description": "Flagship model.", "behavesAs": "claude-opus-4-6"},
                {"model": "glm-5.3", "label": "GLM-5.3", "description": "Previous flagship.", "behavesAs": "claude-opus-4-6"},
                {"model": "glm-5.3-flash", "label": "GLM-5.3 Flash", "description": "Everyday coding, multimodal.", "behavesAs": "claude-sonnet-4-6"},
                {"model": "glm-5.3-flashx", "label": "GLM-5.3 FlashX", "description": "Fastest Flash.", "behavesAs": "claude-sonnet-4-6"},
            ],
        },
        "env": {
            "ENABLE_TOOL_SEARCH": "false",
            "ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic",
            "ANTHROPIC_MODEL": installation.model,
            "ANTHROPIC_DEFAULT_FABLE_MODEL": "glm-5.3-flashx",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": installation.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.3-flash",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.3-flash",
            "CLAUDE_CODE_SUBAGENT_MODEL": "glm-5.3-flash",
            "CLAUDE_CODE_EFFORT_LEVEL": "high",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "1048576",
        },
    }


def copy_state(source: Path, target: Path, skip: Iterable[Path] = ()) -> None:
    """Additive copy that never writes through a symlink in the destination."""
    if source.name == ".credentials.json" or source in skip:
        return
    if source.is_symlink():
        link = os.readlink(source)
        if target.is_symlink():
            if os.readlink(target) == link:
                return
        elif target.is_dir():
            print(f"Warning: kept directory {target}; the source is now a symlink.")
            return
        if target.is_symlink() or target.exists():
            target.unlink()
        os.symlink(link, target)
    elif source.is_dir():
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            print(f"Warning: skipped {source}; {target} is not a plain directory.")
            return
        target.mkdir(exist_ok=True)
        for child in source.iterdir():
            copy_state(child, target / child.name, skip)
    elif source.is_file():
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            print(f"Warning: skipped {source}; {target} is a directory.")
            return
        elif target.exists():
            target.chmod(target.stat().st_mode | 0o200)  # read-only copies, e.g. git objects
        shutil.copy2(source, target)


def deep_merge(local: dict, source: dict) -> dict:
    merged = dict(local)
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def sync_claude_state(home: Path, destination: Path) -> None:
    """Copy user customisations, not authentication/session material."""
    source = home / ".claude"
    if destination.resolve() == source.resolve():
        die(f"{destination} is the same directory as {source}.")
    destination.mkdir(parents=True, exist_ok=True)
    if source.exists():
        for child in source.iterdir():
            if child.name not in CLAUDE_COPY_EXCLUDES:
                # installed_plugins.json keeps pointing into ~/.claude/plugins/cache,
                # so a copy of it would never be read.
                copy_state(child, destination / child.name, skip=(source / "plugins" / "cache",))

    try:
        settings = json.loads(read_text(source / "settings.json") or "{}")
        risky = [name for name in settings.get("env", {}) if name.startswith("ANTHROPIC_")]
        risky += ["apiKeyHelper"] if "apiKeyHelper" in settings else []
        if risky:
            print(
                f"Warning: {destination / 'settings.json'} now contains {', '.join(risky)}; "
                "check that no Anthropic credential or endpoint reaches this provider."
            )
    except (ValueError, AttributeError):
        print(f"Warning: could not inspect {source / 'settings.json'}")

    # Merge shared root state: source values refresh matching keys, provider-only
    # keys (at any depth) survive, and Anthropic credentials never get in.
    source_state = home / ".claude.json"
    destination_state = destination / ".claude.json"
    if not source_state.exists():
        return
    try:
        source_json = json.loads(source_state.read_text(encoding="utf-8"))
        previous = read_text(destination_state)
        destination_json = json.loads(previous) if previous else {}
        if not isinstance(source_json, dict) or not isinstance(destination_json, dict):
            raise ValueError(".claude.json must contain a JSON object")
        for key in ("oauthAccount", "primaryApiKey", "customApiKeyResponses"):
            source_json.pop(key, None)
        merged = deep_merge(destination_json, source_json)
        merged.pop("oauthAccount", None)
        merged.pop("primaryApiKey", None)
        if previous and merged == json.loads(previous):
            return
        if previous:
            write_file(destination / ".claude.json.bak", previous)
        write_file(destination_state, json.dumps(merged, indent=2) + "\n")
    except (OSError, ValueError) as error:
        print(f"Warning: could not merge {destination_state}: {error}")


def key_env_name(item: Installation) -> str:
    if item.provider == "zai":
        return zai_env_key(item)
    if item.provider == "deepseek":
        return "DEEPSEEK_API_KEY"
    return "KIMI_CODE_API_KEY" if item.billing == "coding" else "KIMI_API_KEY"


def claude_profile_name(item: Installation) -> str:
    return f"{item.provider}.json"  # like Codex: one profile, whichever the plan


def previous_installations(wrappers: str) -> List[Installation]:
    """Providers an earlier run set up, so a one-provider rerun keeps the other."""
    billing = {
        "KIMI_CODE_API_KEY": ("kimi", "coding"),
        "KIMI_API_KEY": ("kimi", "api"),
        "ZAI_CODING_PLAN_API_KEY": ("zai", "coding"),
        "ZAI_API_KEY": ("zai", "api"),
        "DEEPSEEK_API_KEY": ("deepseek", "api"),
    }
    names = re.findall(r"\$\{(\w+):\?", wrappers)
    return [Installation(*billing[name], api_key="", model="") for name in names if name in billing]


def keys_content(existing: str, installations: List[Installation]) -> str:
    """Replace the keys just entered; keep every other line."""
    new = {key_env_name(item): f"export {key_env_name(item)}={shlex.quote(item.api_key)}" for item in installations}
    lines = existing.splitlines() or ["# Generated by install_ai_provider_wrappers.py. Keep this file private."]
    for index, line in enumerate(lines):
        match = re.match(r"export (\w+)=", line)
        if match and match.group(1) in new:
            lines[index] = new.pop(match.group(1))
    return "\n".join(lines + list(new.values())) + "\n"


def wrappers_content(installations: List[Installation]) -> str:
    app = f"$HOME/.config/{APP_DIR_NAME}"
    lines = [
        "# Generated by install_ai_provider_wrappers.py. Source this file; do not put keys here.",
        "_ai_provider_sync_claude() {",
        f'  python3 "{app}/install_ai_provider_wrappers.py" --sync-claude "$1"',
        "}",
        "",
    ]
    for item in installations:
        name = item.provider
        key = key_env_name(item)
        lines += [
            f"codex-{name}() (",
            f'  . "{app}/{name}.env" || exit',
            f'  codex --profile {name} "$@"',
            ")",
            "",
            f"claude-{name}-sync() {{",
            f"  _ai_provider_sync_claude {name}",
            "}",
            "",
            f"claude-{name}() (",
            f'  . "{app}/{name}.env" || exit',
            f'  CLAUDE_CONFIG_DIR="$HOME/.claude-{name}" \\',
            f'    ANTHROPIC_API_KEY="${{{key}:?Set {key} in {app}/{name}.env}}" \\',
            f'    claude --settings "$HOME/.claude-{name}/{claude_profile_name(item)}" "$@"',
            ")",
            "",
        ]
    return "\n".join(lines)


def add_shell_source(shell_rc: Path) -> None:
    """Append the managed block, or replace the one already there."""
    wrappers = f"$HOME/.config/{APP_DIR_NAME}/wrappers.sh"
    block = f'{MARKER_START}\n[ -f "{wrappers}" ] && . "{wrappers}"\n{MARKER_END}\n'
    existing = read_text(shell_rc)
    mode = shell_rc.stat().st_mode & 0o777 if shell_rc.exists() else 0o644
    pattern = re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n?"
    updated, replaced = re.subn(pattern, lambda _: block, existing, flags=re.S)
    if updated == existing and replaced:
        return
    if replaced:
        back_up(shell_rc)
    else:
        separator = "" if not existing or existing.endswith("\n") else "\n"
        updated = existing + separator + "\n" + block
    write_file(shell_rc, updated, mode)


def default_shell_rc(home: Path) -> Path:
    current = Path(os.environ.get("SHELL", "")).name
    if current == "zsh":
        return home / ".zshrc"
    if current == "bash":
        return home / ".bashrc"
    return home / (".zshrc" if platform.system() == "Darwin" else ".bashrc")


def initialise_fresh_claude_state(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    state = destination / ".claude.json"
    if not state.exists():
        write_file(state, "{}\n")


def planned_files(home: Path, installations: List[Installation]) -> List[Tuple[Path, str, int]]:
    """Return (path, content, mode) for every file an installation manages."""
    app_dir = home / ".config" / APP_DIR_NAME
    files: List[Tuple[Path, str, int]] = []
    for item in installations:
        toml, catalog = codex_config(item.provider, item)
        config = home / ".codex" / f"{item.provider}.config.toml"
        files += [
            (config, keep_extra_tables(item.provider, toml, read_text(config)), 0o600),
            (home / ".codex" / f"{item.provider}.models.json", json.dumps(catalog, indent=2) + "\n", 0o600),
            (
                home / f".claude-{item.provider}" / claude_profile_name(item),
                json.dumps(claude_profile(item.provider, item), indent=2) + "\n",
                0o600,
            ),
        ]
    for item in installations:
        env = app_dir / f"{item.provider}.env"
        files.append((env, keys_content(read_text(env), [item]), 0o600))
    providers = {item.provider: item for item in previous_installations(read_text(app_dir / "wrappers.sh"))}
    providers.update({item.provider: item for item in installations})
    files += [
        (app_dir / "install_ai_provider_wrappers.py", Path(__file__).read_text(encoding="utf-8"), 0o700),
        (app_dir / "wrappers.sh", wrappers_content([providers[name] for name in sorted(providers)]), 0o600),
    ]
    return files


def confirm_overwrites(files: List[Tuple[Path, str, int]]) -> None:
    changed = [(p, c) for p, c, _ in files if p.exists() and not same_content(p, read_text(p), c)]
    if not changed:
        return
    print("\nThese existing files differ and would be backed up, then overwritten:")
    for path, content in changed:
        print(f"  {path}")
        if path.suffix == ".env":
            print("    (API keys; diff not shown)")
        elif path.suffix != ".py":
            print(describe_change(path, read_text(path), content))
    if not prompt_yes_no("Continue?", default=False):
        die("Nothing was changed.")


def install(home: Path, add_rc: bool, shell_rc: Path) -> None:
    if platform.system() not in {"Darwin", "Linux"}:
        die("This installer currently supports macOS and Linux only.")
    if sys.version_info < (3, 8):
        die("Python 3.8 or newer is required.")

    installations = choose_installations()
    profile_mode = prompt_choice(
        "Create new isolated Claude state by",
        {"duplicate": "copying your ~/.claude setup", "fresh": "starting empty"},
        "duplicate",
    )
    # Everything is asked before anything is written.
    files = planned_files(home, installations)
    confirm_overwrites(files)

    for item in installations:
        state_dir = home / f".claude-{item.provider}"
        if profile_mode == "fresh":
            initialise_fresh_claude_state(state_dir)
        elif state_dir.exists():
            print(
                f"Skipping automatic sync for existing Claude state directory: {state_dir}\n"
                f"Run claude-{item.provider}-sync manually when you want to refresh it."
            )
        else:
            sync_claude_state(home, state_dir)

    for path, content, mode in files:
        if path.exists():
            if same_content(path, read_text(path), content):
                if path.suffix in (".env", ".py"):
                    path.chmod(mode)
                print(f"Unchanged: {path}")
                continue
            back_up(path)
        write_file(path, content, mode)
        print(f"Wrote {path}")

    wrappers = home / ".config" / APP_DIR_NAME / "wrappers.sh"
    if add_rc:
        add_shell_source(shell_rc)
        print(f"New shells get the commands from {shell_rc}")
    else:
        print("No shell rc file was changed.")

    print("\nInstalled wrappers:")
    for item in installations:
        print(f"  codex-{item.provider}")
        print(f"  claude-{item.provider}")
        print(f"  claude-{item.provider}-sync")
    print(f"\nTo use them now, run: . {shlex.quote(str(wrappers))}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-shell-rc", action="store_true", help="Do not modify a shell rc file.")
    parser.add_argument("--shell-rc", type=Path, help="Explicit shell rc file to update.")
    parser.add_argument("--sync-claude", choices=PROVIDERS, help="Refresh one isolated Claude state, then exit.")
    args = parser.parse_args()

    if args.no_shell_rc and args.shell_rc:
        die("Use either --no-shell-rc or --shell-rc, not both.")
    home = Path.home()
    if args.sync_claude:
        target = home / f".claude-{args.sync_claude}"
        sync_claude_state(home, target)
        print(f"Refreshed {target} without copying Claude.ai credentials or runtime state.")
        return
    selected_rc = args.shell_rc.expanduser() if args.shell_rc else default_shell_rc(home)
    add_rc = not args.no_shell_rc
    try:
        if add_rc and not args.shell_rc:
            add_rc = prompt_yes_no(f"Add the codex-* and claude-* commands to {selected_rc}?", default=True)
        install(home, add_rc, selected_rc)
    except (EOFError, KeyboardInterrupt):
        die("Aborted.")


if __name__ == "__main__":
    main()
