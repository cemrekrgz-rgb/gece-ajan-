import datetime
import email.utils
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip_depth += 1
        elif tag.lower() in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript") and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self):
        raw = html.unescape("".join(self.parts))
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        text = "\n".join(line for line in lines if line)
        return re.sub(r"\n{3,}", "\n\n", text).strip()


class FihristParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self._in_item = False
        self._depth = 0
        self._in_link = False
        self._href = ""
        self._text_parts = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        attrs_dict = dict(attrs)
        if tag_l == "div":
            cls = attrs_dict.get("class", "")
            if not self._in_item and re.search(r"\bfihrist-item\b", cls):
                self._in_item = True
                self._depth = 1
                return
            if self._in_item:
                self._depth += 1
        if self._in_item and tag_l == "a" and not self._in_link:
            href = (attrs_dict.get("href") or "").strip()
            if href:
                self._in_link = True
                self._href = href
                self._text_parts = []

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if self._in_item and tag_l == "a" and self._in_link:
            title = html.unescape("".join(self._text_parts)).strip()
            title = re.sub(r"^[\s\u2013\u2014\-]+", "", title).strip()
            if title and self._href:
                self.items.append((title, self._href))
            self._in_link = False
            self._href = ""
            self._text_parts = []
        if self._in_item and tag_l == "div":
            self._depth -= 1
            if self._depth <= 0:
                self._in_item = False
                self._depth = 0

    def handle_data(self, data):
        if self._in_item and self._in_link:
            self._text_parts.append(data)


def log(message):
    print(message, flush=True)


def fetch_bytes(url, headers=None, timeout=30, retries=2, retry_delay=2.0):
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(retry_delay * (attempt + 1))
    raise RuntimeError(f"{type(last_error).__name__}: {last_error}")


def decode_html(raw_bytes, url=""):
    if "/eskiler/" in url:
        return raw_bytes.decode("windows-1254", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("windows-1254", errors="replace")


def html_to_text(raw_html):
    parser = TextExtractor()
    parser.feed(raw_html)
    return parser.get_text()


def get_turkey_now():
    tz_tr = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz_tr)


def parse_item_date(date_str):
    if not date_str:
        return None
    s = date_str.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s[:25], fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone(datetime.timezone.utc)
        except Exception:
            continue
    return None


def is_within_24h(date_str, now_utc):
    dt = parse_item_date(date_str)
    if dt is None:
        return True
    diff = now_utc - dt
    return datetime.timedelta(hours=-6) <= diff <= datetime.timedelta(hours=24)


def strip_tags(text):
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def read_lines_file(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(raw_bytes, source_name, limit, cutoff_utc, filter_24h=True):
    root = ET.fromstring(raw_bytes)
    items = []

    channel = root.find("channel")
    entries = channel.findall("item") if channel is not None else []
    if not entries:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns) or root.findall("{http://www.w3.org/2005/Atom}entry")

    for entry in entries:
        def find_text(names):
            for n in names:
                el = entry.find(n)
                if el is not None and el.text:
                    return el.text.strip()
            return ""

        title = strip_tags(find_text(["title"]))
        link = find_text(["link"])
        if not link:
            link_el = entry.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = (link_el.attrib.get("href") or "").strip()

        pub_date = find_text([
            "pubDate",
            "published",
            "updated",
            "{http://purl.org/dc/elements/1.1/}date",
        ])
        desc = strip_tags(find_text([
            "description",
            "summary",
            "{http://www.w3.org/2005/Atom}summary",
            "{http://purl.org/dc/elements/1.1/}description",
        ]))

        if filter_24h and not is_within_24h(pub_date, cutoff_utc):
            continue
        if not title or not link:
            continue

        items.append({
            "title": title,
            "url": link,
            "date": pub_date or cutoff_utc.strftime("%Y-%m-%d"),
            "source": source_name,
            "summary": desc[:200],
        })
        if len(items) >= limit:
            break
    return items


def fetch_resmi_gazete(date_str_iso, status_list):
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_str_iso}"
    log("Resmî Gazete okunuyor...")
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        text = decode_html(raw, url)
        parser = FihristParser()
        parser.feed(text)
        items = []
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append({
                "title": title,
                "url": full_url,
                "date": date_str_iso,
                "source": "Resmî Gazete",
                "summary": "",
            })
        status_list.append(f"Resmî Gazete: {len(items)} madde")
        log(f"{len(items)} madde alındı (Resmî Gazete)")
        return items
    except Exception as exc:
        status_list.append(f"Resmî Gazete: HATA ({exc})")
        log(f"Resmî Gazete okunamadı: {exc}")
        return []


def fetch_ogm_rss(now_utc, status_list):
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    log("OGM duyuru RSS okunuyor...")
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        items = parse_rss_items(raw, "OGM Duyurular", limit=15, cutoff_utc=now_utc, filter_24h=True)
        status_list.append(f"OGM Duyurular: {len(items)} madde")
        log(f"{len(items)} madde alındı (OGM Duyurular)")
        return items
    except Exception as exc:
        status_list.append(f"OGM Duyurular: HATA ({exc})")
        log(f"OGM RSS okunamadı: {exc}")
        return []


def fetch_google_news(interests, now_utc, status_list):
    items = []
    for topic in interests:
        query = urllib.parse.quote(topic)
        url = f"https://news.google.com/rss/search?q={query}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        log(f"Google Haberler aranıyor: {topic}...")
        try:
            raw = fetch_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, "Google Haberler", limit=5, cutoff_utc=now_utc, filter_24h=True)
            items.extend(found)
            status_list.append(f"Google Haberler ({topic}): {len(found)} madde")
            log(f"{len(found)} madde alındı (Google Haberler - {topic})")
        except Exception as exc:
            status_list.append(f"Google Haberler ({topic}): HATA ({exc})")
            log(f"Google Haberler hatası ({topic}): {exc}")
    return items


def fetch_extra_rss(rss_urls, now_utc, status_list):
    if not rss_urls:
        status_list.append("Ek RSS kaynakları: atlandı (dosya boş veya yok)")
        return []
    items = []
    for url in rss_urls:
        host = urllib.parse.urlparse(url).netloc or url
        log(f"Ek RSS okunuyor: {host}...")
        try:
            raw = fetch_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, host, limit=10, cutoff_utc=now_utc, filter_24h=True)
            items.extend(found)
            status_list.append(f"RSS ({host}): {len(found)} madde")
            log(f"{len(found)} madde alındı ({host})")
        except Exception as exc:
            status_list.append(f"RSS ({host}): HATA ({exc})")
            log(f"Ek RSS hatası ({host}): {exc}")
    return items


def fetch_seen_urls(repo, token):
    seen = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    log("Önceki bülten bağlantıları kontrol ediliyor...")
    try:
        raw = fetch_bytes(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=30,
            retries=2,
        )
        issues = json.loads(raw.decode("utf-8", errors="replace"))
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                seen.add(match.rstrip(".,;"))
        log(f"{len(seen)} önceki bağlantı bulundu")
    except Exception as exc:
        log(f"Önceki issue bağlantıları okunamadı: {exc}")
    return seen


def call_gemini_raw(prompt, api_key, model_name, timeout=180):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}]
    }).encode("utf-8")
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    last_error = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates yanıtı")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p).strip()
            if not text:
                raise RuntimeError("Boş metin yanıtı")
            return text
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_error = RuntimeError(f"HTTP {exc.code}: {err_body}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                log(f"Gemini {exc.code} hatası ({model_name}), 20 sn bekleniyor...")
                time.sleep(20)
            else:
                break
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                log(f"Gemini hatası ({model_name}), 20 sn bekleniyor...")
                time.sleep(20)
            else:
                break
    raise last_error


def call_gemini_with_fallback(prompt, api_key, primary_model, fallback_model):
    try:
        return call_gemini_raw(prompt, api_key, primary_model, timeout=180), primary_model, None
    except Exception as primary_err:
        log(f"Birincil model başarısız ({primary_model}), yedek model deneniyor ({fallback_model})...")
        try:
            text = call_gemini_raw(prompt, api_key, fallback_model, timeout=180)
            note = f"Birincil model ({primary_model}) hata verdi ({primary_err}); yedek model ({fallback_model}) kullanıldı."
            return text, fallback_model, note
        except Exception as fallback_err:
            raise RuntimeError(
                f"Birincil ({primary_model}): {primary_err} | Yedek ({fallback_model}): {fallback_err}"
            )


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:idx + 1])
    raise ValueError("Tamamlanmamış JSON dizisi")


def create_github_issue(repo, token, owner, title, body):
    url = f"https://api.github.com/repos/{repo}/issues"
    payload_obj = {"title": title, "body": body}
    if owner:
        payload_obj["assignees"] = [owner]
    payload = json.dumps(payload_obj).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return resp_data.get("html_url", ""), resp_data.get("number", "")


def send_email_bulletin(gmail_addr, app_password, subject, markdown_body, issue_url):
    if not gmail_addr or not app_password:
        log("Gmail bilgileri eksik, e-posta atlandı.")
        return
    clean_password = app_password.replace(" ", "")
    plain_text = f"{markdown_body}\n\nGitHub Issue: {issue_url}\n"

    html_lines = []
    for line in markdown_body.splitlines():
        s = line.strip()
        if s.startswith("### "):
            html_lines.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            html_lines.append(f"<h2>{html.escape(s[3:])}</h2>")
        elif s.startswith("- "):
            content = s[2:]
            content = re.sub(
                r"\*\*\[([^\]]+)\]\(([^)]+)\)\*\*",
                lambda m: f'<a href="{html.escape(m.group(2))}"><strong>{html.escape(m.group(1))}</strong></a>',
                content,
            )
            html_lines.append(f"<p>&bull; {content}</p>")
        elif s:
            html_lines.append(f"<p>{html.escape(s)}</p>")
    if issue_url:
        html_lines.append(f'<hr><p><a href="{html.escape(issue_url)}">GitHub Issue Bağlantısı</a></p>')
    html_body = "<html><body>" + "\n".join(html_lines) + "</body></html>"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.set_content(plain_text)
    msg.add_alternative(html_body, subtype="html")

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
            server.login(gmail_addr, clean_password)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main():
    now_tr = get_turkey_now()
    now_utc = now_tr.astimezone(datetime.timezone.utc)
    iso_date = now_tr.strftime("%Y-%m-%d")
    tr_date = now_tr.strftime("%d.%m.%Y")

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen")
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash")
    gmail_addr = os.environ.get("GMAIL_ADDRESS", "")
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "")

    log("İlgi alanları ve kaynak dosyaları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_rss = read_lines_file("kaynaklar.txt")

    status_list = []
    raw_items = []
    raw_items.extend(fetch_resmi_gazete(iso_date, status_list))
    raw_items.extend(fetch_ogm_rss(now_utc, status_list))
    raw_items.extend(fetch_google_news(interests, now_utc, status_list))
    raw_items.extend(fetch_extra_rss(extra_rss, now_utc, status_list))

    seen_urls = fetch_seen_urls(repo, token)

    deduped = []
    seen_in_run = set()
    for item in raw_items:
        url = item["url"].rstrip(".,;")
        if url in seen_in_run or url in seen_urls:
            continue
        seen_in_run.add(url)
        item["summary"] = (item.get("summary") or "")[:200]
        deduped.append(item)
        if len(deduped) >= 60:
            break

    log(f"Filtrelenmiş toplam {len(deduped)} madde hazır.")
    status_section = "\n## Kaynak durumu\n" + "\n".join(f"- {s}" for s in status_list)

    if not deduped:
        issue_title = f"Günlük bülten - {tr_date}"
        body = f"Bugün yeni madde bulunamadı.{status_section}"
        issue_url, _ = create_github_issue(repo, token, owner, issue_title, body)
        send_email_bulletin(gmail_addr, gmail_pass, issue_title, body, issue_url)
        return

    numbered_catalog = [
        {
            "numara": i + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "kisa_aciklama": it["summary"],
        }
        for i, it in enumerate(deduped)
    ]

    selection_prompt = (
        "Sen bir haber ve mevzuat küratörüsün. Yalnızca aşağıdaki listedeki numaraları kullanarak "
        "her ilgi alanı için en ilgili en fazla 3 madde seç (toplamda en fazla 10 madde). "
        "Listede olmayan madde numarası uydurma.\n"
        "Yanıtı YALNIZCA şu JSON formatında ver, başka metin yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(numbered_catalog, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    model_notes = []
    try:
        selection_text, used_model, note = call_gemini_with_fallback(
            selection_prompt, api_key, primary_model, fallback_model
        )
        if note:
            model_notes.append(note)
        selections = extract_json_array(selection_text)
    except Exception as exc:
        log(f"Gemini seçim hatası: {exc}")
        preview_lines = [
            f"- {it['title']} ({it['source']}, {it['date']}) - {it['url']}"
            for it in deduped[:20]
        ]
        report_body = (
            f"Kullanılan model ayarları: birincil={primary_model}, yedek={fallback_model}\n"
            f"Hata: {exc}\n"
            f"{status_section}\n\n"
            "## Toplanan başlıklar (ilk 20)\n" + "\n".join(preview_lines)
        )
        issue_url, _ = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", report_body)
        send_email_bulletin(gmail_addr, gmail_pass, "Gemini'ye ulaşılamadı", report_body, issue_url)
        return

    chosen_map = {}
    chosen_indices = set()
    for entry in selections:
        if not isinstance(entry, dict):
            continue
        topic = str(entry.get("ilgi_alani") or "").strip()
        nums = entry.get("maddeler") or []
        valid_nums = []
        for n in nums:
            if isinstance(n, int) and 1 <= n <= len(deduped):
                valid_nums.append(n)
                chosen_indices.add(n)
        if topic:
            chosen_map[topic] = valid_nums[:3]

    if not chosen_indices:
        log("Seçilecek madde bulunamadı, özet çağrısı atlanıyor.")
        issue_title = f"Günlük bülten - {tr_date}"
        body = f"Bugün ilgi alanlarıyla eşleşen yeni madde seçilmedi.{status_section}"
        issue_url, _ = create_github_issue(repo, token, owner, issue_title, body)
        send_email_bulletin(gmail_addr, gmail_pass, issue_title, body, issue_url)
        return

    log("Gemini seçiminden sonra 5 saniye bekleniyor...")
    time.sleep(5)

    contents_by_num = {}
    for num in sorted(chosen_indices):
        item = deduped[num - 1]
        log(f"İçerik getiriliyor (#{num}): {item['title'][:60]}...")
        try:
            raw_page = fetch_bytes(item["url"], timeout=30, retries=2)
            page_text = html_to_text(decode_html(raw_page, item["url"]))[:1500]
        except Exception as exc:
            log(f"Sayfa açılamadı (#{num}): {exc}")
            page_text = f"Başlık: {item['title']}\nAçıklama: {item['summary']}"
        contents_by_num[num] = {
            "numara": num,
            "baslik": item["title"],
            "baglanti": item["url"],
            "kaynak": item["source"],
            "tarih": item["date"],
            "icerik": page_text,
        }

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe bir günlük bülten (Markdown) yaz. "
        "Bilgi uydurma. Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim kuralları:\n"
        "- Her ilgi alanı için bir ara başlık kullan (### İlgi Alanı).\n"
        "- Her maddeyi şu biçimde yaz:\n"
        "  - **[Başlık](bağlantı)** [Kaynak adı] · tarih\n"
        "    2-3 cümlelik Türkçe özet; son cümle bu maddenin kullanıcı için neden önemli olduğunu açıklasın.\n"
        '- Seçili maddesi olmayan ilgi alanı için tam olarak "Bugün yeni bir şey yok." yaz.\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Seçim eşleşmesi:\n{json.dumps([{'ilgi_alani': k, 'maddeler': v} for k, v in chosen_map.items()], ensure_ascii=False)}\n\n"
        f"Maddeler ve içerikleri:\n{json.dumps(list(contents_by_num.values()), ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin_md, used_model, note = call_gemini_with_fallback(
            summary_prompt, api_key, primary_model, fallback_model
        )
        if note:
            model_notes.append(note)
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        preview_lines = [
            f"- {it['title']} ({it['source']}, {it['date']}) - {it['url']}"
            for it in deduped[:20]
        ]
        report_body = (
            f"Kullanılan model ayarları: birincil={primary_model}, yedek={fallback_model}\n"
            f"Hata: {exc}\n"
            f"{status_section}\n\n"
            "## Toplanan başlıklar (ilk 20)\n" + "\n".join(preview_lines)
        )
        issue_url, _ = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", report_body)
        send_email_bulletin(gmail_addr, gmail_pass, "Gemini'ye ulaşılamadı", report_body, issue_url)
        return

    model_info = f"\n- Kullanılan Gemini modeli: {used_model}"
    if model_notes:
        model_info += "\n- Model notu: " + " | ".join(model_notes)

    final_body = f"{bulletin_md.strip()}\n{status_section}{model_info}"
    issue_title = f"Günlük bülten - {tr_date}"

    log("GitHub issue açılıyor...")
    issue_url, issue_num = create_github_issue(repo, token, owner, issue_title, final_body)
    log(f"Issue oluşturuldu: #{issue_num} ({issue_url})")

    send_email_bulletin(gmail_addr, gmail_pass, issue_title, final_body, issue_url)
    log("Tamamlandı.")


if __name__ == "__main__":
    main()
