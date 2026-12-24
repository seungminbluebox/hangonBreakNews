from dataclasses import dataclass, field
import os
import time
import random
import json
import requests
import re
from dotenv import load_dotenv

from openrouter_budget import (
    OpenRouterBudget,
    OpenRouterBudgetError,
    OpenRouterRequestBlocked,
    is_free_model,
)
from cycle_logging import current_context, log_event, record_ai_call, record_retry

load_dotenv()

_BLOCKED_NOTICE_KEYS = set()
AI_FAILURE_REASONS = frozenset({
    "timeout", "network_error", "http_error", "empty_response",
    "invalid_json", "output_truncated", "schema_error", "unexpected_error",
})


class AIRequestError(RuntimeError):
    """Safe, typed AI failure without retaining provider response details."""

    def __init__(self, reason, status_code=None):
        self.reason = reason if reason in AI_FAILURE_REASONS else "unexpected_error"
        self.status_code = status_code if isinstance(status_code, int) else None
        super().__init__(self.reason)


class _FailureSignal(Exception):
    def __init__(self, reason, status_code=None, detail=None):
        self.reason = reason
        self.status_code = status_code
        self.detail = detail


def _response_diagnostics(envelope, requested_model, max_tokens):
    """Project only public model IDs, fixed labels and numeric response sizes."""
    def model_id(value):
        if isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]+/[A-Za-z0-9._:-]{1,100}", value):
            return value
        return "unknown"

    def token_count(value):
        return value if type(value) is int and 0 <= value <= 10_000_000 else None

    fields = {"requested_model": model_id(requested_model), "max_tokens": token_count(max_tokens)}
    envelope = envelope if isinstance(envelope, dict) else {}
    fields["response_model"] = model_id(envelope.get("model"))
    choices = envelope.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    finish_reason = choice.get("finish_reason")
    fields["finish_reason"] = finish_reason if finish_reason in ("stop", "length", "tool_calls", "content_filter", "error") else "unknown"
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    fields["output_chars"] = len(content) if isinstance(content, str) else None
    usage = envelope.get("usage")
    if isinstance(usage, dict):
        fields["completion_tokens"] = token_count(usage.get("completion_tokens"))
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            fields["reasoning_tokens"] = token_count(details.get("reasoning_tokens"))
    return fields

class DummyResponse:
    """기존 파이썬 Gemini SDK의 response.text 프로퍼티와 호환성을 맞추기 위한 클래스"""
    def __init__(self, text, *, finish_reason=None):
        self.text = text
        self.finish_reason = finish_reason


GEMINI_CHAT_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
JSON_ONLY_SUFFIX = "\n\n(IMPORTANT: 응답은 반드시 마크다운 백틱(```json) 없이 순수한 JSON 리스트([...]) 텍스트로만 반환하세요. 어떠한 설명, 사고 과정(Thought), 도입부 문구도 절대 포함하지 마세요. 바로 [ 로 시작해서 ] 로 끝나야 합니다.)"

BREAKING_LLM_PROVIDER_ENV = "BREAKING_LLM_PROVIDER"
VALID_LLM_PROVIDERS = frozenset({"auto", "openrouter", "gemini"})

GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
GNEWS_GEMINI_API_KEY_ENV = "GNEWS_GEMINI_API_KEY"
GEMINI_MODEL_ENV = "GEMINI_MODEL_BREAKING_NEWS"
GEMINI_BACKUP_MODEL_ENV = "GEMINI_BACKUP_MODEL_BREAKING_NEWS"
GNEWS_GEMINI_MODELS_ENV = "GNEWS_GEMINI_MODELS"

DEFAULT_GEMINI_PRIMARY_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_BACKUP_MODEL = "gemini-3.1-flash-lite"
DEFAULT_AUTO_GEMINI_MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")


@dataclass(frozen=True)
class LLMRouteConfig:
    """Resolved LLM provider route; secrets are excluded from repr()."""

    provider: str
    gemini_models: tuple[str, ...] = ()
    gemini_api_key: str | None = field(default=None, repr=False)
    use_openrouter_fallback: bool = True


def _clean_env_value(environment, name):
    value = environment.get(name)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def resolve_llm_provider(environment=None, *, provider=None):
    """Resolve BREAKING_LLM_PROVIDER ('auto' | 'openrouter' | 'gemini'), failing closed on unknown values."""
    env = os.environ if environment is None else environment
    raw = env.get(BREAKING_LLM_PROVIDER_ENV) if provider is None else provider
    if raw is None:
        return "auto"
    if not isinstance(raw, str):
        raise ValueError(
            "Invalid BREAKING_LLM_PROVIDER: expected 'auto', 'openrouter', or 'gemini'."
        )
    normalized = raw.strip().lower()
    if not normalized:
        return "auto"
    if normalized not in VALID_LLM_PROVIDERS:
        raise ValueError(
            "Invalid BREAKING_LLM_PROVIDER: expected 'auto', 'openrouter', or 'gemini'."
        )
    return normalized


def resolve_gemini_api_key(environment=None, *, include_paid_key=True):
    """Resolve the Gemini API key. In paid/direct mode GEMINI_API_KEY takes precedence over GNEWS_GEMINI_API_KEY."""
    env = os.environ if environment is None else environment
    if include_paid_key:
        return _clean_env_value(env, GEMINI_API_KEY_ENV) or _clean_env_value(
            env, GNEWS_GEMINI_API_KEY_ENV
        )
    return _clean_env_value(env, GNEWS_GEMINI_API_KEY_ENV)


def resolve_gemini_models(
    environment=None,
    *,
    provider="gemini",
    model_name=None,
    backup_model_name=None,
    default_auto_models=DEFAULT_AUTO_GEMINI_MODELS,
):
    """Resolve ordered Gemini models for the active provider mode."""
    env = os.environ if environment is None else environment
    resolved_provider = resolve_llm_provider(env, provider=provider)
    if resolved_provider == "openrouter":
        return ()
    if resolved_provider == "gemini":
        primary = (
            (model_name.strip() if isinstance(model_name, str) and model_name.strip() else None)
            or _clean_env_value(env, GEMINI_MODEL_ENV)
            or DEFAULT_GEMINI_PRIMARY_MODEL
        )
        backup = (
            (
                backup_model_name.strip()
                if isinstance(backup_model_name, str) and backup_model_name.strip()
                else None
            )
            or _clean_env_value(env, GEMINI_BACKUP_MODEL_ENV)
            or DEFAULT_GEMINI_BACKUP_MODEL
        )
        return tuple(dict.fromkeys((primary, backup)))
    raw_models = env.get(GNEWS_GEMINI_MODELS_ENV)
    if raw_models is None:
        return tuple(default_auto_models)
    return tuple(name.strip() for name in str(raw_models).split(",") if name.strip())


def resolve_llm_route(
    environment=None,
    *,
    provider=None,
    default_auto_gemini_models=DEFAULT_AUTO_GEMINI_MODELS,
):
    """Build the unified provider routing decision shared by all trackers."""
    env = os.environ if environment is None else environment
    resolved_provider = resolve_llm_provider(env, provider=provider)
    if resolved_provider == "openrouter":
        return LLMRouteConfig(
            provider="openrouter",
            gemini_models=(),
            gemini_api_key=None,
            use_openrouter_fallback=True,
        )
    if resolved_provider == "gemini":
        api_key = resolve_gemini_api_key(env, include_paid_key=True)
        models = resolve_gemini_models(env, provider="gemini")
        return LLMRouteConfig(
            provider="gemini",
            gemini_models=models,
            gemini_api_key=api_key,
            use_openrouter_fallback=False,
        )
    # Default/auto preserves 1b1f883 behavior: free GNEWS_GEMINI_API_KEY first, then OpenRouter free router.
    api_key = resolve_gemini_api_key(env, include_paid_key=False)
    models = (
        resolve_gemini_models(
            env,
            provider="auto",
            default_auto_models=default_auto_gemini_models,
        )
        if api_key
        else ()
    )
    return LLMRouteConfig(
        provider="auto",
        gemini_models=models,
        gemini_api_key=api_key,
        use_openrouter_fallback=True,
    )


def validate_llm_configuration(environment=None, *, provider=None):
    """Fail-closed startup check for provider toggle and required API key."""
    env = os.environ if environment is None else environment
    route = resolve_llm_route(env, provider=provider)
    if route.provider == "gemini":
        if not route.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY (or GNEWS_GEMINI_API_KEY)가 환경변수에 등록되지 않았습니다."
            )
    elif not _clean_env_value(env, "OPENROUTER_API_KEY"):
        raise ValueError("OPENROUTER_API_KEY가 환경변수에 등록되지 않았습니다.")
    return route


def _normalize_google_model_id(value):
    if not isinstance(value, str):
        return None
    for prefix in ("google/", "models/"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return f"google/{value}"


def _safe_model_log_label(value):
    if (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", value)
        and not value.startswith(("AIza", "sk-", "Bearer"))
    ):
        return value
    return "unknown"


def _extract_json_payload(text):
    """사고 과정이나 마크다운이 섞여 있어도 JSON 부분만 꺼낸다."""
    match = re.search(r'```(?:json)?\s*(.*?)\s*```', text, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    for opening, closing in (("[", "]"), ("{", "}")):
        start_idx = text.find(opening)
        end_idx = text.rfind(closing)
        if start_idx != -1 and end_idx != -1:
            return text[start_idx:end_idx + 1].strip()
    return text.strip()


def _content_response(envelope, status_code):
    """Turn an OpenAI-style chat envelope into a DummyResponse or raise a typed failure."""
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _FailureSignal("schema_error", status_code, "invalid_choices")
    choice = choices[0]
    finish_reason = choice.get("finish_reason")
    if finish_reason == "length":
        raise _FailureSignal("output_truncated", status_code)
    message = choice.get("message")
    if not isinstance(message, dict):
        raise _FailureSignal("schema_error", status_code, "invalid_message")
    content = message.get("content")
    if content is None:
        raise _FailureSignal("empty_response", status_code)
    if not isinstance(content, str):
        raise _FailureSignal("schema_error", status_code, "non_text_content")
    content_text = _extract_json_payload(content.strip())
    if not content_text:
        raise _FailureSignal("empty_response", status_code)
    return DummyResponse(content_text, finish_reason=finish_reason)


def gemini_generate_content(
    prompt_text,
    *,
    model_name,
    api_key,
    response_format=None,
    request_timeout=60,
    max_tokens=2000,
    budget=None,
):
    """One call to Google AI Studio's OpenAI-compatible endpoint; any failure raises AIRequestError."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("GEMINI_API_KEY (or GNEWS_GEMINI_API_KEY)가 환경변수에 등록되지 않았습니다.")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise ValueError("max_tokens must be a positive integer")
    if budget is not None:
        from gemini_budget import generate
        text = generate(prompt_text, key=api_key.strip(), model=model_name, max_tokens=max_tokens,
                        timeout=request_timeout, **budget)
        return DummyResponse(text, finish_reason="stop")
    data = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt_text + JSON_ONLY_SUFFIX}],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    if response_format is not None:
        data["response_format"] = response_format
    record_ai_call()
    try:
        res = requests.post(
            GEMINI_CHAT_URL,
            headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
            json=data,
            timeout=request_timeout,
        )
    except requests.exceptions.Timeout:
        raise AIRequestError("timeout")
    except requests.exceptions.RequestException:
        raise AIRequestError("network_error")
    except Exception:
        raise AIRequestError("unexpected_error")
    status_code = getattr(res, "status_code", None)
    if isinstance(status_code, bool) or not isinstance(status_code, int) or status_code >= 400:
        raise AIRequestError("http_error", None if isinstance(status_code, bool) else status_code)
    try:
        envelope = res.json()
    except ValueError:
        raise AIRequestError("invalid_json", status_code)
    if not isinstance(envelope, dict):
        raise AIRequestError("schema_error", status_code)
    if "error" in envelope:
        error_value = envelope["error"]
        error_code = error_value.get("code") if isinstance(error_value, dict) else None
        safe_code = (
            error_code
            if isinstance(error_code, int) and not isinstance(error_code, bool)
            else status_code
        )
        raise AIRequestError("http_error", safe_code)
    answered = envelope.get("model")
    log_event("ai_response_metadata", **_response_diagnostics(
        {**envelope, "model": _normalize_google_model_id(answered)},
        _normalize_google_model_id(model_name),
        max_tokens,
    ))
    try:
        return _content_response(envelope, status_code)
    except _FailureSignal as failure:
        raise AIRequestError(failure.reason, failure.status_code)


def _log_rate_limit_transition(transition, request_budget=None):
    if isinstance(transition, dict):
        changed = transition.get("changed")
        fields = {
            "reason": transition.get("reason"),
            "blocked_until": transition.get("blocked_until"),
        }
    else:
        changed = bool(transition)
        fields = {}
    if changed:
        key = (getattr(request_budget, "path", None), fields.get("reason"), fields.get("blocked_until"))
        if key not in _BLOCKED_NOTICE_KEYS:
            _BLOCKED_NOTICE_KEYS.add(key)
            log_event("rate_limit_transition", level=30, status="blocked", **fields)


def _log_persisted_block(request_budget):
    try:
        snapshot = request_budget.snapshot()
    except Exception:
        return
    reason = snapshot.get("blocked_reason")
    blocked_until = snapshot.get("blocked_until")
    if reason is None or blocked_until is None:
        return
    key = (getattr(request_budget, "path", None), reason, blocked_until)
    if key not in _BLOCKED_NOTICE_KEYS:
        _BLOCKED_NOTICE_KEYS.add(key)
        log_event(
            "rate_limit_transition",
            level=30,
            status="blocked",
            reason=reason,
            blocked_until=blocked_until,
        )


def _clear_blocked_notices(request_budget):
    path = getattr(request_budget, "path", None)
    stale_keys = [key for key in _BLOCKED_NOTICE_KEYS if key[0] == path]
    _BLOCKED_NOTICE_KEYS.difference_update(stale_keys)

def _safe_generate_gemini_content(
    prompt_text,
    max_retries=10,
    *,
    model_name=None,
    backup_model_name=None,
    response_format=None,
    request_timeout=120,
    max_tokens=2000,
    raise_on_failure=False,
    environment=None,
    stage="select",
):
    """Direct Google Gemini broker that bypasses OpenRouter and its free-tier budget."""
    env = os.environ if environment is None else environment
    api_key = resolve_gemini_api_key(env, include_paid_key=True)
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY (or GNEWS_GEMINI_API_KEY)가 환경변수에 등록되지 않았습니다."
        )
    models = resolve_gemini_models(
        env,
        provider="gemini",
        model_name=model_name,
        backup_model_name=backup_model_name,
    )
    try:
        return paid_gemini_request(prompt_text, models=models[:max_retries], key=api_key,
                                    env=env, stage=stage, timeout=request_timeout, max_tokens=max_tokens)
    except AIRequestError:
        if raise_on_failure:
            raise
        return None


def paid_gemini_request(prompt, *, models, key, env, stage, timeout=60, max_tokens=2000,
                        target=None, urgent=False, validate=None, schema=None):
    from gemini_budget import digest, target_id

    target = target or target_id([digest(prompt)])
    for attempt, model in enumerate(models[:2], start=1):
        try:
            answer = gemini_generate_content(
                prompt, api_key=key, model_name=model, request_timeout=timeout, max_tokens=max_tokens,
                budget=dict(env=env, stage=stage, urgent=urgent, target=target, attempt=attempt, schema=schema),
            )
            if validate is None:
                return answer
            try:
                return validate(json.loads(answer.text))
            except (ValueError, TypeError, KeyError, IndexError):
                raise AIRequestError("schema_error") from None
        except AIRequestError as error:
            code = error.status_code
            delay = getattr(error, "retry_after", 15 if code != 429 else None)
            retryable = (error.reason in ("timeout", "network_error", "schema_error", "invalid_json",
                                          "empty_response", "output_truncated")
                         or code in (429, 500, 502, 503, 504))
            if attempt != 1 or len(models) < 2 or not retryable or delay is None or delay > 60:
                raise
            log_event("ai_retry", level=30, stage=stage, attempt=2, reason=error.reason, status_code=code)
            record_retry()
            time.sleep(max(15, delay))
    raise AIRequestError("unexpected_error")


def safe_generate_content(
    prompt_text,
    max_retries=10,
    *,
    model_name=None,
    backup_model_name=None,
    response_format=None,
    provider_preferences=None,
    request_timeout=120,
    request_budget=None,
    max_tokens=2000,
    raise_on_failure=False,
    provider=None,
    environment=None,
    stage="select",
):
    """
    공통 LLM 브로커: BREAKING_LLM_PROVIDER('auto' | 'openrouter' | 'gemini')에 따라 라우팅한다.
    기본('auto') 및 'openrouter' 모드는 기존 OpenRouter + 무료 예산 보호 계약을 유지한다.
    """
    env = os.environ if environment is None else environment
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise ValueError("max_tokens must be a positive integer")

    resolved_provider = resolve_llm_provider(env, provider=provider)
    if resolved_provider == "gemini":
        return _safe_generate_gemini_content(
            prompt_text,
            max_retries=max_retries,
            model_name=model_name,
            backup_model_name=backup_model_name,
            response_format=response_format,
            request_timeout=request_timeout,
            max_tokens=max_tokens,
            raise_on_failure=raise_on_failure,
            environment=env,
            stage=stage,
        )

    # 환경 변수 및 설정
    AI_MODEL_NAME = model_name or env.get("OPENROUTER_MODEL_NAME", "openrouter/free")#
    BACKUP_MODEL_NAME = backup_model_name or env.get("OPENROUTER_BACKUP_MODEL", "openrouter/free")# google/gemini-2.5-flash-lite,nvidia/nemotron-3-super-120b-a12b:free
    OPENROUTER_API_KEY = _clean_env_value(env, "OPENROUTER_API_KEY")

    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY가 환경변수에 등록되지 않았습니다.")

    request_budget = request_budget or OpenRouterBudget.from_environment(env)
        
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://www.hangon.co.kr",
        "X-Title": "Hangon breaking_tracker",
    }
    
    # 속보 분석용 프롬프트는 묶음 처리 요청이므로 JSON 반환을 강제함
    enforced_prompt = prompt_text + JSON_ONLY_SUFFIX

    last_failure = ("unexpected_error", None)

    def retry_or_raise(reason, status_code, attempt):
        nonlocal last_failure
        last_failure = (reason, status_code)
        if attempt < max_retries - 1:
            record_retry()
            if current_context() is None:
                log_event(
                    "ai_retry",
                    level=30,
                    attempt=attempt + 1,
                    max_attempts=max_retries,
                    reason=reason,
                    status_code=status_code,
                )
            time.sleep(random.uniform(3, 8) * (attempt + 1))
            return True
        if raise_on_failure:
            raise AIRequestError(reason, status_code)
        return False

    for attempt in range(max_retries):
        # 첫 2회까지는 메인 모델, 그 이후는 백업 모델 시도
        current_model = AI_MODEL_NAME if attempt < 2 else BACKUP_MODEL_NAME
        status_code = None

        data = {
            "model": current_model,
            "messages": [
                {"role": "user", "content": enforced_prompt}
            ],
            "max_tokens": max_tokens,
            "temperature": 0.2
        }
        if response_format is not None:
            data["response_format"] = response_format
        if provider_preferences is not None:
            data["provider"] = provider_preferences
        
        try:
            reservation = request_budget.reserve(current_model)
            if isinstance(reservation, dict):
                context = current_context()
                if context is not None:
                    context.set_budget(
                        used=reservation.get("daily_used"),
                        limit=reservation.get("daily_limit"),
                    )
                log_event(
                    "ai_request_reserved",
                    level=10,
                    used=reservation.get("daily_used"),
                    remaining=reservation.get("daily_remaining"),
                    slot_used=reservation.get("slot_used"),
                    slot_limit=reservation.get("slot_limit"),
                )
                if reservation.get("breaker_released"):
                    _clear_blocked_notices(request_budget)
                    log_event("rate_limit_transition", level=20, status="unblocked")
            record_ai_call()
            res = requests.post(url, headers=headers, json=data, timeout=request_timeout)
            status_code = getattr(res, "status_code", None)
            is_429 = str(status_code) == "429"
            response_body = getattr(res, "text", "")
            if is_429 and is_free_model(current_model):
                transition = request_budget.record_rate_limit(
                    model_name=current_model,
                    status_code=status_code,
                    body=response_body,
                    headers=getattr(res, "headers", None),
                )
                _log_rate_limit_transition(transition, request_budget)
                raise OpenRouterRequestBlocked(
                    "OpenRouter rate limit blocked further free-model requests."
                )
            res.raise_for_status()
            if isinstance(status_code, int) and status_code >= 400:
                raise _FailureSignal("http_error", status_code)

            try:
                result_json = res.json()
            except (requests.exceptions.JSONDecodeError, json.JSONDecodeError, ValueError):
                raise _FailureSignal("invalid_json", status_code)
            if raise_on_failure:
                log_event("ai_response_metadata", **_response_diagnostics(result_json, current_model, max_tokens))
            if not isinstance(result_json, dict):
                raise _FailureSignal("schema_error", status_code, "invalid_envelope")
            if "error" in result_json:
                error_value = result_json["error"]
                error_code = (
                    error_value.get("code")
                    if isinstance(error_value, dict)
                    else None
                )
                if str(error_code) == "429" and is_free_model(current_model):
                    transition = request_budget.record_rate_limit(
                        model_name=current_model,
                        status_code=429,
                        body=response_body or error_value,
                        headers=getattr(res, "headers", None),
                    )
                    _log_rate_limit_transition(transition, request_budget)
                    raise OpenRouterRequestBlocked(
                        "OpenRouter rate limit blocked further free-model requests."
                    )
                safe_code = error_code if isinstance(error_code, int) else None
                raise _FailureSignal("http_error", safe_code)

            return _content_response(result_json, status_code)

        except OpenRouterRequestBlocked:
            _log_persisted_block(request_budget)
            raise
        except OpenRouterBudgetError:
            raise

        except _FailureSignal as failure:
            if raise_on_failure and failure.detail is not None:
                log_event("ai_response_failure", level=30, reason=failure.reason, detail=failure.detail)
            if retry_or_raise(failure.reason, failure.status_code, attempt):
                continue

        except requests.exceptions.JSONDecodeError:
            if retry_or_raise("invalid_json", status_code, attempt):
                continue

        except requests.exceptions.Timeout:
            if retry_or_raise("timeout", status_code, attempt):
                continue

        except requests.exceptions.HTTPError as error:
            error_status = getattr(getattr(error, "response", None), "status_code", None)
            if str(error_status) == "429" and is_free_model(current_model):
                transition = request_budget.record_rate_limit(
                    model_name=current_model,
                    status_code=429,
                    body=getattr(getattr(error, "response", None), "text", ""),
                    headers=getattr(getattr(error, "response", None), "headers", None),
                )
                _log_rate_limit_transition(transition, request_budget)
                raise OpenRouterRequestBlocked(
                    "OpenRouter rate limit blocked further free-model requests."
                )
            if retry_or_raise("http_error", error_status, attempt):
                continue

        except requests.exceptions.ConnectionError:
            if retry_or_raise("network_error", status_code, attempt):
                continue

        except requests.exceptions.RequestException as error:
            error_status = getattr(getattr(error, "response", None), "status_code", None)
            if str(error_status) == "429" and is_free_model(current_model):
                transition = request_budget.record_rate_limit(
                    model_name=current_model,
                    status_code=429,
                    body=getattr(getattr(error, "response", None), "text", ""),
                    headers=getattr(getattr(error, "response", None), "headers", None),
                )
                _log_rate_limit_transition(transition, request_budget)
                raise OpenRouterRequestBlocked(
                    "OpenRouter rate limit blocked further free-model requests."
                )
            reason = "http_error" if isinstance(error_status, int) and error_status >= 400 else "network_error"
            if retry_or_raise(reason, error_status, attempt):
                continue

        except Exception:
            reason = "http_error" if isinstance(status_code, int) and status_code >= 400 else "unexpected_error"
            if retry_or_raise(reason, status_code, attempt):
                continue

    if current_context() is None:
        log_event("ai_failed", level=40, status="failed", reason=last_failure[0], status_code=last_failure[1])
    if raise_on_failure:
        raise AIRequestError(*last_failure)
    return None
