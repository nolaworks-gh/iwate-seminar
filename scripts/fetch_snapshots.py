#!/usr/bin/env python3
"""情報源のページを取得して、テキストのスナップショットを書き出す。

GitHub Actions（.github/workflows/fetch-snapshots.yml）から毎週実行する。
data/fetch_targets.json の各情報源について、
  1. 一覧ページ（と extra_urls）を取得する
  2. 催し物らしいリンク（follow_pattern に合う、またはリンク文字列に催し物の語を含む）を max_follow 件までたどる
  3. 集約サイトは、記事ページから外部の主催者ページへもう1段たどる
取得前に robots.txt を確認し、拒否されているページや、robots.txt を読めないホストは取得しない。

出力（--out で指定したディレクトリ）：
  index.md       … 情報源ごとの取得結果の一覧
  status.json    … 同じ内容の機械可読版
  <slug>.md      … 情報源ごとの本文テキストとリンク一覧
"""

import argparse
import datetime as dt
import io
import json
import re
import sys
import time
import urllib.robotparser
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader
except ImportError:  # PDF は読めなくても続ける
    PdfReader = None

UA = "iwate-seminar-calendar-bot/1.0 (+https://github.com/nolaworks-gh/iwate-seminar)"
TIMEOUT = 30
DELAY = 1.5  # 同じホストへの連続アクセスの間隔（秒）
MAX_TEXT = 15000  # 1ページあたりの本文の上限（文字）
MAX_PDF_PAGES = 6
EVENT_WORDS = re.compile(
    "セミナー|講座|説明会|研修|商談会|交流会|フォーラム|塾|ワークショップ|講演|勉強会|"
    "シンポジウム|訓練|相談会|イベント|開催|募集|参加者|受講"
)
SKIP_HOSTS = re.compile(
    r"(facebook|twitter|x|instagram|youtube|line|google|apple|adobe|linkedin|note)\.(com|me|jp)$"
)
SKIP_EXT = re.compile(r"\.(jpg|jpeg|png|gif|svg|zip|docx?|xlsx?|pptx?|mp4|mp3)$", re.I)

JST = dt.timezone(dt.timedelta(hours=9))

session = requests.Session()
session.headers["User-Agent"] = UA
_robots = {}
_last_hit = {}


def host_of(url):
    return (urlparse(url).hostname or "").lower()


def robots_ok(url):
    """robots.txt で許可されていれば True。読めないホストは取得しない。"""
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = session.get(base + "/robots.txt", timeout=TIMEOUT)
            if r.status_code in (401, 403):
                rp.parse(["User-agent: *", "Disallow: /"])
            elif r.status_code >= 400:
                rp.parse([])  # robots.txt がない → 制限なし
            else:
                rp.parse(r.text.splitlines())
            _robots[base] = rp
        except requests.RequestException as e:
            _robots[base] = e
    rp = _robots[base]
    if isinstance(rp, Exception):
        return False, f"robots.txt を読めない（{type(rp).__name__}）"
    if not rp.can_fetch(UA, url):
        return False, "robots.txt で拒否"
    return True, ""


def polite_get(url):
    h = host_of(url)
    wait = DELAY - (time.time() - _last_hit.get(h, 0))
    if wait > 0:
        time.sleep(wait)
    try:
        return session.get(url, timeout=TIMEOUT)
    finally:
        _last_hit[h] = time.time()


def in_scope(url, scope):
    h = host_of(url)
    if not (h == scope["host"] or h.endswith("." + scope["host"])):
        return False
    path = scope.get("path")
    return not path or urlparse(url).path.startswith(path)


def decode_html(r):
    if r.encoding is None or r.encoding.lower() in ("iso-8859-1", "ascii"):
        r.encoding = r.apparent_encoding
    return r.text


def html_to_text_and_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "iframe", "svg"]):
        t.decompose()
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = urldefrag(urljoin(base_url, a["href"].strip()))[0]
        if not href.startswith("http"):
            continue
        text = " ".join(a.get_text(" ", strip=True).split())
        if href in seen:
            continue
        seen.add(href)
        links.append((text, href))
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = main.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    title = soup.title.get_text(strip=True) if soup.title else ""
    return title, text, links


def pdf_to_text(data):
    if PdfReader is None:
        return "（PDFを読むライブラリがないため本文なし）"
    try:
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages[:MAX_PDF_PAGES]:
            parts.append(page.extract_text() or "")
        text = "\n".join(parts).strip()
        return text or "（PDFから文字を取り出せなかった。画像のみのチラシの可能性）"
    except Exception as e:  # noqa: BLE001
        return f"（PDFを読めなかった：{type(e).__name__}）"


def fetch_page(url):
    """1ページを取得して dict を返す。失敗も dict で返す。"""
    ok, why = robots_ok(url)
    if not ok:
        return {"url": url, "ok": False, "error": why}
    try:
        r = polite_get(url)
    except requests.RequestException as e:
        return {"url": url, "ok": False, "error": f"{type(e).__name__}"}
    if r.status_code >= 400:
        return {"url": url, "ok": False, "error": f"HTTP {r.status_code}"}
    ctype = r.headers.get("Content-Type", "").lower()
    final = r.url
    if "pdf" in ctype or final.lower().endswith(".pdf"):
        return {"url": final, "ok": True, "kind": "pdf", "title": "", "text": pdf_to_text(r.content)[:MAX_TEXT], "links": []}
    if "xml" in ctype and "html" not in ctype:
        return {"url": final, "ok": True, "kind": "xml", "raw": decode_html(r)}
    title, text, links = html_to_text_and_links(decode_html(r), final)
    return {"url": final, "ok": True, "kind": "html", "title": title, "text": text[:MAX_TEXT], "links": links}


def pick_links(links, target, exclude):
    pat = re.compile(target["follow_pattern"]) if target.get("follow_pattern") else None
    picked = []
    for text, href in links:
        if href in exclude or SKIP_EXT.search(urlparse(href).path):
            continue
        if not in_scope(href, target["scope"]):
            continue
        if (pat and pat.search(href)) or EVENT_WORDS.search(text):
            picked.append((text, href))
    return picked[: target.get("max_follow", 10)]


def external_links(page, scope, limit=3):
    out = []
    for text, href in page.get("links", []):
        h = host_of(href)
        if in_scope(href, scope) or SKIP_HOSTS.search(h) or SKIP_EXT.search(urlparse(href).path):
            continue
        if not (h.endswith(".jp") or h.endswith(".com") or h.endswith(".org")):
            continue
        out.append((text, href))
        if len(out) >= limit:
            break
    return out


def rss_items(raw, flt):
    soup = BeautifulSoup(raw, "html.parser")
    items = []
    for it in soup.find_all(["item", "entry"]):
        title = it.find("title").get_text(strip=True) if it.find("title") else ""
        link_tag = it.find("link")
        link = ""
        if link_tag is not None:
            link = link_tag.get("href") or link_tag.get_text(strip=True) or (link_tag.next_sibling or "").strip()
        desc = it.find(["description", "summary", "content"])
        desc = BeautifulSoup(desc.get_text(), "html.parser").get_text(" ", strip=True) if desc else ""
        date = it.find(["pubdate", "dc:date", "updated", "published"])
        date = date.get_text(strip=True) if date else ""
        if flt and flt not in title + desc:
            continue
        items.append({"title": title, "link": link, "desc": desc[:600], "date": date})
    return items


def render_page(p, level="##"):
    lines = [f"{level} {p.get('title') or p['url']}", f"URL: {p['url']}"]
    if not p["ok"]:
        lines.append(f"取得できず：{p['error']}")
        return "\n".join(lines) + "\n"
    if p.get("kind") == "pdf":
        lines.append("（PDF）")
    lines += ["", "```text", p.get("text", ""), "```"]
    if p.get("links"):
        lines += ["", "<details><summary>ページ内のリンク</summary>", ""]
        lines += [f"- [{t or '（文字なし）'}]({h})" for t, h in p["links"][:200]]
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def run_target(t):
    pages, followed = [], []
    status = {"slug": t["slug"], "name": t["name"], "url": t["url"], "ok": False, "pages": 0, "errors": []}
    seeds = [t["url"]] + t.get("extra_urls", [])
    seen = set()
    candidates = []

    for u in seeds:
        p = fetch_page(u)
        seen.add(u)
        if not p["ok"]:
            status["errors"].append(f"{u}：{p['error']}")
            pages.append(p)
            continue
        status["ok"] = True
        if p.get("kind") == "xml":
            items = rss_items(p["raw"], t.get("rss_filter"))
            text = "\n\n".join(f"- {i['title']}（{i['date']}）\n  {i['link']}\n  {i['desc']}" for i in items) or "（該当する項目なし）"
            pages.append({"url": p["url"], "ok": True, "kind": "rss", "title": f"RSS（「{t.get('rss_filter', '')}」を含む項目 {len(items)}件）", "text": text, "links": [(i["title"], i["link"]) for i in items]})
            candidates += [(i["title"], i["link"]) for i in items if i["link"]]
        else:
            pages.append(p)
            candidates += pick_links(p["links"], t, seen)

    for text, href in candidates[: t.get("max_follow", 10)]:
        if href in seen:
            continue
        seen.add(href)
        p = fetch_page(href)
        p.setdefault("title", text)
        followed.append(p)
        if p["ok"] and (t.get("aggregator") or t.get("follow_external")) and p.get("kind") == "html":
            for etext, ehref in external_links(p, t["scope"]):
                if ehref in seen:
                    continue
                seen.add(ehref)
                ep = fetch_page(ehref)
                ep.setdefault("title", etext)
                ep["via"] = p["url"]
                followed.append(ep)

    status["pages"] = sum(1 for p in pages + followed if p["ok"])
    status["followed_errors"] = sum(1 for p in followed if not p["ok"])
    return status, pages, followed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", default="data/fetch_targets.json")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", help="slug をカンマ区切りで指定すると、その情報源だけ取得する")
    args = ap.parse_args()

    import os

    os.makedirs(args.out, exist_ok=True)
    targets = json.load(open(args.targets, encoding="utf-8"))["targets"]
    if args.only:
        keep = set(args.only.split(","))
        targets = [t for t in targets if t["slug"] in keep]

    now = dt.datetime.now(JST)
    statuses = []
    for t in targets:
        print(f"[{t['slug']}] {t['url']}", flush=True)
        try:
            st, pages, followed = run_target(t)
        except Exception as e:  # noqa: BLE001  1か所の失敗で全体を止めない
            st, pages, followed = {"slug": t["slug"], "name": t["name"], "url": t["url"], "ok": False, "pages": 0, "errors": [f"内部エラー：{type(e).__name__}: {e}"]}, [], []
        statuses.append(st)
        body = [f"# {t['name']}", "", f"取得日時：{now:%Y-%m-%d %H:%M} JST", f"一覧URL：{t['url']}", ""]
        body.append("## 一覧ページ\n")
        body += [render_page(p, "###") for p in pages]
        if followed:
            body.append("## たどったページ\n")
            for p in followed:
                if p.get("via"):
                    p["title"] = f"{p.get('title') or p['url']}（{p['via']} からの外部リンク）"
                body.append(render_page(p, "###"))
        with open(os.path.join(args.out, f"{t['slug']}.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(body))
        print(f"  ok={st['ok']} pages={st['pages']} errors={st['errors']}", flush=True)

    with open(os.path.join(args.out, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"fetched_at": now.isoformat(timespec="minutes"), "targets": statuses}, f, ensure_ascii=False, indent=2)
    ok_n = sum(1 for s in statuses if s["ok"])
    lines = [
        "# 情報源スナップショット",
        "",
        f"取得日時：{now:%Y-%m-%d %H:%M} JST ／ 一覧ページを開けた情報源：{ok_n}／{len(statuses)}",
        "",
        "| 情報源 | 結果 | 取得ページ数 | ファイル | 備考 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for s in statuses:
        note = "；".join(s["errors"])[:200]
        lines.append(f"| {s['name']} | {'開けた' if s['ok'] else '開けなかった'} | {s['pages']} | [{s['slug']}.md]({s['slug']}.md) | {note} |")
    with open(os.path.join(args.out, "index.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"done: {ok_n}/{len(statuses)} sources opened")
    return 0


if __name__ == "__main__":
    sys.exit(main())
