"""OpenRouter transport.

Every AI feature calls through here. Two hard guarantees:

* **Bounded latency** — a logical call returns within its `budget`, because the
  per-request read timeout is always clamped to the time remaining. At most
  ``MAX_ATTEMPTS`` HTTP requests are made, regardless of how many models × keys
  are configured.
* **No wasted quota** — models and keys that just failed are skipped (see
  ``health.py``), and when everything is exhausted the circuit breaker makes
  further calls return instantly with no HTTP request at all.

Callers always have a static fallback, so ``None`` is a normal, cheap outcome.
"""

import json
import logging
import re
import time

import httpx

from app.config import get_settings
from app.services.ai import health

log = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

CONNECT_TIMEOUT = 5.0
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0
MAX_ATTEMPTS = 3
MIN_ATTEMPT_SECONDS = 3.0

# Time budgets by call site — the user-facing ones are deliberately tight.
BUDGET_INTERACTIVE = 12.0   # someone is watching Telegram right now
BUDGET_WARM = 20.0          # background cache warmers
BUDGET_BACKGROUND = 20.0    # Mini App fetches that aren't on the render path
BUDGET_MODERATION = 45.0    # long transcript, admin-initiated, correctness first

_http: httpx.AsyncClient | None = None


def _keys() -> list[str]:
    return [k.strip() for k in get_settings().openrouter_api_keys.split(",") if k.strip()]


def _models(explicit: str | None) -> list[str]:
    """AI_MODEL is a comma-separated fallback chain of OpenRouter model ids."""
    raw = explicit or get_settings().ai_model
    return [m.strip() for m in raw.split(",") if m.strip()]


def ai_available() -> bool:
    return bool(_keys())


def ai_degraded() -> bool:
    """True when callers should expect fallbacks rather than AI answers."""
    return health.breaker_open() or not health.healthy_models(_models(None))


def _read_timeout(max_tokens: int) -> float:
    """Scale with expected output: a 100-token reply shouldn't wait as long as a 1k one."""
    return min(max(8.0 + max_tokens / 25.0, 12.0), 30.0)


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=CONNECT_TIMEOUT),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
    return _http


def _retry_after(response: httpx.Response) -> int:
    for header in ("retry-after", "x-ratelimit-reset"):
        raw = response.headers.get(header)
        if raw and raw.isdigit():
            return min(int(raw), 900)
    return 0


def _classify(status: int, body: str, model_id: str, key: str) -> None:
    """Blame the model or the key for this failure, and cool it accordingly."""
    lowered = body.lower()
    if status == 404 or "not a valid model" in lowered:
        health.penalise_model(model_id, health.MODEL_COOLDOWN_GONE, f"{status} gone")
    elif status == 429 and ("rate-limited upstream" in lowered or "temporarily" in lowered):
        health.penalise_model(model_id, health.MODEL_COOLDOWN_UPSTREAM_429, "upstream 429")
    elif status == 429:
        health.penalise_key(key, health.KEY_COOLDOWN_RATE, "key 429")
    elif status in (401, 402, 403):
        health.penalise_key(key, health.KEY_COOLDOWN_DEAD, f"{status} key rejected")
    elif status in (408, 500, 502, 503, 504, 529):
        health.penalise_model(model_id, health.MODEL_COOLDOWN_SERVER, f"{status} server")
    else:
        health.penalise_model(model_id, 60, f"{status} unexpected")


async def _chat(
    system: str,
    messages: list[dict],
    *,
    max_tokens: int,
    model: str | None = None,
    budget: float = BUDGET_BACKGROUND,
    max_attempts: int = MAX_ATTEMPTS,
    probe: bool = False,
) -> str | None:
    """One completion, bounded by `budget`. Returns None so callers fall back."""
    deadline = time.monotonic() + budget

    keys = _keys()
    if not keys:
        return None

    # Fast rejects — these paths make zero HTTP requests.
    if health.breaker_open() and not (probe and health.probe_allowed()):
        health.note_rejected()
        return None
    live_keys = health.healthy_keys(keys)
    if not live_keys:
        health.note_rejected()
        return None

    all_models = _models(model)
    live_models = health.healthy_models(all_models)
    if not live_models:
        if probe and health.probe_allowed():
            soonest = health.soonest_model(all_models)
            live_models = [soonest] if soonest else []
        if not live_models:
            health.note_rejected()
            return None

    settings = get_settings()
    base_headers = {
        "Content-Type": "application/json",
        # Recommended by OpenRouter for attribution/rankings.
        "HTTP-Referer": settings.public_base_url,
        "X-Title": "PurposeMatch",
    }
    offset = health.next_key_offset()

    # Walk models and keys forward together, so a dead key and a saturated model
    # are both escaped within MAX_ATTEMPTS rather than a full models×keys matrix.
    plan = [
        (live_models[i % len(live_models)], live_keys[(offset + i) % len(live_keys)])
        for i in range(min(max_attempts, len(live_models) * len(live_keys)))
    ]

    for model_id, key in plan:
        remaining = deadline - time.monotonic()
        if remaining < MIN_ATTEMPT_SECONDS:
            break
        payload = {
            "model": model_id,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        timeout = httpx.Timeout(
            min(_read_timeout(max_tokens), remaining),
            connect=min(CONNECT_TIMEOUT, remaining),
            write=WRITE_TIMEOUT,
            pool=POOL_TIMEOUT,
        )
        try:
            response = await _client().post(
                OPENROUTER_URL,
                json=payload,
                headers={**base_headers, "Authorization": f"Bearer {key}"},
                timeout=timeout,
            )
        except httpx.ReadTimeout:
            health.penalise_model(model_id, health.MODEL_COOLDOWN_SLOW, "read timeout")
            continue
        except (httpx.ConnectTimeout, httpx.ConnectError):
            health.penalise_key(key, health.KEY_COOLDOWN_NETWORK, "connect error")
            continue
        except httpx.HTTPError:
            health.penalise_model(model_id, health.MODEL_COOLDOWN_SERVER, "transport error")
            continue

        body = response.text[:400]
        if response.status_code != 200:
            wait = _retry_after(response)
            if response.status_code == 429 and wait:
                health.penalise_key(key, max(health.KEY_COOLDOWN_RATE, wait), "429 retry-after")
            else:
                _classify(response.status_code, body, model_id, key)
            continue

        try:
            data = response.json()
        except ValueError:
            health.penalise_model(model_id, health.MODEL_COOLDOWN_EMPTY, "bad JSON")
            continue

        # Some providers tunnel their error inside a 200 body.
        if "choices" not in data:
            _classify(429 if "rate" in str(data.get("error", "")).lower() else 500,
                      str(data.get("error", ""))[:400], model_id, key)
            continue

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            health.penalise_model(model_id, health.MODEL_COOLDOWN_EMPTY, "malformed choice")
            continue

        if isinstance(content, str) and _visible(content):
            health.record_success()
            return _visible(content)
        health.penalise_model(model_id, health.MODEL_COOLDOWN_EMPTY, "empty reply")

    health.record_total_failure()
    return None


_THINK_RE = re.compile(
    r"<\s*(think|thinking|reasoning|scratchpad)\s*>.*?<\s*/\s*\1\s*>",
    re.DOTALL | re.IGNORECASE,
)


def _visible(content: str) -> str:
    """The part of a reply meant for a human.

    Reasoning-capable models routinely tunnel their chain-of-thought through the
    content field. Whatever survives here is shown verbatim to strangers, so an
    unclosed tag has to fail closed: drop everything up to the last stray
    ``</think>`` rather than hand the user our own prompt back.
    """
    text = _THINK_RE.sub(" ", content)
    # A stray closing tag: the provider omitted the opener. Keep only the tail.
    text = re.split(r"<\s*/\s*(?:think|thinking|reasoning|scratchpad)\s*>", text)[-1]
    # A stray opening tag: the reply was truncated mid-thought. Keep only the head.
    return re.split(r"<\s*(?:think|thinking|reasoning|scratchpad)\s*>", text)[0].strip()


async def complete(
    system: str,
    messages: list[dict],
    *,
    max_tokens: int = 1024,
    budget: float = BUDGET_BACKGROUND,
    model: str | None = None,
    probe: bool = False,
) -> str | None:
    return await _chat(
        system, messages, max_tokens=max_tokens, model=model, budget=budget, probe=probe
    )


def _extract_json(text: str) -> dict | None:
    """Parse a JSON object out of a model reply, tolerating code fences/prose."""
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        candidates.insert(0, fenced.group(1))
    brace = re.search(r"\{.*\}", text, re.DOTALL)
    if brace:
        candidates.append(brace.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


async def complete_json(
    system: str,
    messages: list[dict],
    schema: dict,
    *,
    max_tokens: int = 1024,
    budget: float = BUDGET_MODERATION,
) -> dict | None:
    """Completion constrained to a JSON schema (enforced by prompt + parsing)."""
    system_with_schema = (
        f"{system}\n\n"
        "Respond with ONLY a single JSON object (no prose, no code fences) matching "
        f"exactly this JSON schema:\n{json.dumps(schema)}"
    )
    text = await _chat(system_with_schema, messages, max_tokens=max_tokens, budget=budget)
    if not text:
        return None
    parsed = _extract_json(text)
    if parsed is None:
        log.error("structured output was not valid JSON: %s", text[:200])
        return None
    for key in schema.get("required", []):
        if key not in parsed:
            log.error("structured output missing required key %s", key)
            return None
    return parsed


async def close_ai_client() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
        _http = None
