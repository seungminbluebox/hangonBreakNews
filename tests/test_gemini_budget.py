from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch

from gemini_budget import BudgetBlocked, InputTooLarge
from gnews_tracker import _build_generator, TrackerState
from llm_helper import AIRequestError
from news_pipeline import run_two_stage_pipeline

ENV = {"BREAKING_LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "synthetic",
       "SUPABASE_KEY": "sb_secret_example", "SUPABASE_URL": "https://mock.invalid"}
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)
UUID = "00000000-0000-0000-0000-000000000001"


def article(index):
    return dict(raw_title=f"Central bank considers new policy {index}", raw_description="Policy",
                raw_content="Markets are monitoring new policy.", published_at=NOW.isoformat(),
                provider_article_id=str(index), original_url=f"https://example.com/{index}")


def ok(payload):
    return Mock(status_code=200, json=Mock(return_value=payload))


class DirectBudgetTests(unittest.TestCase):
    @patch("gemini_budget.requests.post")
    def test_order_and_charge_includes_thinking(self, post):
        post.side_effect = [
            ok({"totalTokens": 820}), ok(UUID),
            ok({"modelVersion": "gemini-3.5-flash-lite", "usageMetadata": {"promptTokenCount": 820, "totalTokenCount": 880,
                                  "candidatesTokenCount": 45, "thoughtsTokenCount": 15},
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "[]"}]}}]}),
            ok(True)]
        result = _build_generator(ENV)("text", stage="headline", urgent=True)
        self.assertEqual(result.text, "[]")
        count, reserve, generate, settle = post.call_args_list
        self.assertTrue(count.args[0].endswith(":countTokens"))
        self.assertTrue(reserve.args[0].endswith("reserve_gemini_budget_v1"))
        self.assertTrue(generate.args[0].endswith(":generateContent"))
        self.assertTrue(settle.args[0].endswith("settle_gemini_budget_v1"))
        self.assertTrue(reserve.kwargs["json"]["p_urgent"])
        self.assertEqual(reserve.kwargs["json"]["p_input_tokens"], 1000)
        self.assertEqual(generate.kwargs["json"]["generationConfig"]["maxOutputTokens"], 180)
        self.assertEqual(count.kwargs["json"]["contents"], generate.kwargs["json"]["contents"])
        self.assertEqual(settle.kwargs["json"]["p_output_tokens"], 60)
        self.assertNotIn("Authorization", reserve.kwargs["headers"])
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in post.call_args_list))

    @patch("gemini_budget.requests.post")
    def test_no_generation_without_budget(self, post):
        post.side_effect = [ok({"totalTokens": 10}), Mock(status_code=403)]
        with self.assertRaises(BudgetBlocked):
            _build_generator(ENV)("text")
        self.assertEqual(post.call_count, 2)

    @patch("gemini_budget.requests.post")
    def test_no_retry_for_authentication_or_missing_usage(self, post):
        for result, expected in [(Mock(status_code=403, headers={}), AIRequestError), (ok({}), BudgetBlocked)]:
            post.reset_mock()
            post.side_effect = [ok({"totalTokens": 10}), ok(UUID), result]
            with self.assertRaises(expected):
                _build_generator(ENV)("text")
            self.assertEqual(post.call_count, 3)

    @patch("llm_helper.time.sleep")
    @patch("gemini_budget.requests.post")
    def test_truncated_output_charged_once_per_attempt_and_never_published(self, post, sleep):
        def truncated(model):
            return ok({"modelVersion": model,
                       "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 110,
                                         "candidatesTokenCount": 100},
                       "candidates": [{"finishReason": "MAX_TOKENS",
                                       "content": {"parts": [{"text": "[]"}]}}]})
        post.side_effect = [ok({"totalTokens": 10}), ok(UUID), truncated("gemini-3.5-flash-lite"), ok(True),
                            ok({"totalTokens": 10}), ok(UUID), truncated("gemini-3.1-flash-lite"), ok(True)]
        result = run_two_stage_pipeline([article(1)], _build_generator(ENV))
        self.assertEqual(post.call_count, 8)
        self.assertFalse(result.selected or result.evaluated_urls)
        self.assertEqual(result.unevaluated_urls, {article(1)["original_url"]})
        sleep.assert_called_once_with(15)

    @patch("gemini_budget.generate", side_effect=[InputTooLarge(), "[]", "[]"])
    def test_split_before_generation_and_urgent_first(self, generate):
        result = run_two_stage_pipeline([article(1), article(2)], _build_generator(ENV))
        self.assertEqual(len(result.evaluated_urls), 2)
        self.assertEqual(generate.call_count, 3)
        self.assertTrue(all(c.kwargs["attempt"] == 1 for c in generate.call_args_list))

    def test_typed_selection_avoids_ambiguous_combined_codes(self):
        from news_pipeline import _selection_codes, _selection_schema
        articles = [article(1), article(2)]
        schema = _selection_schema(2)
        self.assertEqual(schema["items"]["prefixItems"][3]["enum"], ["breaking", "new", "official", "update"])
        for bad in (["0:9imb"], ["0:9:m:o:m"], ["0:8,c,n,m"], [[0,9,"indicator","m","scale"]],
                    [[True,9,"market","new","impact"]], [[2,8,"corporate","official","scale"]]):
            with self.assertRaises(ValueError):
                _selection_codes(bad, articles)
        rows = _selection_codes([[0,9,"indicator","official","impact"], [1,8,"corporate","new","scale"]], articles)
        self.assertEqual([r["news_type"] for r in rows], ["official_announcement", "new_development"])
        self.assertEqual([r["source_ref"] for r in rows], ["1", "2"])

    @patch("gemini_budget.requests.post")
    def test_unknown_model_or_contradictory_usage_preserves_reservation(self, post):
        for model, visible, total in (("unknown", 11, 24), ("gemini-3.5-flash-lite", 11, 21),
                                      ("gemini-3.5-flash-lite", 0, 13)):
            post.reset_mock()
            post.side_effect = [ok({"totalTokens": 10}), ok(UUID), ok({
                "modelVersion": model, "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": total,
                                                          "candidatesTokenCount": visible, "thoughtsTokenCount": 3},
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "[]"}]}}],
            })]
            with self.assertRaises(BudgetBlocked):
                _build_generator(ENV)("text")
            self.assertEqual(post.call_count, 3)

    @patch("gemini_budget.generate")
    def test_unsent_headline_reuses_selection_only_for_unchanged_evidence(self, generate):
        for blocked in ([BudgetBlocked("ledger_denied")], [InputTooLarge()] * 3):
            generate.reset_mock()
            generate.side_effect = ['[[0,8,"indicator","new","impact"]]', *blocked, "[]", "[]"]
            state = TrackerState()
            item = article(1)
            result = run_two_stage_pipeline([item], _build_generator(ENV), pending_selections=state.pending_selections)
            self.assertIn(item["original_url"], result.unevaluated_urls)
            run_two_stage_pipeline([item], _build_generator(ENV), pending_selections=state.pending_selections)
            self.assertEqual(generate.call_args.kwargs["stage"], "headline")
            item["raw_content"] = "Revised text"
            run_two_stage_pipeline([item], _build_generator(ENV), pending_selections=state.pending_selections)
            self.assertEqual(generate.call_args.kwargs["stage"], "select")
            state.complete(item["original_url"])
            self.assertFalse(state.pending_selections)

    @patch("gemini_budget.generate")
    def test_rejections_and_duplicate_events_are_final_until_evidence_changes(self, generate):
        first, duplicate = article(1), article(2)
        duplicate["raw_title"] = first["raw_title"]
        generate.side_effect = ['[[0,8,"indicator","new","impact"],[1,7,"indicator","new","scale"]]', '[]']
        result = run_two_stage_pipeline([first, duplicate], _build_generator(ENV))
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result.quality_failed, 1)
        self.assertEqual(result.evaluated_urls, {first["original_url"], duplicate["original_url"]})
        self.assertFalse(result.unevaluated_urls or result.selected)

    def test_ordinary_batches_include_intervening_ticks_while_urgent_is_immediate(self):
        state = TrackerState()
        self.assertFalse(state.enqueue([article(1)], NOW))
        urgent = {**article(0), "raw_title": "Fed cuts rates"}
        self.assertEqual(set(state.enqueue([article(2), urgent], NOW + timedelta(minutes=5))),
                         {urgent["original_url"]})
        state.complete(urgent["original_url"])
        group = state.enqueue([article(3)], NOW + timedelta(minutes=10))
        self.assertEqual(set(group), {article(i)["original_url"] for i in (1, 2, 3)})

    def test_queue_expires_and_rechecks_changed_evidence(self):
        state = TrackerState()
        item = article(1)
        url = item["original_url"]
        self.assertFalse(state.enqueue([item], NOW))
        self.assertIn(url, state.enqueue([], NOW + timedelta(minutes=10)))
        state.reject(url, NOW)
        self.assertFalse(state.enqueue([item], NOW))
        self.assertIn(url, state.enqueue([{**item, "raw_content": "new evidence"}], NOW))
        urgent = {**article(2), "raw_title": "Fed cuts rates"}
        self.assertIn(urgent["original_url"], state.enqueue([urgent], NOW))
        state.reject(url, NOW)
        self.assertFalse(state.enqueue([item], NOW + timedelta(days=1)))
        self.assertNotIn(url, state.rejected)
