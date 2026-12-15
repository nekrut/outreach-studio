from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import httpx
import pytest
from conftest import GIF, JPEG, png_bytes

from outreach_studio import image_import, sources
from outreach_studio.campaign import (
    Campaign,
    find_campaign_images,
    image_listing,
    import_hub_images_from_text,
    import_images,
    new_campaign,
    set_channel_image,
)
from outreach_studio.image_import import (
    ImportProblem,
    collect,
    document_images,
    hub_post_images,
    image_dimensions,
    web_images,
)
from outreach_studio.sources import Extracted

needs_poppler = pytest.mark.skipif(not shutil.which("pdfimages"), reason="pdfimages (poppler-utils) not installed")


def make_hub(tmp_path: Path, folder: str, index: str, images: dict[str, bytes]) -> Path:
    """A Galaxy Hub checkout holding one merged news post."""
    post = tmp_path / "hub" / "content" / "news" / folder[:4] / folder
    post.mkdir(parents=True)
    (post / "index.md").write_text(index, encoding="utf-8")
    for name, data in images.items():
        (post / name).write_bytes(data)
    return tmp_path / "hub"


INDEX = """---
title: "Galaxy at IBSB 2026"
---

## The venue
![View of Jena with the JenTower](./jena.jpg)

<div style="display: grid;">
  <img
    src="./welcome.jpeg"
    alt="Thilo Figge welcoming participants"
    style="width: 100%;" />
</div>

A logo: ![](logo.png)
"""


# ---------------------------------------------------------------------------
# A merged Galaxy Hub news post
# ---------------------------------------------------------------------------


def test_a_merged_hub_post_gives_its_images_and_the_alt_text_it_wrote(tmp_path) -> None:
    hub = make_hub(
        tmp_path,
        "2026-10-21-ibsb2026",
        INDEX,
        {"jena.jpg": JPEG, "welcome.jpeg": JPEG, "logo.png": png_bytes(300, 200), "diagram.svg": b"<svg/>"},
    )
    origin = hub_post_images("https://galaxyproject.org/news/2026-10-21-ibsb2026/", hub)
    assert origin.kind == "hub" and origin.external is False
    assert "2026-10-21-ibsb2026" in origin.label
    by_name = {c.name: c for c in origin.candidates}
    # the SVG is left out: a campaign's Files cannot keep one
    assert set(by_name) == {"jena.jpg", "welcome.jpeg", "logo.png"}
    # alt text comes from both the Markdown and the <img> tag, and an empty alt stays empty for the AI to draft
    assert by_name["jena.jpg"].alt == "View of Jena with the JenTower"
    assert by_name["welcome.jpeg"].alt == "Thilo Figge welcoming participants"
    assert by_name["logo.png"].alt == ""
    assert by_name["logo.png"].detail.startswith("300×200")
    assert by_name["jena.jpg"].preview == "https://galaxyproject.org/images/news/2026-10-21-ibsb2026/jena.jpg"
    # the folder name and a path inside the checkout find the same post
    assert hub_post_images("2026-10-21-ibsb2026", hub).candidates == origin.candidates
    assert hub_post_images("content/news/2026/2026-10-21-ibsb2026/index.md", hub).candidates == origin.candidates
    assert [f.name for f in collect(origin, ["jena.jpg", "logo.png"])] == ["jena.jpg", "logo.png"]
    assert collect(origin, ["jena.jpg"])[0].data == JPEG


def test_a_hub_post_that_keeps_its_images_in_a_subfolder(tmp_path) -> None:
    """About one news post in fourteen puts its figures in images/ instead of beside index.md."""
    hub = make_hub(tmp_path, "2026-10-14-tabicl", "![A confusion matrix](./images/confusion.png)\n", {})
    post = hub / "content" / "news" / "2026" / "2026-10-14-tabicl"
    (post / "images").mkdir()
    (post / "images" / "confusion.png").write_bytes(png_bytes(875, 875))
    origin = hub_post_images("https://galaxyproject.org/news/2026-10-14-tabicl/", hub)
    candidate = origin.candidates[0]
    # the key keeps the path inside the post, the file is stored under its own name, and the preview is the
    # address the built Hub serves it from
    assert candidate.key == "images/confusion.png" and candidate.name == "confusion.png"
    assert candidate.alt == "A confusion matrix"
    assert candidate.preview == "https://galaxyproject.org/images/news/2026-10-14-tabicl/images/confusion.png"
    assert collect(origin, ["images/confusion.png"])[0].data == png_bytes(875, 875)


def test_a_hub_post_that_is_not_there_says_what_to_try(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sources, "_addresses", lambda host, port: ["93.184.216.40"])
    offline = httpx.MockTransport(lambda r: httpx.Response(404))
    hub = make_hub(tmp_path, "2026-10-21-ibsb2026", INDEX, {"jena.jpg": JPEG})
    with pytest.raises(ImportProblem, match="Did you mean 2026-10-21-ibsb2026"):
        hub_post_images("2026-10-21-ibsb-2026", hub, offline)
    with pytest.raises(ImportProblem, match="not a Galaxy Hub news address"):
        hub_post_images("https://galaxyproject.org/blog/something/", hub, offline)
    # No checkout here, and galaxyproject.org (offline in this test) has no such post either: both reasons are given
    with pytest.raises(ImportProblem, match="(?s)HTTP 404.*No Galaxy Hub checkout"):
        hub_post_images("2026-10-21-ibsb2026", tmp_path / "nowhere", offline)
    empty = make_hub(tmp_path / "b", "2026-11-01-text-only", "# No images", {"d.svg": b"<svg/>"})
    with pytest.raises(ImportProblem, match="no PNG, JPEG or GIF images.*SVG"):
        hub_post_images("2026-11-01-text-only", empty, offline)


HUB_PAGE = """<html><body>
  <img src="/images/galaxy_logo_hub_white.svg" alt="Galaxy Community Hub">
  <img src="/images/news/2026-10-14-tabicl/images/confusion.png" alt="Confusion matrix for the five classes">
  <img src="/images/news/2026-10-14-tabicl/shap.jpg" alt="SHAP beeswarm plot">
  <img src="/images/news/2026-09-01-older-post/elsewhere.png" alt="Another post's figure">
  <img src="https://raw.githubusercontent.com/bgruening/presentations/x/logo_freiburg.jpg" alt="UFR">
  <img src="https://training.galaxyproject.org/training-material/shared/images/deNBI.png" alt="de.NBI">
</body></html>"""


@pytest.fixture()
def hub_site(monkeypatch) -> tuple[httpx.MockTransport, list[str]]:
    """galaxyproject.org publishing one news post, and the addresses asked for."""
    monkeypatch.setattr(sources, "_addresses", lambda host, port: ["93.184.216.40"])
    base = "https://galaxyproject.org"
    pages = {
        f"{base}/news/2026-10-14-tabicl/": httpx.Response(200, html=HUB_PAGE),
        f"{base}/images/news/2026-10-14-tabicl/images/confusion.png": httpx.Response(
            200, content=png_bytes(600, 400), headers={"content-type": "image/png"}
        ),
        f"{base}/images/news/2026-10-14-tabicl/shap.jpg": httpx.Response(
            200, content=JPEG, headers={"content-type": "image/jpeg"}
        ),
    }
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return pages.get(str(request.url), httpx.Response(404))

    return httpx.MockTransport(answer), asked


def test_without_a_checkout_a_hub_post_comes_from_galaxyproject_org(tmp_path, hub_site) -> None:
    """A server with no galaxy-hub clone still gets the post's images, with the alt text the post gives them. Only
    the post's own: not the site's logo, another post's figure, or the supporters' banners on the same page."""
    transport, asked = hub_site
    origin = hub_post_images("https://galaxyproject.org/news/2026-10-14-tabicl/", tmp_path / "nowhere", transport)
    assert [(c.name, c.alt) for c in origin.candidates] == [
        ("confusion.png", "Confusion matrix for the five classes"),
        ("shap.jpg", "SHAP beeswarm plot"),
    ]
    assert origin.external is False  # the project's own site: pre-ticked, no republish box
    assert origin.label == "Galaxy Hub news post 2026-10-14-tabicl"
    found = image_import.collect(origin, [c.key for c in origin.candidates], transport)
    assert [(f.name, f.data[:3]) for f in found] == [("confusion.png", b"\x89PN"), ("shap.jpg", JPEG[:3])]
    assert all(url.startswith("https://galaxyproject.org/") for url in asked)


def test_a_checkout_that_has_not_pulled_the_post_falls_back_too(tmp_path, hub_site) -> None:
    transport, _ = hub_site
    stale = make_hub(tmp_path, "2026-10-21-ibsb2026", INDEX, {"jena.jpg": JPEG})
    origin = hub_post_images("2026-10-14-tabicl", stale, transport)
    assert [c.name for c in origin.candidates] == ["confusion.png", "shap.jpg"]


def test_the_checkout_still_wins_when_it_has_the_post(tmp_path, hub_site) -> None:
    transport, asked = hub_site
    hub = make_hub(tmp_path, "2026-10-14-tabicl", "![A local figure](./local.jpg)", {"local.jpg": JPEG})
    origin = hub_post_images("2026-10-14-tabicl", hub, transport)
    assert origin.kind == "hub" and [c.name for c in origin.candidates] == ["local.jpg"]
    assert asked == []


def test_the_fallback_only_ever_reads_galaxyproject_org(tmp_path, hub_site) -> None:
    """The address is rebuilt from the post's folder name, so a look-alike link cannot send the server elsewhere."""
    transport, asked = hub_site
    origin = hub_post_images("https://evil.example.org/news/2026-10-14-tabicl/", tmp_path / "nowhere", transport)
    assert [c.name for c in origin.candidates] == ["confusion.png", "shap.jpg"]
    assert asked == ["https://galaxyproject.org/news/2026-10-14-tabicl/"]
    for bad in ("2026-10-14-tabicl?x=1", "..", "%2e%2e"):
        with pytest.raises(ImportProblem, match="not a Galaxy Hub news post folder name"):
            hub_post_images(bad, tmp_path / "nowhere", transport)


def test_the_import_box_works_without_a_checkout(tmp_path, hub_site) -> None:
    """The New-campaign box: a production server with no galaxy-hub clone still brings the post's images in."""
    transport, _ = hub_site
    c = Campaign(slug="2026-12-15-tabicl", prompt="", created_at="")
    added, problems = import_hub_images_from_text(
        c,
        ["take a look at https://galaxyproject.org/news/2026-10-14-tabicl/ and pull images from it"],
        "scottcain",
        tmp_path / "campaigns",
        hub_path=tmp_path / "nowhere",
        transport=transport,
    )
    assert (added, problems) == (["confusion.png", "shap.jpg"], [])
    assert c.image("confusion.png").alt_text == "Confusion matrix for the five classes"


# ---------------------------------------------------------------------------
# A web page, or one image address
# ---------------------------------------------------------------------------

PAGE = """<html><head>
  <meta property="og:image" content="https://news.example.org/social/card.png">
</head><body>
  <img src="/img/group.jpg" alt="The team at the workshop" width="1200" height="800">
  <img src="https://cdn.example.org/a/figure.PNG" alt="Workflow figure">
  <img src="logo.svg" alt="a vector"><img src="data:image/png;base64,AAAA" alt="inline">
  <img src="/img/group.jpg" alt="the same one again">
</body></html>"""


@pytest.fixture()
def site(monkeypatch) -> httpx.MockTransport:
    public = {"news.example.org": "93.184.216.34", "cdn.example.org": "93.184.216.35", "evil.example.org": "93.184.216.36"}
    monkeypatch.setattr(sources, "_addresses", lambda host, port: [public.get(host, host)])
    pages = {
        "https://news.example.org/post": httpx.Response(200, html=PAGE),
        "https://news.example.org/img/group.jpg": httpx.Response(
            200, content=JPEG, headers={"content-type": "image/jpeg"}
        ),
        "https://news.example.org/social/card.png": httpx.Response(
            200, content=png_bytes(800, 418), headers={"content-type": "image/png"}
        ),
        "https://cdn.example.org/a/figure.PNG": httpx.Response(
            200, content=png_bytes(40, 40), headers={"content-type": "image/png"}
        ),
        "https://news.example.org/empty": httpx.Response(200, html="<html><body><p>words</p></body></html>"),
        "https://news.example.org/notes.txt": httpx.Response(
            200, content=b"plain", headers={"content-type": "text/plain"}
        ),
        "https://evil.example.org/x.png": httpx.Response(200, content=GIF, headers={"content-type": "image/gif"}),
    }
    return httpx.MockTransport(lambda r: pages.get(str(r.url), httpx.Response(404)))


def test_a_page_offers_the_images_it_shows(site) -> None:
    origin = web_images("https://news.example.org/post", site)
    assert origin.kind == "page" and origin.external is True
    keys = [c.key for c in origin.candidates]
    # relative addresses resolve against the page, the same image twice counts once,
    # and SVG and data: images are left out
    assert keys == [
        "https://news.example.org/img/group.jpg",
        "https://cdn.example.org/a/figure.PNG",
        "https://news.example.org/social/card.png",
    ]
    first = origin.candidates[0]
    assert (first.name, first.alt, first.detail) == ("group.jpg", "The team at the workshop", "1200×800 in the page")
    assert origin.candidates[2].detail == "social preview image"
    got = collect(origin, keys, site)
    assert [(f.name, f.alt) for f in got] == [
        ("group.jpg", "The team at the workshop"),
        ("figure.png", "Workflow figure"),
        ("card.png", ""),
    ]


def test_only_what_the_origin_offered_is_ever_fetched(site) -> None:
    """A tampered-with form cannot make the server fetch an address the page never gave."""
    origin = web_images("https://news.example.org/post", site)
    assert collect(origin, ["https://evil.example.org/x.png"], site) == []


def test_one_image_address_and_the_things_that_are_not_images(site) -> None:
    origin = web_images("https://news.example.org/social/card.png", site)
    assert origin.kind == "image" and origin.external is True
    assert [(c.name, c.detail) for c in origin.candidates] == [("card.png", "800×418, 2 KB")]
    for url, message in (
        ("https://news.example.org/empty", "no images found"),
        ("https://news.example.org/notes.txt", "not a web page or an image"),
        ("https://news.example.org/missing", "HTTP 404"),
        ("http://127.0.0.1:8787/", "only public web addresses"),
        ("not a url", "must start with http"),
    ):
        with pytest.raises(ImportProblem, match=message):
            web_images(url, site)


# ---------------------------------------------------------------------------
# An attached document
# ---------------------------------------------------------------------------


def docx_with(images: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<xml/>")
        for name, data in images.items():
            z.writestr(f"word/media/{name}", data)
    return buf.getvalue()


def test_a_word_document_gives_the_images_in_it_without_the_small_ones(tmp_path) -> None:
    doc = tmp_path / "Program 2026.docx"
    doc.write_bytes(docx_with({"image1.png": png_bytes(900, 600), "image2.png": png_bytes(20, 20)}))
    origin = document_images(doc, "Program 2026.docx")
    assert origin.kind == "document" and origin.external is True
    # the 20×20 bullet is left out; the figure is named after the document
    assert [(c.name, c.key) for c in origin.candidates] == [("program-2026-1.png", "word/media/image1.png")]
    assert origin.candidates[0].detail.startswith("900×600")
    assert collect(origin, ["word/media/image1.png"])[0].data == png_bytes(900, 600)
    doc.write_bytes(docx_with({"image1.png": png_bytes(10, 10)}))
    with pytest.raises(ImportProblem, match="no images in it big enough"):
        document_images(doc, "Program 2026.docx")


@needs_poppler
def test_a_pdf_gives_the_images_embedded_in_it(tmp_path) -> None:
    pdf = tmp_path / "poster.pdf"
    pdf.write_bytes(_pdf_with_image(png_bytes(640, 480)))
    origin = document_images(pdf, "Poster session.pdf")
    assert len(origin.candidates) == 1
    candidate = origin.candidates[0]
    assert candidate.name == "poster-session-1.png" and candidate.detail.startswith("640×480")
    assert image_dimensions(collect(origin, [candidate.key])[0].data) == (640, 480)


def _pdf_with_image(png: bytes) -> bytes:
    """A one-page PDF showing `png`, stored as a raw RGB stream (what pdfimages pulls back out)."""
    import zlib

    width, height = image_dimensions(png)
    raw = zlib.compress(bytes([255, 0, 0]) * width * height)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents 4 0 R "
        b"/Resources << /XObject << /Im0 5 0 R >> >> >>" % (width, height),
        b"",
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB /BitsPerComponent 8 "
        b"/Filter /FlateDecode /Length %d >>\nstream\n" % (width, height, len(raw)) + raw + b"\nendstream",
    ]
    ops = b"q %d 0 0 %d 0 0 cm /Im0 Do Q" % (width, height)
    objects[3] = b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"\nendstream"
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


# ---------------------------------------------------------------------------
# Reading image headers
# ---------------------------------------------------------------------------


def test_image_dimensions_reads_png_gif_and_jpeg() -> None:
    assert image_dimensions(png_bytes(1200, 630)) == (1200, 630)
    assert image_dimensions(GIF) == (1, 1)
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (
        b"\xff\xc0\x00\x11\x08" + (480).to_bytes(2, "big") + (640).to_bytes(2, "big") + b"\x03\x01\x11\x00"
    )
    assert image_dimensions(jpeg) == (640, 480)
    assert image_dimensions(b"not an image") == (0, 0)


# ---------------------------------------------------------------------------
# Into a campaign
# ---------------------------------------------------------------------------


def test_images_imported_into_a_campaign_keep_their_alt_text_and_reach_the_ai(tmp_path, cfg) -> None:
    hub = make_hub(tmp_path, "2026-10-21-ibsb2026", INDEX, {"jena.jpg": JPEG, "logo.png": png_bytes(300, 200)})
    cdir = tmp_path / "campaigns"
    accounts = [cfg.accounts["galaxy_hub"], cfg.accounts["linkedin_1"]]
    camp = new_campaign("Galaxy at IBSB", accounts, created_by="nekrut", campaigns_dir=cdir)

    origin = find_campaign_images(camp, "2026-10-21-ibsb2026", cdir, hub_path=hub)
    assert origin.external is False
    added, refused = import_images(camp, origin, ["jena.jpg", "logo.png"], "nekrut", cdir)
    assert (added, refused) == (["jena.jpg", "logo.png"], [])
    # the alt text the post wrote comes with it; an image the post left bare has none, for the AI to draft
    assert camp.image("jena.jpg").alt_text == "View of Jena with the JenTower"
    assert camp.image("logo.png").alt_text == ""
    assert not camp.image("jena.jpg").alt_confirmed
    assert (tmp_path / "campaigns" / camp.slug / "images" / "jena.jpg").read_bytes() == JPEG
    assert any(e.action == "imported" for e in camp.history)

    # they land on no channel, and the AI is told about them so the chat can place them
    assert [i.images for i in camp.items.values()] == [[], []]
    assert [(i.name, i.alt, i.channels) for i in image_listing(camp)] == [
        ("jena.jpg", "View of Jena with the JenTower", ()),
        ("logo.png", "", ()),
    ]
    assert set_channel_image(camp, "linkedin_1", "jena.jpg", True) is None
    assert camp.items["linkedin_1"].images == ["jena.jpg"]

    # importing the same post again changes nothing: add_image knows the bytes
    again, refused_again = import_images(camp, origin, ["jena.jpg"], "nekrut", cdir)
    assert again == [] and "already in Files as jena.jpg" in refused_again[0]
    camp.save(cdir)
    assert len(Campaign.load_slug(camp.slug, cdir).images) == 2


def test_a_reference_finds_the_right_kind_of_origin(tmp_path, cfg, site) -> None:
    hub = make_hub(tmp_path, "2026-10-21-ibsb2026", INDEX, {"jena.jpg": JPEG})
    cdir = tmp_path / "campaigns"
    camp = new_campaign("Galaxy at IBSB", [cfg.accounts["linkedin_1"]], created_by="nekrut", campaigns_dir=cdir)
    from outreach_studio.campaign import add_source

    src = add_source(
        camp,
        Extracted("file", "Program 2026.docx", "docx", sources.DOCX_TYPE, "Talks", docx_with({"image1.png": png_bytes(900, 600)})),
        "nekrut",
        cdir,
    )

    assert find_campaign_images(camp, "2026-10-21-ibsb2026", cdir, hub_path=hub).kind == "hub"
    assert find_campaign_images(camp, "https://galaxyproject.org/news/2026-10-21-ibsb2026/", cdir, hub_path=hub).kind == "hub"
    from outreach_studio.campaign import source_key

    assert find_campaign_images(camp, f"source:{source_key(src)}", cdir).kind == "document"
    assert find_campaign_images(camp, "https://news.example.org/post", cdir, transport=site).kind == "page"
    for ref, message in (("", "Paste a Galaxy Hub news address"), ("just words", "use a Galaxy Hub news address")):
        with pytest.raises(ImportProblem, match=message):
            find_campaign_images(camp, ref, cdir)
    with pytest.raises(ImportProblem, match="no longer attached"):
        find_campaign_images(camp, "source:gone.docx", cdir)


def test_an_image_too_big_for_a_campaign_is_refused_with_its_name(tmp_path, cfg, monkeypatch) -> None:
    monkeypatch.setattr(image_import, "MIN_EMBEDDED_PIXELS", 1)
    hub = make_hub(tmp_path, "2026-11-05-big", "![big](./big.png)", {"big.png": png_bytes(4000, 3000)})
    cdir = tmp_path / "campaigns"
    camp = new_campaign("Big", [cfg.accounts["linkedin_1"]], created_by="nekrut", campaigns_dir=cdir)
    monkeypatch.setattr("outreach_studio.campaign.MAX_IMAGE_BYTES", 1024)
    origin = hub_post_images("2026-11-05-big", hub)
    added, refused = import_images(camp, origin, ["big.png"], "nekrut", cdir)
    assert added == [] and "big.png: larger than" in refused[0]


def test_non_numeric_img_dimensions_are_ignored() -> None:
    malicious = '<img src="/a.png" width=\'100<script>alert(1)</script>\' height="200">'
    candidates = image_import.page_image_candidates(malicious, "https://news.example.org/post")
    assert len(candidates) == 1
    assert candidates[0].detail == ""


def test_collect_reads_document_once_for_multiple_picked_images(tmp_path, monkeypatch) -> None:
    doc = tmp_path / "Program 2026.docx"
    doc.write_bytes(docx_with({"image1.png": png_bytes(900, 600), "image2.png": png_bytes(800, 500)}))
    origin = document_images(doc, "Program 2026.docx")
    calls = {"n": 0}
    real = image_import._docx_images

    def spy(data: bytes, label: str):
        calls["n"] += 1
        return real(data, label)

    monkeypatch.setattr(image_import, "_docx_images", spy)
    found = collect(origin, [c.key for c in origin.candidates])
    assert len(found) == 2 and calls["n"] == 1


def test_hub_news_refs_deduplicates_url_and_folder_name(tmp_path, cfg) -> None:
    from outreach_studio.campaign import hub_news_refs, import_hub_images_from_text

    refs = hub_news_refs([
        "Check out 2026-10-21-ibsb2026 and https://galaxyproject.org/news/2026-10-21-ibsb2026/",
        "https://galaxyproject.org/news/2026/2026-10-21-ibsb2026/",
    ])
    assert len(refs) == 1
    hub = make_hub(tmp_path, "2026-10-21-ibsb2026", INDEX, {"jena.jpg": JPEG})
    cdir = tmp_path / "campaigns"
    camp = new_campaign("IBSB", [cfg.accounts["linkedin_1"]], created_by="nekrut", campaigns_dir=cdir)
    added, problems = import_hub_images_from_text(
        camp,
        ["See 2026-10-21-ibsb2026", "https://galaxyproject.org/news/2026-10-21-ibsb2026/"],
        "nekrut",
        cdir,
        hub_path=hub,
    )
    assert added == ["jena.jpg"] and problems == []
