import ast
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


class BreakingTrackerConfigTests(unittest.TestCase):
    def test_nyt_and_al_jazeera_are_separate_rss_feeds(self):
        source_path = Path(__file__).resolve().parents[1] / "breaking_tracker.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))
        rss_feeds = next(
            ast.literal_eval(node.value)
            for node in module.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "RSS_FEEDS"
                for target in node.targets
            )
        )

        self.assertIn(
            "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
            rss_feeds,
        )
        self.assertIn(
            "https://www.aljazeera.com/xml/rss/all.xml",
            rss_feeds,
        )

    def test_breaking_tracker_imports_and_validates_shared_llm_provider_config(self):
        source_path = Path(__file__).resolve().parents[1] / "breaking_tracker.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))

        imported_from_llm_helper = set()
        for node in module.body:
            if isinstance(node, ast.ImportFrom) and node.module == "llm_helper":
                imported_from_llm_helper.update(alias.name for alias in node.names)

        self.assertIn("safe_generate_content", imported_from_llm_helper)
        self.assertIn("validate_llm_configuration", imported_from_llm_helper)

        main_func = next(
            node for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "main"
        )
        first_stmt = main_func.body[0]
        self.assertIsInstance(first_stmt, ast.Expr)
        self.assertIsInstance(first_stmt.value, ast.Call)
        self.assertIsInstance(first_stmt.value.func, ast.Name)
        self.assertEqual(first_stmt.value.func.id, "validate_llm_configuration")

    @patch("llm_helper.requests.post")
    def test_breaking_tracker_filter_honors_gemini_provider_toggle_via_safe_generate_content(self, post):
        from llm_helper import GEMINI_CHAT_URL, safe_generate_content

        source_path = Path(__file__).resolve().parents[1] / "breaking_tracker.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))
        filter_func = next(
            node for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "filter_breaking_news"
        )
        post.return_value = Mock(status_code=200, json=Mock(return_value={
            "model": "gemini-3.5-flash-lite",
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps([{
                        "temp_id": 0,
                        "title": "미 연준, 기준금리 동결",
                        "importance_score": 9,
                        "category": "indicator",
                    }])
                },
            }],
        }))
        namespace = {
            "is_market_open": lambda: True,
            "json": json,
            "safe_generate_content": safe_generate_content,
        }
        exec(compile(ast.Module(body=[filter_func], type_ignores=[]), "breaking_tracker.py", "exec"), namespace)

        env = {
            "BREAKING_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "paid-gemini-secret",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "llm_helper.OpenRouterBudget.from_environment",
            side_effect=AssertionError("OpenRouter budget must not be touched in gemini mode"),
        ):
            result = namespace["filter_breaking_news"](
                [{"title": "Fed holds rates steady", "link": "https://example.com/fed"}],
                [],
            )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["original_url"], "https://example.com/fed")
        self.assertEqual(post.call_args.args[0], GEMINI_CHAT_URL)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gemini-3.5-flash-lite")


if __name__ == "__main__":
    unittest.main()
