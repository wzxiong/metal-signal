#!/usr/bin/env python3
"""抓取外部观点（Kitco 专栏）的最新文章列表。

  python -m scripts.commentary

只取标题、发布时间、摘要片段和链接，用来在页面侧边给出"别人在关注什么"，
**不参与任何信号计算**。作者是 Przemyslaw Radomski（Sunshine Profits），
他的文章是技术面 / 历史类比为主的主观分析，不适合量化进模型。

数据源：https://www.kitco.com/author/przemyslaw-radomski
页面是 Next.js，文章列表放在 __NEXT_DATA__ 的 dehydratedState 里。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from scripts.config import BEIJING, DATA_DIR, USER_AGENT

SOURCE_URL = "https://www.kitco.com/author/przemyslaw-radomski"
SITE_BASE = "https://www.kitco.com"
AUTHOR = "Przemyslaw Radomski"
LIMIT = 6
TEASER_CHARS = 110

COMMENTARY_FILE = DATA_DIR / "commentary.json"

# 标题/摘要关键词 -> 本站关注的维度，方便对照
TAG_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("黄金", ("gold",)),
    ("白银", ("silver",)),
    ("铜", ("copper",)),
    ("美元", ("usd", "dollar", "dxy", "greenback")),
    ("利率/美联储", ("rate", "yield", "fed", "hawkish", "dovish", "fomc")),
    ("矿业股", ("miner", "mining", "gdx", "stocks")),
    ("历史类比", ("2013", "2011", "analog", "similar", "history")),
    ("实物需求", ("india", "china", "import", "demand", "physical")),
    ("供给/关税", ("supply", "tariff", "production", "mine")),
)
MAX_TAGS = 3


# 每次最多推送几篇，避免某天补抓时刷屏
MAX_PUSH_PER_RUN = 3
# 每次最多调用几次大模型（新建文章 + 首次补齐历史摘要）
MAX_SUMMARIZE_PER_RUN = 6
CORE_CHARS = 150

# DeepSeek（OpenAI 兼容）。没配 key 时自动退回摘录式摘要。
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
SUMMARY_MODEL = "deepseek-chat"
SUMMARY_MAX_CHARS = 6000

SUMMARY_VERSION = 2

SUMMARY_PROMPT = """下面是一篇贵金属分析文章。请用中文总结作者观点，**只转述作者本人的判断**，
不要加入你自己的评价、推测或投资建议。

严格输出一个 JSON 对象（不要 markdown 代码块），字段如下：
{
  "view": "一句话核心观点：写清方向和节奏/条件，不超过 60 字；若作者同时有短期和中期判断，都写进去",
  "points": ["主要依据 1", "主要依据 2", "主要依据 3"],
  "levels": ["文中给出的关键价位、阻力/支撑位或触发条件，每条一句；没有就给空数组"],
  "stance": "看多|看空|中性"
}

要求：
- view 必须是读者一眼能懂的结论，不能只复述指标变化；
- points 2-3 条，每条不超过 45 字；
- stance 表示作者对贵金属（主要是黄金）的中期倾向。

标题：{title}
正文：
{body}
"""


class CommentaryError(RuntimeError):
    pass


def _fetch_html(url: str) -> str:
    import requests

    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    try:
        resp = requests.get(url, headers=headers, timeout=25)
    except Exception as exc:  # noqa: BLE001
        raise CommentaryError(f"请求失败: {exc}") from exc
    if resp.status_code != 200:
        raise CommentaryError(f"HTTP {resp.status_code}")
    return resp.text


def extract_next_data(page: str) -> dict[str, Any]:
    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S
    )
    if not match:
        raise CommentaryError("页面里找不到 __NEXT_DATA__")
    try:
        return json.loads(match.group(1))
    except ValueError as exc:
        raise CommentaryError(f"__NEXT_DATA__ 解析失败: {exc}") from exc


def _article_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    queries = (
        data.get("props", {})
        .get("pageProps", {})
        .get("dehydratedState", {})
        .get("queries", [])
    )
    for query in queries:
        key = query.get("queryKey") or []
        if isinstance(key, list) and key and key[0] == "nodeListByAuthor":
            items = (query.get("state", {}).get("data") or {}).get("nodeListByAuthor", {})
            return (items or {}).get("items") or []
    raise CommentaryError("没有找到 nodeListByAuthor 列表")


def _clean_text(value: str) -> str:
    text = re.sub(r"<[^>]+>", "", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _teaser(value: str) -> str:
    text = _clean_text(value)
    text = re.sub(r"^\(Kitco Commentary\)\s*[-–—]\s*", "", text)
    if len(text) <= TEASER_CHARS:
        return text
    return text[:TEASER_CHARS].rstrip() + "…"


def _tags(title: str, teaser: str) -> list[str]:
    haystack = f"{title} {teaser}".lower()
    found = [label for label, words in TAG_RULES if any(w in haystack for w in words)]
    return found[:MAX_TAGS]


def _published(item: dict[str, Any]) -> str:
    raw = str(item.get("createdAt") or "")
    match = re.match(r"(\d{4}-\d{2}-\d{2})", raw)
    if match:
        return match.group(1)
    alias = str(item.get("urlAlias") or "")
    match = re.search(r"/(\d{4}-\d{2}-\d{2})/", alias)
    return match.group(1) if match else ""


def parse_articles(page: str, limit: int = LIMIT) -> list[dict[str, Any]]:
    data = extract_next_data(page)
    out: list[dict[str, Any]] = []

    for item in _article_items(data):
        title = _clean_text(str(item.get("title") or ""))
        alias = str(item.get("urlAlias") or "").strip()
        if not title or not alias:
            continue
        teaser = _teaser(str(item.get("teaserSnippet") or ""))
        out.append(
            {
                "title": title,
                "url": f"{SITE_BASE}{alias}",
                "date": _published(item),
                "teaser": teaser,
                "tags": _tags(title, teaser),
            }
        )
        if len(out) >= limit:
            break

    if not out:
        raise CommentaryError("解析结果为空")
    return out


def extract_article_node(page: str) -> dict[str, Any]:
    """从文章页取 nodeByUrlAlias（含正文 HTML）。"""
    data = extract_next_data(page)
    queries = (
        data.get("props", {})
        .get("pageProps", {})
        .get("dehydratedState", {})
        .get("queries", [])
    )
    for query in queries:
        key = query.get("queryKey") or []
        if isinstance(key, list) and key and key[0] == "nodeByUrlAlias":
            node = (query.get("state", {}).get("data") or {}).get("nodeByUrlAlias")
            if isinstance(node, dict):
                return node
    raise CommentaryError("没有找到 nodeByUrlAlias")


def _html_to_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _article_text(page: str) -> str:
    """取文章正文纯文本（给大模型用）。"""
    node = extract_article_node(page)
    body_html = str((node.get("bodyWithEmbeddedMedia") or {}).get("value") or "")
    text = _html_to_text(body_html)
    if not text:
        raise CommentaryError("正文为空")
    return text


def digest_article(page: str) -> dict[str, Any]:
    """摘录式摘要：首段论点 + 小标题提纲 + 关键价位。

    不做改写、不做推断——所有内容都出自原文，避免把作者的观点说成别的意思。
    """
    node = extract_article_node(page)
    body_html = str((node.get("bodyWithEmbeddedMedia") or {}).get("value") or "")
    if not body_html:
        raise CommentaryError("正文为空")

    paragraphs = re.findall(r"<p[^>]*>(.*?)</p>", body_html, re.S)
    texts = [_html_to_text(p) for p in paragraphs]
    texts = [t for t in texts if len(t) > 40]

    headings = [
        _html_to_text(raw[:200]).rstrip(":：")
        for raw in re.findall(r"<p[^>]*>\s*<strong>(.*?)</strong>\s*</p>", body_html, re.S)
    ]
    headings = [h for h in headings if 3 <= len(h) <= 60][:5]

    plain = _html_to_text(body_html)
    raw_numbers = re.findall(
        r"\$[0-9][0-9,.]*|\b\d+(?:\.\d+)?\s*(?:bps?|percent|%)\b", plain
    )
    numbers = [n.rstrip(".,;").strip() for n in raw_numbers]

    core = texts[0] if texts else ""
    core = re.sub(r"^\(Kitco Commentary\)\s*[-–—]\s*", "", core)
    if len(core) > CORE_CHARS:
        core = core[:CORE_CHARS].rstrip() + "…"

    return {
        "core": core,
        "sections": headings,
        "numbers": list(dict.fromkeys(n.strip() for n in numbers))[:6],
    }


def summarize_article(
    title: str,
    body: str,
    api_key: str,
    model: str = SUMMARY_MODEL,
    caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """调用 DeepSeek 生成中文要点。失败返回 None，由调用方退回摘录。"""
    # 提示词里带 JSON 示例的大括号，不能用 str.format
    prompt = SUMMARY_PROMPT.replace("{title}", title).replace(
        "{body}", body[:SUMMARY_MAX_CHARS]
    )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 700,
        "response_format": {"type": "json_object"},
    }

    if caller is not None:
        data = caller(payload)
    else:
        import requests

        try:
            resp = requests.post(
                DEEPSEEK_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=90,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ 摘要请求失败: {exc}")
            return None
        if resp.status_code != 200:
            print(f"  ✗ 摘要接口返回 HTTP {resp.status_code}: {resp.text[:160]}")
            return None
        try:
            data = resp.json()
        except ValueError:
            return None

    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None

    return parse_summary(str(text), model=model)


def parse_summary(text: str, model: str = SUMMARY_MODEL) -> dict[str, Any] | None:
    """解析模型输出。兼容旧的要点格式，主要走 JSON 结构。"""
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()

    obj: dict[str, Any] | None = None
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            obj = loaded
    except ValueError:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                loaded = json.loads(raw[start : end + 1])
                if isinstance(loaded, dict):
                    obj = loaded
            except ValueError:
                obj = None

    if obj is not None and obj.get("view"):
        points = [
            str(p).strip()[:80]
            for p in (obj.get("points") or [])
            if str(p).strip()
        ][:3]
        levels = [
            str(p).strip()[:80]
            for p in (obj.get("levels") or [])
            if str(p).strip()
        ][:4]
        return {
            "v": SUMMARY_VERSION,
            "view": str(obj["view"]).strip()[:120],
            "points": points,
            "levels": levels,
            "stance": str(obj.get("stance") or "").strip()[:10],
            "model": model,
        }

    # 旧格式兜底：3 条要点 + 倾向
    bullets, stance = [], ""
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.match(r"^[-•*]\s", line):
            bullets.append(re.sub(r"^[-•*]\s+", "", line)[:60])
        elif line.startswith("倾向"):
            stance = re.split(r"[:：]", line, maxsplit=1)[-1].strip()[:10]

    if not bullets:
        return None
    return {
        "v": SUMMARY_VERSION,
        "view": "",
        "points": bullets[:3],
        "levels": [],
        "stance": stance,
        "model": model,
    }


def build_feishu_card(item: dict[str, Any], digest: dict[str, Any]) -> dict[str, Any]:
    """飞书自定义机器人 interactive 卡片。"""
    tags = " / ".join(item.get("tags") or []) or "贵金属"
    ai = item.get("ai") or {}
    elements: list[dict[str, Any]] = []

    def section(title: str, lines: list[str]) -> dict[str, Any]:
        body = "\n".join(f"- {escape_md(line)}" for line in lines)
        return {
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**{title}**\n{body}"},
        }

    elements.append(
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f'**{escape_md(str(item.get("date") or ""))}** · {escape_md(tags)}',
            },
        }
    )

    view = ai.get("view")
    if view:
        # 先给结论，再给依据和条件——这是这一版卡片最重要的改动
        conclusion = f"**核心观点**\n{escape_md(view)}"
        if ai.get("stance"):
            conclusion += f"\n\n**倾向**：{escape_md(ai['stance'])}"
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": conclusion}})

        if ai.get("points"):
            elements.append({"tag": "hr"})
            elements.append(section("作者依据", ai["points"]))
        if ai.get("levels"):
            elements.append({"tag": "hr"})
            elements.append(section("关键价位 / 条件", ai["levels"]))
        elif digest.get("numbers"):
            elements.append({"tag": "hr"})
            elements.append(
                section("提到的价位", [str(n) for n in digest["numbers"]][:6])
            )
    elif ai.get("bullets"):
        blocks = [f"- {escape_md(b)}" for b in ai["bullets"]]
        if ai.get("stance"):
            blocks.append(f"\n**倾向**：{escape_md(ai['stance'])}")
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(blocks)}}
        )
        if digest.get("numbers"):
            joined = " · ".join(escape_md(n) for n in digest["numbers"])
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**提到的价位**：{joined}"}}
            )
    else:
        if digest.get("core"):
            elements.append(
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": escape_md(digest["core"])},
                }
            )
        if digest.get("sections"):
            outline = "\n".join(f"- {escape_md(s)}" for s in digest["sections"])
            elements.append({"tag": "hr"})
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**文中结构**\n{outline}"}}
            )
        if digest.get("numbers"):
            joined = " · ".join(escape_md(n) for n in digest["numbers"])
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**提到的价位**：{joined}"}}
            )

    elements.append(
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "阅读全文"},
                    "url": item["url"],
                    "type": "primary",
                }
            ],
        }
    )
    note = (
        "AI 摘要（DeepSeek）转述作者观点，可能有误，请以原文为准；不构成投资建议。"
        if ai.get("view") or ai.get("bullets")
        else "内容为原文摘录（首段 + 小标题 + 价位），未经改写；不构成投资建议。"
    )
    elements.append({"tag": "note", "elements": [{"tag": "lark_md", "content": note}]})

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": {"看多": "green", "看空": "orange", "中性": "grey"}.get(
                    str(ai.get("stance") or ""), "blue"
                ),
                "title": {"tag": "plain_text", "content": _truncate(str(item["title"]), 60)},
            },
            "elements": elements,
        },
    }


def escape_md(text: str) -> str:
    """只转义 lark_md 里真正有语义的字符，避免满屏反斜杠。"""
    return re.sub(r"([*_~`\[\]])", r"\\\1", text or "")


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _sign(secret: str, timestamp: str) -> str:
    to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def post_feishu(
    webhook: str,
    payload: dict[str, Any],
    secret: str | None = None,
    poster: Callable[[str, dict[str, Any]], int] | None = None,
) -> bool:
    """推送到飞书自定义机器人。poster 可注入用于测试。"""
    body = dict(payload)
    if secret:
        stamp = str(int(time.time()))
        body["timestamp"] = stamp
        body["sign"] = _sign(secret, stamp)

    if poster is not None:
        status = poster(webhook, body)
    else:
        import requests

        try:
            resp = requests.post(webhook, json=body, timeout=15)
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ 飞书推送失败: {exc}")
            return False
        status = resp.status_code
        if status != 200:
            print(f"  ✗ 飞书返回 HTTP {status}: {resp.text[:200]}")
            return False

        # 飞书签名错误 / 参数错误时 HTTP 仍是 200，必须看 body 里的 code
        try:
            result = resp.json()
        except ValueError:
            return True
        code = result.get("code", 0) if isinstance(result, dict) else 0
        if code not in (0, None):
            print(f"  ✗ 飞书返回 code={code}: {result.get('msg')}")
            return False
        return True

    return status == 200


def new_items(old: dict[str, Any] | None, current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """和上一次抓到的列表比对，返回新增文章。

    第一次运行（没有旧文件）时返回空——避免把历史文章一次性推一遍。
    """
    if not old or not old.get("items"):
        return []
    seen = {str(item.get("url") or "") for item in old["items"]}
    return [item for item in current if str(item["url"]) not in seen]


def notify(
    items: list[dict[str, Any]],
    webhook: str,
    secret: str | None = None,
    fetch: Callable[[str], str] | None = None,
    poster: Callable[[str, dict[str, Any]], int] | None = None,
) -> int:
    """把新增文章推送到飞书，返回成功条数。"""
    fetch = fetch or _fetch_html
    sent = 0

    for item in items[:MAX_PUSH_PER_RUN]:
        try:
            digest = digest_article(fetch(item["url"]))
        except CommentaryError as exc:
            print(f"  ⚠ {item['title'][:40]}… 正文解析失败（{exc}），只推标题")
            digest = {"core": item.get("teaser", ""), "sections": [], "numbers": []}

        card = build_feishu_card(item, digest)
        if post_feishu(webhook, card, secret=secret, poster=poster):
            sent += 1
            print(f"  ✓ 已推送：{item['title'][:50]}")
        time.sleep(1)

    return sent


def run(
    output_path: Path | str = COMMENTARY_FILE,
    fetch: Callable[[str], str] | None = None,
    write: bool = True,
    notify_new: bool = True,
    webhook: str | None = None,
    secret: str | None = None,
    poster: Callable[[str, dict[str, Any]], int] | None = None,
) -> dict[str, Any] | None:
    """抓取文章列表、落盘，并把新文章推到飞书。

    抓取失败时保留上一次的结果，返回 None。
    """
    fetch = fetch or _fetch_html
    output_path = Path(output_path)

    previous = load(output_path)

    try:
        page = fetch(SOURCE_URL)
        items = parse_articles(page)
    except CommentaryError as exc:
        print(f"  ✗ 外部观点抓取失败: {exc}（保留上一次结果）")
        return None

    fresh = new_items(previous, items)

    # 复用上一次已经生成过的摘要，避免每次都重新调用模型
    cached = {str(it.get("url") or ""): it.get("ai") for it in (previous or {}).get("items", [])}
    for item in items:
        summary = cached.get(item["url"])
        # 摘要结构升级过（v2 开始带核心观点），旧缓存自动重新生成
        if summary and summary.get("v") == SUMMARY_VERSION:
            item["ai"] = summary

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if api_key:
        pending = [it for it in items if not it.get("ai")][:MAX_SUMMARIZE_PER_RUN]
        for item in pending:
            try:
                body = _article_text(fetch(item["url"]))
            except CommentaryError as exc:
                print(f"  ⚠ {item['title'][:36]}… 正文取不到（{exc}）")
                continue
            summary = summarize_article(item["title"], body, api_key)
            if summary:
                item["ai"] = summary
            time.sleep(0.5)
        if pending:
            print(f"  🤖 已生成 {sum(1 for it in pending if it.get('ai'))} 条 AI 摘要")
    elif fresh:
        print("  ⚠ 未配置 DEEPSEEK_API_KEY，只发摘录")

    payload = {
        "source": SOURCE_URL,
        "author": AUTHOR,
        "fetched_at": datetime.now(timezone.utc).astimezone(BEIJING).strftime("%Y-%m-%d %H:%M"),
        "items": items,
    }

    print(f"  ✓ 外部观点: 取到 {len(items)} 篇（最新 {items[0]['date']}）")
    if write:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    if fresh:
        print(f"  🆕 新文章 {len(fresh)} 篇" + ("" if previous else "（首次抓取，不推送历史）"))
    else:
        print("  没有新文章")

    if notify_new and fresh:
        webhook = (
            webhook
            or os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
            or os.environ.get("FEISHU_WEBHOOK", "").strip()
        )
        secret = secret or os.environ.get("FEISHU_SECRET", "").strip() or None
        if not webhook:
            print("  ⚠ 未配置 FEISHU_WEBHOOK，跳过飞书推送")
        else:
            notify(fresh, webhook, secret=secret, fetch=fetch, poster=poster)

    return payload


def load(path: Path | str = COMMENTARY_FILE) -> dict[str, Any] | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"  ⚠ {path} 解析失败（{exc}），本次不展示外部观点")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取 Kitco 专栏文章列表")
    parser.add_argument("--output", default=str(COMMENTARY_FILE))
    args = parser.parse_args(argv)

    run(output_path=args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
