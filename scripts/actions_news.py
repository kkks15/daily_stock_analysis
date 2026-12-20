"""Keyless news for a single Actions run, using the app's SearXNG JSON interface."""
import html
import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from lxml import etree as ElementTree

SHANGHAI = ZoneInfo("Asia/Shanghai")
TIMEOUT = (4, 12)


def clean(value):
    return " ".join(re.sub(r"<[^>]*>", " ", html.unescape(value or "")).split())[:500]


def terms(query):
    """Keep the issuer, turn the app's lists of synonyms into alternatives."""
    words = query.split()
    if not words:
        return "", []
    if words[0] in {"A股", "股市", "大盘", "市场"}:
        return query, []
    if len(words) < 2 or not re.search(r"[\u4e00-\u9fff]", words[0]):
        return query, []
    rest = [w for w in words[1:] if not re.fullmatch(r"\d{6}", w)]
    if not rest or rest[0] in {"最新", "股票"}:
        return words[0], []
    if "公司公告" in rest:
        return words[0], ["公告", "披露"]
    if len(rest) >= 3:
        return words[0], rest
    return query, []


def google(subject, keywords, days):
    phrase = " OR ".join(f'"{subject}" {word}' for word in keywords) if keywords else subject
    response = requests.get("https://news.google.com/rss/search", timeout=TIMEOUT, params={
        "q": f"{phrase} when:{days}d", "gl": "CN", "hl": "zh-CN", "ceid": "CN:zh-Hans",
    })
    response.raise_for_status()
    parser = ElementTree.XMLParser(resolve_entities=False, no_network=True)
    root = ElementTree.fromstring(response.content, parser=parser)
    if root.find("channel") is None:
        raise ValueError("Missing RSS channel")
    for item in root.findall("./channel/item")[:50]:
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate", "")).astimezone(SHANGHAI)
        except (TypeError, ValueError, OverflowError):
            continue
        url = item.findtext("link", "")
        if not url.startswith("https://news.google.com/"):
            continue
        yield stamp, clean(item.findtext("title")), clean(item.findtext("description")), url


def eastmoney(subject, keywords, days):
    section = "cmsArticleWebOld"
    args = {"keyword": subject, "type": [section], "client": "web", "clientType": "web",
            "clientVersion": "curr", "param": {section: {"searchScope": "default",
            "sort": "date", "pageIndex": 1, "pageSize": 15, "preTag": "", "postTag": ""}}}
    response = requests.get("https://search-api-web.eastmoney.com/search/jsonp",
                            params={"cb": "news", "param": json.dumps(args, ensure_ascii=False)},
                            timeout=TIMEOUT)
    response.raise_for_status()
    body = response.content.decode("utf-8").strip().rstrip(";")
    data = json.loads(body[body.index("{"):body.rindex("}") + 1])
    for item in data["result"][section]:
        code = str(item.get("code", ""))
        if not code.isdigit():
            continue
        try:
            stamp = datetime.strptime(item["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI)
        except (KeyError, TypeError, ValueError):
            continue
        title, text = clean(item.get("title")), clean(item.get("content"))
        yield stamp, title, text, f"https://finance.eastmoney.com/a/{code}.html"


def search(query, days):
    subject, keywords = terms(query)
    issuer = subject != query and not any(ch.isspace() for ch in subject)
    now = datetime.now(SHANGHAI)
    results, errors, seen = [], [], set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {fn.__name__: pool.submit(list, fn(subject, keywords, days)) for fn in (google, eastmoney)}
        for name, task in tasks.items():
            try:
                rows = task.result()
            except Exception as exc:
                logging.warning("News source %s failed: %s", name, type(exc).__name__)
                errors.append(name)
                continue
            for stamp, title, content, url in rows:
                if not now - timedelta(days=days) <= stamp <= now or not title or title in seen:
                    continue
                # RSS can match only the last OR term, including unrelated sports headlines.
                if issuer and subject not in title + content:
                    continue
                if keywords and not any(word in title + content for word in keywords):
                    continue
                seen.add(title)
                results.append(dict(title=title, content=content or title, url=url,
                                    publishedDate=stamp.isoformat(), engine=name))
    results.sort(key=lambda row: row["publishedDate"], reverse=True)
    return {"results": results[:20], "unresponsive_engines": errors if len(errors) == 2 else []}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Avoid recording stock names and queries in runner logs.

    def do_GET(self):
        path = urlparse(self.path)
        params = parse_qs(path.query)
        query = params.get("q", [""])[0].strip()
        if path.path != "/search" or not 0 < len(query) <= 300:
            return self.send_error(400)
        days = {"day": 1, "week": 7, "month": 30, "year": 180}.get(params.get("time_range", [""])[0], 7)
        body = json.dumps(search(query, days), ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Path(sys.argv[1]).write_text(f"http://127.0.0.1:{server.server_port}\n", encoding="utf-8")
        server.serve_forever()
