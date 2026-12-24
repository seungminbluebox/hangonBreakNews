"""Bounded Gemini calls for direct/paid breaking news, using Backend's shared ledger."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from urllib.parse import urlsplit
from uuid import UUID

import requests

from cycle_logging import log_event, record_ai_call
from llm_helper import AIRequestError, DEFAULT_GEMINI_PRIMARY_MODEL, DEFAULT_GEMINI_BACKUP_MODEL

CAPS = {"select": (1200, 100), "headline": (1000, 180)}
MODELS = (DEFAULT_GEMINI_PRIMARY_MODEL, DEFAULT_GEMINI_BACKUP_MODEL)
KST = timezone(timedelta(hours=9))
API = "https://generativelanguage.googleapis.com/v1beta/models/"


class BudgetBlocked(RuntimeError):
    """A reservation, usage report or ledger response could not be confirmed."""


class AlreadyAttempted(BudgetBlocked):
    """This exact batch has already been sent."""


class InputTooLarge(ValueError):
    """The prompt needs splitting. No generation was sent."""


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


def target_id(fingerprints):
    return digest([datetime.now(KST).date().isoformat(), sorted(fingerprints)])


def _rpc(env, name, payload):
    base = (env.get("SUPABASE_URL") or "").strip().rstrip("/")
    key = (env.get("SUPABASE_SERVICE_ROLE_KEY") or env.get("SUPABASE_KEY") or "").strip()
    try:
        parsed = urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment or not key):
            raise BudgetBlocked("ledger_configuration")
        headers = {"apikey": key, "Content-Type": "application/json"}
        if not key.startswith("sb_secret_"):
            headers["Authorization"] = "Bearer " + key
        response = requests.post(base + "/rest/v1/rpc/" + name, json=payload, headers=headers,
                                 timeout=8, allow_redirects=False)
        if response.status_code != 200:
            if response.status_code == 400:
                error = response.json()
                if isinstance(error, dict) and error.get("message") == "gemini_budget_duplicate":
                    raise AlreadyAttempted("already_attempted")
            raise BudgetBlocked("ledger_denied")
        return response.json()
    except (requests.RequestException, ValueError):
        raise BudgetBlocked("ledger_unavailable") from None


def _google(model, method, data, key, timeout):
    try:
        response = requests.post(API + model + ":" + method, json=data,
                                 headers={"x-goog-api-key": key}, timeout=timeout,
                                 allow_redirects=False)
    except requests.Timeout:
        raise AIRequestError("timeout") from None
    except requests.RequestException:
        raise AIRequestError("network_error") from None
    if response.status_code != 200:
        error = AIRequestError("http_error", response.status_code)
        retry_after = response.headers.get("Retry-After") if response.headers else None
        if retry_after is not None:
            error.retry_after = int(retry_after) if str(retry_after).isdigit() else None
        raise error
    try:
        result = response.json()
    except ValueError:
        raise AIRequestError("invalid_json") from None
    if not isinstance(result, dict):
        raise AIRequestError("schema_error")
    return result


def generate(prompt, *, model, key, env, stage, target, urgent, attempt, timeout, max_tokens, schema=None):
    if stage not in CAPS or attempt not in (1, 2) or model != MODELS[attempt - 1]:
        raise BudgetBlocked("unpriced_route")
    input_limit, output_limit = CAPS[stage]
    output_limit = min(output_limit, max_tokens)
    contents = [{"role": "user", "parts": [{"text": prompt}]}]
    data = {"contents": contents, "generationConfig": {
        "maxOutputTokens": output_limit, "temperature": 0.2,
        "responseMimeType": "application/json", "thinkingConfig": {"thinkingLevel": "MINIMAL"},
    }}
    count_contents = contents
    if schema is not None:
        data["generationConfig"]["responseJsonSchema"] = schema
        # Account for the structured-output constraint before reserving a paid call.
        schema_text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        count_contents = [{"role": "user", "parts": [{"text": prompt}, {"text": schema_text}]}]
    try:
        count = _google(model, "countTokens", {"contents": count_contents}, key, 8).get("totalTokens")
    except AIRequestError:
        raise BudgetBlocked("input_unconfirmed") from None
    if type(count) is not int or count <= 0:
        raise BudgetBlocked("input_unconfirmed")
    if count + (64 if schema else 0) > input_limit:
        if attempt == 1:
            raise InputTooLarge()
        raise BudgetBlocked("backup_input_too_large")
    reservation = _rpc(env, "reserve_gemini_budget_v1", {
        "p_stage": stage, "p_target": target, "p_attempt": attempt, "p_model": model,
        "p_tier": "standard", "p_input_tokens": input_limit, "p_output_tokens": output_limit,
        "p_input_hash": digest([model, data]), "p_urgent": bool(urgent),
    })
    try:
        if not isinstance(reservation, str) or str(UUID(reservation)) != reservation:
            raise ValueError()
    except ValueError:
        raise BudgetBlocked("ledger_denied") from None
    record_ai_call()
    result = _google(model, "generateContent", data, key, timeout)
    usage = result.get("usageMetadata")
    if result.get("modelVersion") != model or not isinstance(usage, dict):
        raise BudgetBlocked("usage_unknown")
    actual_input, total = usage.get("promptTokenCount"), usage.get("totalTokenCount")
    visible, thoughts = usage.get("candidatesTokenCount"), usage.get("thoughtsTokenCount", 0)
    if (any(type(n) is not int or n < 0 for n in (actual_input, total, visible, thoughts))
            or actual_input <= 0 or visible <= 0 or total != actual_input + visible + thoughts):
        raise BudgetBlocked("usage_unknown")
    # Total includes hidden thinking tokens as well as visible output.
    actual_output = total - actual_input
    settled = _rpc(env, "settle_gemini_budget_v1", {
        "p_reservation_id": reservation, "p_input_tokens": actual_input,
        "p_output_tokens": actual_output, "p_tier": "standard",
    })
    if settled is not True or actual_input > input_limit or actual_output > output_limit:
        raise BudgetBlocked("usage_outside_reservation")
    log_event("ai_response_metadata", requested_model="google/" + model,
              response_model="google/" + model,
              prompt_tokens=actual_input, completion_tokens=actual_output, max_tokens=output_limit)
    candidates = result.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise AIRequestError("schema_error")
    answer = candidates[0]
    if answer.get("finishReason") != "STOP":
        raise AIRequestError("output_truncated" if answer.get("finishReason") == "MAX_TOKENS" else "schema_error")
    content = answer.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise AIRequestError("empty_response")
    text = "".join(p["text"] for p in parts if isinstance(p, dict) and not p.get("thought")
                   and isinstance(p.get("text"), str))
    if not text.strip():
        raise AIRequestError("empty_response")
    return text
