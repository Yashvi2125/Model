"""
Google Gemini model client integration for AutoGen agents.
Connects to Google AI Studio using the official Gemini endpoint.
"""
import asyncio
from typing import Optional
from config.settings import GEMINI_API_KEY, GEMINI_MODEL, GEMINI_MODEL_CHAIN
from autogen_ext.models.openai import OpenAIChatCompletionClient
from autogen_core.models import ModelFamily

# Global concurrency semaphore for all Gemini calls (limit 2 concurrent calls)
_gemini_semaphore: Optional[asyncio.Semaphore] = None


def get_gemini_semaphore() -> asyncio.Semaphore:
    global _gemini_semaphore
    if _gemini_semaphore is None:
        _gemini_semaphore = asyncio.Semaphore(2)
    return _gemini_semaphore


def register_gemini_model_transformer(model_name: str) -> None:
    """Register a model with AutoGen's OpenAI message transformer to support Gemini format."""
    try:
        from autogen_ext.models.openai import _message_transform
        from autogen_ext.models.openai._transformation import register_transformer

        _message_transform.assistant_transformer_funcs_gemini["tools"] = (
            _message_transform.thought_assistant_transformer_funcs_gemini
        )
        register_transformer("openai", model_name, _message_transform.__GEMINI_TRANSFORMER_MAP)
    except Exception:
        pass


# Register all models in GEMINI_MODEL_CHAIN dynamically at startup
try:
    from autogen_ext.models.openai import _message_transform
    from autogen_ext.models.openai._transformation import register_transformer

    _message_transform.assistant_transformer_funcs_gemini["tools"] = (
        _message_transform.thought_assistant_transformer_funcs_gemini
    )
    register_transformer("openai", "gemini", _message_transform.__GEMINI_TRANSFORMER_MAP)

    all_models = set(GEMINI_MODEL_CHAIN) | {
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    }
    for m in all_models:
        register_gemini_model_transformer(m)
except Exception:
    pass

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


class NativeGeminiChatClient:
    """Lightweight AutoGen ChatCompletionClient backed by the native google-genai SDK.

    Bypasses Google's /v1beta/openai/ compat layer to prevent 400 Bad Request /
    404 Not Found errors from OpenAI schema differences in regions like Singapore (ap-southeast-1).
    """

    def __init__(self, model: str, api_key: str, max_tokens: Optional[int] = None):
        import google.genai as genai

        self._model = model
        self._resolved_model = model
        self._create_args = {"model": model, **({"max_tokens": max_tokens} if max_tokens else {})}
        self._genai = genai.Client(api_key=api_key)
        self._max_tokens = max_tokens
        self._last_usage = None
        self.model_info = {
            "vision": False,
            "function_calling": True,
            "json_output": True,
            "family": ModelFamily.GEMINI_2_5_FLASH,
            "structured_output": False,
        }

    async def create(
        self,
        messages,
        *,
        tools=(),
        tool_choice="auto",
        json_output=None,
        extra_create_args=None,
        cancellation_token=None,
    ):
        from autogen_core.models import CreateResult, RequestUsage
        import google.genai.types as genai_types

        sys_parts: list[str] = []
        contents: list[genai_types.Content] = []
        for m in messages:
            text = getattr(m, "content", "")
            if not isinstance(text, str):
                text = str(text)
            cls_name = type(m).__name__
            if "System" in cls_name:
                sys_parts.append(text)
            elif "Assistant" in cls_name:
                contents.append(genai_types.Content(role="model", parts=[genai_types.Part.from_text(text=text)]))
            else:
                contents.append(genai_types.Content(role="user", parts=[genai_types.Part.from_text(text=text)]))

        cfg_kwargs: dict = {"temperature": 0.4}
        if sys_parts:
            cfg_kwargs["system_instruction"] = "\n\n".join(sys_parts)
        if self._max_tokens:
            cfg_kwargs["max_output_tokens"] = self._max_tokens

        resp = await asyncio.to_thread(
            self._genai.models.generate_content,
            model=self._model,
            contents=contents,
            config=genai_types.GenerateContentConfig(**cfg_kwargs),
        )
        text = getattr(resp, "text", None) or ""
        if not text:
            try:
                text = resp.candidates[0].content.parts[0].text
            except Exception:
                text = ""
        um = getattr(resp, "usage_metadata", None)
        usage = RequestUsage(
            prompt_tokens=int(getattr(um, "prompt_token_count", 0) or 0),
            completion_tokens=int(getattr(um, "candidates_token_count", 0) or 0),
        )
        self._last_usage = usage
        return CreateResult(finish_reason="stop", content=text, usage=usage, cached=False)

    async def create_stream(
        self,
        messages,
        *,
        tools=(),
        tool_choice="auto",
        json_output=None,
        extra_create_args=None,
        cancellation_token=None,
    ):
        res = await self.create(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            json_output=json_output,
            extra_create_args=extra_create_args or {},
            cancellation_token=cancellation_token,
        )
        yield res

    async def close(self) -> None:
        return None

    def actual_usage(self):
        from autogen_core.models import RequestUsage

        return self._last_usage or RequestUsage(prompt_tokens=0, completion_tokens=0)

    def total_usage(self):
        from autogen_core.models import RequestUsage

        return self._last_usage or RequestUsage(prompt_tokens=0, completion_tokens=0)

    def count_tokens(self, messages, *, tools=()) -> int:
        return sum(len(str(getattr(m, "content", ""))) // 4 for m in messages)

    def remaining_tokens(self, messages, *, tools=()) -> int:
        return max(0, 100000 - self.count_tokens(messages, tools=tools))


def create_gemini_model_client(
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: str = DEFAULT_GEMINI_BASE_URL,
    max_tokens: Optional[int] = None,
) -> NativeGeminiChatClient:
    """
    Create an AutoGen ChatCompletionClient configured for Google Gemini via native google-genai SDK.
    """
    effective_model = model or GEMINI_MODEL or (GEMINI_MODEL_CHAIN[0] if GEMINI_MODEL_CHAIN else "gemini-3.5-flash-lite")
    effective_key = api_key or GEMINI_API_KEY

    if not effective_key:
        raise ValueError(
            "GEMINI_API_KEY is missing. Please set GEMINI_API_KEY in your .env file or environment."
        )

    client = NativeGeminiChatClient(
        model=effective_model,
        api_key=effective_key,
        max_tokens=max_tokens,
    )

    # Enforce concurrency limit (2) and central gateway rate limiting/priority queue per Gemini request
    orig_create = client.create

    async def throttled_create(*args, **kwargs):
        from server.ai.gateway import (
            PRIORITY_URGENT,
            gateway,
            is_overload_error,
            is_rate_limit_error,
            parse_retry_delay,
        )

        sem = get_gemini_semaphore()
        async with sem:
            if gateway.is_enabled():
                await gateway.acquire_slot(
                    model=effective_model,
                    priority=PRIORITY_URGENT,
                    feature="itinerary_planning",
                )
            try:
                res = await orig_create(*args, **kwargs)
                if gateway.is_enabled():
                    gateway.record_call(feature="itinerary_planning", model=effective_model, status=200)
                return res
            except Exception as exc:
                if gateway.is_enabled():
                    code = getattr(exc, "status_code", None) or ("429" if is_rate_limit_error(exc) else "503" if is_overload_error(exc) else "error")
                    gateway.record_call(feature="itinerary_planning", model=effective_model, status=code)
                    if is_rate_limit_error(exc):
                        delay = parse_retry_delay(exc)
                        gateway.learn_429(effective_model, delay)
                raise

    client.create = throttled_create
    return client


def create_qwen_model_client(
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    max_tokens: Optional[int] = None,
) -> OpenAIChatCompletionClient:
    """
    Create an AutoGen OpenAIChatCompletionClient configured for Qwen (hosted Groq or local Ollama).
    """
    from autogen_core.models import ModelFamily
    import config.settings as ai_settings

    effective_model = model or getattr(ai_settings, "LOCAL_LLM_MODEL", "qwen2.5:3b-instruct")
    raw_url = base_url or getattr(ai_settings, "LOCAL_LLM_BASE_URL", "http://host.docker.internal:11434")
    norm_url = raw_url.rstrip("/")
    if not norm_url.endswith("/v1"):
        norm_url = f"{norm_url}/v1"
    raw_key = api_key if api_key is not None else getattr(ai_settings, "LOCAL_LLM_API_KEY", "")
    effective_max_tokens = max_tokens if max_tokens is not None else (3500 if bool(raw_key) else 2048)
    effective_key = raw_key or "ollama"

    client = OpenAIChatCompletionClient(
        model=effective_model,
        api_key=effective_key,
        base_url=norm_url,
        max_tokens=effective_max_tokens,
        max_retries=0,
        timeout=180.0,
        model_info={
            "vision": False,
            "function_calling": True,
            "json_output": True,
            "family": ModelFamily.UNKNOWN,
            "structured_output": False,
        },
    )

    orig_create = client.create

    async def throttled_qwen_create(*args, **kwargs):
        from server.ai.gateway import (
            PRIORITY_URGENT,
            gateway,
            is_overload_error,
            is_rate_limit_error,
            parse_retry_delay,
        )

        msgs = args[0] if args else kwargs.get("messages", [])
        prompt_est = sum(len(str(getattr(m, "content", ""))) // 4 for m in (msgs or []))
        est_tokens = prompt_est + effective_max_tokens
        tpm_limit = int(getattr(ai_settings, "GROQ_TPM_LIMIT", 6000) or 6000)
        if raw_key and gateway.is_enabled() and (gateway.recent_tokens(effective_model) + est_tokens > tpm_limit):
            raise RuntimeError(
                f"429 TPM budget guard: estimated {est_tokens} tokens would exceed {tpm_limit} TPM on '{effective_model}'"
            )

        if gateway.is_enabled():
            await gateway.acquire_slot(
                model=effective_model,
                priority=PRIORITY_URGENT,
                feature="itinerary_planning",
            )
        try:
            res = await orig_create(*args, **kwargs)
            if gateway.is_enabled():
                gateway.record_call(feature="itinerary_planning", model=effective_model, status=200)
                u = getattr(res, "usage", None)
                if u:
                    gateway.record_tokens(
                        effective_model,
                        int(getattr(u, "prompt_tokens", 0) or 0) + int(getattr(u, "completion_tokens", 0) or 0),
                    )
            return res
        except Exception as exc:
            if gateway.is_enabled():
                code = getattr(exc, "status_code", None) or ("429" if is_rate_limit_error(exc) else "503" if is_overload_error(exc) else "error")
                gateway.record_call(feature="itinerary_planning", model=effective_model, status=code)
                if is_rate_limit_error(exc):
                    gateway.learn_429(effective_model, parse_retry_delay(exc))
            raise

    client.create = throttled_qwen_create
    return client


# Default model client instance for AutoGen agents
try:
    if GEMINI_API_KEY:
        model_client = create_gemini_model_client()
    else:
        model_client = None
except Exception:
    model_client = None
