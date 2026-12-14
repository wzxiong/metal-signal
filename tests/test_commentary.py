"""外部观点（Kitco 专栏）解析测试。"""

from __future__ import annotations

import json
import unittest

from scripts.commentary import (
    CommentaryError,
    build_feishu_card,
    digest_article,
    new_items,
    parse_articles,
    post_feishu,
    run,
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
