#!/usr/bin/env python3
"""KKTC Devlet Basımevi'ni izler ve yeni Resmî Gazete için Telegram bildirimi gönderir."""

from __future__ import annotations

import html
import json
import os
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any

SITE_URL = "https://basimevi.gov.ct.tr/"
STATE_PATH = Path(__file__).with_name("state.json")
USER_AGENT = "Mozilla/5.0 (compatible; KKTC-Resmi-Gazete-Monitor/1.0)"
PDF_LINK_RE = re.compile(
    r"""<a\b[^>]*href=["'](?P<href>[^"']*\.pdf(?:\?[^"']*)?)["'][^>]*>
        \s*(?:<[^>]+>\s*)*(?P<number>\d{1,4})\s*(?:</[^>]+>\s*)*
        </a>(?P<tail>.{0,1500}?)
        (?P<date>\d{1,2}\.\d{1,2}\.\d{4})""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


class SiteUnavailable(RuntimeError):
    """İzlenen site geçici olarak cevap vermediğinde kullanılır."""


def _request_deadline_exceeded(_signum: int, _frame: Any) -> None:
    """Bir HTTP isteğinin kesin süre sınırını aşmasını engeller."""
    raise TimeoutError("HTTP isteği kesin süre sınırını aştı")


SITE_HOST = urllib.parse.urlsplit(SITE_URL).hostname
_site_tls_warning = False


def is_official_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https" and parsed.hostname == SITE_HOST
        and parsed.port in (None, 443) and not parsed.username and not parsed.password
    )


class OfficialOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_official_url(newurl):
            raise urllib.error.URLError("Basımevi dışındaki yönlendirme reddedildi")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_official(req: urllib.request.Request, timeout: int) -> bytes:
    global _site_tls_warning
    # Scope the temporary exception to this public read-only official host.
    # No Telegram credentials, cookies or POST requests use this opener.
    if req.data is not None or not is_official_url(req.full_url):
        raise ValueError("Geçersiz Basımevi isteği")
    verified = urllib.request.build_opener(
        OfficialOnlyRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )
    try:
        with verified.open(req, timeout=timeout) as response:
            return response.read()
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise
        print("UYARI: Basımevi TLS sertifikası doğrulanamadı; yalnızca herkese açık resmî sayfa için geçici istisna kullanılıyor.")
        _site_tls_warning = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        fallback = urllib.request.build_opener(
            OfficialOnlyRedirect(), urllib.request.HTTPSHandler(context=context)
        )
        with fallback.open(req, timeout=timeout) as response:
            return response.read()


def request(
    url: str,
    data: bytes | None = None,
    timeout: int = 40,
    attempts: int = 3,
) -> bytes:
    is_site = is_official_url(url) and data is None
    headers = {
        "User-Agent": USER_AGENT,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers)
    last_error: Exception | None = None
    for attempt in range(attempts):
        previous_handler = signal.signal(signal.SIGALRM, _request_deadline_exceeded)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            if is_site:
                return read_official(req, timeout)
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, SiteUnavailable) as exc:
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(3 * (attempt + 1))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
    safe_target = SITE_URL if is_site else (urllib.parse.urlsplit(url).hostname or "HTTP")
    raise SiteUnavailable(f"İstek başarısız: {safe_target} ({last_error})")


def clean_text(raw: str) -> str:
    raw = re.sub(r"<(?:script|style)\b.*?</(?:script|style)>", " ", raw, flags=re.I | re.S)
    return SPACE_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw))).strip()


def extract_summary(page: str, match: re.Match[str], number: str, issue_date: str) -> str:
    row_start = page.rfind("<tr", 0, match.start())
    row_end = page.find("</tr>", match.end())
    if row_start == -1 or row_end == -1 or row_end - row_start > 30000:
        return ""
    text = clean_text(page[row_start:row_end])
    text = re.sub(rf"^\s*{re.escape(number)}\s*", "", text)
    text = text.replace(issue_date, "", 1).strip(" |:-")
    return text[:850].rstrip()


def fetch_issues() -> list[dict[str, str]]:
    cache_buster = int(time.time())
    page_url = f"{SITE_URL}?_monitor={cache_buster}"
    page = request(page_url, timeout=40, attempts=1).decode("utf-8", errors="replace")
    issues: list[dict[str, str]] = []
    seen: set[tuple[int, int]] = set()

    for match in PDF_LINK_RE.finditer(page):
        href = html.unescape(match.group("href"))
        pdf_number_match = re.search(r"/(\d{1,4})\.pdf(?:\?|$)", href, re.IGNORECASE)
        number = match.group("number")
        if pdf_number_match and int(pdf_number_match.group(1)) != int(number):
            print(f"UYARI: Sayı/PDF uyuşmazlığı atlandı: {number} / {pdf_number_match.group(1)}")
            continue
        issue_date = match.group("date")
        pdf_url = urllib.parse.urljoin(SITE_URL, href)
        if not is_official_url(pdf_url):
            continue
        try:
            published = datetime.strptime(issue_date, "%d.%m.%Y").date()
        except ValueError:
            continue
        if published > date.today():
            continue
        # A newspaper number is unique within its publication year.
        # Keep the first entry in the official newest-first list.
        key = (published.year, int(number))
        if key in seen:
            print(f"UYARI: Tekrarlanan sayı atlandı: {number} — {issue_date}")
            continue
        seen.add(key)
        issues.append(
            {
                "number": number,
                "date": issue_date,
                "url": pdf_url,
                "tls_warning": "yes" if _site_tls_warning else "",
                "summary": extract_summary(page, match, number, issue_date),
            }
        )

    if not issues:
        raise RuntimeError("Sayfadaki Resmî Gazete kayıtları bulunamadı; site yapısı değişmiş olabilir.")
    return issues


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        raise RuntimeError("state.json bulunamadı.")
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def telegram_send(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids: list[str] = []

    for env_name in ("TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID_2"):
        chat_id = os.environ.get(env_name, "").strip()
        if chat_id and chat_id not in chat_ids:
            chat_ids.append(chat_id)

    if not token or not chat_ids:
        raise RuntimeError("Telegram bot tokeni veya alıcı Chat ID bilgisi ayarlanmamış.")

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    for chat_id in chat_ids:
        payload = urllib.parse.urlencode(
            {
                "chat_id": chat_id,
                "text": message,
                "disable_web_page_preview": "true",
            }
        ).encode()
        response = json.loads(request(endpoint, data=payload).decode("utf-8"))
        if not response.get("ok"):
            raise RuntimeError(f"{chat_id} alıcısına Telegram bildirimi başarısız: {response}")


def issue_order(issue: dict[str, str]) -> tuple[int, int]:
    """Yayınları yıl ve sayı ile sıralar; sitenin eski liste göstermesine karşı kullanılır."""
    date_match = re.search(r"(\d{4})$", issue.get("date", ""))
    if not date_match:
        raise RuntimeError(f"Geçersiz Resmî Gazete tarihi: {issue.get('date')}")
    return int(date_match.group(1)), int(issue["number"])


def state_order(state: dict[str, Any]) -> tuple[int, int]:
    date_match = re.search(r"(\d{4})$", str(state.get("last_date", "")))
    if not date_match:
        raise RuntimeError(f"Geçersiz kayıt tarihi: {state.get('last_date')}")
    return int(date_match.group(1)), int(state["last_number"])


def issue_message(issue: dict[str, str], test: bool = False) -> str:
    heading = "✅ Test başarılı" if test else "📰 Yeni KKTC Resmî Gazete yayımlandı"
    lines = [
        heading,
        "",
        f"Sayı: {issue['number']}",
        f"Tarih: {issue['date']}",
    ]
    if issue.get("summary"):
        lines.extend(["", f"İçerik: {issue['summary']}"])
    if issue.get("tls_warning"):
        lines.extend(["", "Not: Basımevi bağlantısının SSL sertifikası doğrulanamadı; haberde kullanmadan önce resmî belgeyi kontrol edin."])
    lines.extend(["", f"PDF: {issue['url']}", f"Ana sayfa: {SITE_URL}"])
    return "\n".join(lines)[:4000]


def main() -> int:
    state = load_state()

    if os.environ.get("SEND_TEST", "").lower() == "true":
        saved_issue = {
            "number": str(state.get("last_number", "—")),
            "date": str(state.get("last_date", "—")),
            "url": str(state.get("last_url")) if is_official_url(str(state.get("last_url", ""))) else SITE_URL,
            "summary": "",
        }
        telegram_send(issue_message(saved_issue, test=True))
        print("Test bildirimi tüm kayıtlı Telegram alıcılarına gönderildi.")
        return 0

    try:
        issues = fetch_issues()
        print(f"Resmî kaynak okundu: {len(issues)} sayı.")
    except (SiteUnavailable, RuntimeError, ValueError) as official_error:
        print(f"HATA: Resmî kaynak okunamadı: {official_error}", file=sys.stderr)
        return 1

    latest = max(issues, key=issue_order)
    old_order = state_order(state)
    latest_order = issue_order(latest)

    if latest_order < old_order:
        print(
            "UYARI: Basımevi sitesi eski bir liste gösteriyor; kayıt geriye alınmadı. "
            f"Kayıtlı son sayı: {state['last_number']}, sitede görünen: {latest['number']}."
        )
    elif latest_order == old_order:
        if (
            latest["date"] != str(state.get("last_date", ""))
            or latest["url"] != str(state.get("last_url", ""))
        ):
            state.update(
                {
                    "last_date": latest["date"],
                    "last_url": latest["url"],
                    "updated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
                }
            )
            print(f"Sayı {latest['number']} için tarih/bağlantı bilgisi sessizce güncellendi.")
        else:
            print(f"Yeni sayı yok. Son sayı: {latest['number']} — {latest['date']}")
    else:
        new_issues = [
            issue
            for issue in issues
            if old_order < issue_order(issue) <= latest_order
        ]
        if not new_issues:
            new_issues = [latest]

        ordered = sorted(new_issues, key=issue_order)
        # Avoid flooding both chats after a long outage. Preserve normal per-issue
        # notifications for ordinary updates, and summarize a large backlog.
        if len(ordered) > 5 or (latest_order[0] == old_order[0] and latest_order[1] - old_order[1] > 5):
            listing = "\n".join(f"{issue['number']} — {issue['date']}" for issue in ordered)
            message = (
                f"📰 Resmî Gazete takibi yeniden güncellendi\n"
                f"Önceki kayıt: {state['last_number']} — {state['last_date']}.\n"
                f"Listede {len(ordered)} yeni sayı bulundu (liste eksik olabilir).\n\n"
                f"{listing}\n\nEn güncel gazete:\n{issue_message(latest)}"
            )
            telegram_send(message[:4000])
            print(f"Toplu bildirim gönderildi: {len(ordered)} sayı; son sayı {latest['number']}")
        else:
            for issue in ordered:
                telegram_send(issue_message(issue))
                print(f"Bildirim gönderildi: {issue['number']} — {issue['date']}")

        state.update(
            {
                "last_number": latest["number"],
                "last_date": latest["date"],
                "last_url": latest["url"],
                "updated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
            }
        )

    heartbeat = date.fromisoformat(state.get("heartbeat_at", "1970-01-01"))
    if (date.today() - heartbeat).days >= 45:
        state["heartbeat_at"] = date.today().isoformat()
        print("45 günlük etkinlik kaydı yenilendi.")

    save_state(state)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        raise SystemExit(1)
