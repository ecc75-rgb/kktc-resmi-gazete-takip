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


# Only certificate issuer URLs on known public CA domains are allowed.
# AIA certificates are untrusted until OpenSSL validates the complete chain.
CA_DOMAINS = (
    "digicert.com", "sectigo.com", "comodoca.com", "comodoca.net",
    "globalsign.com", "globalsign.net", "letsencrypt.org", "pki.goog",
    "entrust.net", "entrust.com", "ssl.com", "godaddy.com", "starfieldtech.com",
    "certum.pl", "turktrust.com.tr", "e-tugra.com.tr", "kamusm.gov.tr",
    "buypass.com", "identrust.com", "geotrust.com", "thawte.com",
)
SITE_HOST = urllib.parse.urlsplit(SITE_URL).hostname
_site_context: ssl.SSLContext | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _openssl(*args: str, input_data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["openssl", *args], input=input_data, capture_output=True,
        timeout=8, check=True,
    ).stdout


def _issuer_urls(cert: bytes) -> list[str]:
    output = _openssl("x509", "-noout", "-ext", "authorityInfoAccess", input_data=cert)
    return re.findall(r"CA Issuers\s*-\s*URI:([^\s]+)", output.decode("ascii", "replace"))


def _download_issuer(url: str) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username or parsed.password
        or parsed.port not in (None, 80, 443)
        or not any(host == domain or host.endswith("." + domain) for domain in CA_DOMAINS)
    ):
        raise ValueError("Sertifika sağlayıcısı izin listesinde değil")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(url, timeout=5) as response:
        data = response.read(131073)
    if len(data) > 131072:
        raise ValueError("Sertifika dosyası çok büyük")
    try:
        return _openssl("x509", "-inform", "DER", "-outform", "PEM", input_data=data)
    except subprocess.CalledProcessError:
        return _openssl("x509", "-inform", "PEM", "-outform", "PEM", input_data=data)


def _repair_site_chain() -> ssl.SSLContext:
    # This connection obtains a certificate ONLY, not website content.
    # The leaf and any fetched issuer certificates must pass normal PKI
    # and hostname validation before we make a verified HTTPS request.
    assert SITE_HOST
    leaf = ssl.get_server_certificate((SITE_HOST, 443), timeout=5).encode("ascii")
    chain: list[bytes] = []
    current = leaf
    with tempfile.TemporaryDirectory() as directory:
        leaf_file = Path(directory) / "leaf.pem"
        chain_file = Path(directory) / "chain.pem"
        leaf_file.write_bytes(leaf)
        for _ in range(4):
            urls = _issuer_urls(current)
            issuer = None
            for url in urls:
                try:
                    candidate = _download_issuer(url)
                    if candidate != leaf and candidate not in chain:
                        issuer = candidate
                        break
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
            if issuer is None:
                break
            chain.append(issuer)
            chain_file.write_bytes(b"".join(chain))
            try:
                _openssl(
                    "verify", "-purpose", "sslserver", "-verify_hostname", SITE_HOST,
                    "-untrusted", str(chain_file), str(leaf_file),
                )
            except subprocess.CalledProcessError:
                current = issuer
                continue
            context = ssl.create_default_context()
            # Do not trust an intermediate as a root; require a normal root chain.
            if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
                context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
            context.load_verify_locations(cadata=b"".join(chain).decode("ascii"))
            return context
    raise SiteUnavailable("Basımevi sertifika zinciri güvenilir köke kadar doğrulanamadı")


def request(
    url: str,
    data: bytes | None = None,
    timeout: int = 40,
    attempts: int = 3,
) -> bytes:
    global _site_context
    is_site = urllib.parse.urlsplit(url).hostname == SITE_HOST and data is None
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
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=_site_context if is_site else None) as response:
                    return response.read()
            except urllib.error.URLError as exc:
                if not is_site or not isinstance(exc.reason, ssl.SSLCertVerificationError):
                    raise
                # Normal verification failed; try the CA's missing intermediate.
                # Telegram never uses this fallback.
                _site_context = _repair_site_chain()
                with urllib.request.urlopen(req, timeout=timeout, context=_site_context) as response:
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
    seen: set[tuple[str, str]] = set()

    for match in PDF_LINK_RE.finditer(page):
        href = html.unescape(match.group("href"))
        pdf_number_match = re.search(r"/(\d{1,4})\.pdf(?:\?|$)", href, re.IGNORECASE)
        number = pdf_number_match.group(1) if pdf_number_match else match.group("number")
        issue_date = match.group("date")
        key = (number, issue_date)
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            {
                "number": number,
                "date": issue_date,
                "url": urllib.parse.urljoin(SITE_URL, href),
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
    lines.extend(["", f"PDF: {issue['url']}", f"Ana sayfa: {SITE_URL}"])
    return "\n".join(lines)[:4000]


def main() -> int:
    state = load_state()

    if os.environ.get("SEND_TEST", "").lower() == "true":
        saved_issue = {
            "number": str(state.get("last_number", "—")),
            "date": str(state.get("last_date", "—")),
            "url": str(state.get("last_url", SITE_URL)),
            "summary": "",
        }
        telegram_send(issue_message(saved_issue, test=True))
        print("Test bildirimi tüm kayıtlı Telegram alıcılarına gönderildi.")
        return 0

    issues: list[dict[str, str]] | None = None
    last_site_error: SiteUnavailable | None = None

    for burst_attempt in range(4):
        try:
            issues = fetch_issues()
            if burst_attempt:
                print(f"Basımevi sitesi {burst_attempt + 1}. hızlı denemede yeniden erişilebilir oldu.")
            break
        except SiteUnavailable as exc:
            last_site_error = exc
            if burst_attempt < 3:
                print(
                    f"UYARI: Site cevap vermedi. 25 saniye sonra hızlı tekrar "
                    f"denenecek ({burst_attempt + 1}/4)."
                )
                time.sleep(25)

    if issues is None:
        print(
            "UYARI: Basımevi sitesi kısa hızlı takip boyunca cevap vermedi. "
            f"Sonraki planlı kontrolde yeniden denenecek. ({last_site_error})"
        )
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
        if len(ordered) > 5:
            listing = "\n".join(f"{issue['number']} — {issue['date']}" for issue in ordered)
            message = (
                f"📰 Resmî Gazete takibi yeniden güncellendi\n"
                f"Listede {len(ordered)} yeni sayı bulundu.\n\n"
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
