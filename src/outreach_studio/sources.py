"""Source material for a campaign: files and web pages the AI reads before writing. Never published.

Each source becomes plain text: PDFs through pdftotext (poppler), Word files from their document.xml, web pages
from their HTML. A PDF without a text layer (a scan) keeps only the file; Gemini reads its pages (agy only).
"""

from __future__ import annotations

import io
import ipaddress
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.parse
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

import httpx

MAX_SOURCE_FILES = 5
MAX_SOURCE_LINKS = 5
MAX_SOURCE_BYTES = 20 * 1024 * 1024
# All sources together, about 250k tokens. agy's agents read files 46 KB per call, so 1M characters is ~22 calls
# for each agent that reads them
MAX_SOURCE_CHARS = 1_000_000
FETCH_TIMEOUT = 20
TEXT_SUFFIXES = {".txt", ".text", ".md", ".markdown"}
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MIN_CHARS_PER_PAGE = 10  # fewer non-space characters than this per page: a scan
_MIN_PAGE_CHARS = 200  # less text than this on a web page: built by JavaScript, or a login wall


class SourceError(ValueError):
    """A source that cannot be read, with a message for the person who added it."""


@dataclass
class Extracted:
    kind: str  # "file" | "url"
    label: str  # the uploaded file's name, or the URL
    ext: str  # pdf | docx | txt | md | html: type of the original
    content_type: str
    text: str  # "" for a scanned PDF
    data: bytes | None = None  # the original, kept for download and for Gemini (uploads and fetched PDFs)
    title: str = ""  # a web page's <title>
    pages: int = 0
    scanned: bool = False  # a PDF without a text layer


def read_sources(
    files: list[tuple[str, bytes]], links: list[str], scanned_ok: bool = True, transport: httpx.BaseTransport | None = None
) -> list[Extracted]:
    """Read uploaded files and fetch links, enforcing the limits. Raises SourceError."""
    if len(files) > MAX_SOURCE_FILES:
        raise SourceError(f"At most {MAX_SOURCE_FILES} source files per campaign")
    if len(links) > MAX_SOURCE_LINKS:
        raise SourceError(f"At most {MAX_SOURCE_LINKS} source links per campaign")
    found = [read_file(name, data) for name, data in files] + [read_url(link, transport) for link in links]
    for s in found:
        if s.scanned and not scanned_ok:
            raise SourceError(
                f"{s.label} is a scanned PDF without text; only Gemini (OUTREACH_LLM_PROVIDER=agy) can read its pages"
            )
    total = sum(len(s.text) for s in found)
    if total > MAX_SOURCE_CHARS:
        raise SourceError(
            f"The sources hold {total:,} characters of text; the limit is {MAX_SOURCE_CHARS:,}. "
            "Upload only the relevant pages."
        )
    return found


def read_file(filename: str, data: bytes) -> Extracted:
    label = _label(filename) or "upload"
    if len(data) > MAX_SOURCE_BYTES:
        raise SourceError(f"{label}: larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MB")
    if not data:
        raise SourceError(f"{label}: the file is empty")
    if b"%PDF-" in data[:1024]:
        text, pages, scanned = pdf_text(data, label)
        return Extracted("file", label, "pdf", "application/pdf", text, data, pages=pages, scanned=scanned)
    if data[:4] == b"PK\x03\x04":
        return Extracted("file", label, "docx", DOCX_TYPE, docx_text(data, label), data)
    suffix = Path(label).suffix.lower()
    if suffix in TEXT_SUFFIXES:
        if b"\x00" in data:
            raise SourceError(f"{label}: not a text file")
        ext = "md" if suffix in (".md", ".markdown") else "txt"
        return Extracted("file", label, ext, "text/plain", _clean(data.decode("utf-8-sig", errors="replace")), data)
    raise SourceError(f"{label}: use a PDF, Word (.docx), text or Markdown file")


def pdf_text(data: bytes, label: str) -> tuple[str, int, bool]:
    """(text with a marker before each page, pages, scanned) from pdftotext -layout."""
    if not shutil.which("pdftotext"):
        raise SourceError("Reading PDFs needs pdftotext on the server (apt install poppler-utils)")
    with tempfile.TemporaryDirectory(prefix="outreach-pdf-") as tmp:
        path = Path(tmp) / "source.pdf"
        path.write_bytes(data)
        try:
            proc = subprocess.run(
                ["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=120
            )
        except subprocess.TimeoutExpired as exc:
            raise SourceError(f"{label}: reading the PDF took too long") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace")
        if "password" in detail.lower() or "encrypt" in detail.lower():
            raise SourceError(f"{label}: the PDF is password-protected")
        raise SourceError(f"{label}: not a readable PDF")
    pages = proc.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()  # pdftotext ends every page, the last one too, with a form feed
    text = "\n\n".join(f"[page {n}]\n{_clean(p)}" for n, p in enumerate(pages, 1))
    scanned = len(re.sub(r"\s", "", "".join(pages))) < _MIN_CHARS_PER_PAGE * max(len(pages), 1)
    return ("" if scanned else text), len(pages), scanned


def docx_text(data: bytes, label: str) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > 10 * MAX_SOURCE_BYTES:
                raise SourceError(f"{label}: the document is too large")
            root = ElementTree.fromstring(z.read(info))
    except (KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise SourceError(f"{label}: not a Word (.docx) file") from exc
    out: list[str] = []

    def walk(node: ElementTree.Element) -> None:
        if node.tag == _W + "t":
            out.append(node.text or "")
        elif node.tag == _W + "tab":
            out.append("\t")
        elif node.tag in (_W + "br", _W + "cr"):
            out.append("\n")
        for child in node:
            walk(child)
        if node.tag == _W + "p":
            out.append("\n")

    walk(root)
    return _clean("".join(out))


@dataclass
class Fetched:
    """What one public http(s) address answered with."""

    url: str  # the address the bytes came from, after any redirects
    data: bytes
    content_type: str
    charset: str


def fetch(
    url: str, transport: httpx.BaseTransport | None = None, max_bytes: int = MAX_SOURCE_BYTES
) -> Fetched:
    """GET a public http(s) address, following redirects by hand so every hop is checked. Only public addresses,
    so a link cannot make the server read its own or the local network's services. Raises SourceError."""
    url = url.strip()
    if not re.match(r"^https?://\S+$", url):
        raise SourceError(f"{_label(url)}: links must start with http:// or https://")
    current = url
    with httpx.Client(
        timeout=FETCH_TIMEOUT,
        follow_redirects=False,
        transport=transport,
        headers={"User-Agent": "OutreachStudio/1.0 (Galaxy Project outreach; reads pages the team links)"},
    ) as client:
        for _ in range(6):
            _check_public(current)
            try:
                with client.stream("GET", current) as r:
                    if r.is_redirect and r.headers.get("location"):
                        current = urllib.parse.urljoin(current, r.headers["location"])
                        continue
                    if r.status_code >= 400:
                        raise SourceError(f"{url}: the server answered HTTP {r.status_code}")
                    body = bytearray()
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise SourceError(f"{url}: larger than {max_bytes // (1024 * 1024)} MB")
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    charset = r.charset_encoding or "utf-8"
                    break
            except httpx.HTTPError as exc:
                raise SourceError(f"{url}: could not fetch it ({type(exc).__name__})") from exc
        else:
            raise SourceError(f"{url}: too many redirects")
    return Fetched(current, bytes(body), ctype, charset)


def read_url(url: str, transport: httpx.BaseTransport | None = None) -> Extracted:
    """Fetch a web page (or a PDF or text file behind a link) as source text for the AI."""
    url = url.strip()
    got = fetch(url, transport)
    data, ctype, charset = got.data, got.content_type, got.charset
    if ctype == "application/pdf" or data[:5] == b"%PDF-":
        text, pages, scanned = pdf_text(data, url)
        return Extracted("url", url, "pdf", "application/pdf", text, data, pages=pages, scanned=scanned)
    if ctype == DOCX_TYPE:
        return Extracted("url", url, "docx", DOCX_TYPE, docx_text(data, url), data)
    try:
        decoded = data.decode(charset, errors="replace")
    except LookupError:
        decoded = data.decode("utf-8", errors="replace")
    if ctype in ("text/plain", "text/markdown", "text/x-markdown"):
        return Extracted("url", url, "txt", "text/plain", _clean(decoded))
    if ctype in ("text/html", "application/xhtml+xml", ""):
        title, text = html_text(decoded)
        if len(text) < _MIN_PAGE_CHARS:
            raise SourceError(
                f"{url}: the page has almost no text (it may be built by JavaScript or need a login). "
                "Save it as a PDF and upload the file instead."
            )
        return Extracted("url", url, "html", "text/html", text, title=title)
    raise SourceError(f"{url}: not a web page, PDF, Word or text file ({ctype})")


def _check_public(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SourceError(f"{_label(url)}: links must start with http:// or https://")
    try:
        addresses = _addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as exc:
        raise SourceError(f"{_label(url)}: cannot find the server {parts.hostname}") from exc
    for addr in addresses:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
        if not ip.is_global:
            raise SourceError(f"{_label(url)}: only public web addresses can be read")


def _addresses(host: str, port: int) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class _HTMLText(HTMLParser):
    """Visible text of a page, one block per line; script, style and navigation dropped."""

    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "head", "iframe", "object"}
    BLOCK = {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "footer", "form",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "ol", "p", "pre", "section", "table",
        "tr", "ul",
    }  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "title":
            self._in_title = True
        elif tag in self.SKIP:
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_text(page: str) -> tuple[str, str]:
    """(title, text) of an HTML page."""
    parser = _HTMLText()
    parser.feed(page)
    parser.close()
    return " ".join(parser.title.split()), _clean("".join(parser.parts))


def _clean(text: str) -> str:
    """Trim line ends, shrink layout runs of spaces (pdftotext -layout pads columns) and blank-line runs."""
    lines = [re.sub(r"[ \t]{3,}", "   ", line.rstrip()) for line in text.replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _label(name: str) -> str:
    """A file name or URL safe to show and to put in a prompt: one line, no folders, at most 200 characters."""
    name = re.split(r"[\\/]", name or "")[-1] if not re.match(r"^https?://", name or "") else name
    return " ".join(name.split())[:200]
