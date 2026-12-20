from datetime import datetime, timezone
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from gnews_adapter import ScheduledHeadlineCollector
from gnews_tracker import (
    TrackerState,
    _build_generator,
    main,
    run_dry_run,
    run_production,
    run_simple_cycle,
)


class GNewsDryRunTests(unittest.TestCase):
    def test_default_preview_uses_one_current_fetch_pipeline_and_never_outputs_body(self):
        from news_pipeline import PipelineResult
        outputs = []
        with patch("gnews_tracker._filter_pipeline_candidates", return_value=([{"id": "candidate"}], set())), patch(
            "gnews_tracker.run_two_stage_pipeline", return_value=PipelineResult()
        ) as pipeline:
            run_dry_run(
                "test-key", Mock(), client_factory=Mock(), collector=Mock(return_value=[]),
                output=outputs.append,
            )
        pipeline.assert_called_once()
        self.assertEqual(json.loads(outputs[-1]), [])
    def test_stage_generator_passes_stage_schema_and_token_budget(self):
        with patch("llm_helper.safe_generate_content") as safe_generate_content:
            generator = _build_generator(
                {
                    "GNEWS_AI_MODEL_NAME": "openrouter/free",
                    "GNEWS_AI_BACKUP_MODEL": "google/gemma-test:free",
                    "GNEWS_SELECTION_MAX_TOKENS": "8192",
                    "GNEWS_SUMMARY_MAX_TOKENS": "4096",
                }
            )
            generator("selection", stage="selection")
            generator("summary", stage="summary")

        self.assertEqual(safe_generate_content.call_count, 2)
        selection_call, summary_call = safe_generate_content.call_args_list
        self.assertEqual(selection_call.kwargs["max_retries"], 1)
        self.assertEqual(selection_call.kwargs["max_tokens"], 8192)
        self.assertEqual(
            selection_call.kwargs["response_format"]["json_schema"]["name"],
            "news_selection_shortlist",
        )
        self.assertEqual(summary_call.kwargs["max_tokens"], 4096)
        self.assertEqual(
            summary_call.kwargs["response_format"]["json_schema"]["name"],
            "news_headlines",
        )

    def test_stage_generator_rejects_paid_models_and_invalid_token_budget(self):
        with self.assertRaises(ValueError):
            _build_generator({"GNEWS_AI_MODEL_NAME": "google/gemini-2.5-flash"})
        with self.assertRaises(ValueError):
            _build_generator({"GNEWS_SELECTION_MAX_TOKENS": "0"})

    def test_prints_safe_preview_without_exposing_api_key(self):
        fetched_at = datetime(2026, 8, 3, 2, 0, tzinfo=timezone.utc)
        article = {
            "provider": "gnews",
            "provider_article_id": "us-article-1",
            "source_id": "example.com",
            "source_name": "Example News",
            "source_tier": "unrated",
            "source_url": "https://example.com",
            "source_country": "us",
            "original_url": "https://example.com/economy/story",
            "published_at": "2026-08-03T01:00:00+00:00",
            "updated_at": None,
            "fetched_at": "2026-08-03T02:00:00+00:00",
            "original_timezone": "UTC",
            "original_language": "en",
            "market_scope": "us",
            "raw_title": "US economic headline — market update",
            "raw_description": "A short description of the economic event.",
            "raw_content": "A longer article body supplied by the API.",
            "normalized_title": None,
            "normalized_content": None,
            "image_url": None,
        }
        selected_article = {
            **article,
            "normalized_title": "미국 경제 새 소식 📊",
            "normalized_content": "새롭게 확인된 경제 사실을 발표했다.",
            "importance_score": 6,
            "category": "indicator",
            "news_type": "official_announcement",
            "selection_reason": "새로운 경제 수치가 공식 발표됨",
        }
        client = object()
        generator = Mock()
        client_factory = Mock(return_value=client)
        collector = Mock(return_value=[article])
        selector = Mock(return_value=[selected_article])
        sleeper = Mock()
        outputs = []

        articles = run_dry_run(
            "private-test-key",
            generator,
            client_factory=client_factory,
            collector=collector,
            selector=selector,
            clock=lambda: fetched_at,
            sleeper=sleeper,
            output=outputs.append,
        )

        self.assertEqual(articles, [selected_article])
        client_factory.assert_called_once_with(api_key="private-test-key")
        collector.assert_called_once_with(
            client,
            fetched_at=fetched_at,
            sleeper=sleeper,
        )
        selector.assert_called_once_with([article], generator)
        self.assertEqual(
            json.loads(outputs[-1]),
            [
                {
                    "market_scope": "us",
                    "source_name": "Example News",
                    "published_at": "2026-08-03T01:00:00+00:00",
                    "title": "미국 경제 새 소식 📊",
                    "importance_score": 6,
                    "category": "indicator",
                    "news_type": "official_announcement",
                    "selection_reason": "새로운 경제 수치가 공식 발표됨",
                    "raw_title": "US economic headline — market update",
                    "original_url": "https://example.com/economy/story",
                }
            ],
        )
        self.assertIn("fetching", outputs[0])
        self.assertIn("fetched=1", outputs[1])
        self.assertIn("미국 경제 새 소식", outputs[-1])
        all_output = "\n".join(outputs)
        self.assertNotIn("private-test-key", all_output)
        self.assertNotIn(article["raw_content"], all_output)
        outputs[-1].encode("utf-8")

    def test_dry_run_keeps_later_batch_results_when_one_ai_batch_fails(self):
        base_article = {
            "provider": "gnews",
            "source_id": "example.com",
            "source_name": "Example News",
            "source_tier": "unrated",
            "source_url": "https://example.com",
            "source_country": "us",
            "published_at": "2026-08-03T01:00:00+00:00",
            "updated_at": None,
            "fetched_at": "2026-08-03T02:00:00+00:00",
            "original_timezone": "UTC",
            "original_language": "en",
            "market_scope": "us",
            "raw_description": "A new economic development.",
            "raw_content": "The source article content.",
            "normalized_title": None,
            "normalized_content": None,
            "image_url": None,
        }
        collected = [
            {
                **base_article,
                "provider_article_id": f"article-{index}",
                "original_url": f"https://example.com/article-{index}",
                "raw_title": f"Economic headline {index}",
            }
            for index in range(11)
        ]
        selected_article = {
            **collected[10],
            "normalized_title": "경제 정책 발표",
            "normalized_content": "새로운 경제 정책이 발표됐습니다.",
            "importance_score": 8,
            "category": "indicator",
            "news_type": "official_announcement",
            "selection_reason": "새 정책이 공식 발표됨",
        }
        selector = Mock(
            side_effect=[
                ValueError("unsafe first batch"),
                [selected_article],
            ]
        )
        outputs = []

        result = run_dry_run(
            "private-test-key",
            Mock(),
            client_factory=Mock(return_value=object()),
            collector=Mock(return_value=collected),
            selector=selector,
            clock=lambda: datetime(2026, 8, 3, 2, 0, tzinfo=timezone.utc),
            sleeper=Mock(),
            output=outputs.append,
        )

        self.assertEqual(result, [selected_article])
        self.assertEqual(selector.call_count, 2)
        self.assertEqual(len(selector.call_args_list[0].args[0]), 10)
        self.assertEqual(len(selector.call_args_list[1].args[0]), 1)
        self.assertIn("batch 1/2 failed", "\n".join(outputs))
        self.assertEqual(json.loads(outputs[-1])[0]["title"], "경제 정책 발표")

    def test_main_reuses_openrouter_generator_and_runs_once(self):
        generator = Mock()
        selected = [{"provider_article_id": "article-1"}]
        runner = Mock(return_value=selected)
        environment = {
            "GNEWS_API_KEY": "gnews-test-key",
            "OPENROUTER_API_KEY": "openrouter-test-key",
        }

        result = main(
            environment=environment,
            generator=generator,
            runner=runner,
        )

        self.assertEqual(result, selected)
        runner.assert_called_once_with("gnews-test-key", generator)

    def test_main_stops_before_network_calls_when_a_required_key_is_missing(self):
        for environment, missing_name in (
            ({"OPENROUTER_API_KEY": "openrouter-key"}, "GNEWS_API_KEY"),
            ({"GNEWS_API_KEY": "gnews-key"}, "OPENROUTER_API_KEY"),
        ):
            with self.subTest(missing_name=missing_name):
                with self.assertRaisesRegex(SystemExit, missing_name):
                    main(
                        environment=environment,
                        generator=Mock(),
                        runner=Mock(),
                    )

    def test_main_uses_free_auto_router_with_structured_output_by_default(self):
        runner = Mock(return_value=[])
        environment = {
            "GNEWS_API_KEY": "gnews-test-key",
            "OPENROUTER_API_KEY": "openrouter-test-key",
        }

        with patch("llm_helper.safe_generate_content") as safe_generate_content:
            main(environment=environment, runner=runner)

        generator = runner.call_args.args[1]
        self.assertIs(generator.func, safe_generate_content)
        self.assertEqual(generator.keywords["max_retries"], 1)
        self.assertEqual(generator.keywords["request_timeout"], 60)
        self.assertEqual(
            generator.keywords["model_name"],
            "openrouter/free",
        )
        self.assertEqual(
            generator.keywords["backup_model_name"],
            "openrouter/free",
        )
        self.assertEqual(
            generator.keywords["response_format"]["type"],
            "json_schema",
        )
        self.assertEqual(
            generator.keywords["provider_preferences"],
            {"require_parameters": True, "allow_fallbacks": True},
        )

    def test_main_runs_production_by_default_with_existing_database_config(self):
        production_runner = Mock(return_value="stopped")
        generator = Mock()
        environment = {
            "GNEWS_API_KEY": "gnews-test-key",
            "OPENROUTER_API_KEY": "openrouter-test-key",
            "SUPABASE_URL": "https://database.example",
            "SUPABASE_KEY": "supabase-test-key",
        }

        result = main(
            environment=environment,
            generator=generator,
            production_runner=production_runner,
        )

        self.assertEqual(result, "stopped")
        production_runner.assert_called_once_with(
            "gnews-test-key",
            generator,
            environment=environment,
        )

    def test_dry_run_never_requires_database_configuration(self):
        dry_run_runner = Mock(return_value=[])
        generator = Mock()
        environment = {
            "GNEWS_API_KEY": "gnews-test-key",
            "OPENROUTER_API_KEY": "openrouter-test-key",
        }

        result = main(
            environment=environment,
            generator=generator,
            dry_run=True,
            dry_run_runner=dry_run_runner,
        )

        self.assertEqual(result, [])
        dry_run_runner.assert_called_once_with("gnews-test-key", generator)


class GNewsProductionTests(unittest.TestCase):
    def test_search_failure_with_world_results_is_partial_cycle(self):
        from cycle_logging import current_context

        world = {
            "original_url": "https://example.com/world",
            "provider_article_id": "world-1",
            "raw_title": "World event",
            "raw_description": "A concrete event.",
            "raw_content": "A concrete event.",
            "source_id": "example.com",
        }

        def collector(client, *, fetched_at, sleeper):
            current_context().increment("fetch_failures")
            return [world]

        repository = Mock()
        repository.existing_urls.return_value = set()
        repository.recent_news.return_value = []
        outputs = []
        pipeline_result = SimpleNamespace(
            selected=[], evaluated_urls=set(), cut_urls=set(), quality_failed=0
        )
        with patch("gnews_tracker.run_two_stage_pipeline", return_value=pipeline_result):
            stats = run_simple_cycle(
                Mock(),
                Mock(),
                repository,
                Mock(),
                TrackerState(),
                collector=collector,
                clock=lambda: datetime(2026, 8, 3, 2, 0, tzinfo=timezone.utc),
                output=outputs.append,
            )

        self.assertEqual(stats["fetched"], 1)
        self.assertEqual(stats["fetch_failures"], 1)
        self.assertTrue(any("status=partial" in line for line in outputs))

    def test_uses_essential_plan_collection_schedule(self):
        fake_supabase = SimpleNamespace(create_client=Mock(return_value=object()))
        fake_push = SimpleNamespace(send_push_notification=Mock())
        fake_revalidate = SimpleNamespace(revalidate_path=Mock())
        environment = {
            "SUPABASE_URL": "https://database.example",
            "SUPABASE_KEY": "supabase-test-key",
        }

        with patch.dict(
            sys.modules,
            {
                "supabase": fake_supabase,
                "push_notification": fake_push,
                "revalidate": fake_revalidate,
            },
        ), patch("gnews_tracker.run_forever", return_value="stopped") as run_forever:
            result = run_production(
                "gnews-test-key",
                Mock(),
                environment=environment,
                output=Mock(),
            )

        self.assertEqual(result, "stopped")
        production_cycle = run_forever.call_args.args[0]
        self.assertIsInstance(
            production_cycle.keywords.get("collector"),
            ScheduledHeadlineCollector,
        )


class GNewsStageRouteTests(unittest.TestCase):
    ENV = {"GNEWS_GEMINI_API_KEY": "gemini-test-key"}

    def test_free_gemini_models_answer_before_the_openrouter_router(self):
        with patch("llm_helper.gemini_generate_content", return_value=SimpleNamespace(text="[]")) as gemini, patch(
            "llm_helper.safe_generate_content"
        ) as openrouter:
            result = _build_generator(self.ENV)("selection", stage="selection")

        self.assertEqual(result.text, "[]")
        gemini.assert_called_once()
        self.assertEqual(gemini.call_args.kwargs["model_name"], "gemini-3.1-flash-lite")
        self.assertEqual(gemini.call_args.kwargs["api_key"], "gemini-test-key")
        self.assertEqual(
            gemini.call_args.kwargs["response_format"]["json_schema"]["name"],
            "news_selection_shortlist",
        )
        openrouter.assert_not_called()

    def test_each_failed_gemini_model_hands_over_to_the_next_then_openrouter_free(self):
        from llm_helper import AIRequestError

        with patch("llm_helper.gemini_generate_content", side_effect=AIRequestError("http_error", 429)) as gemini, patch(
            "llm_helper.safe_generate_content", return_value=SimpleNamespace(text="[]")
        ) as openrouter:
            result = _build_generator(self.ENV)("headline", stage="headline")

        self.assertEqual(result.text, "[]")
        self.assertEqual(
            [call.kwargs["model_name"] for call in gemini.call_args_list],
            ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
        )
        openrouter.assert_called_once()
        self.assertEqual(openrouter.call_args.kwargs["model_name"], "openrouter/free")
        self.assertEqual(openrouter.call_args.kwargs["provider"], "openrouter")

    def test_without_a_gemini_key_only_the_openrouter_router_is_called(self):
        with patch("llm_helper.gemini_generate_content") as gemini, patch(
            "llm_helper.safe_generate_content", return_value=SimpleNamespace(text="[]")
        ) as openrouter:
            _build_generator({})("selection", stage="selection")

        gemini.assert_not_called()
        openrouter.assert_called_once()

    def test_provider_openrouter_strictly_ignores_all_gemini_keys(self):
        env = {
            "BREAKING_LLM_PROVIDER": "openrouter",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "GNEWS_GEMINI_API_KEY": "free-gemini-secret",
            "OPENROUTER_API_KEY": "openrouter-secret",
        }
        with patch("llm_helper.gemini_generate_content") as gemini, patch(
            "llm_helper.safe_generate_content", return_value=SimpleNamespace(text="[]")
        ) as openrouter, self.assertLogs("hangon.cycle", level="INFO") as captured:
            result = _build_generator(env)("selection", stage="selection")

        self.assertEqual(result.text, "[]")
        gemini.assert_not_called()
        openrouter.assert_called_once()
        self.assertEqual(openrouter.call_args.kwargs["provider"], "openrouter")
        logs = "\n".join(captured.output)
        self.assertIn("provider=openrouter", logs)
        self.assertNotIn("paid-gemini-secret", logs)
        self.assertNotIn("free-gemini-secret", logs)
        self.assertNotIn("openrouter-secret", logs)

    def test_provider_gemini_routes_directly_to_gemini_35_then_31_without_openrouter(self):
        from llm_helper import AIRequestError

        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
            "GNEWS_GEMINI_API_KEY": "free-gemini-secret",
        }
        with patch(
            "llm_helper.gemini_generate_content",
            side_effect=[AIRequestError("http_error", 503), SimpleNamespace(text="[]")],
        ) as gemini, patch("llm_helper.safe_generate_content") as openrouter, self.assertLogs(
            "hangon.cycle", level="INFO"
        ) as captured:
            result = _build_generator(env)("headline", stage="headline")

        self.assertEqual(result.text, "[]")
        self.assertEqual(
            [call.kwargs["model_name"] for call in gemini.call_args_list],
            ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        )
        self.assertEqual(
            [call.kwargs["api_key"] for call in gemini.call_args_list],
            ["paid-gemini-secret", "paid-gemini-secret"],
        )
        openrouter.assert_not_called()
        logs = "\n".join(captured.output)
        self.assertIn("provider=gemini", logs)
        self.assertNotIn("paid-gemini-secret", logs)
        self.assertNotIn("free-gemini-secret", logs)

    def test_provider_gemini_raises_ai_request_error_when_all_models_fail_without_openrouter_fallback(self):
        from llm_helper import AIRequestError

        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GNEWS_GEMINI_API_KEY": "fallback-gemini-secret",
            "GEMINI_MODEL_BREAKING_NEWS": "gemini-3.5-custom",
            "GEMINI_BACKUP_MODEL_BREAKING_NEWS": "gemini-3.1-custom",
        }
        with patch(
            "llm_helper.gemini_generate_content",
            side_effect=AIRequestError("timeout"),
        ) as gemini, patch("llm_helper.safe_generate_content") as openrouter:
            with self.assertRaises(AIRequestError) as raised:
                _build_generator(env)("selection", stage="selection")

        self.assertEqual(raised.exception.reason, "timeout")
        self.assertEqual(
            [call.kwargs["model_name"] for call in gemini.call_args_list],
            ["gemini-3.5-custom", "gemini-3.1-custom"],
        )
        self.assertEqual(gemini.call_args_list[0].kwargs["api_key"], "fallback-gemini-secret")
        openrouter.assert_not_called()

    def test_provider_gemini_does_not_require_openrouter_key_in_main(self):
        runner = Mock(return_value=[])
        env = {
            "GNEWS_API_KEY": "gnews-test-key",
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
        }
        with patch("llm_helper.gemini_generate_content") as gemini_generate_content:
            main(environment=env, runner=runner)

        generator = runner.call_args.args[1]
        self.assertEqual(generator.provider, "gemini")
        self.assertIs(generator.func, gemini_generate_content)
        self.assertEqual(generator.gemini_models, ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"))

    def test_provider_gemini_missing_key_and_unknown_provider_fail_closed(self):
        with self.assertRaisesRegex(SystemExit, "GEMINI_API_KEY"):
            main(
                environment={
                    "GNEWS_API_KEY": "gnews-test-key",
                    "BREAKING_LLM_PROVIDER": "gemini",
                },
                runner=Mock(),
            )
        with self.assertRaisesRegex(ValueError, "BREAKING_LLM_PROVIDER"):
            main(
                environment={
                    "GNEWS_API_KEY": "gnews-test-key",
                    "OPENROUTER_API_KEY": "openrouter-test-key",
                    "BREAKING_LLM_PROVIDER": "unknown-provider",
                },
                runner=Mock(),
            )
        with self.assertRaisesRegex(ValueError, "BREAKING_LLM_PROVIDER"):
            _build_generator({"BREAKING_LLM_PROVIDER": "unknown-provider"})

    def test_auto_mode_ignores_paid_gemini_api_key_until_toggled(self):
        with patch("llm_helper.gemini_generate_content") as gemini, patch(
            "llm_helper.safe_generate_content", return_value=SimpleNamespace(text="[]")
        ) as openrouter:
            _build_generator({"GEMINI_API_KEY": "paid-gemini-secret"})("selection", stage="selection")

        gemini.assert_not_called()
        openrouter.assert_called_once()

    def test_provider_gemini_runs_two_stage_pipeline_without_touching_openrouter_budget(self):
        from news_pipeline import run_two_stage_pipeline

        article = {
            "provider": "gnews",
            "provider_article_id": "article-0",
            "source_id": "reuters.com",
            "source_name": "Reuters",
            "original_url": "https://example.com/article-0",
            "published_at": "2026-10-11T10:00:00Z",
            "raw_title": "Federal Reserve cuts benchmark rate by 0.25%p",
            "raw_description": "The Federal Reserve cut its benchmark interest rate by 0.25%p on Wednesday.",
            "raw_content": "The Federal Reserve cut its benchmark interest rate by 0.25%p on Wednesday.",
        }
        selection_reply = json.dumps([{
            "temp_id": 0,
            "source_ref": "article-0",
            "importance_score": 9,
            "category": "indicator",
            "news_type": "official_announcement",
            "selection_reason": "미국 기준금리 인하 결정",
        }])
        headline_reply = json.dumps([{
            "temp_id": 0,
            "source_ref": "article-0",
            "title": "미 연준, 기준금리 0.25%p 인하",
            "source_excerpt": "The Federal Reserve cut its benchmark interest rate by 0.25%p on Wednesday.",
        }])
        responses = [
            Mock(status_code=200, json=Mock(return_value={
                "model": "gemini-3.5-flash-lite",
                "choices": [{"finish_reason": "stop", "message": {"content": selection_reply}}],
            })),
            Mock(status_code=200, json=Mock(return_value={
                "model": "gemini-3.5-flash-lite",
                "choices": [{"finish_reason": "stop", "message": {"content": headline_reply}}],
            })),
        ]
        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
        }
        with patch("llm_helper.requests.post", side_effect=responses) as post, patch(
            "llm_helper.OpenRouterBudget.from_environment",
            side_effect=AssertionError("OpenRouter budget must not be touched in gemini mode"),
        ):
            generator = _build_generator(env)
            result = run_two_stage_pipeline([article], generator)

        self.assertEqual(len(result.selected), 1)
        self.assertEqual(post.call_count, 2)
        self.assertTrue(
            all(
                call.kwargs["json"]["model"] == "gemini-3.5-flash-lite"
                for call in post.call_args_list
            )
        )


if __name__ == "__main__":
    unittest.main()
