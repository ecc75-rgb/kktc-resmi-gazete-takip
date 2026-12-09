#!/usr/bin/env python3
"""KKTC Devlet Basımevi'ni izler ve yeni Resmî Gazete için Telegram bildirimi gönderir."""

from __future__ import annotations

import html
import json
import os
import re
import signal
import ssl
import subprocess
import tempfile
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

SITE_URL = "https://basimevi.gov.ct.tr/"
STATE_PATH = Path(__file__).with_name("state.json")
USER_AGENT = "Mozilla/5.0 (compatible; KKTC-Resmi-Gazete-Monitor/1.0)"
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


class SiteUnavailable(RuntimeError):
    """İzlenen site geçici olarak cevap vermediğinde kullanılır."""


def _request_deadline_exceeded(_signum: int, _frame: Any) -> None:
    """Bir HTTP isteğinin kesin süre sınırını aşmasını engeller."""
    raise TimeoutError("HTTP isteği kesin süre sınırını aştı")


SITE_HOST = urllib.parse.urlsplit(SITE_URL).hostname
# Published by Let's Encrypt: YR1 -> Root YR (cross-signed) -> ISRG Root X1.
# These are intermediates, not new trust anchors.
CA_CHAIN_URLS = (
    "https://letsencrypt.org/certs/gen-y/int-yr1.pem",
    "https://letsencrypt.org/certs/gen-y/root-yr-by-x1.pem",
)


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


def repaired_tls_context() -> ssl.SSLContext:
    # Download only fixed CA-published certificates using normal HTTPS.
    # Validate both against the existing system roots before loading them.
    certs: list[bytes] = []
    for url in CA_CHAIN_URLS:
        with urllib.request.urlopen(url, timeout=6, context=ssl.create_default_context()) as response:
            if response.geturl() != url:
                raise SiteUnavailable("Sertifika sağlayıcısı beklenmeyen yönlendirme döndürdü")
            pem = response.read(65537)
        if len(pem) > 65536 or pem.count(b"-----BEGIN CERTIFICATE-----") != 1:
            raise SiteUnavailable("Geçersiz ara sertifika")
        certs.append(pem)
    with tempfile.TemporaryDirectory() as directory:
        intermediate = Path(directory) / "yr1.pem"
        cross_signed = Path(directory) / "yr-cross.pem"
        intermediate.write_bytes(certs[0])
        cross_signed.write_bytes(certs[1])
        for command in (
            ["openssl", "verify", str(cross_signed)],
            ["openssl", "verify", "-untrusted", str(cross_signed), str(intermediate)],
        ):
            result = subprocess.run(command, capture_output=True, timeout=5, check=True)
    context = ssl.create_default_context()
    if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
        context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=b"\n".join(certs).decode("ascii"))
    return context


def read_official(req: urllib.request.Request, timeout: int) -> bytes:
    if req.data is not None or not is_official_url(req.full_url):
        raise ValueError("Geçersiz Basımevi isteği")
    verified = urllib.request.build_opener(
        OfficialOnlyRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )
    try:
        with verified.open(req, timeout=timeout) as response:
            content = response.read()
        print("Basımevi HTTPS: sistem sertifikaları ile doğrulandı.")
        return content
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise
        print("Basımevi HTTPS: eksik YR1 / Root YR zinciri tamamlanıyor.")
    context = repaired_tls_context()
    verified = urllib.request.build_opener(
        OfficialOnlyRedirect(), urllib.request.HTTPSHandler(context=context)
    )
    with verified.open(req, timeout=timeout) as response:
        content = response.read()
    print("Basımevi HTTPS: YR1 → Root YR → ISRG Root X1 zinciri ve alan adı doğrulandı.")
    return content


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
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, subprocess.SubprocessError, SiteUnavailable) as exc:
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


class GazetteTableParser(HTMLParser):
    """Collect each table row separately; never match links across rows."""
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict[str, Any]]] = []
        self.stack: list[dict[str, Any]] = []
        self.anchors: list[dict[str, Any]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.stack.append({"cells": [], "cell": None})
        elif tag in ("td", "th") and self.stack:
            cell = {"text": [], "links": []}
            self.stack[-1]["cells"].append(cell)
            self.stack[-1]["cell"] = cell
        elif tag == "a" and self.stack:
            cell = self.stack[-1]["cell"]
            if cell is not None:
                anchor = {"href": dict(attrs).get("href") or "", "text": []}
                cell["links"].append(anchor)
                self.anchors.append(anchor)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchors:
            self.anchors.pop()
        elif tag in ("td", "th") and self.stack:
            self.stack[-1]["cell"] = None
        elif tag == "tr" and self.stack:
            row = self.stack.pop()
            if row["cells"]:
                self.rows.append(row["cells"])

    def handle_data(self, data):
        for row in self.stack:
            if row["cell"] is not None:
                row["cell"]["text"].append(data)
        for anchor in self.anchors:
            anchor["text"].append(data)


def normalized(parts: list[str]) -> str:
    return SPACE_RE.sub(" ", " ".join(parts)).strip()


def parse_issues(page: str) -> list[dict[str, str]]:
    parser = GazetteTableParser()
    parser.feed(page)
    issues: dict[tuple[int, int], dict[str, str]] = {}
    for row in parser.rows:
        # Publication number and date are in the first two columns. Nested
        # content tables are ignored unless they independently satisfy both.
        if len(row) < 2:
            continue
        number = normalized(row[0]["text"])
        issue_date = normalized(row[1]["text"])
        if not re.fullmatch(r"\d{1,4}", number) or not re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", issue_date):
            continue
        try:
            published = datetime.strptime(issue_date, "%d.%m.%Y").date()
        except ValueError:
            continue
        if published > date.today():
            continue
        pdf_url = ""
        for cell in row:
            for anchor in cell["links"]:
                href = urllib.parse.urljoin(SITE_URL, anchor["href"])
                if not is_official_url(href):
                    continue
                path = urllib.parse.unquote(urllib.parse.urlsplit(href).path)
                # Official archive also uses revision filenames, e.g. 129_1.pdf.
                match = re.search(r"/(\d{4})/(\d{1,4})(?:_\d+)?\.pdf$", path, re.I)
                if match and int(match[1]) == published.year and int(match[2]) == int(number):
                    pdf_url = href
                    break
            if pdf_url:
                break
        if not pdf_url:
            # Report the actual public links to distinguish missing links from
            # legacy filename variations. Never infer an unpublished PDF.
            candidates = [
                urllib.parse.urljoin(SITE_URL, anchor["href"])
                for cell in row for anchor in cell["links"]
                if anchor["href"] and is_official_url(urllib.parse.urljoin(SITE_URL, anchor["href"]))
            ]
            print(f"UYARI: Aynı satırda doğrulanmış PDF yok: {number} — {issue_date}; bağlantılar: {candidates[:5]}")
            continue
        key = (published.year, int(number))
        if key in issues:
            continue
        issues[key] = {
            "number": str(int(number)),
            "date": issue_date,
            "url": pdf_url,
            "summary": " ".join(normalized(cell["text"]) for cell in row[2:])[:850].strip(),
        }
    return sorted(issues.values(), key=issue_order, reverse=True)


def fetch_issues() -> list[dict[str, str]]:
    page_url = f"{SITE_URL}?_monitor={int(time.time())}"
    page = request(page_url, timeout=40, attempts=1).decode("utf-8", errors="replace")
    issues = parse_issues(page)
    if not issues:
        raise RuntimeError("Resmî Gazete tablosundaki aynı satıra ait sayı, tarih ve PDF eşleşmeleri bulunamadı.")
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
    # A parser regression must not silently mark a very incomplete archive OK.
    if len(issues) < min(20, max(1, old_order[1])) and latest["date"].endswith(str(old_order[0])):
        print(f"HATA: Resmî tablo beklenenden az kayıt içeriyor: {len(issues)}", file=sys.stderr)
        return 1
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
