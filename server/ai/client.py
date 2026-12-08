"""Thin async helpers around the Google GenAI SDK.

Replaces the AutoGen OpenAI-compat path (which returns 503 for Interactions-API
keys that start with 'AQ.'). Uses google-genai directly for all LLM calls while
keeping the same llm_text / llm_json / AIError interface the rest of the app expects.

The AutoGen team is kept for the multi-agent travel planner workflow (workflow.py /
travel_team.py), but all single-turn chat calls (preference extraction, conflict
resolution, chat reply, budget extraction) go through this module.
"""
import asyncio
import json
import logging
import re
import time
from typing import Any, Optional

import config.settings as ai_settings
from models.gemini_model import get_gemini_semaphore
from server.config import get_settings

log = logging.getLogger("tripmate.ai")

# Model cooldown dictionary: model_name -> expiration timestamp (epoch seconds)
_model_cooldown: dict[str, float] = {}


class AIError(Exception):
    """Carries a message that is safe to show to end users."""

    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


class AINotConfigured(AIError):
    pass


def _configured(value) -> bool:
    return bool(value) and "your_" not in str(value).lower()


def ai_status() -> dict:
    try:
        s = get_settings()
        qwen_key = getattr(ai_settings, "LOCAL_LLM_API_KEY", "") or getattr(s, "local_llm_api_key", "")
    except Exception:
        qwen_key = getattr(ai_settings, "LOCAL_LLM_API_KEY", "")
    return {
        "gemini_configured": _configured(ai_settings.GEMINI_API_KEY),
        "qwen_configured": _configured(qwen_key),
        "tavily_configured": _configured(ai_settings.TAVILY_API_KEY),
        "model": ai_settings.GEMINI_MODEL,
        "model_chain": getattr(ai_settings, "GEMINI_MODEL_CHAIN", [ai_settings.GEMINI_MODEL]),
    }


from server.ai.gateway import (
    PRIORITY_URGENT,
    QueueTimeoutError,
    QuotaSkippedError,
    gateway,
    is_daily_quota_error,
    is_overload_error,
    is_rate_limit_error,
    parse_retry_delay,
)


def format_delay(seconds: Optional[float]) -> str:
    """Format seconds into human-readable text (e.g. '15s', '2 minutes', '3.5 hours')."""
    if not seconds or seconds <= 0:
        return ""
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        mins = max(1, int(round(seconds / 60)))
        return f"{mins} minute{'s' if mins != 1 else ''}"
    hours = round(seconds / 3600, 1)
    hours_val = int(hours) if hours == int(hours) else hours
    return f"{hours_val} hour{'s' if hours_val != 1 else ''}"


def mark_model_cooldown(model_name: str, exc: Exception) -> None:
    """Put a model in cooldown so subsequent calls try other models in the chain."""
    delay = parse_retry_delay(exc)
    if is_daily_quota_error(exc):
        # Daily quota exhausted: cooldown for the provided delay or 24 hours
        cooldown_secs = delay if (delay and delay > 300) else 86400.0
    else:
        # Per-minute rate limit: cooldown for delay or 60s
        cooldown_secs = delay if delay else 60.0

    expiry = time.time() + cooldown_secs
    _model_cooldown[model_name] = expiry
    log.warning(
        "Model '%s' placed in cooldown until %f (duration: %s) due to %s",
        model_name,
        expiry,
        format_delay(cooldown_secs),
        type(exc).__name__,
    )


def is_model_available(model_name: str) -> bool:
    """Check whether a model has passed its cooldown period."""
    exp = _model_cooldown.get(model_name)
    if not exp:
        return True
    if time.time() >= exp:
        _model_cooldown.pop(model_name, None)
        return True
    return False


# ── native google-genai client ────────────────────────────────────────────────

def _get_genai_client():
    """Return a google.genai.Client, raising AINotConfigured if the key is missing."""
    if not _configured(ai_settings.GEMINI_API_KEY):
        raise AINotConfigured(
            "The AI assistant isn't set up yet. Add GEMINI_API_KEY to the .env file and restart the backend."
        )
    import google.genai as genai  # installed: google-genai>=1.0.0
    return genai.Client(api_key=ai_settings.GEMINI_API_KEY)


def get_client():
    """
    Compatibility shim: workflow.py / gemini_model.py still use the AutoGen
    OpenAI-compat client for the multi-agent travel-team. Return that client
    when asked; raise AINotConfigured when the key is missing.
    """
    has_gemini = _configured(ai_settings.GEMINI_API_KEY)
    has_qwen = bool(getattr(ai_settings, "LOCAL_LLM_API_KEY", "")) or getattr(ai_settings, "LLM_PROVIDER", "") == "qwen"
    if not has_gemini and not has_qwen:
        raise AINotConfigured(
            "The AI assistant isn't set up yet. Add GEMINI_API_KEY (or LOCAL_LLM_API_KEY) to the .env file and restart the backend."
        )
    from models import gemini_model
    if has_gemini:
        return gemini_model.model_client or gemini_model.create_gemini_model_client()
    return gemini_model.create_qwen_model_client()


# ── error helpers ─────────────────────────────────────────────────────────────

def friendly_error(exc: Exception) -> AIError:
    if isinstance(exc, AIError):
        return exc
    text = str(exc).lower()
    log.warning("AI call failed: %s: %s", type(exc).__name__, str(exc)[:300])

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in text or "timeout" in text:
        return AIError("The AI took too long to respond. Please try again.")

    if is_overload_error(exc):
        return AIError("The AI service is temporarily overloaded by Google. Please try again in a moment.")

    if is_rate_limit_error(exc):
        delay = parse_retry_delay(exc)
        delay_str = format_delay(delay)
        if is_daily_quota_error(exc):
            if delay_str:
                return AIError(f"The daily free AI quota is used up. It will reset later (try again in {delay_str}).")
            return AIError("The daily free AI quota is used up. It will reset later. Please try again tomorrow.")
        else:
            if delay_str:
                return AIError(f"The AI service is rate-limited right now. Please wait {delay_str} and try again.")
            return AIError("The AI service is rate-limited right now. Wait a minute and try again.")

    if "401" in text or "403" in text or "api key" in text or "permission" in text:
        return AIError("The AI provider rejected the API key. Check GEMINI_API_KEY in the .env file.")
    if ("404" in text and "model" in text) or "not_found" in text or "no longer available" in text:
        return AIError("The configured Gemini model wasn't found. Check GEMINI_MODEL in the .env file.")
    if "503" in text or "service unavailable" in text or "unavailable" in text:
        return AIError("The AI service is temporarily unavailable. Please try again in a moment.")
    return AIError("The AI service returned an error. Please try again in a moment.")


# ── core LLM helpers (google-genai native) ────────────────────────────────────

_THINK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def _strip_thinking(text: str) -> str:
    cleaned = _THINK_RE.sub("", text or "")
    cleaned = re.sub(r"<think>[\s\S]*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


async def _call_hosted_qwen_text(
    system: str,
    user: str,
    qwen_model: str,
    base_url: str,
    api_key: str,
    timeout: int,
    feature: str,
    priority: int,
    max_tokens: int = 750,
    json_mode: bool = False,
) -> str:
    """Call an OpenAI-compatible hosted Qwen endpoint (e.g. Groq) with gateway metering."""
    import httpx

    norm_url = base_url.rstrip("/")
    if not norm_url.endswith("/v1"):
        norm_url = f"{norm_url}/v1"

    if gateway.is_enabled():
        await gateway.acquire_slot(
            model=qwen_model,
            priority=priority,
            feature=feature,
            timeout=timeout,
        )

    # Keep <= 950 so Groq's 1,000 OTPM limit passes while leaving room for multi-day JSON
    clamped_max_tokens = max(1, min(int(max_tokens), 950))
    payload = {
        "model": qwen_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.4,
        "max_tokens": clamped_max_tokens,
    }
    if "qwen3" in qwen_model.lower():
        payload["reasoning_effort"] = "none"
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=float(timeout)) as http:
        resp = await http.post(f"{norm_url}/chat/completions", json=payload, headers=headers)
        if resp.status_code == 400 and "reasoning_effort" in resp.text.lower() and "reasoning_effort" in payload:
            payload.pop("reasoning_effort", None)
            resp = await http.post(f"{norm_url}/chat/completions", json=payload, headers=headers)
        if resp.status_code == 400 and "response_format" in resp.text.lower() and "response_format" in payload:
            payload.pop("response_format", None)
            resp = await http.post(f"{norm_url}/chat/completions", json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"Error code: {resp.status_code} - {resp.text[:300]}")
        body = resp.json()

    usage = body.get("usage") or {}
    total_tok = int(usage.get("total_tokens") or (int(usage.get("prompt_tokens", 0) or 0) + int(usage.get("completion_tokens", 0) or 0)))
    if gateway.is_enabled() and total_tok > 0:
        gateway.record_tokens(qwen_model, total_tok)

    choices = body.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
    cleaned = _strip_thinking(content)
    if not cleaned:
        raise RuntimeError("Hosted Qwen returned an empty response")
    return cleaned


async def llm_text(
    system: str,
    user: str,
    timeout: int | None = None,
    feature: str = "single_turn",
    priority: int = PRIORITY_URGENT,
    json_mode: bool = False,
) -> str:
    """
    Single-turn text generation.
    When LLM_PROVIDER == 'qwen' and LOCAL_LLM_API_KEY is set (hosted Groq Qwen),
    tries Qwen first (clamped to <= 950 max_tokens, <= 450 for chat_reply) and falls back automatically to Google Gemini.
    Otherwise iterates through the configured Gemini model chain.
    """
    settings = get_settings()
    effective_timeout = timeout or settings.ai_timeout_seconds
    last_exc = None

    llm_provider = (getattr(ai_settings, "LLM_PROVIDER", "") or getattr(settings, "llm_provider", "gemini")).lower()
    qwen_key = getattr(ai_settings, "LOCAL_LLM_API_KEY", "") or getattr(settings, "local_llm_api_key", "")
    qwen_model = getattr(ai_settings, "LOCAL_LLM_MODEL", "") or getattr(settings, "local_llm_model", "qwen2.5:3b-instruct")
    qwen_url = getattr(ai_settings, "LOCAL_LLM_BASE_URL", "") or getattr(settings, "local_llm_base_url", "")

    if llm_provider == "qwen" and _configured(qwen_key) and qwen_url and is_model_available(qwen_model) and gateway.is_model_available(qwen_model):
        try:
            qwen_max_tokens = 450 if feature == "chat_reply" else (950 if json_mode else 750)
            content = await _call_hosted_qwen_text(
                system=system,
                user=user,
                qwen_model=qwen_model,
                base_url=qwen_url,
                api_key=qwen_key,
                timeout=effective_timeout,
                feature=feature,
                priority=priority,
                max_tokens=qwen_max_tokens,
                json_mode=json_mode,
            )
            log.info("AI call answered successfully by '%s' (feature: %s)", qwen_model, feature)
            if gateway.is_enabled():
                gateway.record_call(feature=feature, model=qwen_model, status=200)
            cleaned_qwen = _strip_thinking(content)
            if not cleaned_qwen:
                raise RuntimeError("Hosted Qwen returned an empty response")
            return cleaned_qwen
        except QuotaSkippedError as exc:
            log.info("AI call '%s' skipped to save quota", feature)
            raise AIError(str(exc)) from exc
        except QueueTimeoutError as exc:
            last_exc = exc
            log.warning("Qwen '%s' timed out in priority queue (feature: %s); falling back to Gemini", qwen_model, feature)
        except asyncio.TimeoutError as exc:
            last_exc = exc
            if gateway.is_enabled():
                gateway.record_call(feature=feature, model=qwen_model, status="timeout")
            log.warning("Qwen '%s' timed out after %ds (feature: %s); falling back to Gemini", qwen_model, effective_timeout, feature)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if gateway.is_enabled():
                status_code = getattr(exc, "status_code", None) or ("429" if is_rate_limit_error(exc) else "503" if is_overload_error(exc) else "error")
                gateway.record_call(feature=feature, model=qwen_model, status=status_code)
            if is_rate_limit_error(exc):
                mark_model_cooldown(qwen_model, exc)
                if gateway.is_enabled():
                    gateway.learn_429(qwen_model, parse_retry_delay(exc))
            log.warning("Hosted Qwen '%s' failed (%s) for feature '%s'; falling back to Gemini", qwen_model, exc, feature)

    model_chain = []
    for m in [
        *list(ai_settings.GEMINI_MODEL_CHAIN or []),
        getattr(ai_settings, "GEMINI_MODEL", None),
        getattr(ai_settings, "GEMINI_FALLBACK_MODEL", None),
    ]:
        if m and m not in model_chain:
            model_chain.append(m)
    if not model_chain:
        model_chain = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # Try non-cooled models first, then any remaining cooled-down models in chain as last resort
    candidate_models = [m for m in model_chain if is_model_available(m)]
    for m in model_chain:
        if m not in candidate_models:
            candidate_models.append(m)

    try:
        client = _get_genai_client()
    except AINotConfigured as exc:
        if last_exc is not None:
            raise friendly_error(last_exc) from last_exc
        raise exc

    prompt = f"{system}\n\n{user}"
    import google.genai.types as genai_types

    async def _call_model(model_name: str):
        sem = get_gemini_semaphore()
        async with sem:
            if gateway.is_enabled():
                await gateway.acquire_slot(
                    model=model_name,
                    priority=priority,
                    feature=feature,
                    timeout=effective_timeout,
                )
            return await asyncio.wait_for(
                asyncio.to_thread(
                    client.models.generate_content,
                    model=model_name,
                    contents=prompt,
                    config=genai_types.GenerateContentConfig(
                        system_instruction=system,
                        temperature=0.4,
                    ),
                ),
                timeout=effective_timeout,
            )

    response = None
    model_that_answered = None

    for model_name in candidate_models:
        try:
            response = await _call_model(model_name)
            model_that_answered = model_name
            log.info("AI call answered successfully by '%s' (feature: %s)", model_name, feature)
            if gateway.is_enabled():
                gateway.record_call(feature=feature, model=model_name, status=200)
            break
        except QuotaSkippedError as exc:
            last_exc = exc
            log.info("AI call '%s' skipped to save quota", feature)
            raise AIError(str(exc)) from exc
        except QueueTimeoutError as exc:
            last_exc = exc
            log.warning("AI call '%s' timed out in priority queue: %s", feature, exc)
            raise AIError("The request waited too long in the queue. Please try again.") from exc
        except asyncio.TimeoutError as exc:
            last_exc = exc
            if gateway.is_enabled():
                gateway.record_call(feature=feature, model=model_name, status="timeout")
            log.warning("AI model '%s' timed out after %ds (feature: %s)", model_name, effective_timeout, feature)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if gateway.is_enabled():
                status_code = getattr(exc, "status_code", None) or ("429" if is_rate_limit_error(exc) else "503" if is_overload_error(exc) else "error")
                gateway.record_call(feature=feature, model=model_name, status=status_code)
            if is_rate_limit_error(exc):
                mark_model_cooldown(model_name, exc)
                delay = parse_retry_delay(exc)
                if gateway.is_enabled():
                    gateway.learn_429(model_name, delay)
                log.warning("AI model '%s' rate limited (%s); falling back to next model", model_name, exc)
            else:
                err_str = str(exc).lower()
                is_recoverable = any(k in err_str for k in (
                    "503", "404", "400", "413", "bad request", "bad_request",
                    "invalid_argument", "overloaded", "unavailable", "not_found", "location",
                ))
                if is_recoverable:
                    log.warning("AI model '%s' encountered recoverable error (%s); trying next model", model_name, exc)
                else:
                    # Non-recoverable error (e.g. auth 401/403)
                    raise friendly_error(exc) from exc

    if response is None:
        raise friendly_error(last_exc or RuntimeError("All AI models in chain failed"))

    # Extract text
    try:
        content = response.text
    except Exception:
        try:
            content = response.candidates[0].content.parts[0].text
        except Exception:
            content = ""

    cleaned = _strip_thinking(content or "")
    if not cleaned:
        raise AIError("The AI returned an empty response. Please try again.")
    return cleaned


def extract_json(text: str) -> dict[str, Any]:
    t = re.sub(r"^```(?:json)?|```$", "", _strip_thinking(text), flags=re.MULTILINE).strip()
    start = t.find("{")
    if start == -1:
        raise AIError("The AI response couldn't be understood. Please try again.")
    end = t.rfind("}")
    if end > start:
        try:
            data = json.loads(t[start: end + 1])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    # Recover completed objects from a truncated top-level array (e.g. {"items": [{...}, {"category": "fo...)
    frag = t[start:]
    for key in ('"items"', '"conflicts"', '"suggestions"', '"sections"', '"bullets"'):
        if key in frag and "[" in frag:
            for m in reversed(list(re.finditer(r"\}", frag))):
                candidate = frag[: m.end()] + "]}"
                try:
                    data = json.loads(candidate)
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    continue
    raise AIError("The AI response couldn't be understood. Please try again.")


async def llm_json(
    system: str,
    user: str,
    timeout: int | None = None,
    feature: str = "single_turn",
    priority: int = PRIORITY_URGENT,
) -> dict[str, Any]:
    return extract_json(await llm_text(system, user, timeout, feature=feature, priority=priority, json_mode=True))
