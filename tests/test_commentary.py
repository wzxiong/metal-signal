"""外部观点（Kitco 专栏）解析测试。"""

from __future__ import annotations

import json
import unittest

from scripts.commentary import (
    CommentaryError,
    build_feishu_card,
    digest_article,
    new_items,
    parse_summary,
    parse_articles,
    post_feishu,
    run,
    summarize_article,
)


def page(items: list[dict]) -> str:
    payload = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {"queryKey": ["reporters"], "state": {"data": {}}},
                        {
                            "queryKey": ["nodeListByAuthor", {"urlAlias": "/author/x"}],
                            "state": {
                                "data": {"nodeListByAuthor": {"total": len(items), "items": items}}
                            },
                        },
                    ]
                }
            }
        }
    }
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></html>"
    )


ITEM = {
    "title": "Gold&#x27;s rebound now matches 2013&#x27;s, almost to the percent",
    "urlAlias": "/opinion/2026-12-10/golds-rebound-now-matches-2013s-almost-percent",
    "createdAt": "2026-12-10T12:16:33-0500",
    "teaserSnippet": "(Kitco Commentary) - Yesterday, I wrote that if gold held up after a hawkish Fed, "
    "the final part of its upswing would likely still be ahead. " * 3,
    "author": {"name": "Przemyslaw Radomski"},
}


class ParseTest(unittest.TestCase):
    def test_parses_fields(self) -> None:
        items = parse_articles(page([ITEM]))
        self.assertEqual(len(items), 1)
        article = items[0]
        self.assertIn("Gold's rebound", article["title"])
        self.assertEqual(article["date"], "2026-12-10")
        self.assertEqual(
            article["url"],
            "https://www.kitco.com/opinion/2026-12-10/golds-rebound-now-matches-2013s-almost-percent",
        )

    def test_teaser_is_cleaned_and_truncated(self) -> None:
        teaser = parse_articles(page([ITEM]))[0]["teaser"]
        self.assertNotIn("(Kitco Commentary)", teaser)
        self.assertLessEqual(len(teaser), 120)
        self.assertTrue(teaser.endswith("…"))

    def test_tags_follow_keywords(self) -> None:
        tags = parse_articles(page([ITEM]))[0]["tags"]
        self.assertIn("黄金", tags)
        self.assertIn("历史类比", tags)

    def test_limit_respected(self) -> None:
        items = parse_articles(page([ITEM] * 10), limit=3)
        self.assertEqual(len(items), 3)

    def test_missing_next_data_raises(self) -> None:
        with self.assertRaises(CommentaryError):
            parse_articles("<html></html>")

    def test_empty_list_raises(self) -> None:
        with self.assertRaises(CommentaryError):
            parse_articles(page([]))


ARTICLE_BODY = (
    "<p>(Kitco Commentary) - Yesterday, I wrote that if gold held up after a hawkish Fed, "
    "the final part of its upswing would likely still be ahead. It came within hours.</p>"
    "<p><strong>What Happened After the Fed</strong></p>"
    "<p>The Fed raised rates by 25 basis points, to 4.00-4.25 percent, and gold fell to $3,740.</p>"
    "<p><strong>Silver Led the Rally</strong></p>"
    "<p>Silver futures are at about $45.60 while the USD Index is at 104.8, which matters.</p>"
)


def article_page() -> str:
    payload = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {
                            "queryKey": ["nodeByUrlAlias", {"urlAlias": "/opinion/x"}],
                            "state": {
                                "data": {
                                    "nodeByUrlAlias": {
                                        "title": "x",
                                        "bodyWithEmbeddedMedia": {"value": ARTICLE_BODY},
                                    }
                                }
                            },
                        }
                    ]
                }
            }
        }
    }
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></html>"
    )


class DigestTest(unittest.TestCase):
    def test_extracts_core_sections_numbers(self) -> None:
        digest = digest_article(article_page())
        self.assertTrue(digest["core"].startswith("Yesterday, I wrote"))
        self.assertNotIn("(Kitco Commentary)", digest["core"])
        self.assertEqual(digest["sections"], ["What Happened After the Fed", "Silver Led the Rally"])
        self.assertIn("$3,740", digest["numbers"])
        self.assertIn("4.25 percent", digest["numbers"])

    def test_card_structure(self) -> None:
        digest = digest_article(article_page())
        card = build_feishu_card(
            {"title": "Gold 2013", "date": "2026-12-10", "tags": ["黄金"], "url": "https://kitco.com/x"},
            digest,
        )
        self.assertEqual(card["msg_type"], "interactive")
        self.assertEqual(card["card"]["header"]["title"]["content"], "Gold 2013")
        texts = json.dumps(card, ensure_ascii=False)
        self.assertIn("What Happened After the Fed", texts)
        self.assertIn("https://kitco.com/x", texts)

    def test_missing_body_raises(self) -> None:
        with self.assertRaises(CommentaryError):
            digest_article("<html></html>")


class SummaryParseTest(unittest.TestCase):
    def test_json_summary_has_view_points_levels(self) -> None:
        raw = json.dumps(
            {
                "view": "短期或有一小段反弹，中期仍看空",
                "points": ["美元接近长期下降阻力线", "黄金没有跟随美元创新低"],
                "levels": ["美元指数 106.4", "黄金支撑 3641.94"],
                "stance": "看空",
            },
            ensure_ascii=False,
        )
        parsed = parse_summary(raw)
        self.assertEqual(parsed["view"], "短期或有一小段反弹，中期仍看空")
        self.assertEqual(parsed["points"], ["美元接近长期下降阻力线", "黄金没有跟随美元创新低"])
        self.assertEqual(parsed["levels"], ["美元指数 106.4", "黄金支撑 3641.94"])
        self.assertEqual(parsed["stance"], "看空")
        self.assertEqual(parsed["v"], 2)

    def test_json_in_code_fence(self) -> None:
        raw = '```json\n{"view": "x", "points": ["a"], "stance": "中性"}\n```'
        self.assertEqual(parse_summary(raw)["view"], "x")

    def test_legacy_bullet_format_still_works(self) -> None:
        raw = "- 要点一\n- 要点二\n倾向：看空"
        parsed = parse_summary(raw)
        self.assertEqual(parsed["points"], ["要点一", "要点二"])
        self.assertEqual(parsed["stance"], "看空")
        self.assertEqual(parsed["view"], "")

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(parse_summary("完全不是摘要"))

    def test_card_leads_with_view_not_bullets(self) -> None:
        item = {
            "title": "Gold shows strength as the dollar hits a 21-month high",
            "date": "2026-12-14",
            "tags": ["黄金"],
            "url": "https://kitco.com/x",
            "ai": {
                "v": 2,
                "view": "短期或有一小段反弹，中期仍看空",
                "points": ["美元接近长期下降阻力线"],
                "levels": ["美元指数 106.4"],
                "stance": "看空",
            },
        }
        card = build_feishu_card(item, {"core": "", "sections": [], "numbers": []})
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn("核心观点", text)
        self.assertIn("短期或有一小段反弹，中期仍看空", text)
        self.assertIn("美元指数 106.4", text)
        self.assertEqual(card["card"]["header"]["template"], "orange")

    def test_prompt_renders_json_example_and_returns_parsed(self) -> None:
        captured = {}

        def caller(payload):
            captured.update(payload)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "view": "短期反弹、中期看空",
                                    "points": ["a"],
                                    "levels": [],
                                    "stance": "看空",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }

        summary = summarize_article("T", "B", "key", caller=caller)
        self.assertEqual(summary["view"], "短期反弹、中期看空")
        prompt = captured["messages"][0]["content"]
        self.assertIn('"view"', prompt)
        self.assertIn("标题：T", prompt)
        self.assertEqual(captured["response_format"], {"type": "json_object"})


class NewItemsTest(unittest.TestCase):
    def test_first_run_returns_nothing(self) -> None:
        self.assertEqual(new_items(None, [{"url": "a"}]), [])
        self.assertEqual(new_items({"items": []}, [{"url": "a"}]), [])

    def test_only_unseen_urls(self) -> None:
        old = {"items": [{"url": "a"}, {"url": "b"}]}
        current = [{"url": "c"}, {"url": "b"}, {"url": "a"}]
        self.assertEqual([i["url"] for i in new_items(old, current)], ["c"])


class PostTest(unittest.TestCase):
    def test_post_returns_true_on_200(self) -> None:
        seen = {}

        def poster(url, body):
            seen["url"] = url
            seen["body"] = body
            return 200

        ok = post_feishu("https://hook", {"msg_type": "text"}, poster=poster)
        self.assertTrue(ok)
        self.assertEqual(seen["url"], "https://hook")

    def test_signature_added_when_secret_given(self) -> None:
        captured = {}

        def poster(url, body):
            captured.update(body)
            return 200

        post_feishu("https://hook", {"msg_type": "text"}, secret="s3cret", poster=poster)
        self.assertIn("timestamp", captured)
        self.assertIn("sign", captured)

    def test_post_returns_false_on_error(self) -> None:
        self.assertFalse(post_feishu("https://hook", {}, poster=lambda u, b: 500))


class RunTest(unittest.TestCase):
    def test_writes_file(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "commentary.json"
            payload = run(output_path=out, fetch=lambda url: page([ITEM]))
            self.assertIsNotNone(payload)
            stored = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(stored["author"], "Przemyslaw Radomski")
            self.assertEqual(len(stored["items"]), 1)
            self.assertIn("fetched_at", stored)

    def test_failure_keeps_previous_file(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "commentary.json"
            out.write_text('{"items": [{"title": "old"}]}', encoding="utf-8")

            def boom(url):
                raise CommentaryError("blocked")

            self.assertIsNone(run(output_path=out, fetch=boom))
            self.assertIn("old", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
