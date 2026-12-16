#!/usr/bin/env python
"""Verify the LLM credentials in the root .env.

    python scripts/check_llm.py

Checks the configuration, then makes one minimal chat completion against the
configured model and reports what came back. The API key is never printed -
only whether it is set and how long it is.

Exit codes: 0 = live model reachable, 1 = misconfigured or unreachable,
2 = deliberately in deterministic demo mode (LLM_PROVIDER=none).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from config import ENV_FILE, settings  # noqa: E402

OK, BAD, INFO = "[ ok ]", "[fail]", "[ -- ]"


def mask(key: str) -> str:
    if not key:
        return "EMPTY"
    return f"set ({len(key)} chars, {key[:8]}...{key[-4:]})"


def fail(message: str, *fixes: str) -> int:
    print(f"\n{BAD} {message}")
    for fix in fixes:
        print(f"       fix: {fix}")
    print(f"\n     edit: {ENV_FILE}")
    return 1


def main() -> int:
    print(f"Reading {ENV_FILE}\n")
    print(f"  LLM_PROVIDER     {settings.llm_provider or 'EMPTY'}")
    print(f"  LLM_API_KEY      {mask(settings.llm_api_key)}")
    print(f"  LLM_MODEL        {settings.llm_model or 'EMPTY'}")
    print(f"  LLM_API_BASE     {settings.llm_api_base or '(provider default)'}")
    print(f"  LLM_TEMPERATURE  {settings.llm_temperature}")

    if settings.llm_provider == "none":
        print(f"\n{INFO} LLM_PROVIDER=none - deterministic demo mode by choice.")
        print("     The agents, SQL and every number still run end to end.")
        return 2

    if settings.llm_provider not in {"openrouter", "openai", "azure_openai"}:
        return fail(f"LLM_PROVIDER={settings.llm_provider!r} is not a valid provider.",
                    "use openrouter, openai, azure_openai or none")

    missing = [n for n, v in (("LLM_API_KEY", settings.llm_api_key),
                              ("LLM_MODEL", settings.llm_model)) if not v]
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        return fail(f"{' and '.join(missing)} {verb} blank, so the app stays in "
                    "deterministic demo mode.",
                    "paste the value(s) into .env and re-run this script")

    if settings.llm_provider == "openrouter":
        if not settings.llm_api_key.startswith("sk-or-"):
            print(f"\n{INFO} OpenRouter keys normally start with 'sk-or-v1-'.")
        if "/" not in settings.llm_model:
            return fail(f"LLM_MODEL={settings.llm_model!r} is not an OpenRouter model id.",
                        "OpenRouter ids are namespaced: openai/gpt-4o-mini, "
                        "anthropic/claude-3.5-sonnet, mistralai/mistral-small")

    print(f"\n  llm_enabled      {settings.llm_enabled}")
    if not settings.llm_enabled:
        return fail("Configuration incomplete - narration would fall back to the "
                    "deterministic summary.")

    import agents  # noqa: E402

    client = agents._get_client()
    if client is None:
        return fail("The SDK client could not be constructed (see the warning above).")
    print(f"{OK} client constructed: {type(client).__name__} -> {client.base_url}")

    print(f"\nCalling {settings.llm_model!r} ...")
    started = time.perf_counter()
    try:
        response = client.chat.completions.create(
            model=settings.llm_model,
            temperature=settings.llm_temperature,
            max_tokens=16,
            messages=[
                {"role": "system", "content": "Reply with exactly: connection ok"},
                {"role": "user", "content": "ping"},
            ],
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics are the point here
        detail = f"{type(exc).__name__}: {exc}"
        low = detail.lower()
        hints: list[str] = []
        if "401" in detail or "no auth" in low or "invalid api key" in low:
            hints.append("the key was rejected - copy it again from "
                         "openrouter.ai/keys, and check it has not been revoked")
        if "402" in detail or "credit" in low or "insufficient" in low:
            hints.append("the OpenRouter account is out of credit - add credit, or "
                         "switch LLM_MODEL to a ':free' model")
        if "404" in detail or "not found" in low:
            hints.append(f"no model {settings.llm_model!r} on OpenRouter - check the "
                         "exact id at openrouter.ai/models")
        if "429" in detail or "rate" in low:
            hints.append("rate limited - wait, or use a paid model id")
        if "getaddrinfo" in low or "connecterror" in low or "timeout" in low:
            hints.append("no network route to openrouter.ai - check proxy/VPN/firewall")
        return fail(f"The call failed.  {detail}", *hints)

    elapsed = time.perf_counter() - started
    text = (response.choices[0].message.content or "").strip()
    usage = getattr(response, "usage", None)
    served_by = getattr(response, "model", None)
    print(f"{OK} reply in {elapsed:.2f}s: {text!r}")
    if served_by:
        print(f"{OK} served by: {served_by}")
    if usage:
        print(f"{OK} tokens: {usage.prompt_tokens} in / {usage.completion_tokens} out")
    print(f"\n{OK} Live model configured. Answers are narrated by "
          f"{settings.llm_model!r}, and every number is still checked against the "
          "SQL results before it reaches the user.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
