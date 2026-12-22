"""Format readers for rag-mcp's ingest.

Every reader turns one source into a Document: a title plus a list of paragraphs, each tagged with where it came
from (a PDF page number and/or a section heading), so search results can be cited.

Supported: PDF (text, scanned via OCR, password-protected), EPUB, DOCX, DOC, Markdown, plain text, HTML files,
and web pages (single URLs or a small same-site crawl that respects robots.txt).
"""

import collections, fnmatch, getpass, html, io, math, os, re, shutil, subprocess, sys, tempfile, time, unicodedata
import urllib.error, urllib.parse, urllib.request, urllib.robotparser
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

try:
    import pymupdf  # PyMuPDF >= 1.24
except ImportError:  # older installs
    import fitz as pymupdf  # type: ignore

USER_AGENT = "rag-mcp/1.0 (+https://github.com/jpfranca-br/rag-mcp)"
FILE_KINDS = {".pdf": "pdf", ".epub": "epub", ".docx": "docx", ".doc": "doc", ".md": "md", ".markdown": "md",
              ".txt": "txt", ".html": "html", ".htm": "html"}


class Skip(Exception):
    """A source that can't be read; the message says why and is shown in the ingest report."""


@dataclass
class Para:
    text: str
    page: int | None = None      # PDF page (1-based); None for reflowable formats
    section: str | None = None   # heading path, e.g. "Chapter 2 › Fear"


@dataclass
class Document:
    key: str                     # relative path inside the collection folder, or the URL
    kind: str
    title: str = ""
    paras: list = field(default_factory=list)
    pages: int | None = None
    ocr_pages: int = 0
    notes: list = field(default_factory=list)  # non-fatal remarks for the report


# ---------------------------------------------------------------- text helpers

PAGE_NO = re.compile(r"^\s*(?:p(?:age|ág(?:ina)?)\.?\s*)?\d{1,4}\s*(?:(?:of|de|/)\s*\d{1,4})?\s*$", re.I)
SENT_END = re.compile(r"[.!?:;»\"”)\]]\s*$")


def norm_line(s):
    """Case-, digit- and space-insensitive key used to spot repeated headers, footers and boilerplate."""
    s = unicodedata.normalize("NFKC", s).strip().lower()
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"\s+", " ", s)


def dehyphenate(prev, nxt):
    if prev.endswith("-") and nxt[:1].islower():
        return prev[:-1] + nxt
    return prev + " " + nxt


def squash(s):
    return re.sub(r"[ \t\u00a0]+", " ", s).strip()


def join_broken(paras):
    """Glues a paragraph that a page or layout break cut in two (no end punctuation, next starts lowercase)."""
    out = []
    for p in paras:
        if out and out[-1].section == p.section and not SENT_END.search(out[-1].text) and p.text[:1].islower():
            out[-1] = Para(dehyphenate(out[-1].text, p.text), out[-1].page, out[-1].section)
        else:
            out.append(p)
    return out


# ---------------------------------------------------------------- PDF (text, OCR, passwords)

def _blocks(raw):
    out = []
    for b in raw:
        if b[6] != 0:  # image block
            continue
        lines = [l.strip() for l in b[4].splitlines() if l.strip()]
        if lines:
            out.append(lines)
    return out


def _boilerplate(pages):
    """Lines that repeat at the top or bottom of many pages: running headers, footers, copyright lines."""
    if len(pages) < 3:
        return set()
    seen = collections.Counter()
    for blocks in pages:
        flat = [l for b in blocks for l in b]
        seen.update(set(norm_line(l) for l in flat[:3] + flat[-3:]))
    limit = max(2, math.ceil(len(pages) * 0.4))
    return {k for k, n in seen.items() if n >= limit and len(k) > 1}


def _blocks_to_paras(pages, drop_line, page_numbers=True, sections=None):
    boiler = _boilerplate(pages)
    paras = []
    for i, blocks in enumerate(pages, 1):
        for lines in blocks:
            keep = [l for l in lines if norm_line(l) not in boiler and not PAGE_NO.match(l) and not drop_line(l)]
            if not keep:
                continue
            text = keep[0]
            for l in keep[1:]:
                text = dehyphenate(text, l)
            text = squash(text)
            if text:
                paras.append(Para(text, i if page_numbers else None, sections[i - 1] if sections else None))
    return join_broken(paras)


def _password_entry(passwords, key):
    name = Path(key).name
    for pattern, pw in passwords.items():
        if pattern in (key, name) or fnmatch.fnmatch(key, pattern) or fnmatch.fnmatch(name, pattern):
            yield pw


def unlock(doc, key, ctx):
    """Opens a password-protected PDF: passwords file first, then (on a terminal) asks the user."""
    for pw in _password_entry(ctx.passwords, key):
        if doc.authenticate(str(pw)):
            return True
    if not ctx.interactive:
        return False
    for attempt in range(3):
        pw = getpass.getpass(f"\n🔒 {key} is password-protected. Password (Enter to skip): ")
        if not pw:
            return False
        if doc.authenticate(pw):
            if ctx.save_password:
                ctx.save_password(key, pw)
            return True
        print("   Wrong password.", file=sys.stderr)
    return False


_TESSDATA = []


def tessdata():
    """Folder with tesseract's language files: TESSDATA_PREFIX if valid, else asked from tesseract itself."""
    if not _TESSDATA:
        found = None
        env = os.environ.get("TESSDATA_PREFIX")
        if env and Path(env).is_dir() and any(Path(env).glob("*.traineddata")):
            found = env
        elif shutil.which("tesseract"):
            r = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True)
            m = re.search(r'"([^"]+)"', r.stdout + r.stderr)
            found = m.group(1) if m else None
        _TESSDATA.append(found)
    return _TESSDATA[0]


def read_pdf(path, key, opts, ctx, data=None):
    try:
        doc = pymupdf.open(stream=data, filetype="pdf") if data is not None else pymupdf.open(path)
    except Exception as e:
        raise Skip(f"can't open PDF: {e}")
    if doc.needs_pass and not unlock(doc, key, ctx):
        raise Skip("password-protected: add it to secrets/pdf-passwords.yaml or run ingest in a terminal to type it")
    d = Document(key, "pdf", pages=doc.page_count)
    pages = []
    for page in doc:
        blocks = _blocks(page.get_text("blocks", sort=True))
        chars = sum(len(l) for b in blocks for l in b)
        scanned = chars < 40 and bool(page.get_images())
        if opts.ocr == "always" or (opts.ocr == "auto" and scanned):
            try:
                td = tessdata()
                if not td:
                    raise RuntimeError("tesseract is not installed")
                tp = page.get_textpage_ocr(language=opts.ocr_languages, dpi=300, full=True, tessdata=td)
                blocks = _blocks(page.get_text("blocks", sort=True, textpage=tp))
                d.ocr_pages += 1
            except Exception as e:  # tesseract missing or language not installed
                d.notes.append(f"OCR failed on page {page.number + 1}: {e}")
        pages.append(blocks)
    d.paras = _blocks_to_paras(pages, opts.drop_line)
    d.title = (doc.metadata or {}).get("title") or ""
    doc.close()
    return d


# ---------------------------------------------------------------- EPUB

def read_epub(path, key, opts, ctx):
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        raise Skip(f"can't open EPUB: {e}")
    if doc.needs_pass:
        raise Skip("EPUB is DRM-protected; only DRM-free books can be read")
    toc = doc.get_toc(simple=True)  # [level, title, page]
    chapter = [None] * doc.page_count
    for lvl, title, pno in sorted(toc, key=lambda t: t[2]):
        if lvl <= 2 and 1 <= pno <= doc.page_count:
            for i in range(pno - 1, doc.page_count):
                chapter[i] = squash(title)
    pages = [_blocks(p.get_text("blocks", sort=True)) for p in doc]
    d = Document(key, "epub")
    d.paras = _blocks_to_paras(pages, opts.drop_line, page_numbers=False, sections=chapter)
    d.title = (doc.metadata or {}).get("title") or ""
    doc.close()
    return d


# ---------------------------------------------------------------- DOCX / DOC

HEADING_STYLE = re.compile(r"^(heading|título|titulo|überschrift|titre|encabezado)\s*(\d)?", re.I)


def _docx_paras(docx_doc, opts):
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    path, paras, title = [], [], ""
    body = docx_doc.element.body
    for el in body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, docx_doc)
            text = squash(p.text)
            if not text or opts.drop_line(text):
                continue
            style = (p.style.name if p.style is not None else "") or ""
            if style.lower() == "title":
                title = title or text
                continue
            m = HEADING_STYLE.match(style)
            if m:
                lvl = int(m.group(2) or 1)
                path = path[:lvl - 1] + [text]
                continue
            paras.append(Para(text, None, " › ".join(path) or None))
        elif tag == "tbl":
            for row in Table(el, docx_doc).rows:
                cells = []
                for c in row.cells:
                    t = squash(c.text)
                    if t and (not cells or cells[-1] != t):  # merged cells repeat
                        cells.append(t)
                if cells:
                    paras.append(Para(" | ".join(cells), None, " › ".join(path) or None))
    return paras, title


def read_docx(path, key, opts, ctx):
    import docx
    try:
        d0 = docx.Document(str(path))
    except Exception as e:
        raise Skip(f"can't open DOCX (password-protected or damaged?): {e}")
    paras, title = _docx_paras(d0, opts)
    d = Document(key, "docx", paras=paras)
    d.title = d0.core_properties.title or title or ""
    return d


def read_doc(path, key, opts, ctx):
    """Legacy Word .doc: antiword, then catdoc, then LibreOffice (if installed) via DOCX."""
    text = None
    for cmd in (["antiword", "-w", "0", "-m", "UTF-8.txt", str(path)], ["catdoc", "-w", "-d", "utf-8", str(path)]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, timeout=120)
            if r.returncode == 0 and r.stdout.strip():
                text = r.stdout.decode("utf-8", "replace")
                break
    if text is None:
        office = shutil.which("soffice") or shutil.which("libreoffice")
        if not office:
            raise Skip("can't read .doc: install antiword, catdoc or LibreOffice (the Docker image has antiword)")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([office, "--headless", "--convert-to", "docx", "--outdir", tmp, str(path)],
                           capture_output=True, timeout=300)
            out = Path(tmp) / (Path(path).stem + ".docx")
            if not out.exists():
                raise Skip("LibreOffice couldn't convert this .doc")
            d = read_docx(out, key, opts, ctx)
            d.kind = "doc"
            return d
    blocks = re.split(r"\n\s*\n", text) if "\n\n" in text else text.split("\n")
    paras = [Para(squash(b.replace("\n", " "))) for b in blocks]
    paras = [p for p in paras if p.text and not opts.drop_line(p.text)]
    return Document(key, "doc", paras=join_broken(paras))


# ---------------------------------------------------------------- Markdown / text

FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def md_inline(s):
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)               # images
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)            # links → text
    s = re.sub(r"<[^>]+>", "", s)                             # inline HTML
    s = re.sub(r"(\*\*|__|\*|_|`)(?=\S)(.+?)(?<=\S)\1", r"\2", s)
    return html.unescape(s)


def parse_markdown(text, opts, markdown=True):
    title = ""
    m = FRONT_MATTER.match(text)
    if m:
        t = re.search(r"^title:\s*['\"]?(.+?)['\"]?\s*$", m.group(1), re.M)
        title = t.group(1) if t else ""
        text = text[m.end():]
    paras, path, buf, fence = [], [], [], False

    def flush():
        if buf:
            lines = [md_inline(l) if markdown else l for l in buf]
            listy = all(re.match(r"\s*([-*+]|\d+[.)])\s+", l) for l in buf) or "|" in buf[0]
            t = ("\n".join(squash(l) for l in lines) if listy else squash(" ".join(lines))).strip()
            if t and not opts.drop_line(t):
                paras.append(Para(t, None, " › ".join(path) or None))
            buf.clear()

    for line in text.splitlines():
        if markdown and line.strip().startswith(("```", "~~~")):
            fence = not fence
            flush()
            continue
        if fence:
            buf.append(line)
            continue
        h = MD_HEADING.match(line) if markdown else None
        if h:
            flush()
            lvl, name = len(h.group(1)), md_inline(h.group(2))
            if lvl == 1 and not title and not path:
                title = name
            path = path[:lvl - 1] + [name]
            continue
        if not line.strip() or (markdown and re.match(r"^\s*([-*_]\s*){3,}$", line)):
            flush()
            continue
        buf.append(line)
    flush()
    return paras, title


def read_md(path, key, opts, ctx, kind="md"):
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    paras, title = parse_markdown(text, opts, markdown=(kind == "md"))
    return Document(key, kind, title=title, paras=paras)


# ---------------------------------------------------------------- HTML (files and web)

def html_to_doc(raw_html, key, kind, opts):
    import trafilatura
    md = trafilatura.extract(raw_html, output_format="markdown", include_tables=True, include_links=False,
                             include_images=False, favor_recall=True) or ""
    paras, h1 = parse_markdown(md, opts)
    meta = trafilatura.extract_metadata(raw_html)
    title = (meta.title if meta and meta.title else "") or h1
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
        title = squash(html.unescape(m.group(1))) if m else ""
    return Document(key, kind, title=title, paras=paras)


def read_html(path, key, opts, ctx):
    return html_to_doc(Path(path).read_text(encoding="utf-8", errors="replace"), key, "html", opts)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|webp|svg|ico|css|js|zip|gz|tgz|rar|7z|mp3|mp4|mov|avi|woff2?|ttf|exe|dmg|iso)$", re.I)


class Crawler:
    def __init__(self, delay=0.5, timeout=30):
        self.delay, self.timeout, self.robots, self.last = delay, timeout, {}, 0.0

    def allowed(self, url):
        u = urllib.parse.urlsplit(url)
        base = f"{u.scheme}://{u.netloc}"
        if base not in self.robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                req = urllib.request.Request(base + "/robots.txt", headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    rp.parse(r.read().decode("utf-8", "replace").splitlines())
            except Exception:
                rp.parse([])  # no robots.txt: everything allowed
            self.robots[base] = rp
        return self.robots[base].can_fetch(USER_AGENT, url)

    def get(self, url):
        wait = self.delay - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/pdf,*/*;q=0.5"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.geturl(), (r.headers.get("content-type") or "").lower(), r.read(30 * 1024 * 1024)


def crawl(start_urls, crawl_opts, opts, ctx, report):
    """Fetches the start URLs and, with depth > 0, same-site pages they link to. Yields Documents."""
    depth = int(crawl_opts.get("depth", 0))
    max_pages = int(crawl_opts.get("max_pages", 50))
    same_prefix = crawl_opts.get("same_prefix", True)
    c = Crawler(delay=float(crawl_opts.get("delay", 0.5)))
    queue = collections.deque((u, 0, u) for u in start_urls)
    seen, count = set(), 0
    while queue and count < max_pages:
        url, d, root = queue.popleft()
        url = urllib.parse.urldefrag(url)[0]
        if url in seen:
            continue
        seen.add(url)
        if not c.allowed(url):
            report(url, "skipped: disallowed by robots.txt")
            continue
        try:
            final, ctype, body = c.get(url)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            report(url, f"couldn't fetch: {e}")
            continue
        count += 1
        if "pdf" in ctype or final.lower().endswith(".pdf"):
            try:
                yield read_pdf(None, url, opts, ctx, data=body)
            except Skip as e:
                report(url, str(e))
            continue
        if "html" not in ctype and "xml" not in ctype:
            report(url, f"skipped: not a web page ({ctype or 'unknown type'})")
            continue
        text = body.decode("utf-8", "replace")
        doc = html_to_doc(text, url, "web", opts)
        yield doc
        if d < depth:
            parser = _Links()
            parser.feed(text)
            r = urllib.parse.urlsplit(root)
            prefix = root.rsplit("/", 1)[0] + "/" if same_prefix else f"{r.scheme}://{r.netloc}/"
            for href in parser.links:
                nxt = urllib.parse.urldefrag(urllib.parse.urljoin(final, href))[0]
                if nxt.startswith(("http://", "https://")) and nxt.startswith(prefix) and not SKIP_EXT.search(
                        urllib.parse.urlsplit(nxt).path) and nxt not in seen:
                    queue.append((nxt, d + 1, root))


READERS = {"pdf": read_pdf, "epub": read_epub, "docx": read_docx, "doc": read_doc, "md": read_md,
           "txt": lambda p, k, o, c: read_md(p, k, o, c, kind="txt"), "html": read_html}
