"""Images a campaign takes in from somewhere other than an upload.

Four origins: a Galaxy Hub news post already merged into the local checkout, the images on a web page, one image
address, and the images inside an attached PDF or Word document. Finding and importing are two steps: a finder
returns candidates with whatever alt text their origin already carries, and `collect` fetches or extracts only
the ones a person ticked. Everything but a Hub post is `external`: those arrive unticked and the caller must not
import them until someone has said they may be republished.

Nothing here writes to a campaign. The caller passes what `collect` returns to `campaign.add_image`, which stays
the one place that decides what a campaign's Files accept.
"""

from __future__ import annotations

import difflib
import html as html_mod
import io
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from outreach_studio.sources import SourceError, fetch

MAX_CANDIDATES = 40  # per origin, before anyone picks
MAX_IMPORT_BYTES = 20 * 1024 * 1024  # a download that cannot be an image a campaign keeps (add_image caps at 5 MB)
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif"}
# Embedded images smaller than this are rules, bullets, logos and spacers, not figures
MIN_EMBEDDED_PIXELS = 150
MIN_EMBEDDED_BYTES = 4 * 1024  # only for an image whose header does not give its size
HUB_IMAGE_BASE = "https://galaxyproject.org/images/news"
HUB_NEWS_BASE = "https://galaxyproject.org/news"
_HUB_POST_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_HUB_NEWS_PATH = re.compile(r"/news/(?:\d{4}/)?([^/?#]+)")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(\s*(?:\./)?([^)\s]+)")
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR = r"{}\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))"


class ImportProblem(ValueError):
    """Why images cannot be imported, in words for the person who asked."""


@dataclass(frozen=True)
class Candidate:
    """One image an origin offers. `key` identifies it when the pick comes back."""

    key: str
    name: str  # the file name to store it under
    alt: str = ""  # alt text the origin already carries; "" means the AI drafts it
    detail: str = ""  # size or dimensions, shown beside it
    size: int = 0  # bytes, when the origin says so without a download; 0 means unknown
    preview: str = ""  # an address a browser can show it from, for the picker; "" when there is none


@dataclass
class Origin:
    """Where a set of candidates came from, and whether taking them needs a second yes."""

    kind: str  # "hub" | "page" | "image" | "document"
    ref: str  # what the person typed, or source:<key>; finding it again must give the same candidates
    label: str  # the origin in words
    external: bool  # not Galaxy's own: the caller must confirm before importing
    candidates: list[Candidate] = field(default_factory=list)
    base: Path | None = None  # the folder or file the bytes come from, for hub and document origins


@dataclass(frozen=True)
class Found:
    """An image someone picked, ready for add_image."""

    name: str
    data: bytes
    alt: str = ""


# ---------------------------------------------------------------------------
# Galaxy Hub news posts (the local checkout)
# ---------------------------------------------------------------------------


def hub_post_name(ref: str) -> str:
    """The folder name of a Hub news post, from its galaxyproject.org address, its folder name, or its path inside
    a checkout. Raises ImportProblem for anything that is not one of those."""
    ref = (ref or "").strip().rstrip("/")
    if not ref:
        raise ImportProblem("Paste a Galaxy Hub news address or a post folder name.")
    if re.match(r"^https?://", ref):
        match = _HUB_NEWS_PATH.search(urllib.parse.urlsplit(ref).path)
        if not match:
            raise ImportProblem(f"{ref} is not a Galaxy Hub news address (they look like .../news/2026-11-10-name/).")
        name = match.group(1)
    else:
        name = re.split(r"[\\/]", ref.removesuffix("/index.md"))[-1]
    if not _HUB_POST_NAME.match(name):
        raise ImportProblem(f"{name} is not a Galaxy Hub news post folder name.")
    return name


def hub_post_folder(ref: str, hub_path: Path) -> Path:
    """The folder of a merged Hub news post in the local checkout. Raises ImportProblem naming what to try instead."""
    name = hub_post_name(ref)
    news = hub_path / "content" / "news"
    if not news.is_dir():
        raise ImportProblem(
            f"No Galaxy Hub checkout at {hub_path}. Set GALAXY_HUB_PATH to a clone of galaxyproject/galaxy-hub."
        )
    folders = sorted(p for p in news.glob("*/*") if p.is_dir())
    for folder in folders:
        if folder.name == name:
            return folder
    close = difflib.get_close_matches(name, [f.name for f in folders], n=3, cutoff=0.6)
    hint = f" Did you mean {', '.join(close)}?" if close else " Check the folder name, and that your checkout is up to date."
    raise ImportProblem(f"No news post {name} in {news}.{hint}")


def hub_post_images(ref: str, hub_path: Path, transport: httpx.BaseTransport | None = None) -> Origin:
    """The images of a merged Hub news post, with the alt text the post gives them. Read from the local checkout
    when it has the post; otherwise (no checkout on this server, or one that has not pulled the post yet) from the
    post as galaxyproject.org publishes it."""
    try:
        folder = hub_post_folder(ref, hub_path)
    except ImportProblem as local:
        name = hub_post_name(ref)  # a reference that names no post at all is not worth a download
        try:
            return hub_post_web_images(name, transport)
        except ImportProblem as web:
            raise ImportProblem(f"{web} ({local})") from web
    alts = hub_post_alt_text(folder)
    candidates = []
    for path in _post_files(folder):
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        # Most posts keep their images beside index.md, some in an images/ folder: the key, and the address the
        # built Hub serves them from, both keep that path
        relative = path.relative_to(folder).as_posix()
        candidates.append(
            Candidate(
                key=relative,
                name=path.name,
                alt=alts.get(path.name, ""),
                detail=_size_label(path.stat().st_size, path.read_bytes()),
                size=path.stat().st_size,
                # The built Hub serves a post's images from /images/news/<folder>/, not from the post's own address
                preview=f"{HUB_IMAGE_BASE}/{folder.name}/{urllib.parse.quote(relative)}",
            )
        )
    if not candidates:
        svg = any(p.suffix.lower() == ".svg" for p in _post_files(folder))
        extra = " It has SVG images, which posts cannot carry; export them as PNG and upload those." if svg else ""
        raise ImportProblem(f"{folder.name} has no PNG, JPEG or GIF images.{extra}")
    return Origin(
        kind="hub",
        ref=ref.strip(),
        label=f"Galaxy Hub news post {folder.name}",
        external=False,
        candidates=candidates[:MAX_CANDIDATES],
        base=folder,
    )


def hub_post_web_images(name: str, transport: httpx.BaseTransport | None = None) -> Origin:
    """The images of a Hub news post as galaxyproject.org publishes it. Only the post's own images, which the Hub
    serves from /images/news/<folder>/: the site's logos and the supporters' banners on the same page are not part of
    the post. The address is built from the folder name, so this only ever reads galaxyproject.org."""
    url = f"{HUB_NEWS_BASE}/{name}/"
    try:
        got = fetch(url, transport, max_bytes=MAX_IMPORT_BYTES)
    except SourceError as exc:
        raise ImportProblem(f"Could not read the news post {name} from galaxyproject.org: {exc}") from exc
    page = got.data.decode("utf-8", errors="replace")
    own = f"{HUB_IMAGE_BASE}/{name}/"
    candidates = [c for c in page_image_candidates(page, got.url) if c.key.startswith(own)]
    if not candidates:
        raise ImportProblem(f"{name} has no PNG, JPEG or GIF images on galaxyproject.org.")
    return Origin(
        kind="page",
        ref=name,
        label=f"Galaxy Hub news post {name}",
        external=False,  # the project's own site: the same trust as the checkout
        candidates=candidates[:MAX_CANDIDATES],
    )


def _post_files(folder: Path) -> list[Path]:
    """Every file of a news post, its images/ folder included, in a settled order."""
    return sorted(p for p in folder.rglob("*") if p.is_file() and not any(part.startswith(".") for part in p.parts))


def hub_post_alt_text(folder: Path) -> dict[str, str]:
    """{file name: alt text} from a news post's index.md, which shows images as Markdown or as <img> tags."""
    index = folder / "index.md"
    if not index.is_file():
        return {}
    text = index.read_text(encoding="utf-8", errors="replace")
    alts: dict[str, str] = {}
    for alt, src in _MD_IMAGE.findall(text):
        _remember_alt(alts, src, alt)
    for tag in _IMG_TAG.findall(text):
        src, alt = _attr(tag, "src"), _attr(tag, "alt")
        if src:
            _remember_alt(alts, src, alt)
    return alts


def _remember_alt(alts: dict[str, str], src: str, alt: str) -> None:
    name = re.split(r"[\\/]", src.split("?")[0].split("#")[0])[-1]
    alt = " ".join(html_mod.unescape(alt or "").split())
    if name and alt and not alts.get(name):
        alts[name] = alt


def _attr(tag: str, name: str) -> str:
    match = re.search(_ATTR.format(name), tag, re.IGNORECASE)
    return next((g for g in match.groups() if g is not None), "") if match else ""


# ---------------------------------------------------------------------------
# A web page, or one image address
# ---------------------------------------------------------------------------


def web_images(url: str, transport: httpx.BaseTransport | None = None) -> Origin:
    """The images a public page shows, or the single image an address points at. The bytes are not downloaded
    here: the candidates are addresses, fetched only once someone picks them."""
    url = (url or "").strip()
    try:
        got = fetch(url, transport, max_bytes=MAX_IMPORT_BYTES)
    except SourceError as exc:
        raise ImportProblem(str(exc)) from exc
    host = urllib.parse.urlsplit(got.url).hostname or url
    if got.content_type.startswith("image/") or _image_type(got.data):
        if not _image_type(got.data):
            raise ImportProblem(f"{url}: not a JPEG, PNG or GIF image.")
        name = _name_from_url(got.url, _image_type(got.data))
        return Origin(
            kind="image",
            ref=url,
            label=f"image from {host}",
            external=True,
            candidates=[
                Candidate(
                    key=got.url,
                    name=name,
                    detail=_size_label(len(got.data), got.data),
                    size=len(got.data),
                    preview=got.url,
                )
            ],
        )
    if got.content_type and got.content_type not in ("text/html", "application/xhtml+xml"):
        raise ImportProblem(f"{url}: not a web page or an image ({got.content_type}).")
    try:
        page = got.data.decode(got.charset, errors="replace")
    except LookupError:
        page = got.data.decode("utf-8", errors="replace")
    candidates = page_image_candidates(page, got.url)
    if not candidates:
        raise ImportProblem(
            f"{url}: no images found on that page. Pages that build themselves with JavaScript hide their "
            "images from us; save the image and upload it instead."
        )
    return Origin(
        kind="page",
        ref=url,
        label=f"web page {host}",
        external=True,
        candidates=candidates[:MAX_CANDIDATES],
    )


def page_image_candidates(page: str, base_url: str) -> list[Candidate]:
    """Every image a page shows: its <img> tags, then its social preview. Addresses are made absolute against the
    page's own, so a picked one points where the page pointed."""
    found: dict[str, Candidate] = {}

    def offer(src: str, alt: str = "", detail: str = "") -> None:
        if not src or src.startswith("data:"):
            return
        absolute = urllib.parse.urljoin(base_url, html_mod.unescape(src.strip()))
        parts = urllib.parse.urlsplit(absolute)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return
        suffix = Path(parts.path).suffix.lower()
        if suffix and suffix not in IMAGE_SUFFIXES:
            return  # .svg and .webp: a campaign's Files cannot keep them
        if absolute not in found:
            found[absolute] = Candidate(
                key=absolute,
                name=_name_from_url(absolute, ""),
                alt=" ".join(html_mod.unescape(alt or "").split()),
                detail=detail,
                preview=absolute,
            )

    for tag in _IMG_TAG.findall(page):
        width, height = _attr(tag, "width").strip(), _attr(tag, "height").strip()
        size = f"{width}×{height} in the page" if width.isdigit() and height.isdigit() else ""
        offer(_attr(tag, "src") or _attr(tag, "data-src"), _attr(tag, "alt"), size)
    for meta in re.findall(r"<meta\b[^>]*>", page, re.IGNORECASE | re.DOTALL):
        prop = (_attr(meta, "property") or _attr(meta, "name")).lower()
        if prop in ("og:image", "og:image:url", "twitter:image"):
            offer(_attr(meta, "content"), detail="social preview image")
    return list(found.values())


# ---------------------------------------------------------------------------
# An attached PDF or Word document
# ---------------------------------------------------------------------------


def document_images(path: Path, label: str, ref: str | None = None) -> Origin:
    """The images embedded in a PDF or Word document the team attached as a source. Small ones (rules, bullets,
    logos) are left out."""
    if not path.is_file():
        raise ImportProblem(f"{label}: the file is no longer on the server.")
    data = path.read_bytes()
    extracted = _pdf_images(path, label) if data[:5] == b"%PDF-" else _docx_images(data, label)
    stem = re.sub(r"[^a-z0-9]+", "-", Path(label).stem.lower()).strip("-")[:40] or "figure"
    candidates = []
    for key, blob in extracted:
        kind = _image_type(blob)
        if kind is None:
            continue
        width, height = image_dimensions(blob)
        if width and height:
            if width < MIN_EMBEDDED_PIXELS or height < MIN_EMBEDDED_PIXELS:
                continue
        elif len(blob) < MIN_EMBEDDED_BYTES:  # no header to go by: judge it by weight instead
            continue
        candidates.append(
            Candidate(
                key=key,
                name=f"{stem}-{len(candidates) + 1}.{kind.rpartition('/')[2].replace('jpeg', 'jpg')}",
                detail=_size_label(len(blob), blob),
                size=len(blob),
            )
        )
    if not candidates:
        raise ImportProblem(f"{label}: no images in it big enough to post (anything under {MIN_EMBEDDED_PIXELS}px is skipped).")
    return Origin(
        kind="document",
        ref=ref or f"source:{path.name}",
        label=f"document {label}",
        external=True,
        candidates=candidates[:MAX_CANDIDATES],
        base=path,
    )


def _pdf_images(path: Path, label: str) -> list[tuple[str, bytes]]:
    """Every image pdfimages can pull out of a PDF, biggest first, in the format it was stored in."""
    if not shutil.which("pdfimages"):
        raise ImportProblem("Taking images out of a PDF needs pdfimages on the server (apt install poppler-utils)")
    with tempfile.TemporaryDirectory(prefix="outreach-pdfimg-") as tmp:
        out = Path(tmp)
        try:
            proc = subprocess.run(
                ["pdfimages", "-all", str(path), str(out / "img")], capture_output=True, timeout=120
            )
        except subprocess.TimeoutExpired as exc:
            raise ImportProblem(f"{label}: reading its images took too long") from exc
        if proc.returncode != 0:
            raise ImportProblem(f"{label}: could not read its images ({proc.stderr.decode('utf-8', 'replace')[:120]})")
        files = sorted(p for p in out.iterdir() if p.is_file())
        return sorted(((p.name, p.read_bytes()) for p in files), key=lambda pair: -len(pair[1]))


def _docx_images(data: bytes, label: str) -> list[tuple[str, bytes]]:
    """A .docx keeps what it shows under word/media/."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.startswith("word/media/") and not n.endswith("/")]
            return sorted(((n, z.read(n)) for n in names), key=lambda pair: -len(pair[1]))
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ImportProblem(f"{label}: use a PDF or a Word (.docx) file") from exc


# ---------------------------------------------------------------------------
# Picking
# ---------------------------------------------------------------------------


def collect(origin: Origin, keys: list[str], transport: httpx.BaseTransport | None = None) -> list[Found]:
    """The bytes of the candidates whose keys were picked, in the origin's order. A key the origin does not offer
    is ignored, so a stale or edited form can never make the server fetch something else."""
    wanted = [c for c in origin.candidates if c.key in set(keys)]
    if not wanted:
        return []
    doc_blobs = _document_blobs(origin) if origin.kind == "document" else {}
    found: list[Found] = []
    for candidate in wanted:
        if origin.kind == "hub":
            data = (origin.base / candidate.key).read_bytes() if origin.base else b""
        elif origin.kind == "document":
            data = doc_blobs.get(candidate.key, b"")
        else:
            try:
                data = fetch(candidate.key, transport, max_bytes=MAX_IMPORT_BYTES).data
            except SourceError as exc:
                raise ImportProblem(str(exc)) from exc
        if data:
            found.append(Found(name=candidate.name, data=data, alt=candidate.alt))
    return found


def _document_blobs(origin: Origin) -> dict[str, bytes]:
    if origin.base is None or not origin.base.is_file():
        return {}
    data = origin.base.read_bytes()
    pairs = _pdf_images(origin.base, origin.base.name) if data[:5] == b"%PDF-" else _docx_images(data, origin.base.name)
    return dict(pairs)


# ---------------------------------------------------------------------------
# Image bytes
# ---------------------------------------------------------------------------


def _image_type(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def image_dimensions(data: bytes) -> tuple[int, int]:
    """(width, height) of a PNG, GIF or JPEG, or (0, 0) when they cannot be read from its header."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data[:3] == b"\xff\xd8\xff":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker, length = data[i + 1], int.from_bytes(data[i + 2 : i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big")
            if length < 2:
                break
            i += 2 + length
    return 0, 0


def _size_label(size: int, data: bytes) -> str:
    width, height = image_dimensions(data)
    human = f"{size / (1024 * 1024):.1f} MB" if size >= 1024 * 1024 else f"{max(1, round(size / 1024))} KB"
    return f"{width}×{height}, {human}" if width and height else human


def _name_from_url(url: str, content_type: str) -> str:
    """A file name for an image fetched from the web; add_image makes it unique in the campaign."""
    name = re.split(r"[\\/]", urllib.parse.urlsplit(url).path)[-1]
    name = urllib.parse.unquote(name).split("?")[0]
    stem, _, suffix = name.rpartition(".")
    if stem and f".{suffix.lower()}" in IMAGE_SUFFIXES:
        return f"{stem}.{suffix.lower()}"
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif"}.get(content_type, "")
    return f"{name or 'image'}.{ext}" if ext else (name or "image")
