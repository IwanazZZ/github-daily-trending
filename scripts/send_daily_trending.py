#!/usr/bin/env python3
"""Fetch daily GitHub Trending (Top 10) + recent hot AI/LLM/Agent repos and deliver via:
- Static feed files (--write-site docs) for iPhone Shortcuts + Notes / Safari (GitHub Pages)
- Email via SMTP (iPhone Mail / iCloud / QQ / 163 / Gmail)
- iPhone Bark (BARK_URL)
- WeChat via PushPlus (PUSHPLUS_TOKEN) or ServerChan (SERVERCHAN_KEY)

Zero external dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

CN_TZ = dt.timezone(dt.timedelta(hours=8))

HEADERS_HTML = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    decoded = html.unescape(no_tags)
    return re.sub(r"\s+", " ", decoded).strip()


def truncate_text(text: str, max_chars: int = 80) -> str:
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def has_mostly_chinese(text: str) -> bool:
    if not text:
        return True
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    return cjk >= 4 and (cjk / max(len(text), 1)) >= 0.15


def _translate_google_gtx(text: str) -> str:
    q = urllib.parse.quote(text)
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q={q}"
    req = urllib.request.Request(url, headers={"User-Agent": HEADERS_HTML["User-Agent"]})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()


def _translate_google_clients5(text: str) -> str:
    q = urllib.parse.quote(text)
    url = f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=auto&tl=zh-CN&q={q}"
    req = urllib.request.Request(url, headers={"User-Agent": HEADERS_HTML["User-Agent"]})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, list) and first:
            return str(first[0]).strip()
        if isinstance(first, str):
            return first.strip()
    return ""


def _translate_mymemory(text: str) -> str:
    # MyMemory free endpoint caps single queries at 500 bytes; trim safely if needed.
    trimmed = text[:450].strip()
    q = urllib.parse.quote(trimmed)
    url = f"https://api.mymemory.translated.net/get?q={q}&langpair=en|zh-CN"
    req = urllib.request.Request(url, headers={"User-Agent": HEADERS_HTML["User-Agent"]})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if int(data.get("responseStatus", 0) or 0) != 200:
        raise RuntimeError(f"MyMemory status={data.get('responseStatus')}")
    out = (data.get("responseData") or {}).get("translatedText", "").strip()
    if not out or "MYMEMORY WARNING" in out.upper():
        raise RuntimeError("MyMemory quota/warning")
    return html.unescape(out)


def enrich_chinese_descriptions(items: list[dict], enabled: bool = True) -> None:
    providers = [
        ("google_gtx", _translate_google_gtx),
        ("mymemory", _translate_mymemory),
        ("google_clients5", _translate_google_clients5),
    ]
    disabled_providers: set[str] = set()
    stats: dict[str, int] = {"skipped_zh": 0, "fallback_en": 0}

    for item in items:
        orig = (item.get("description") or "").strip()
        if not orig:
            item["description_zh"] = ""
            continue
        if not enabled or has_mostly_chinese(orig):
            item["description_zh"] = orig
            stats["skipped_zh"] += 1
            continue

        translated = ""
        for name, fn in providers:
            if name in disabled_providers:
                continue
            try:
                res = fn(orig)
                if res and has_mostly_chinese(res):
                    translated = res
                    stats[name] = stats.get(name, 0) + 1
                    break
            except Exception as exc:
                print(f"[translate] {name} failed ({exc}); switching to next provider.")
                disabled_providers.add(name)

        if translated:
            item["description_zh"] = translated
        else:
            item["description_zh"] = orig
            stats["fallback_en"] += 1

    print(f"[translate] summary: {stats}")


def fetch_github_trending(limit: int = 10) -> tuple[list[dict], str | None]:
    url = "https://github.com/trending?since=daily"
    req = urllib.request.Request(url, headers=HEADERS_HTML)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            content = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return [], f"获取 GitHub Trending 失败: {exc}"

    articles = re.findall(r'<article class="Box-row">[\s\S]*?</article>', content)
    items: list[dict] = []
    for block in articles:
        repo_m = re.search(r'<h2[^>]*>[\s\S]*?<a[^>]*href="/([^"/?#]+/[^"/?#]+)"', block)
        if not repo_m:
            continue
        repo = repo_m.group(1).strip()

        desc_m = re.search(r'<p\s+class="[^"]*col-9[^"]*">([\s\S]*?)</p>', block)
        desc = clean_html_text(desc_m.group(1)) if desc_m else ""

        lang_m = re.search(r'itemprop="programmingLanguage"[^>]*>([^<]+)<', block)
        lang = clean_html_text(lang_m.group(1)) if lang_m else "Unknown"

        stars_m = re.search(r'href="/[^"]+/stargazers"[^>]*>([\s\S]*?)</a>', block)
        stars = clean_html_text(stars_m.group(1)) if stars_m else "-"

        forks_m = re.search(r'href="/[^"]+/forks"[^>]*>([\s\S]*?)</a>', block)
        forks = clean_html_text(forks_m.group(1)) if forks_m else "-"

        today_m = re.search(r"([\d,]+\s+stars\s+today)", block)
        stars_today = today_m.group(1).strip() if today_m else ""

        items.append(
            {
                "rank": len(items) + 1,
                "repo": repo,
                "url": f"https://github.com/{repo}",
                "language": lang,
                "stars": stars,
                "forks": forks,
                "stars_today": stars_today,
                "description": desc,
            }
        )
        if len(items) >= limit:
            break

    return items, None


def fetch_ai_hot_repos(limit: int = 8, lookback_days: int = 14) -> tuple[list[dict], str | None]:
    since_date = (dt.datetime.now(CN_TZ) - dt.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    query = urllib.parse.quote(f"(ai OR llm OR agent OR mcp) created:>={since_date}")
    url = f"https://api.github.com/search/repositories?q={query}&sort=stars&order=desc&per_page={limit}"

    headers = {
        "User-Agent": "Daily-GitHub-Trending-Push",
        "Accept": "application/vnd.github+json",
    }
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return [], f"获取近期 AI 热点项目失败: {exc}"

    items: list[dict] = []
    for raw in payload.get("items", [])[:limit]:
        created_raw = raw.get("created_at", "")
        created_date = created_raw[:10] if len(created_raw) >= 10 else ""
        items.append(
            {
                "repo": raw.get("full_name", ""),
                "url": raw.get("html_url", ""),
                "language": raw.get("language") or "Unknown",
                "stars": f"{raw.get('stargazers_count', 0):,}",
                "forks": f"{raw.get('forks_count', 0):,}",
                "created_at": created_date,
                "topics": (raw.get("topics") or [])[:5],
                "description": (raw.get("description") or "").strip(),
            }
        )
    return items, None


def render_html(
    date_str: str,
    trending: list[dict],
    trending_err: str | None,
    ai_hot: list[dict],
    ai_err: str | None,
) -> str:
    trending_repos = {item["repo"].lower() for item in trending}

    def esc(val: str) -> str:
        return html.escape(val or "")

    trending_rows = []
    for item in trending:
        today_badge = (
            f'<span style="display:inline-block;background:#dcfce7;color:#166534;'
            f'font-size:12px;font-weight:600;padding:2px 8px;border-radius:999px;margin-left:6px;">'
            f'+{esc(item["stars_today"].replace(" stars today", ""))} 今日</span>'
            if item["stars_today"]
            else ""
        )
        zh_desc = item.get("description_zh") or item["description"]
        orig_desc = item["description"]
        if zh_desc and orig_desc and zh_desc != orig_desc:
            desc_html = (
                f'<div style="color:#0f4c81;font-size:14.5px;font-weight:600;line-height:1.6;margin-top:8px;">{esc(zh_desc)}</div>'
                f'<div style="color:#9ca3af;font-size:12px;line-height:1.45;margin-top:4px;">原文：{esc(orig_desc)}</div>'
            )
        elif zh_desc:
            desc_html = f'<div style="color:#0f4c81;font-size:14.5px;font-weight:600;line-height:1.6;margin-top:8px;">{esc(zh_desc)}</div>'
        else:
            desc_html = '<div style="color:#9ca3af;font-size:13px;margin-top:6px;">（暂无简介）</div>'
        trending_rows.append(
            f"""
            <div style="border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px;margin-bottom:12px;background:#ffffff;">
              <div style="font-size:16px;font-weight:700;line-height:1.4;">
                <span style="color:#2563eb;margin-right:6px;">#{item["rank"]}</span>
                <a href="{esc(item["url"])}" style="color:#111827;text-decoration:none;">{esc(item["repo"])}</a>
              </div>
              <div style="margin-top:6px;font-size:12px;color:#6b7280;">
                <span style="display:inline-block;background:#f3f4f6;color:#374151;padding:2px 8px;border-radius:999px;margin-right:6px;">{esc(item["language"])}</span>
                <span>★ {esc(item["stars"])}</span>
                <span style="margin-left:10px;">⑂ {esc(item["forks"])}</span>
                {today_badge}
              </div>
              {desc_html}
            </div>
            """
        )

    trending_section = (
        f'<p style="color:#b91c1c;">{esc(trending_err)}</p>'
        if (trending_err and not trending_rows)
        else "\n".join(trending_rows)
    )

    ai_rows = []
    for item in ai_hot:
        in_top10 = (
            '<span style="display:inline-block;background:#dbeafe;color:#1d4ed8;'
            'font-size:11px;font-weight:600;padding:2px 7px;border-radius:999px;margin-left:6px;">同时入选 Top 10</span>'
            if item["repo"].lower() in trending_repos
            else ""
        )
        topics_html = "".join(
            f'<span style="display:inline-block;background:#f5f3ff;color:#5b21b6;'
            f'font-size:11px;padding:2px 7px;border-radius:999px;margin:4px 4px 0 0;">{esc(t)}</span>'
            for t in item["topics"]
        )
        zh_desc = item.get("description_zh") or item["description"]
        orig_desc = item["description"]
        if zh_desc and orig_desc and zh_desc != orig_desc:
            desc_html = (
                f'<div style="color:#0f4c81;font-size:14.5px;font-weight:600;line-height:1.6;margin-top:8px;">{esc(zh_desc)}</div>'
                f'<div style="color:#9ca3af;font-size:12px;line-height:1.45;margin-top:4px;">原文：{esc(orig_desc)}</div>'
            )
        elif zh_desc:
            desc_html = f'<div style="color:#0f4c81;font-size:14.5px;font-weight:600;line-height:1.6;margin-top:8px;">{esc(zh_desc)}</div>'
        else:
            desc_html = '<div style="color:#9ca3af;font-size:13px;margin-top:6px;">（暂无简介）</div>'
        ai_rows.append(
            f"""
            <div style="border:1px solid #ede9fe;border-radius:10px;padding:14px 16px;margin-bottom:12px;background:#faf8ff;">
              <div style="font-size:15px;font-weight:700;line-height:1.4;">
                <a href="{esc(item["url"])}" style="color:#111827;text-decoration:none;">{esc(item["repo"])}</a>
                {in_top10}
              </div>
              <div style="margin-top:6px;font-size:12px;color:#6b7280;">
                <span style="display:inline-block;background:#f3f4f6;color:#374151;padding:2px 8px;border-radius:999px;margin-right:6px;">{esc(item["language"])}</span>
                <span>★ {esc(item["stars"])}</span>
                <span style="margin-left:10px;">⑂ {esc(item["forks"])}</span>
                <span style="margin-left:10px;">创建于 {esc(item["created_at"])}</span>
              </div>
              {desc_html}
              {f'<div style="margin-top:4px;">{topics_html}</div>' if topics_html else ''}
            </div>
            """
        )

    ai_section = (
        f'<p style="color:#b91c1c;">{esc(ai_err)}</p>'
        if (ai_err and not ai_rows)
        else "\n".join(ai_rows)
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>GitHub 每日热点日报（{esc(date_str)}）</title>
</head>
<body style="margin:0;padding:0;background:#f9fafb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;color:#111827;">
  <div style="max-width:680px;margin:0 auto;padding:24px 16px;">
    <div style="background:linear-gradient(135deg,#111827 0%,#1f2937 100%);color:#ffffff;border-radius:14px;padding:22px 24px;margin-bottom:20px;">
      <div style="font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#93c5fd;">GitHub Daily Digest</div>
      <h1 style="margin:6px 0 0 0;font-size:22px;line-height:1.3;">GitHub 每日热点日报（{esc(date_str)}）</h1>
      <div style="margin-top:8px;font-size:13px;color:#d1d5db;">全站 Trending 日榜 Top 10 + 近 14 天高热度 AI / LLM / Agent 新星项目</div>
    </div>

    <h2 style="font-size:17px;margin:20px 0 12px 0;color:#111827;">一、GitHub 全站热门 Top 10</h2>
    {trending_section}

    <h2 style="font-size:17px;margin:24px 0 12px 0;color:#111827;">二、近期高热度 AI / 大模型 / Agent 新星</h2>
    {ai_section}

    <div style="margin-top:24px;padding-top:14px;border-top:1px solid #e5e7eb;font-size:12px;color:#9ca3af;text-align:center;">
      由 GitHub Actions 自动生成 · 数据来源：
      <a href="https://github.com/trending?since=daily" style="color:#6b7280;">GitHub Trending</a> &amp; GitHub Search API
    </div>
  </div>
</body>
</html>
"""


def render_notes_html(
    date_str: str,
    trending: list[dict],
    trending_err: str | None,
    ai_hot: list[dict],
    ai_err: str | None,
) -> str:
    """Semantic rich HTML tuned for Apple Notes via iPhone Shortcuts ('Make Rich Text from HTML').

    Note: iOS Apple Notes intentionally normalizes custom CSS font colors to preserve Light/Dark mode
    readability, while faithfully keeping headings, bold, italic, links, blockquotes, and spacing.
    Visual hierarchy here relies on bold Chinese summaries + blockquote italic English + clean spacing.
    """
    trending_repos = {item["repo"].lower() for item in trending}

    def esc(val: str) -> str:
        return html.escape(val or "")

    blocks: list[str] = [
        f"<h1><b>GitHub 每日热点日报（{esc(date_str)}）</b></h1>",
        "<p>全站热门 Top 10 ＋ 近 14 天高热度 AI / Agent 新星</p>",
        "<br />",
        "<h2><b>🔥 一、GitHub 全站热门 Top 10</b></h2>",
    ]

    if trending:
        for item in trending:
            today_str = (
                f" · 今日 +{esc(item['stars_today'].replace(' stars today', ''))}"
                if item["stars_today"]
                else ""
            )
            blocks.append(
                f'<h3><b>{item["rank"]}. <a href="{esc(item["url"])}">{esc(item["repo"])}</a></b></h3>'
            )
            blocks.append(
                f"<p>{esc(item['language'])} · ★ {esc(item['stars'])}{today_str}</p>"
            )
            zh_desc = item.get("description_zh") or ""
            orig_desc = item["description"]
            if zh_desc and zh_desc != orig_desc:
                blocks.append(f"<p><b>💡 {esc(zh_desc)}</b></p>")
                if orig_desc:
                    blocks.append(f"<blockquote><i>{esc(orig_desc)}</i></blockquote>")
            elif orig_desc:
                blocks.append(f"<p><b>💡 {esc(orig_desc)}</b></p>")
            blocks.append("<br />")
    elif trending_err:
        blocks.append(f"<p>{esc(trending_err)}</p>")

    blocks.append("<hr />")
    blocks.append("<h2><b>🤖 二、近期高热度 AI / 大模型 / Agent 新星</b></h2>")

    if ai_hot:
        for idx, item in enumerate(ai_hot, 1):
            tag = " [同时入选 Top 10]" if item["repo"].lower() in trending_repos else ""
            blocks.append(
                f'<h3><b>{idx}. <a href="{esc(item["url"])}">{esc(item["repo"])}</a>{tag}</b></h3>'
            )
            blocks.append(
                f"<p>{esc(item['language'])} · ★ {esc(item['stars'])} · 创建于 {esc(item['created_at'])}</p>"
            )
            zh_desc = item.get("description_zh") or ""
            orig_desc = item["description"]
            if zh_desc and zh_desc != orig_desc:
                blocks.append(f"<p><b>💡 {esc(zh_desc)}</b></p>")
                if orig_desc:
                    blocks.append(f"<blockquote><i>{esc(orig_desc)}</i></blockquote>")
            elif orig_desc:
                blocks.append(f"<p><b>💡 {esc(orig_desc)}</b></p>")
            blocks.append("<br />")
    elif ai_err:
        blocks.append(f"<p>{esc(ai_err)}</p>")

    blocks.append(
        '<p>完整榜单：<a href="https://github.com/trending?since=daily">GitHub Trending</a></p>'
    )

    body = "\n".join(blocks)
    return (
        '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n'
        '  <meta charset="utf-8" />\n'
        f"  <title>GitHub 每日热点日报（{esc(date_str)}）</title>\n"
        "</head>\n"
        '<body style="font-family:-apple-system,\'PingFang SC\',sans-serif;line-height:1.6;">\n'
        f"{body}\n"
        "</body>\n</html>\n"
    )


def render_plain_notes(
    date_str: str,
    trending: list[dict],
    trending_err: str | None,
    ai_hot: list[dict],
    ai_err: str | None,
) -> str:
    """Clean plain text formatted specifically for Apple Notes & iPhone Shortcuts."""
    trending_repos = {item["repo"].lower() for item in trending}
    lines = [
        f"GitHub 每日热点日报（{date_str}）",
        "",
        "一、GitHub 全站热门 Top 10",
        "",
    ]
    if trending:
        for item in trending:
            today = (
                f"｜今日 +{item['stars_today'].replace(' stars today', '')}"
                if item["stars_today"]
                else ""
            )
            lines.append(f"{item['rank']}. {item['repo']}（{item['language']}｜★ {item['stars']}{today}）")
            zh_desc = item.get("description_zh") or item["description"]
            if zh_desc:
                lines.append(f"   中文简介：{zh_desc}")
            if item["description"] and zh_desc != item["description"]:
                lines.append(f"   英文原文：{item['description']}")
            lines.append(f"   {item['url']}")
            lines.append("")
    elif trending_err:
        lines.extend([trending_err, ""])

    lines.extend(["二、近期高热度 AI / 大模型 / Agent 新星", ""])
    if ai_hot:
        for idx, item in enumerate(ai_hot, 1):
            tag = " [同时入选 Top 10]" if item["repo"].lower() in trending_repos else ""
            lines.append(
                f"{idx}. {item['repo']}{tag}（{item['language']}｜★ {item['stars']}｜{item['created_at']}）"
            )
            zh_desc = item.get("description_zh") or item["description"]
            if zh_desc:
                lines.append(f"   中文简介：{zh_desc}")
            if item["description"] and zh_desc != item["description"]:
                lines.append(f"   英文原文：{item['description']}")
            lines.append(f"   {item['url']}")
            lines.append("")
    elif ai_err:
        lines.extend([ai_err, ""])

    lines.append("完整榜单：https://github.com/trending?since=daily")
    return "\n".join(lines).strip() + "\n"


def render_markdown(
    date_str: str,
    trending: list[dict],
    trending_err: str | None,
    ai_hot: list[dict],
    ai_err: str | None,
) -> str:
    trending_repos = {item["repo"].lower() for item in trending}
    lines = [f"# GitHub 每日热点日报（{date_str}）", "", "## 一、GitHub 全站热门 Top 10", ""]
    if trending:
        for item in trending:
            today = (
                f" · 今日 +{item['stars_today'].replace(' stars today', '')}"
                if item["stars_today"]
                else ""
            )
            lines.append(
                f"{item['rank']}. **[{item['repo']}]({item['url']})**（{item['language']} · ★ {item['stars']}{today}）"
            )
            zh_desc = item.get("description_zh") or item["description"]
            if zh_desc:
                lines.append(f"   {zh_desc}")
            lines.append("")
    elif trending_err:
        lines.extend([trending_err, ""])

    lines.extend(["## 二、近期高热度 AI / 大模型 / Agent 新星", ""])
    if ai_hot:
        for idx, item in enumerate(ai_hot, 1):
            tag = "（同时入选 Top 10）" if item["repo"].lower() in trending_repos else ""
            lines.append(
                f"{idx}. **[{item['repo']}]({item['url']})**{tag}（{item['language']} · ★ {item['stars']} · {item['created_at']}）"
            )
            zh_desc = item.get("description_zh") or item["description"]
            if zh_desc:
                lines.append(f"   {zh_desc}")
            lines.append("")
    elif ai_err:
        lines.extend([ai_err, ""])

    lines.append("查看完整榜：[GitHub Trending](https://github.com/trending?since=daily)")
    return "\n".join(lines)


def render_bark_body(trending: list[dict], ai_hot: list[dict], max_bytes: int = 2800) -> str:
    """Compact digest safely under Apple APNs 4KB UTF-8 payload limit."""
    lines: list[str] = ["【全站 Top 10】"]
    for item in trending[:10]:
        today = (
            f" (+{item['stars_today'].replace(' stars today', '')})"
            if item["stars_today"]
            else ""
        )
        desc = truncate_text(item.get("description_zh") or item["description"], 36)
        line = f"{item['rank']}. {item['repo']} [{item['language']}] ★{item['stars']}{today}"
        if desc:
            line += f"\n   {desc}"
        lines.append(line)

    if ai_hot:
        lines.append("")
        lines.append("【近期 AI / Agent 新星】")
        for idx, item in enumerate(ai_hot[:5], 1):
            desc = truncate_text(item.get("description_zh") or item["description"], 32)
            line = f"{idx}. {item['repo']} ★{item['stars']}"
            if desc:
                line += f" - {desc}"
            lines.append(line)

    out_lines: list[str] = []
    used = 0
    for line in lines:
        chunk = (line + "\n").encode("utf-8")
        if used + len(chunk) > max_bytes:
            out_lines.append("…（点击通知查看完整榜）")
            break
        out_lines.append(line)
        used += len(chunk)

    return "\n".join(out_lines).strip()


def write_static_site(
    site_dir: Path,
    date_str: str,
    title: str,
    html_body: str,
    notes_html: str,
    plain_notes: str,
    trending: list[dict],
    ai_hot: list[dict],
) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text(html_body, encoding="utf-8")
    (site_dir / "notes.html").write_text(notes_html, encoding="utf-8")
    (site_dir / "latest.txt").write_text(plain_notes, encoding="utf-8")
    summary_names = ", ".join(item["repo"] for item in trending[:3])
    payload = {
        "date": date_str,
        "title": title,
        "summary": f"Top 3: {summary_names}" if summary_names else title,
        "trending": trending,
        "ai_hot": ai_hot,
    }
    (site_dir / "latest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Wrote static feed to {site_dir} (index.html, notes.html, latest.txt, latest.json).")


def send_bark(title: str, body: str, bark_url: str, target_url: str) -> None:
    cleaned = bark_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    path_parts = [p for p in parsed.path.split("/") if p]
    if not path_parts:
        raise RuntimeError("BARK_URL 格式无效，应为 https://api.day.app/<你的Key>/")

    device_key = path_parts[0]
    endpoint = f"{parsed.scheme}://{parsed.netloc}/push"
    payload = {
        "device_key": device_key,
        "title": title,
        "body": body,
        "group": "GitHub热点",
        "icon": "https://github.githubassets.com/favicons/favicon.png",
        "url": target_url,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    if res.get("code") != 200:
        raise RuntimeError(f"Bark 返回异常: {res}")
    print("Bark iPhone push sent successfully.")


def send_pushplus(title: str, html_body: str, token: str) -> None:
    payload = {
        "token": token.strip(),
        "title": title,
        "content": html_body,
        "template": "html",
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://www.pushplus.plus/send",
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    if res.get("code") != 200:
        raise RuntimeError(f"PushPlus 返回异常: {res}")
    print("PushPlus WeChat push sent successfully.")


def send_serverchan(title: str, markdown_body: str, sendkey: str) -> None:
    key = sendkey.strip()
    m = re.match(r"^sctp(\d+)t", key)
    if m:
        endpoint = f"https://{m.group(1)}.push.ft07.com/send/{key}.send"
    else:
        endpoint = f"https://sctapi.ftqq.com/{key}.send"

    form = urllib.parse.urlencode({"title": title, "desp": markdown_body}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    if res.get("code") != 0:
        raise RuntimeError(f"Server酱 返回异常: {res}")
    print("ServerChan WeChat push sent successfully.")


def send_email(subject: str, text_body: str, html_body: str) -> None:
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    email_to_raw = os.environ.get("EMAIL_TO", "").strip() or smtp_user

    recipients = [addr.strip() for addr in email_to_raw.split(",") if addr.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header("GitHub 每日热点推送", "utf-8")), smtp_user))
    msg["To"] = ", ".join(recipients)

    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    context = ssl.create_default_context()
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30, context=context) as server:
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, recipients, msg.as_string())
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, recipients, msg.as_string())

    print(f"Email sent successfully to: {', '.join(recipients)}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch daily GitHub trending projects and deliver to iPhone Mail / Shortcuts / Bark / WeChat."
    )
    parser.add_argument("--dry-run", action="store_true", help="Fetch and render digest without sending pushes.")
    parser.add_argument("--out", default="", help="Optional HTML output path when using --dry-run.")
    parser.add_argument(
        "--write-site",
        default="",
        help="Optional directory (e.g. docs) to write index.html, latest.txt, and latest.json for GitHub Pages / iPhone Shortcuts.",
    )
    parser.add_argument(
        "--allow-no-push",
        action="store_true",
        help="Exit 0 even if no external push secret (SMTP/Bark/WeChat) is configured (useful when only publishing static site for iPhone Shortcuts).",
    )
    args = parser.parse_args()

    date_str = dt.datetime.now(CN_TZ).strftime("%Y-%m-%d")
    trending, trending_err = fetch_github_trending(limit=10)
    ai_hot, ai_err = fetch_ai_hot_repos(limit=8, lookback_days=14)

    if not trending and not ai_hot:
        print(f"Failed to fetch both sources: trending={trending_err}; ai_hot={ai_err}", file=sys.stderr)
        return 1

    enable_zh = os.environ.get("TRANSLATE_ZH", "1").strip().lower() not in ("0", "false", "no")
    enrich_chinese_descriptions(trending, enabled=enable_zh)
    enrich_chinese_descriptions(ai_hot, enabled=enable_zh)

    title = f"GitHub 每日热点日报（{date_str}）"
    plain_notes = render_plain_notes(date_str, trending, trending_err, ai_hot, ai_err)
    markdown_body = render_markdown(date_str, trending, trending_err, ai_hot, ai_err)
    html_body = render_html(date_str, trending, trending_err, ai_hot, ai_err)
    notes_html = render_notes_html(date_str, trending, trending_err, ai_hot, ai_err)
    bark_body = render_bark_body(trending, ai_hot)

    print(f"Fetched {len(trending)} trending repos and {len(ai_hot)} hot AI repos for {date_str}.")

    if args.write_site:
        write_static_site(
            Path(args.write_site), date_str, title, html_body, notes_html, plain_notes, trending, ai_hot
        )

    if args.dry_run:
        if args.out:
            Path(args.out).write_text(html_body, encoding="utf-8")
            print(f"Saved HTML preview to {args.out}")
        return 0

    bark_url = os.environ.get("BARK_URL", "").strip()
    pushplus_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    serverchan_key = os.environ.get("SERVERCHAN_KEY", "").strip()
    smtp_ready = all(
        os.environ.get(k, "").strip() for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS")
    )

    if not any([bark_url, pushplus_token, serverchan_key, smtp_ready]):
        if args.allow_no_push and args.write_site:
            print("No push secrets configured; static site updated for iPhone Shortcuts / Safari.")
            return 0
        print(
            "未配置任何推送渠道！请在 GitHub Secrets 中至少配置以下之一，或启用 GitHub Pages 配合 iPhone 快捷指令：\n"
            "  - SMTP_HOST + SMTP_USER + SMTP_PASS（iPhone 自带邮件 / 任意邮箱）\n"
            "  - BARK_URL（iPhone Bark 原生推送）\n"
            "  - PUSHPLUS_TOKEN / SERVERCHAN_KEY（微信推送）",
            file=sys.stderr,
        )
        return 1

    target_url = os.environ.get("REPORT_URL", "").strip() or "https://github.com/trending?since=daily"
    errors: list[str] = []

    if smtp_ready:
        try:
            send_email(title, plain_notes, html_body)
        except Exception as exc:
            errors.append(f"Email: {exc}")

    if bark_url:
        try:
            send_bark(title, bark_body, bark_url, target_url)
        except Exception as exc:
            errors.append(f"Bark: {exc}")

    if pushplus_token:
        try:
            send_pushplus(title, html_body, pushplus_token)
        except Exception as exc:
            errors.append(f"PushPlus: {exc}")

    if serverchan_key:
        try:
            send_serverchan(title, markdown_body, serverchan_key)
        except Exception as exc:
            errors.append(f"ServerChan: {exc}")

    if errors:
        for err in errors:
            print(f"Push error -> {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
