import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup
from .storage import Store, now

LOG = logging.getLogger(__name__)
# Official vendor documentation only. Every host here is a first-party domain of the company that makes the
# product; nothing user-generated, no aggregators, no mirrors.
HOSTS = {
    # OpenAI
    "developers.openai.com", "platform.openai.com", "openai.com", "academy.openai.com", "help.openai.com",
    # Anthropic
    "platform.claude.com", "code.claude.com", "docs.anthropic.com", "www.anthropic.com", "academy.claude.com",
    # Google
    "ai.google.dev", "support.google.com", "developers.google.com", "cloud.google.com",
    # Microsoft and GitHub
    "learn.microsoft.com", "support.microsoft.com", "docs.github.com", "github.blog", "github.com",
    # Amazon Web Services
    "docs.aws.amazon.com", "aws.amazon.com",
    # Meta
    "ai.meta.com",
    # xAI
    "docs.x.ai", "help.x.com",
    # Perplexity
    "docs.perplexity.ai", "www.perplexity.ai",
    # Mistral
    "docs.mistral.ai", "help.mistral.ai",
    # DeepSeek, Alibaba, Cohere, IBM
    "api-docs.deepseek.com", "www.alibabacloud.com", "docs.cohere.com", "www.ibm.com", "developer.ibm.com",
    # Tool makers worth following
    "docs.cursor.com", "cursor.com", "www.notion.com", "www.adobe.com", "helpx.adobe.com", "huggingface.co",
    # Vendor newsrooms. Still first-hand - the company announcing its own work - so a quote from here carries
    # the same weight as a quote from its documentation.
    "blog.google", "deepmind.google", "blogs.nvidia.com",
    # Trade press. SECOND-HAND, and the only hosts here that are: these write *about* announcements rather
    # than making them, so they also carry rumour, speculation and the occasional plain error. The quote
    # check still holds - every quote is matched character for character against the page actually fetched -
    # but that only proves the outlet said it, never that the outlet was right. Treated as a deliberate
    # trade for speed, agreed with the operator, not as an oversight.
    "techcrunch.com", "www.theverge.com", "arstechnica.com", "www.technologyreview.com",
}


def valid_url(url: str) -> bool:
    parsed = urlparse(url)
    official_repo = parsed.hostname != "github.com" or parsed.path.split("/")[1:2] in (["openai"], ["anthropics"], ["github"], ["google-gemini"])
    return (official_repo and parsed.scheme == "https" and parsed.hostname in HOSTS
            and not parsed.username and not parsed.password and parsed.port in (None, 443))


def fetch(url: str) -> tuple[str, str]:
    for _ in range(6):
        if not valid_url(url):
            raise ValueError("source_host")
        with requests.get(url, timeout=(10, 30), allow_redirects=False, stream=True,
                          headers={"User-Agent": "AutomationFace/1.0 (personal editorial research)"}) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > 3_000_000:
                    raise ValueError("source_size")
                chunks.append(chunk)
            return url, b"".join(chunks).decode("utf-8", errors="replace")
    raise ValueError("source_redirect")


def seed(store: Store):
    store.execute("UPDATE sources SET url='https://github.com/openai/codex',verified=0,error=NULL WHERE url='https://developers.openai.com/codex/'")
    path = Path(__file__).resolve().parents[1] / "config/sources.json"
    for source in json.loads(path.read_text(encoding="utf-8")):
        store.execute("INSERT OR IGNORE INTO sources(name,url,category) VALUES (?,?,?)",
                      (source["name"], source["url"], source["category"]))


def parse_document(url: str, raw: str) -> tuple[str, str]:
    soup = BeautifulSoup(raw, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else url
    for node in soup(["script", "style", "nav", "footer", "header"]):
        node.decompose()
    main = soup.find("main") or soup.find("article") or soup
    body = main.get_text(" ", strip=True)
    if len(body) < 200:
        raise ValueError("source_empty")
    return title[:500], body[:60000]


def collect(store: Store) -> dict:
    result = {"ok": 0, "failed": 0}
    for source in store.rows("SELECT * FROM sources WHERE enabled=1"):
        try:
            url, raw = fetch(source["url"])
            pages = [(url, raw)]
            if "<rss" in raw[:1000] or "<feed" in raw[:1000]:
                root = ET.fromstring(raw)
                links = [item.findtext("link") for item in root.findall(".//item")]
                links += [n.attrib.get("href") for n in root.findall(".//{http://www.w3.org/2005/Atom}entry/{http://www.w3.org/2005/Atom}link")]
                pages = [fetch(link) for link in links[:5] if link and valid_url(link)]
            if not pages:
                raise ValueError("source_empty")
            for final_url, html in pages:
                title, body = parse_document(final_url, html)
                digest = hashlib.sha256(body.encode()).hexdigest()
                store.execute("""INSERT INTO documents(source_id,url,title,body,digest,fetched)
                  VALUES (?,?,?,?,?,?) ON CONFLICT(url,digest) DO UPDATE SET fetched=excluded.fetched""",
                              (source["id"], final_url, title, body, digest, now()))
                current = store.rows("SELECT id FROM documents WHERE url=? AND digest=?", (final_url, digest))[0]["id"]
                affected = store.rows("""SELECT p.id FROM posts p JOIN documents d ON d.id=p.document_id
                  WHERE d.url=? AND p.document_id<>? AND p.status IN ('pending','approved','error')""", (final_url, current))
                for post in affected:
                    store.execute("""UPDATE posts SET document_id=?,status='pending',revision=revision+1,
                      approved_revision=NULL,asset=NULL,asset_revision=NULL,error='source_changed' WHERE id=?""", (current, post["id"]))
                    store.event(post["id"], "source_changed")
            store.execute("UPDATE sources SET verified=1,error=NULL WHERE id=?", (source["id"],))
            result["ok"] += 1
        except (requests.RequestException, ValueError, ET.ParseError, KeyError):
            LOG.warning("Source collection failed: source_id=%s", source["id"])
            store.execute("UPDATE sources SET error='source_failed' WHERE id=?", (source["id"],))
            result["failed"] += 1
    store.set("collected_at", now())
    return result


def collection_due(store: Store) -> bool:
    """True when sources have not been refreshed within the configured window (default once a day)."""
    if not store.setting("auto_collect", True):
        return False
    last = store.setting("collected_at", "")
    if not last:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
    except ValueError:
        return True
    return age >= timedelta(hours=float(store.setting("auto_collect_hours", 20)))
