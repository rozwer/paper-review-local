"""Per-request translations. Never translate uploaded files or review content."""
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

MESSAGES = json.loads(Path(__file__).with_name("messages.json").read_text(encoding="utf-8"))


def language(tag):
    parts = tag.strip().lower().replace("_", "-").split(".", 1)[0].split("-")
    if parts[0] == "zh":
        return "zh-Hant" if parts[1:2] in (["hant"], ["tw"], ["mo"], ["hk"]) else "zh-Hans"
    return parts[0] if parts[0] in ("ja", "en") else None


SYSTEM = next((language(os.getenv(k, "")) for k in ("PAPER_REVIEW_LANG", "LC_ALL", "LC_MESSAGES", "LANG")
               if language(os.getenv(k, ""))), "ja")
current = ContextVar("language", default=SYSTEM)


def select(headers, url):
    query = parse_qs(urlsplit(url).query)
    cookies = dict(part.strip().split("=", 1) for part in headers.get("Cookie", "").split(";") if "=" in part)
    for value in (headers.get("X-Paper-Language", ""), query.get("lang", [""])[0], cookies.get("paper_review_lang", "")):
        if code := language(value):
            return code
    best, priority = SYSTEM, 0
    for item in headers.get("Accept-Language", "").split(","):
        tag, _, options = item.partition(";")
        try:
            weight = float(options.strip().removeprefix("q=") or 1)
        except ValueError:
            continue
        if weight > priority and (code := language(tag)):
            best, priority = code, weight
    return best


def tr(key):
    return MESSAGES[current.get()][key]


def render(template):
    code = current.get()
    page = re.sub(r"\{\{(\w+)\}\}", lambda m: code if m[1] == "lang" else tr(m[1]), template)
    data = json.dumps(MESSAGES[code], ensure_ascii=False).replace("<", "\\u003c")
    return page.replace("/* messages */ null", data)


def error(message):
    if current.get() == "ja":
        return message
    for key, value in MESSAGES["ja"].items():
        if value == message:
            return tr(key)
    for token, key in (
        ("引用が", "ambiguous"), ("件目", "invalidSuggestion"), ("1〜100", "proposalCount"),
        ("選び直", "chooseAgain"), ("原稿が変わ", "wrongVersion"), ("PDFが変わ", "wrongVersion"),
        ("Tailscale CLI", "tsCli"), ("Tailscale Serve", "tsServe"), ("空きポート", "tsPort"),
        ("ログイン名", "tsLogin"), ("Tailscale", "tsConnect"), ("送信先", "tsDevice"),
        ("共有を終了", "tsStop"), ("ファイル名", "filename"), ("タイムアウト", "timeout"),
        ("変換", "convert"), ("ファイル", "inputType"), ("No comments", "needComments"),
        ("PDF", "invalidPdf")
    ):
        if token in message:
            return tr(key)
    return tr("failed")
