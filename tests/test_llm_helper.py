import os
import tempfile
import unittest
import requests
from unittest.mock import Mock, patch

from llm_helper import AIRequestError, safe_generate_content
from openrouter_budget import OpenRouterRequestBlocked
from openrouter_budget import OpenRouterBudget


class LlmHelperTests(unittest.TestCase):
    @patch("llm_helper.requests.post")
    def test_supports_model_override_and_structured_response_format(self, post):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "choices": [{"message": {"content": "[]"}}]
        }
        post.return_value = response
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "news_selection",
                "strict": True,
                "schema": {"type": "array", "items": {"type": "object"}},
            },
        }

        with tempfile.TemporaryDirectory() as directory:
            request_budget = OpenRouterBudget(
                path=os.path.join(directory, "budget.sqlite3"),
                limit=900,
            )
            with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
                result = safe_generate_content(
                    "select news",
                    max_retries=1,
                    model_name="google/gemma-test:free",
                    backup_model_name="nvidia/backup-test:free",
                    response_format=response_format,
                    provider_preferences={
                        "require_parameters": True,
                        "allow_fallbacks": True,
                    },
                    request_timeout=30,
                    request_budget=request_budget,
                )

        self.assertEqual(result.text, "[]")
        request = post.call_args
        self.assertEqual(request.kwargs["timeout"], 30)
        self.assertEqual(request.kwargs["json"]["model"], "google/gemma-test:free")
        self.assertEqual(request.kwargs["json"]["response_format"], response_format)
        self.assertEqual(
            request.kwargs["json"]["provider"],
            {"require_parameters": True, "allow_fallbacks": True},
        )
        self.assertNotIn("test-key", request.kwargs["json"])

    @patch("llm_helper.requests.post")
    def test_reserves_each_free_http_attempt(self, post):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"choices": [{"message": {"content": "[]"}}]}
        post.return_value = response
        budget = Mock()

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            safe_generate_content("select news", max_retries=2, request_budget=budget)

        budget.reserve.assert_called_once_with("openrouter/free")

    @patch("llm_helper.requests.post")
    def test_daily_429_stops_retry_and_persists_breaker(self, post):
        response = Mock(status_code=429, text='{"error":"free-models-per-day"}')
        response.headers = {}
        response.raise_for_status.side_effect = Exception("429")
        post.return_value = response
        budget = Mock()

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            with self.assertRaises(OpenRouterRequestBlocked):
                safe_generate_content("select news", max_retries=3, request_budget=budget)

        post.assert_called_once()
        budget.record_rate_limit.assert_called_once()

    @patch("llm_helper.time.sleep")
    @patch("llm_helper.requests.post")
    def test_paid_model_429_retries_without_free_breaker(self, post, sleep):
        response = Mock(status_code=429, text="rate limited", headers={})
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        post.return_value = response
        budget = Mock()

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            result = safe_generate_content(
                "select news",
                max_retries=2,
                model_name="google/gemini-2.5-flash",
                backup_model_name="google/gemini-2.5-flash",
                request_budget=budget,
            )

        self.assertIsNone(result)
        self.assertEqual(post.call_count, 2)
        budget.record_rate_limit.assert_not_called()

    @patch("llm_helper.time.sleep")
    @patch("llm_helper.requests.post")
    def test_gnews_opt_in_reports_fixed_failure_reasons_and_caps_retries(self, post, sleep):
        def response(*, body, status=200, finish_reason="stop"):
            item = Mock(status_code=status, text=body, headers={})
            item.raise_for_status.return_value = None
            if body == "not-json":
                item.json.side_effect = ValueError("secret-json")
            else:
                item.json.return_value = body
            item._finish_reason = finish_reason
            return item

        cases = [
            ("timeout", lambda: requests.Timeout("secret-timeout")),
            ("network_error", lambda: requests.ConnectionError("secret-network")),
            ("http_error", lambda: requests.HTTPError(response=response(body={}, status=503))),
            ("empty_response", lambda: response(body={"choices": [{"message": {"content": ""}}]})),
            ("invalid_json", lambda: response(body="not-json")),
            ("output_truncated", lambda: response(body={"choices": [{"finish_reason": "length", "message": {"content": "[]"}}]})),
            ("schema_error", lambda: response(body={"choices": []})),
            ("unexpected_error", lambda: RuntimeError("secret-unexpected")),
        ]

        for reason, make_failure in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                item = make_failure()
                if isinstance(item, Exception):
                    post.side_effect = [item, item]
                else:
                    post.side_effect = [item, item]
                budget = OpenRouterBudget(
                    path=os.path.join(directory, "budget.sqlite3"), limit=990
                )
                with patch.dict(
                    "os.environ",
                    {"OPENROUTER_API_KEY": "test-key"},
                    clear=False,
                ):
                    with self.assertRaises(AIRequestError) as raised:
                        safe_generate_content(
                            "select news",
                            max_retries=2,
                            request_budget=budget,
                            raise_on_failure=True,
                        )
                self.assertEqual(raised.exception.reason, reason)
                self.assertEqual(post.call_count, 2)
                post.reset_mock()
                sleep.reset_mock()

    @patch("llm_helper.requests.post")
    def test_default_failure_contract_still_returns_none(self, post):
        response = Mock(status_code=200, text="", headers={})
        response.raise_for_status.return_value = None
        response.json.return_value = {"choices": [{"message": {"content": ""}}]}
        post.return_value = response
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            result = safe_generate_content(
                "select news", max_retries=1, request_budget=Mock()
            )
        self.assertIsNone(result)



class GeminiGenerateContentTests(unittest.TestCase):
    FORMAT = {"type": "json_schema", "json_schema": {"name": "news_selection", "strict": True,
                                                     "schema": {"type": "array"}}}

    @patch("llm_helper.requests.post")
    def test_sends_the_schema_to_ai_studio_and_returns_the_json_text(self, post):
        from llm_helper import GEMINI_CHAT_URL, gemini_generate_content

        post.return_value = Mock(status_code=200, json=Mock(return_value={
            "model": "gemini-3.1-flash-lite",
            "choices": [{"finish_reason": "stop", "message": {"content": "```json\n[]\n```"}}],
        }))
        result = gemini_generate_content("select news", model_name="gemini-3.1-flash-lite",
                                         api_key="gemini-test-key", response_format=self.FORMAT,
                                         request_timeout=60, max_tokens=8192)

        self.assertEqual(result.text, "[]")
        self.assertEqual(post.call_args.args[0], GEMINI_CHAT_URL)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], "gemini-3.1-flash-lite")
        self.assertEqual(body["response_format"], self.FORMAT)
        self.assertEqual(body["max_tokens"], 8192)
        self.assertNotIn("provider", body)
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer gemini-test-key")
        self.assertNotIn("gemini-test-key", str(body))

    @patch("llm_helper.requests.post")
    def test_quota_errors_timeouts_and_truncation_raise_typed_failures(self, post):
        from llm_helper import gemini_generate_content

        cases = (
            (Mock(status_code=429), ("http_error", 429)),
            (requests.exceptions.Timeout(), ("timeout", None)),
            (Mock(status_code=200, json=Mock(return_value={
                "choices": [{"finish_reason": "length", "message": {"content": "[{"}}]})),
             ("output_truncated", 200)),
            (Mock(status_code=200, json=Mock(return_value={
                "error": {"code": 503, "message": "secret-upstream-detail"}})),
             ("http_error", 503)),
        )
        for outcome, expected in cases:
            with self.subTest(expected=expected):
                post.reset_mock(side_effect=True, return_value=True)
                if isinstance(outcome, Exception):
                    post.side_effect = outcome
                else:
                    post.return_value = outcome
                with self.assertRaises(AIRequestError) as raised:
                    gemini_generate_content("select news", model_name="gemini-3.1-flash-lite",
                                            api_key="gemini-test-key")
                self.assertEqual((raised.exception.reason, raised.exception.status_code), expected)


class BreakingLlmProviderToggleTests(unittest.TestCase):
    def test_resolve_provider_defaults_to_auto_and_rejects_unknown_values(self):
        from llm_helper import resolve_llm_provider, resolve_llm_route

        self.assertEqual(resolve_llm_provider({}), "auto")
        self.assertEqual(resolve_llm_provider({"BREAKING_LLM_PROVIDER": ""}), "auto")
        self.assertEqual(resolve_llm_provider({"BREAKING_LLM_PROVIDER": "   "}), "auto")
        self.assertEqual(resolve_llm_provider({"BREAKING_LLM_PROVIDER": "AUTO"}), "auto")
        self.assertEqual(resolve_llm_provider({"BREAKING_LLM_PROVIDER": " OpenRouter "}), "openrouter")
        self.assertEqual(resolve_llm_provider({"BREAKING_LLM_PROVIDER": "GEMINI"}), "gemini")

        for invalid in ("anthropic", "openai", "gemini-paid", "true", "invalid"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "BREAKING_LLM_PROVIDER"):
                    resolve_llm_provider({"BREAKING_LLM_PROVIDER": invalid})
                with self.assertRaisesRegex(ValueError, "BREAKING_LLM_PROVIDER"):
                    resolve_llm_route({"BREAKING_LLM_PROVIDER": invalid})

    def test_auto_route_preserves_1b1f883_and_does_not_enable_paid_gemini_key_implicitly(self):
        from llm_helper import resolve_llm_route

        # Paid GEMINI_API_KEY alone does NOT switch auto mode to paid Gemini.
        route_paid_only = resolve_llm_route({"GEMINI_API_KEY": "paid-secret"})
        self.assertEqual(route_paid_only.provider, "auto")
        self.assertIsNone(route_paid_only.gemini_api_key)
        self.assertEqual(route_paid_only.gemini_models, ())
        self.assertTrue(route_paid_only.use_openrouter_fallback)

        # GNEWS_GEMINI_API_KEY keeps exact 1b1f883 model order + OpenRouter fallback.
        route_free = resolve_llm_route({"GNEWS_GEMINI_API_KEY": "free-secret"})
        self.assertEqual(route_free.provider, "auto")
        self.assertEqual(route_free.gemini_api_key, "free-secret")
        self.assertEqual(
            route_free.gemini_models,
            ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"),
        )
        self.assertTrue(route_free.use_openrouter_fallback)
        self.assertNotIn("free-secret", repr(route_free))

    def test_gemini_route_prefers_gemini_api_key_with_gnews_fallback_and_model_overrides(self):
        from llm_helper import resolve_llm_route

        route_both = resolve_llm_route({
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "GNEWS_GEMINI_API_KEY": "free-gemini-secret",
        })
        self.assertEqual(route_both.provider, "gemini")
        self.assertEqual(route_both.gemini_api_key, "paid-gemini-secret")
        self.assertEqual(
            route_both.gemini_models,
            ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
        )
        self.assertFalse(route_both.use_openrouter_fallback)
        self.assertNotIn("paid-gemini-secret", repr(route_both))

        route_fallback_key = resolve_llm_route({
            "BREAKING_LLM_PROVIDER": "gemini",
            "GNEWS_GEMINI_API_KEY": "free-gemini-secret",
            "GEMINI_MODEL_BREAKING_NEWS": "gemini-3.5-flash-lite-custom",
            "GEMINI_BACKUP_MODEL_BREAKING_NEWS": "gemini-3.1-flash-lite-custom",
        })
        self.assertEqual(route_fallback_key.gemini_api_key, "free-gemini-secret")
        self.assertEqual(
            route_fallback_key.gemini_models,
            ("gemini-3.5-flash-lite-custom", "gemini-3.1-flash-lite-custom"),
        )

    @patch("llm_helper.requests.post")
    def test_safe_generate_content_gemini_mode_calls_gemini_and_bypasses_openrouter_budget(self, post):
        from llm_helper import GEMINI_CHAT_URL

        post.return_value = Mock(status_code=200, json=Mock(return_value={
            "model": "gemini-3.5-flash-lite",
            "choices": [{"finish_reason": "stop", "message": {"content": '[{"ok": true}]'}}],
        }))
        budget = Mock()
        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "OPENROUTER_API_KEY": "openrouter-unused-secret",
        }
        with patch.dict(os.environ, env, clear=True):
            result = safe_generate_content("select news", max_retries=2, request_budget=budget)

        self.assertEqual(result.text, '[{"ok": true}]')
        self.assertEqual(post.call_args.args[0], GEMINI_CHAT_URL)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gemini-3.5-flash-lite")
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer paid-gemini-secret",
        )
        budget.reserve.assert_not_called()
        budget.record_rate_limit.assert_not_called()

    @patch("llm_helper.time.sleep")
    @patch("llm_helper.requests.post")
    def test_safe_generate_content_gemini_mode_retries_backup_model_and_falls_back_key(self, post, sleep):
        from llm_helper import GEMINI_CHAT_URL

        post.side_effect = [
            Mock(status_code=503),
            Mock(status_code=200, json=Mock(return_value={
                "model": "gemini-3.1-flash-lite",
                "choices": [{"finish_reason": "stop", "message": {"content": "[]"}}],
            })),
        ]
        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GNEWS_GEMINI_API_KEY": "gnews-gemini-secret",
        }
        with patch.dict(os.environ, env, clear=True):
            result = safe_generate_content("select news", max_retries=2)

        self.assertEqual(result.text, "[]")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].args[0], GEMINI_CHAT_URL)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["model"], "gemini-3.5-flash-lite")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["model"], "gemini-3.1-flash-lite")
        self.assertEqual(
            post.call_args_list[0].kwargs["headers"]["Authorization"],
            "Bearer gnews-gemini-secret",
        )
        sleep.assert_called_once()

    @patch("llm_helper.requests.post")
    def test_safe_generate_content_gemini_mode_custom_model_env_and_failure_contract(self, post):
        post.return_value = Mock(status_code=429)
        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "GEMINI_MODEL_BREAKING_NEWS": "gemini-3.5-custom",
            "GEMINI_BACKUP_MODEL_BREAKING_NEWS": "gemini-3.1-custom",
        }
        with patch.dict(os.environ, env, clear=True):
            result = safe_generate_content("select news", max_retries=1)
        self.assertIsNone(result)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gemini-3.5-custom")

        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AIRequestError) as raised:
                safe_generate_content("select news", max_retries=1, raise_on_failure=True)
        self.assertEqual((raised.exception.reason, raised.exception.status_code), ("http_error", 429))

    @patch("llm_helper.requests.post")
    def test_safe_generate_content_openrouter_mode_ignores_gemini_keys_and_uses_budget(self, post):
        response = Mock(status_code=200, headers={})
        response.raise_for_status.return_value = None
        response.json.return_value = {"choices": [{"message": {"content": "[]"}}]}
        post.return_value = response
        budget = Mock()
        env = {
            "BREAKING_LLM_PROVIDER": "openrouter",
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "GNEWS_GEMINI_API_KEY": "free-gemini-secret",
        }
        with patch.dict(os.environ, env, clear=True):
            result = safe_generate_content("select news", max_retries=1, request_budget=budget)

        self.assertEqual(result.text, "[]")
        self.assertEqual(post.call_args.args[0], "https://openrouter.ai/api/v1/chat/completions")
        budget.reserve.assert_called_once_with("openrouter/free")

    def test_safe_generate_content_fails_closed_on_unknown_provider_or_missing_gemini_key(self):
        with patch.dict(os.environ, {"BREAKING_LLM_PROVIDER": "bogus"}, clear=True):
            with self.assertRaisesRegex(ValueError, "BREAKING_LLM_PROVIDER"):
                safe_generate_content("select news", max_retries=1)
        with patch.dict(os.environ, {"BREAKING_LLM_PROVIDER": "gemini"}, clear=True):
            with self.assertRaisesRegex(ValueError, "GEMINI_API_KEY"):
                safe_generate_content("select news", max_retries=1)

    @patch("llm_helper.requests.post")
    def test_gemini_diagnostics_never_leak_api_keys_or_prompt(self, post):
        secret_key = "AIzaSySyntheticPrivateSecretKey999"
        post.return_value = Mock(status_code=200, json=Mock(return_value={
            "model": f"models/gemini-3.5-flash-lite",
            "choices": [{"finish_reason": "stop", "message": {"content": "[]"}}],
            "usage": {"completion_tokens": 12},
        }))
        with patch.dict(
            os.environ,
            {"BREAKING_LLM_PROVIDER": "gemini", "GEMINI_API_KEY": secret_key},
            clear=True,
        ), self.assertLogs("hangon.cycle", level="INFO") as captured:
            safe_generate_content("PRIVATE_PROMPT_TEXT", max_retries=1)

        logs = "\n".join(captured.output)
        self.assertIn("requested_model=google/gemini-3.5-flash-lite", logs)
        self.assertIn("response_model=google/gemini-3.5-flash-lite", logs)
        self.assertNotIn(secret_key, logs)
        self.assertNotIn("PRIVATE_PROMPT_TEXT", logs)


if __name__ == "__main__":
    unittest.main()
