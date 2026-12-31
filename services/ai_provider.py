import base64
import logging
import os
import re
from typing import Iterator, Optional

import httpx
from anthropic import (
    APIConnectionError as AnthropicConnectionError,
    APIError as AnthropicAPIError,
    APITimeoutError as AnthropicTimeoutError,
    AuthenticationError as AnthropicAuthenticationError,
    Anthropic,
    NotFoundError as AnthropicNotFoundError,
    PermissionDeniedError as AnthropicPermissionDeniedError,
    RateLimitError as AnthropicRateLimitError,
)
from dotenv import load_dotenv
from google import genai
from google.genai._interactions import (
    APIConnectionError as GeminiAPIConnectionError,
    APIError as GeminiAPIError,
    APITimeoutError as GeminiAPITimeoutError,
)
from openai import (
    APIConnectionError as OpenAIConnectionError,
    APIError as OpenAIAPIError,
    APITimeoutError as OpenAITimeoutError,
    AuthenticationError as OpenAIAuthenticationError,
    NotFoundError as OpenAINotFoundError,
    OpenAI,
    PermissionDeniedError as OpenAIPermissionDeniedError,
    RateLimitError as OpenAIRateLimitError,
)


load_dotenv()
logger = logging.getLogger(__name__)

PROVIDER_SETTINGS = {
    "GEMINI": {
        "key_names": ("GEMINI_API_KEY",),
        "model_env": "GEMINI_MODEL",
        "default_model": "gemini-helium",
    },
    "OPENAI": {
        "key_names": ("OPENAI_API_KEY",),
        "model_env": "OPENAI_MODEL",
        "default_model": "gpt-4o-mini",
    },
    "CLAUDE": {
        "key_names": ("CLAUDE_API_KEY", "ANTHROPIC_API_KEY"),
        "model_env": "CLAUDE_MODEL",
        "default_model": "claude-haiku-4-5",
    },
    "GROK": {
        "key_names": ("GROK_API_KEY", "XAI_API_KEY"),
        "model_env": "GROK_MODEL",
        "default_model": "grok-4.7",
    },
    "OPENROUTER": {
        "key_names": ("OpenRouter_Key", "OPENROUTER_API_KEY"),
        "model_env": "OPENROUTER_MODEL",
        "default_model": "openrouter/auto",
    },
}
DEFAULT_MODEL = PROVIDER_SETTINGS["OPENAI"]["default_model"]
GROK_API_BASE = "https://api.grok.com/v1"
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"


class AIProviderError(RuntimeError):
    http_status = 502

    def __init__(
        self,
        message: str,
        provider_status: Optional[int] = None,
        provider_name: Optional[str] = None,
    ):
        super().__init__(message)
        self.provider_status = provider_status
        self.provider_name = provider_name


class AIProviderConfigurationError(AIProviderError):
    http_status = 503


class AIProviderTimeout(AIProviderError):
    http_status = 504


class AIProviderUnavailable(AIProviderError):
    http_status = 503


def current_provider() -> str:
    provider = os.getenv("CURRENT_AI", "GEMINI").strip().upper() or "GEMINI"
    if provider not in PROVIDER_SETTINGS:
        supported = ", ".join(PROVIDER_SETTINGS)
        raise AIProviderConfigurationError(
            f"Unsupported CURRENT_AI value. Choose one of: {supported}."
        )
    return provider


def _provider_config(provider: str):
    settings = PROVIDER_SETTINGS[provider]
    key_name = next(
        (name for name in settings["key_names"] if os.getenv(name, "").strip()),
        None,
    )
    if key_name is None:
        expected_keys = " or ".join(settings["key_names"])
        raise AIProviderConfigurationError(
            f"No API key is configured for CURRENT_AI={provider}. Set {expected_keys}."
        )
    return (
        os.environ[key_name].strip(),
        os.getenv(settings["model_env"], "").strip() or settings["default_model"],
    )


def is_configured() -> bool:
    try:
        _provider_config(current_provider())
    except AIProviderConfigurationError:
        return False
    return True


def _translate_error(provider: str, error: Exception) -> AIProviderError:
    provider_status = getattr(error, "status_code", None)
    if provider_status is None:
        provider_status = getattr(error, "code", None)
    provider_detail = _provider_error_detail(error)
    logger.warning(
        "%s request failed: type=%s status=%s detail=%s.",
        provider,
        type(error).__name__,
        provider_status,
        provider_detail or "not provided",
    )
    if isinstance(
        error,
        (
            GeminiAPITimeoutError,
            OpenAITimeoutError,
            AnthropicTimeoutError,
            httpx.TimeoutException,
        ),
    ):
        return AIProviderTimeout(
            f"{provider} request timed out. Please retry; for receipts, try a smaller or clearer image.",
            provider_status,
            provider,
        )
    if isinstance(error, GeminiAPIConnectionError):
        return AIProviderUnavailable(
            "Could not connect to Gemini. Check the backend's internet connection and retry.",
            provider_status,
            provider,
        )
    if isinstance(
        error,
        (OpenAIAuthenticationError, AnthropicAuthenticationError),
    ):
        return AIProviderConfigurationError(
            f"{provider} rejected its configured API key.",
            provider_status,
            provider,
        )
    if isinstance(
        error,
        (OpenAIPermissionDeniedError, AnthropicPermissionDeniedError),
    ):
        return AIProviderConfigurationError(
            f"{provider} denied access to the configured model or project.",
            provider_status,
            provider,
        )
    if isinstance(error, (OpenAINotFoundError, AnthropicNotFoundError)):
        return AIProviderConfigurationError(
            f"The configured {provider} model was not found. Check its model setting and project access.",
            provider_status,
            provider,
        )
    if isinstance(error, (OpenAIRateLimitError, AnthropicRateLimitError)) or provider_status == 429:
        return AIProviderUnavailable(
            f"{provider} rate limit or API quota was reached. Check provider usage and retry later.",
            provider_status,
            provider,
        )
    if isinstance(error, (OpenAIConnectionError, AnthropicConnectionError, httpx.TransportError)):
        return AIProviderUnavailable(
            f"Could not connect to {provider}. Please try again later.",
            provider_status,
            provider,
        )
    if provider_status == 401 or provider_status == 403:
        return AIProviderConfigurationError(
            f"{provider} rejected the configured API key or project access.",
            provider_status,
            provider,
        )
    if provider_status == 404:
        return AIProviderConfigurationError(
            f"The configured {provider} model was not found.",
            provider_status,
            provider,
        )
    if isinstance(provider_status, int) and provider_status >= 500:
        return AIProviderUnavailable(
            f"{provider} is temporarily unavailable (HTTP {provider_status}). Please retry shortly.",
            provider_status,
            provider,
        )
    if provider_status is not None:
        return AIProviderError(
            f"{provider} rejected the request (HTTP {provider_status}).",
            provider_status,
            provider,
        )
    return AIProviderUnavailable(
        f"{provider} could not complete the request ({type(error).__name__}). Check backend logs for details.",
        None,
        provider,
    )


def _provider_error_detail(error: object) -> str:
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        error_body = body.get("error")
        if isinstance(error_body, dict) and isinstance(error_body.get("message"), str):
            detail = error_body["message"]
        else:
            detail = ""
    else:
        detail = ""

    if not detail:
        detail = getattr(error, "message", "") or str(error)

    detail = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [redacted]", detail)
    detail = re.sub(r"\b(?:sk|xai)-[A-Za-z0-9_-]{12,}\b", "[redacted]", detail)
    detail = re.sub(r"\bAIza[A-Za-z0-9_-]{20,}\b", "[redacted]", detail)
    return detail[:300].replace("\n", " ")


def _interaction_value(value: object, name: str):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _gemini_text_from_content(content: object) -> str:
    if not isinstance(content, list):
        return ""
    return "".join(
        text
        for item in content
        if _interaction_value(item, "type") == "text"
        and isinstance((text := _interaction_value(item, "text")), str)
    )


def _gemini_response_text(response) -> str:
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text

    steps = getattr(response, "steps", None)
    if isinstance(steps, list):
        text_parts = []
        collecting = False
        for step in reversed(steps):
            step_type = _interaction_value(step, "type")
            if step_type == "user_input":
                break
            if step_type == "thought":
                continue
            if step_type != "model_output":
                if collecting:
                    break
                continue
            content = _interaction_value(step, "content")
            if not isinstance(content, list):
                continue
            should_stop = False
            for item in reversed(content):
                if _interaction_value(item, "type") == "text":
                    collecting = True
                    text = _interaction_value(item, "text")
                    text_parts.append(text if isinstance(text, str) else "")
                elif collecting:
                    should_stop = True
                    break
            if should_stop:
                break
        text = "".join(reversed(text_parts))
        if text.strip():
            return text

    return _gemini_text_from_content(getattr(response, "outputs", None))


def _gemini_empty_response_error(response) -> AIProviderError:
    status = getattr(response, "status", None) or "unknown"
    model = getattr(response, "model", None) or "not provided"
    usage = getattr(response, "usage", None)
    output_tokens = getattr(usage, "total_output_tokens", None)
    thought_tokens = getattr(usage, "total_thought_tokens", None)
    steps = getattr(response, "steps", None)
    step_types = [
        _interaction_value(step, "type")
        for step in steps
        if _interaction_value(step, "type")
    ] if isinstance(steps, list) else []
    errors = getattr(response, "errors", None) or []
    error_summary = "; ".join(
        filter(
            None,
            (
                f"{_interaction_value(error, 'code') or 'provider error'}: "
                f"{_provider_error_detail(error)}"
                for error in errors
            ),
        )
    )[:300]
    logger.warning(
        "GEMINI returned no visible output: model=%s status=%s steps=%s "
        "output_tokens=%s thought_tokens=%s errors=%s.",
        model,
        status,
        step_types or "none",
        output_tokens if output_tokens is not None else "not provided",
        thought_tokens if thought_tokens is not None else "not provided",
        error_summary or "none",
    )

    if error_summary:
        detail = f"GEMINI did not return text (status={status}): {error_summary}"
    elif (
        isinstance(output_tokens, int)
        and output_tokens > 0
        and isinstance(thought_tokens, int)
        and thought_tokens / output_tokens >= 0.9
    ):
        detail = (
            f"GEMINI used most of its output budget for internal thinking and returned no final text "
            f"(status={status}, thought_tokens={thought_tokens}/{output_tokens}). "
            "The request now uses low thinking effort; check the Gemini model and retry."
        )
    else:
        detail = f"GEMINI returned no visible text (status={status}, model={model}). Please retry."
    return AIProviderError(detail, provider_name="GEMINI")


def _image_data_url(image_bytes: bytes, image_mime_type: str) -> str:
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{image_mime_type};base64,{encoded}"


def _extract_chat_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    text_parts = []
    for part in content:
        if isinstance(part, str):
            text_parts.append(part)
            continue
        part_type = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
        part_text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if (
            isinstance(part_text, str)
            and part_type in {None, "text", "output_text"}
        ):
            text_parts.append(part_text)
    return "".join(text_parts)


def _empty_chat_response_error(provider: str, response, choice) -> AIProviderError:
    finish_reason = getattr(choice, "finish_reason", None)
    usage = getattr(response, "usage", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    token_details = getattr(usage, "completion_tokens_details", None)
    reasoning_tokens = getattr(token_details, "reasoning_tokens", None)
    model = getattr(response, "model", None)

    logger.warning(
        "%s returned no visible completion text: model=%s finish_reason=%s "
        "completion_tokens=%s reasoning_tokens=%s.",
        provider,
        model or "not provided",
        finish_reason or "not provided",
        completion_tokens if completion_tokens is not None else "not provided",
        reasoning_tokens if reasoning_tokens is not None else "not provided",
    )

    if (
        isinstance(completion_tokens, int)
        and completion_tokens > 0
        and isinstance(reasoning_tokens, int)
        and reasoning_tokens / completion_tokens >= 0.95
    ):
        if provider == "OPENROUTER":
            detail = (
                f"{provider} used nearly all completion tokens for internal reasoning and returned "
                f"no final text (finish_reason={finish_reason or 'unknown'}). The request disables "
                "reasoning; set OPENROUTER_MODEL to a compatible model and retry."
            )
        else:
            detail = (
                f"{provider} used nearly all completion tokens for internal reasoning and returned "
                f"no final text (finish_reason={finish_reason or 'unknown'}). "
                "Please retry with a larger output budget."
            )
    else:
        detail = (
            f"{provider} returned no visible completion text "
            f"(finish_reason={finish_reason or 'unknown'}). Please retry."
        )
    return AIProviderError(detail, provider_name=provider)


def _openai_client(provider: str, api_key: str, timeout_seconds: float) -> OpenAI:
    options = {
        "api_key": api_key,
        "timeout": timeout_seconds,
        "max_retries": 0,
    }
    if provider == "GROK":
        options["base_url"] = GROK_API_BASE
    elif provider == "OPENROUTER":
        options["base_url"] = OPENROUTER_API_BASE
    return OpenAI(**options)


def _openai_user_content(
    user_prompt: str,
    image_bytes: Optional[bytes],
    image_mime_type: Optional[str],
) -> str | list[dict]:
    if image_bytes is None:
        return user_prompt
    if not image_mime_type:
        raise ValueError("image_mime_type is required when image_bytes is provided.")
    return [
        {"type": "text", "text": user_prompt},
        {
            "type": "image_url",
            "image_url": {"url": _image_data_url(image_bytes, image_mime_type)},
        },
    ]


def _gemini_input(
    user_prompt: str,
    image_bytes: Optional[bytes],
    image_mime_type: Optional[str],
) -> str | list[dict]:
    if image_bytes is None:
        return user_prompt
    if not image_mime_type:
        raise ValueError("image_mime_type is required when image_bytes is provided.")
    return [
        {"type": "text", "text": user_prompt},
        {
            "type": "image",
            "data": base64.b64encode(image_bytes).decode("ascii"),
            "mime_type": image_mime_type,
        },
    ]


def _anthropic_content(
    user_prompt: str,
    image_bytes: Optional[bytes],
    image_mime_type: Optional[str],
) -> str | list[dict]:
    if image_bytes is None:
        return user_prompt
    if not image_mime_type:
        raise ValueError("image_mime_type is required when image_bytes is provided.")
    return [
        {"type": "text", "text": user_prompt},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image_mime_type,
                "data": base64.b64encode(image_bytes).decode("ascii"),
            },
        },
    ]


def _gemini_client(api_key: str, timeout_seconds: float):
    return genai.Client(
        api_key=api_key,
        http_options=genai.types.HttpOptions(
            timeout=int(timeout_seconds * 1000),
            retry_options=genai.types.HttpRetryOptions(
                attempts=1,
                initial_delay=0.25,
                max_delay=0.25,
                exp_base=1,
                jitter=0,
                http_status_codes=[500, 502, 503, 504],
            ),
        ),
    )


def _gemini_generation_config(model: str, max_completion_tokens: int) -> dict:
    model_name = model.strip().lower()
    thinking_level = "minimal" if model_name.startswith("gemini-helium") else "low"
    return {
        "max_output_tokens": max_completion_tokens,
        "thinking_level": thinking_level,
    }


def _generate_json(
    provider: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    image_bytes: Optional[bytes],
    image_mime_type: Optional[str],
    timeout_seconds: float,
    max_completion_tokens: int,
) -> str:
    if provider == "GEMINI":
        client = _gemini_client(api_key, timeout_seconds)
        try:
            response = client.interactions.create(
                model=model,
                input=_gemini_input(user_prompt, image_bytes, image_mime_type),
                system_instruction=system_prompt,
                generation_config=_gemini_generation_config(model, max_completion_tokens),
                response_format={"type": "text", "mime_type": "application/json"},
                store=False,
            )
            text = _gemini_response_text(response)
            if not text.strip():
                raise _gemini_empty_response_error(response)
        except (GeminiAPIError, httpx.TimeoutException, httpx.TransportError) as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    elif provider == "CLAUDE":
        client = Anthropic(api_key=api_key, timeout=timeout_seconds, max_retries=0)
        try:
            response = client.messages.create(
                model=model,
                max_tokens=max_completion_tokens,
                system=system_prompt,
                messages=[{
                    "role": "user",
                    "content": _anthropic_content(user_prompt, image_bytes, image_mime_type),
                }],
            )
            text = "\n".join(
                block.text for block in response.content
                if getattr(block, "type", None) == "text"
            )
        except AnthropicAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    elif provider == "GROK":
        client = _openai_client(provider, api_key, timeout_seconds)
        user_content = user_prompt
        if image_bytes is not None:
            if not image_mime_type:
                raise ValueError("image_mime_type is required when image_bytes is provided.")
            user_content = [
                {"type": "input_text", "text": user_prompt},
                {
                    "type": "input_image",
                    "image_url": _image_data_url(image_bytes, image_mime_type),
                },
            ]
        try:
            response = client.responses.create(
                model=model,
                instructions=system_prompt,
                input=[{"role": "user", "content": user_content}],
                max_output_tokens=max_completion_tokens,
                text={"format": {"type": "json_object"}},
                store=False,
            )
            text = response.output_text
        except OpenAIAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    else:
        client = _openai_client(provider, api_key, timeout_seconds)
        try:
            request_kwargs = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": _openai_user_content(user_prompt, image_bytes, image_mime_type),
                    },
                ],
                "response_format": {"type": "json_object"},
            }
            if provider == "OPENROUTER":
                request_kwargs["reasoning_effort"] = "none"
            request_kwargs[
                "max_tokens" if provider == "OPENROUTER" else "max_completion_tokens"
            ] = max_completion_tokens
            response = client.chat.completions.create(
                **request_kwargs,
            )
            if not response.choices:
                raise AIProviderError(
                    f"{provider} returned no completion choices.",
                    provider_name=provider,
                )
            choice = response.choices[0]
            text = _extract_chat_text(getattr(choice.message, "content", None))
            if not text.strip():
                raise _empty_chat_response_error(provider, response, choice)
        except OpenAIAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()

    if not isinstance(text, str) or not text.strip():
        raise AIProviderError(f"{provider} returned no text content.", provider_name=provider)
    return text.strip()


def generate_json(
    system_prompt: str,
    user_prompt: str,
    *,
    image_bytes: Optional[bytes] = None,
    image_mime_type: Optional[str] = None,
    timeout_seconds: float = 20,
    max_completion_tokens: int = 700,
) -> str:
    provider = current_provider()
    api_key, model = _provider_config(provider)
    return _generate_json(
        provider,
        api_key,
        model,
        system_prompt,
        user_prompt,
        image_bytes,
        image_mime_type,
        timeout_seconds,
        max_completion_tokens,
    )


def _stream_text(
    provider: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_seconds: float,
    max_completion_tokens: int,
) -> Iterator[str]:
    received_text = False
    finish_reason = None
    if provider == "GEMINI":
        client = _gemini_client(api_key, timeout_seconds)
        try:
            stream = client.interactions.create(
                model=model,
                input=user_prompt,
                system_instruction=system_prompt,
                generation_config=_gemini_generation_config(model, max_completion_tokens),
                store=False,
                stream=True,
            )
            with stream:
                for event in stream:
                    if event.event_type == "error":
                        raise AIProviderUnavailable("Gemini streaming request failed.", provider_name=provider)
                    if event.event_type == "content.delta":
                        delta_text = getattr(event.delta, "text", None)
                        if isinstance(delta_text, str) and delta_text:
                            received_text = True
                            yield delta_text
        except (GeminiAPIError, httpx.TimeoutException, httpx.TransportError) as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    elif provider == "CLAUDE":
        client = Anthropic(api_key=api_key, timeout=timeout_seconds, max_retries=0)
        try:
            with client.messages.stream(
                model=model,
                max_tokens=max_completion_tokens,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
            ) as stream:
                for text in stream.text_stream:
                    if text:
                        received_text = True
                        yield text
        except AnthropicAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    elif provider == "GROK":
        client = _openai_client(provider, api_key, timeout_seconds)
        try:
            stream = client.responses.create(
                model=model,
                instructions=system_prompt,
                input=[{"role": "user", "content": user_prompt}],
                max_output_tokens=max_completion_tokens,
                store=False,
                stream=True,
            )
            for event in stream:
                if getattr(event, "type", None) == "response.output_text.delta":
                    text = getattr(event, "delta", None)
                    if isinstance(text, str) and text:
                        received_text = True
                        yield text
        except OpenAIAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    else:
        client = _openai_client(provider, api_key, timeout_seconds)
        try:
            request_kwargs = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": True,
            }
            if provider == "OPENROUTER":
                request_kwargs["reasoning_effort"] = "none"
            request_kwargs[
                "max_tokens" if provider == "OPENROUTER" else "max_completion_tokens"
            ] = max_completion_tokens
            stream = client.chat.completions.create(
                **request_kwargs,
            )
            for event in stream:
                if not event.choices:
                    continue
                choice = event.choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                text = _extract_chat_text(getattr(delta, "content", None))
                if isinstance(text, str) and text:
                    received_text = True
                    yield text
        except OpenAIAPIError as error:
            raise _translate_error(provider, error) from error
        finally:
            client.close()
    if not received_text:
        raise AIProviderError(
            f"{provider} returned no visible streamed text "
            f"(finish_reason={finish_reason or 'unknown'}). Please retry.",
            provider_name=provider,
        )


def stream_text(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout_seconds: float = 20,
    max_completion_tokens: int = 1200,
) -> Iterator[str]:
    provider = current_provider()
    api_key, model = _provider_config(provider)
    yield from _stream_text(
        provider,
        api_key,
        model,
        system_prompt,
        user_prompt,
        timeout_seconds,
        max_completion_tokens,
    )
