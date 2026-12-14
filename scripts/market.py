#!/usr/bin/env python3
"""Yahoo Finance 行情客户端。

不用 yfinance（版本频繁破坏、要拖 pandas），但保留了它最关键的一招：
用 curl_cffi 做浏览器 TLS 指纹伪装。Yahoo 会对裸 requests 的云端 IP 直接返回
HTTP 429，伪装后基本不再触发；装不上 curl_cffi 时自动退回 requests。

特性：
  * 浏览器指纹（可选）+ 多主机 + 尊重 Retry-After 的抖动退避
  * 429 冷却：一旦被限流，后续请求先等冷却时间，避免连环被拒
  * 统一的响应解析与错误类型，同时支持"最新价"与"日线序列"
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

import requests

from scripts.config import USER_AGENT, YAHOO_HOSTS

try:  # 浏览器指纹伪装，显著降低被 429 的概率
    from curl_cffi import requests as _browser_requests

    HAS_BROWSER_TLS = True
except Exception:  # noqa: BLE001 - 缺依赖时优雅降级
    _browser_requests = None
    HAS_BROWSER_TLS = False

TIMEOUT = 20

# Yahoo 对云端 IP 长期返回 429（实测 GitHub runner 全部端点三周都是 Too Many Requests）。
# r.jina.ai 带 x-respond-with: text 时会把目标 URL 的响应原样返回，
# 等于一个透明代理——JSON 结构与直连完全一致，解析器不用改。
PROXY_PREFIX = "https://r.jina.ai/"
PROXY_TIMEOUT = 45
RETRIES = 4
BACKOFF_BASE = 4.0
BACKOFF_MAX = 25.0
COOLDOWN_AFTER_429 = 6.0


class YahooError(RuntimeError):
    """行情接口返回了无法使用的结果。"""


@dataclass(frozen=True)
class Quote:
    """一次成功的即时报价。"""

    price: float
    symbol: str
    market_time: datetime | None = None
    market_date: date | None = None
    currency: str = "USD"


_SESSION: Any = None
_COOLDOWN_UNTIL = 0.0
_CRUMB: str | None = None
_SESSION_WARM = False


def transport_name() -> str:
    return "curl_cffi(chrome)" if HAS_BROWSER_TLS else "requests"


def session() -> Any:
    """优先用 curl_cffi 伪装 Chrome，回落普通 requests。"""
    global _SESSION
    if _SESSION is not None:
        return _SESSION

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if HAS_BROWSER_TLS:
        _SESSION = _browser_requests.Session(impersonate="chrome")
        _SESSION.headers.update(headers)
    else:
        _SESSION = requests.Session()
        _SESSION.headers.update(headers)
    return _SESSION


def _warm_session(force: bool = False) -> str | None:
    """先取 cookie + crumb，让请求看起来像一个正常的浏览器会话。

    Yahoo 对云端 IP 的"软封"很多时候只是因为没有合法会话：
    返回 result: [] 而不是 429。带上 cookie/crumb 后成功率明显提高。
    """
    global _CRUMB, _SESSION_WARM

    if _SESSION_WARM and _CRUMB and not force:
        return _CRUMB

    session_obj = session()
    try:
        # fc.yahoo.com 通常返回 404，目的只是写入 cookie
        session_obj.get("https://fc.yahoo.com", timeout=TIMEOUT)
    except Exception:  # noqa: BLE001 - 拿不到 cookie 也继续
        pass

    try:
        resp = session_obj.get(
            "https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=TIMEOUT
        )
        text = (resp.text or "").strip()
        if resp.status_code == 200 and 0 < len(text) <= 24:
            _CRUMB = text
    except Exception:  # noqa: BLE001
        pass

    _SESSION_WARM = True
    return _CRUMB


def _sleep_before_request() -> None:
    """429 冷却期内先等一会儿，避免连续撞墙。"""
    wait = _COOLDOWN_UNTIL - time.monotonic()
    if wait > 0:
        time.sleep(min(wait, 15))


def _note_rate_limited() -> None:
    global _COOLDOWN_UNTIL
    _COOLDOWN_UNTIL = time.monotonic() + COOLDOWN_AFTER_429


def _retry_after(resp: Any) -> float | None:
    raw = (resp.headers or {}).get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def extract_json_payload(text: str) -> dict[str, Any] | None:
    """从代理返回的文本里取出第一个 JSON 对象。"""
    start = text.find("{")
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) and "chart" in obj else None


def _get_via_proxy(path: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """通过 r.jina.ai 读取 chart 接口（绕过 Yahoo 的 429）。"""
    from urllib.parse import urlencode

    query = urlencode(params)
    target = f"{YAHOO_HOSTS[0]}{path}" + (f"?{query}" if query else "")
    try:
        resp = session().get(
            f"{PROXY_PREFIX}{target}",
            headers={"x-respond-with": "text", "x-no-cache": "true"},
            timeout=PROXY_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"    代理请求失败: {exc}")
        return None

    if resp.status_code != 200:
        print(f"    代理返回 HTTP {resp.status_code}: {(resp.text or '')[:120]}")
        return None

    payload = extract_json_payload(resp.text or "")
    if payload is None:
        print(f"    代理响应无法解析: {(resp.text or '')[:120]}")
        return None

    results = ((payload.get("chart") or {}).get("result") or [])
    if not results:
        print(f"    代理返回空结果: {str(payload)[:120]}")
        return None
    return payload


def _get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    """带退避地请求 chart 接口，返回解析后的 JSON。"""
    last_error: Exception | None = None
    crumb = _warm_session()

    for attempt in range(RETRIES):
        _sleep_before_request()
        for host in YAHOO_HOSTS:
            url = f"{host}{path}"
            query = dict(params)
            if crumb:
                query["crumb"] = crumb
            try:
                resp = session().get(url, params=query, timeout=TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - 传输层错误（两种会话都可能）
                last_error = exc
                continue

            status = resp.status_code
            if status == 200:
                try:
                    payload = resp.json()
                except ValueError as exc:
                    last_error = exc
                    continue

                if not (isinstance(payload, dict) and "chart" in payload):
                    last_error = YahooError("响应缺少 chart 字段")
                    continue

                chart = payload.get("chart") or {}
                if chart.get("error"):
                    # 明确的接口错误（例如 symbol 不存在），换 symbol 更快
                    raise YahooError(f"接口错误: {chart['error']}")

                if chart.get("result"):
                    return payload

                # Yahoo 被限流时常常返回 result: [] 而不是 429
                last_error = YahooError("接口返回空结果（疑似限流）")
                _note_rate_limited()
                proxied = _get_via_proxy(path, params)
                if proxied is not None:
                    return proxied
                # 会话可能失效了，下一轮重新握手
                crumb = _warm_session(force=True)
                break

            if status == 429:
                last_error = YahooError("HTTP 429 限流")
                _note_rate_limited()
                proxied = _get_via_proxy(path, params)
                if proxied is not None:
                    return proxied
                wait = _retry_after(resp)
                if wait:
                    time.sleep(min(wait, 15))
                break  # 换主机没意义，直接进入下一轮退避

            last_error = YahooError(f"HTTP {status}")

        if attempt < RETRIES - 1:
            backoff = min(BACKOFF_BASE * (2**attempt), BACKOFF_MAX)
            time.sleep(backoff + random.uniform(0, 1.5))

    raise YahooError(f"请求失败: {last_error}")


def _chart_result(payload: dict[str, Any]) -> dict[str, Any]:
    chart = payload.get("chart") or {}
    error = chart.get("error")
    if error:
        raise YahooError(f"接口错误: {error}")
    results = chart.get("result") or []
    if not results:
        raise YahooError("接口返回空结果")
    result = results[0]
    if not isinstance(result, dict):
        raise YahooError("结果格式异常")
    return result


def _exchange_tz(meta: dict[str, Any]) -> timezone:
    offset = meta.get("gmtoffset")
    if isinstance(offset, (int, float)):
        return timezone(timedelta(seconds=int(offset)))
    return timezone.utc


def _meta_date(meta: dict[str, Any], ts: int) -> date:
    """行情时间戳 -> 交易所所在时区的自然日（用于即时报价）。"""
    return datetime.fromtimestamp(int(ts), tz=_exchange_tz(meta)).date()


# 期货日线的 timestamp 是"交易日开盘"时刻（美东 18:00 前一自然日），
# 直接取日期会把每个交易日标成前一天，周一还会标成周日。
SESSION_START_HOUR = 16


def _trading_date(meta: dict[str, Any], ts: int) -> date:
    """日线时间戳 -> 它真正所属的交易日。"""
    local = datetime.fromtimestamp(int(ts), tz=_exchange_tz(meta))
    day = local.date()
    if local.hour >= SESSION_START_HOUR:
        day += timedelta(days=1)
    while day.weekday() >= 5:  # 周六 / 周日 -> 顺延到周一
        day += timedelta(days=1)
    return day


def parse_quote(payload: dict[str, Any], symbol: str) -> Quote:
    """从 chart 响应里取最新价。"""
    result = _chart_result(payload)
    meta = result.get("meta") or {}

    price = meta.get("regularMarketPrice")
    if not isinstance(price, (int, float)) or price <= 0:
        # 退回到日线最后一个非空收盘
        closes = _closes(result)
        if not closes:
            raise YahooError("没有可用价格")
        price = closes[-1]

    market_time = None
    market_date = None
    ts = meta.get("regularMarketTime")
    if isinstance(ts, (int, float)):
        market_time = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        market_date = _meta_date(meta, int(ts))

    return Quote(
        price=float(price),
        symbol=symbol,
        market_time=market_time,
        market_date=market_date,
        currency=str(meta.get("currency") or "USD"),
    )


def _closes(result: dict[str, Any]) -> list[float]:
    """取出全部非空收盘价。"""
    indicators = result.get("indicators") or {}
    quote = indicators.get("quote") or []
    if not quote or not isinstance(quote[0], dict):
        return []
    raw = quote[0].get("close") or []
    return [float(v) for v in raw if isinstance(v, (int, float))]


def parse_daily(payload: dict[str, Any]) -> list[tuple[date, float]]:
    """从 chart 响应里取 (交易日, 收盘价) 序列，按日期升序。"""
    return _daily_rows(_chart_result(payload))


def _daily_rows(result: dict[str, Any]) -> list[tuple[date, float]]:
    """只吃已经拆好的 chart.result，供内部复用。"""
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []

    indicators = result.get("indicators") or {}
    quotes = indicators.get("quote") or []
    if not quotes or not isinstance(quotes[0], dict):
        raise YahooError("没有日线数据")
    closes = quotes[0].get("close") or []

    rows: dict[date, float] = {}
    for ts, close in zip(timestamps, closes):
        if not isinstance(ts, (int, float)):
            continue
        if not isinstance(close, (int, float)) or close <= 0:
            continue
        rows[_trading_date(meta, int(ts))] = float(close)

    return sorted(rows.items())


# 日线收盘时刻（交易所当地时间）：期货 17:00 ET 收盘，指数 16:00 ET。
# 取 16:30 做统一分界——对指数已经不早于收盘，对期货最多早判断半小时，
# 而我们的抓取时点（北京时间下午 ≈ 美东凌晨）离这个边界很远。
SESSION_CLOSE_MINUTES = 16 * 60 + 30


def _last_closed_bar(
    rows: list[tuple[date, float]],
    meta: dict[str, Any],
    now: datetime | None = None,
) -> tuple[date, float]:
    """只保留"已收盘"的那根日线。

    Yahoo 的 marketState 对期货不可靠（盘中仍返回 CLOSED），所以以
    "这根 K 的交易日是否早于交易所当地的今天，或今天但已过收盘时刻"为准。
    """
    if len(rows) < 2:
        return rows[-1]

    state = str(meta.get("marketState") or "").upper()
    if state == "REGULAR":
        return rows[-2]

    tz = _exchange_tz(meta)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    last_day = rows[-1][0]

    if last_day > now_local.date():
        return rows[-2]
    if last_day == now_local.date() and (
        now_local.hour * 60 + now_local.minute < SESSION_CLOSE_MINUTES
    ):
        return rows[-2]
    return rows[-1]


def fetch_close(symbols: Sequence[str], period: str = "1mo") -> Quote | None:
    """取"最近一个已收盘交易日"的收盘价。

    这是站点唯一的价格口径：盘中那根未完成的日线直接丢弃，
    保证历史 CSV、走势图、信号计算全部基于同口径的收盘价。
    """
    for index, symbol in enumerate(symbols):
        if index:
            time.sleep(0.6)  # 温和限速，避免触发雅虎软限流
        try:
            payload = _get(
                f"/v8/finance/chart/{symbol}",
                {"range": period, "interval": "1d"},
            )
            result = _chart_result(payload)
            meta = result.get("meta") or {}
            rows = _daily_rows(result)
            if not rows:
                raise YahooError("没有日线数据")

            day, close = _last_closed_bar(rows, meta)
            return Quote(
                price=close,
                symbol=symbol,
                market_date=day,
                currency=str(meta.get("currency") or "USD"),
            )
        except (YahooError, ValueError) as exc:
            print(f"    {symbol}: {exc}")
            continue
    return None


def fetch_quote(symbols: Sequence[str]) -> Quote | None:
    """依次尝试候选 symbol，返回第一个成功的报价。"""
    for symbol in symbols:
        try:
            payload = _get(
                f"/v8/finance/chart/{symbol}",
                {"range": "5d", "interval": "1d"},
            )
            return parse_quote(payload, symbol)
        except (YahooError, ValueError) as exc:
            print(f"    {symbol}: {exc}")
            continue
    return None


def fetch_daily(symbol: str, years: int = 2) -> list[tuple[date, float]]:
    """取最近 N 年的日线收盘。"""
    payload = _get(
        f"/v8/finance/chart/{symbol}",
        {"range": f"{years}y", "interval": "1d", "events": "div,split"},
    )
    return parse_daily(payload)


def fetch_fred_series(series_id: str, years: int = 2) -> list[tuple[date, float]]:
    """从 FRED 取日频宏观序列（免 key 的 CSV 接口）。

    10 年期 TIPS 实际收益率是黄金最直接的定价锚，原文反复强调
    "黄金最大的对手是真实利率"，所以这条数据和金价同等重要。
    """
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    last_error: Exception | None = None

    for attempt in range(RETRIES):
        try:
            resp = session().get(url, timeout=TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(2.0 * (attempt + 1))
            continue

        if resp.status_code == 200:
            return _parse_fred_csv(resp.text, years)

        last_error = YahooError(f"FRED HTTP {resp.status_code}")
        time.sleep(2.0 * (attempt + 1))

    raise YahooError(f"FRED 拉取失败: {last_error}")


def _parse_fred_csv(text: str, years: int) -> list[tuple[date, float]]:
    """解析 observation_date,value；"." 表示非交易日/缺值。"""
    lines = text.splitlines()
    if not lines:
        return []

    cutoff = date.today().replace(year=date.today().year - years)
    rows: list[tuple[date, float]] = []
    for line in lines[1:]:
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        raw_day, raw_value = parts[0], parts[1]
        if raw_value in {".", "", "NA"}:
            continue
        try:
            day = date.fromisoformat(raw_day)
            value = float(raw_value)
        except ValueError:
            continue
        if day >= cutoff:
            rows.append((day, value))

    rows.sort()
    return rows


def fetch_many_daily(
    symbols: Iterable[str], years: int = 2
) -> dict[str, list[tuple[date, float]]]:
    """批量取日线，单个失败不影响其它。"""
    out: dict[str, list[tuple[date, float]]] = {}
    for symbol in symbols:
        try:
            out[symbol] = fetch_daily(symbol, years=years)
            print(f"    {symbol}: {len(out[symbol])} 个交易日")
        except (YahooError, ValueError) as exc:
            print(f"    {symbol}: 失败 ({exc})")
        time.sleep(0.6)  # 温和限速
    return out
