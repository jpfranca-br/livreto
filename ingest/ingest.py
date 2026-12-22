#!/usr/bin/env python3
"""Livreto ingest: turns your documents into searchable libraries for the MCP server.

  python ingest.py list                  collections in collections.yaml and what's built
  python ingest.py extract [ids…]        read and clean only — free, no API key. Writes library/<id>/text/*.txt
                                         and library/<id>/report.csv so you can check titles and cleanup.
  python ingest.py build   [ids…]        extract + embed + write library/<id>.db (atomic; the server reloads it).
                                         Embeddings are cached (library/embed-cache.db): re-runs pay only for new text.
  python ingest.py stats   [ids…]        what's in each built library

No ids = every collection. Run it in a terminal to be asked for passwords of protected PDFs
(or list them in secrets/pdf-passwords.yaml).

Settings: RAG_CONFIG (collections.yaml), SOURCES_DIR (sources), LIBRARY_DIR (library),
SECRETS_FILE (secrets/pdf-passwords.yaml), GEMINI_API_KEY, EMBED_PROVIDER (gemini | fake),
EMBED_MODEL (gemini-embedding-001), EMBED_DIM (768), EMBED_PAUSE (0).
"""

import argparse, collections, csv, hashlib, json, math, os, re, sqlite3, struct, sys, time, unicodedata
import urllib.error, urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import warnings

import yaml

warnings.filterwarnings("ignore", category=Warning, module=r"urllib3|trafilatura|charset_normalizer")

from readers import FILE_KINDS, READERS, Document, Para, Skip, crawl, norm_line

TARGET_WORDS, MAX_WORDS, OVERLAP_WORDS, BATCH = 350, 520, 70, 100
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
CACHE_VERSION = "v3"


# ---------------------------------------------------------------- configuration

@dataclass
class Collection:
    id: str
    name: str
    description: str = ""
    folder: str = ""
    urls: list = field(default_factory=list)
    crawl: dict = field(default_factory=dict)
    include: list = field(default_factory=list)
    exclude: list = field(default_factory=list)
    ocr: str = "auto"                  # auto | always | never
    ocr_languages: str = "eng"         # tesseract codes joined with +, e.g. por+eng
    filename_pattern: str = ""         # regex with optional (?P<number>…) and (?P<title>…) groups
    cite: str = "{title}"              # citation label, fields: {title} {number} {file}
    drop_lines: list = field(default_factory=list)  # regexes: lines/paragraphs to remove anywhere
    cut_from: list = field(default_factory=list)    # regexes: drop everything from the first match in a document's last 60%

    def __post_init__(self):
        self.folder = self.folder or self.id
        self._drop = [re.compile(r, re.I) for r in self.drop_lines]
        self._cut = [re.compile(r, re.I) for r in self.cut_from]
        self._fname = re.compile(self.filename_pattern) if self.filename_pattern else None
        if self.ocr not in ("auto", "always", "never"):
            raise ValueError(f"{self.id}: ocr must be auto, always or never")

    def drop_line(self, s):
        return any(r.search(s) for r in self._drop)


def load_config(path):
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        sys.exit(f"{path} not found — copy collections.example.yaml to collections.yaml and edit it")
    cols = []
    for cid, c in (data.get("collections") or {}).items():
        if not ID_RE.match(str(cid)):
            sys.exit(f"collection id '{cid}': use lowercase letters, digits, - and _ (max 41)")
        c = c or {}
        known = Collection.__dataclass_fields__.keys() - {"id"}
        unknown = set(c) - set(known)
        if unknown:
            sys.exit(f"collection '{cid}': unknown setting(s) {', '.join(sorted(unknown))}")
        try:
            cols.append(Collection(id=str(cid), name=c.get("name") or str(cid), **{k: v for k, v in c.items() if k != "name"}))
        except (ValueError, re.error) as e:
            sys.exit(f"collection '{cid}': {e}")
    if not cols:
        sys.exit(f"{path} has no collections")
    return cols


# ---------------------------------------------------------------- passwords

class Context:
    def __init__(self, secrets_file, interactive):
        self.secrets_file = Path(secrets_file)
        self.passwords = {}
        if self.secrets_file.exists():
            self.passwords = {str(k): str(v) for k, v in (yaml.safe_load(self.secrets_file.read_text(encoding="utf-8")) or {}).items()}
        self.interactive = interactive
        self.save_password = self._save if interactive else None

    def _save(self, key, pw):
        ans = input(f"   Save this password in {self.secrets_file} for next time? [y/N] ").strip().lower()
        if ans not in ("y", "yes", "s", "sim"):
            return
        try:
            self.secrets_file.parent.mkdir(parents=True, exist_ok=True)
            with self.secrets_file.open("a", encoding="utf-8") as f:
                f.write(yaml.safe_dump({key: pw}, allow_unicode=True))
            os.chmod(self.secrets_file, 0o600)
            self.passwords[key] = pw
        except OSError as e:
            print(f"   Couldn't save it ({e}); you'll be asked again next time.", file=sys.stderr)


# ---------------------------------------------------------------- reading a collection

def _matches(rel, patterns):
    import fnmatch
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(Path(rel).name, p) for p in patterns)


def source_files(col, sources_dir):
    root = Path(sources_dir) / col.folder
    if not root.exists():
        return root, []
    files = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.startswith((".", "~$")):
            continue
        rel = p.relative_to(root).as_posix()
        if p.suffix.lower() not in FILE_KINDS:
            continue
        if col.include and not _matches(rel, col.include):
            continue
        if col.exclude and _matches(rel, col.exclude):
            continue
        files.append((p, rel))
    return root, files


def junk_title(t):
    return not t or len(t) < 3 or re.fullmatch(r"(?i)(untitled|sem t[ií]tulo|microsoft word.*|documento?\s*\d*|.*\.(docx?|pdf|txt|md))", t.strip())


def finish_document(doc, col, rel_for_name):
    """Number/title from the file name pattern, cleanup rules, and the citation label."""
    number = None
    if rel_for_name:
        stem = Path(rel_for_name).stem
    else:  # web: last part of the URL path
        import urllib.parse
        stem = urllib.parse.unquote(Path(urllib.parse.urlsplit(doc.key).path).stem)
    fn_title = None
    if col._fname and stem:
        m = col._fname.search(stem)
        if m:
            gd = m.groupdict()
            if gd.get("number"):
                number = int(gd["number"]) if gd["number"].isdigit() else gd["number"]
            if gd.get("title"):
                fn_title = re.sub(r"\s*-{2,}\s*", " – ", gd["title"]).strip(" -–_")
    title = fn_title or (None if junk_title(doc.title) else doc.title.strip())
    if not title and stem:
        title = re.sub(r"[_]+", " ", stem).strip()
    if not title:
        first = next((p.text for p in doc.paras if 3 < len(p.text) < 120), "")
        title = first or doc.key
    doc.title, doc.number = title, number
    if col._cut and doc.paras:
        start = int(len(doc.paras) * 0.4)
        for i in range(start, len(doc.paras)):
            m = next((m for r in col._cut for m in [r.search(doc.paras[i].text)] if m), None)
            if m:
                head = doc.paras[i].text[:m.start()].strip()
                doc.paras = doc.paras[:i] + ([Para(head, doc.paras[i].page, doc.paras[i].section)] if head else [])
                break
    doc.paras = [p for p in doc.paras if not col.drop_line(p.text)
                 and not (p.section and p.text.strip().lower() == p.section.split(" › ")[-1].strip().lower())]
    try:
        label = col.cite.format(title=title, number=number if number is not None else "", file=Path(doc.key).name)
    except (KeyError, IndexError):
        label = title
    if "{number}" in col.cite and number is None:
        label = title
    doc.label = label.strip() or title
    return doc


def read_collection(col, sources_dir, ctx, problems):
    docs = []
    root, files = source_files(col, sources_dir)
    if not files and not col.urls:
        problems.append((col.folder, f"no documents: put files in {root} or add urls to the collection"))
    for path, rel in files:
        kind = FILE_KINDS[path.suffix.lower()]
        try:
            doc = READERS[kind](path, rel, col, ctx)
        except Skip as e:
            problems.append((rel, str(e)))
            continue
        except Exception as e:  # a damaged file must not stop the whole build
            problems.append((rel, f"couldn't read ({type(e).__name__}: {e})"))
            continue
        docs.append(finish_document(doc, col, rel))
    if col.urls:
        for doc in crawl(col.urls, col.crawl or {}, col, ctx, lambda u, msg: problems.append((u, msg))):
            docs.append(finish_document(doc, col, None))

    # Paragraphs repeated across many documents are boilerplate (notices, standard headers).
    if len(docs) >= 10:
        seen = collections.Counter()
        for d in docs:
            seen.update({norm_line(p.text) for p in d.paras if len(p.text.split()) >= 4})
        limit = max(5, len(docs) // 20)
        common = {k for k, n in seen.items() if n >= limit}
        for d in docs:
            d.paras = [p for p in d.paras if norm_line(p.text) not in common]

    for d in docs:
        d.text = "\n\n".join(p.text for p in d.paras)
        d.words = len(d.text.split())
        d.chunks = make_chunks(d.paras)
        if d.words < 50:
            hint = " — scanned? set ocr: auto/always" if d.kind == "pdf" and col.ocr == "never" else ""
            problems.append((d.key, f"only {d.words} words of text{hint}"))
        for n in d.notes:
            problems.append((d.key, n))
        if d.ocr_pages:
            problems.append((d.key, f"read {d.ocr_pages} page(s) with OCR — check its text file"))
    nums = collections.Counter(d.number for d in docs if d.number is not None)
    for n, c in nums.items():
        if c > 1:
            problems.append((", ".join(d.key for d in docs if d.number == n), f"same number {n} in {c} documents"))
    return docs


# ---------------------------------------------------------------- chunking

def split_long(p):
    if len(p.split()) <= MAX_WORDS:
        return [p]
    out, cur = [], []
    for s in re.split(r"(?<=[.!?])\s+", p):
        if cur and len(" ".join(cur + [s]).split()) > TARGET_WORDS:
            out.append(" ".join(cur))
            cur = []
        cur.append(s)
    if cur:
        out.append(" ".join(cur))
    final = []
    for c in out:
        w = c.split()
        final += [" ".join(w[i:i + MAX_WORDS]) for i in range(0, len(w), MAX_WORDS)] or [c]
    return final


def make_chunks(paras):
    """~TARGET_WORDS-word chunks on paragraph boundaries, overlapping slightly, starting fresh at a new section."""
    units = [Para(piece, p.page, p.section) for p in paras for piece in split_long(p.text)]
    chunks, cur = [], []
    count = lambda xs: sum(len(u.text.split()) for u in xs)

    def flush():
        if cur:
            text = "\n\n".join(u.text for u in cur)
            pages = [u.page for u in cur if u.page is not None]
            chunks.append({"page_from": min(pages) if pages else None, "page_to": max(pages) if pages else None,
                           "section": cur[0].section, "text": text, "words": len(text.split())})

    for u in units:
        new_section = cur and u.section != cur[-1].section and count(cur) >= 60
        if cur and (new_section or count(cur) + len(u.text.split()) > MAX_WORDS or count(cur) >= TARGET_WORDS):
            flush()
            tail = []
            if not new_section:
                for x in reversed(cur):
                    if count(tail) + len(x.text.split()) > OVERLAP_WORDS:
                        break
                    tail.insert(0, x)
            cur = tail if tail and len(tail) < len(cur) else []
        cur.append(u)
    flush()
    return chunks


# ---------------------------------------------------------------- embeddings

class GeminiEmbedder:
    def __init__(self, key, model, dim):
        if not key:
            sys.exit("GEMINI_API_KEY is not set (get one at https://aistudio.google.com/apikey)")
        base = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
        self.url = f"{base}/v1beta/models/{model}:batchEmbedContents"
        self.key, self.model, self.dim, self.legacy = key, model, dim, False

    def _req(self, title, text):
        r = {"model": f"models/{self.model}", "content": {"parts": [{"text": text}]}}
        cfg = {"taskType": "RETRIEVAL_DOCUMENT", "outputDimensionality": self.dim}
        if title:
            cfg["title"] = title
        if self.legacy:
            r.update(cfg)
        else:
            r["embedContentConfig"] = cfg
        return r

    def embed(self, items):
        body = json.dumps({"requests": [self._req(t, x) for t, x in items]}).encode()
        for attempt in range(8):
            req = urllib.request.Request(self.url, data=body, method="POST",
                                         headers={"x-goog-api-key": self.key, "content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    vecs = [e["values"] for e in json.load(r)["embeddings"]]
                if any(len(v) != self.dim for v in vecs) and not self.legacy:
                    # embedContentConfig accepted but not applied (so taskType/title were ignored too): resend top-level.
                    print(f"  API ignored embedContentConfig (got {len(vecs[0])} dims); switching to top-level fields", flush=True)
                    self.legacy = True
                    body = json.dumps({"requests": [self._req(t, x) for t, x in items]}).encode()
                    continue
                return vecs
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")[:500]
                if e.code == 400 and "embedContentConfig" in msg and not self.legacy:
                    self.legacy = True
                    body = json.dumps({"requests": [self._req(t, x) for t, x in items]}).encode()
                    continue
                if e.code in (429, 500, 502, 503, 504):
                    wait = min(90, 5 * 2 ** attempt)
                    print(f"  Gemini HTTP {e.code}, retrying in {wait}s…", flush=True)
                    time.sleep(wait)
                    continue
                sys.exit(f"Gemini HTTP {e.code}: {msg}")
            except (urllib.error.URLError, TimeoutError):
                time.sleep(min(60, 5 * 2 ** attempt))
        sys.exit("Gemini kept failing; run build again later (finished batches are cached)")


class FakeEmbedder:
    """Offline tests only: deterministic bag-of-words hashing (server.mjs has the same function)."""

    def __init__(self, dim):
        self.model, self.dim = "fake", dim

    def embed(self, items):
        return [fake_vector(f"{t or ''} {x}", self.dim) for t, x in items]


def fake_vector(text, dim):
    v = [0.0] * dim
    for tok in re.findall(r"\w+", unicodedata.normalize("NFKD", text.lower())):
        tok = "".join(c for c in tok if not unicodedata.combining(c))
        if len(tok) >= 3:
            v[int.from_bytes(hashlib.sha1(tok.encode()).digest()[:4], "little") % dim] += 1.0
    return v


def fit(v, dim):
    """Gemini embeddings are Matryoshka-trained: the first `dim` values, re-normalized, are a valid smaller embedding."""
    v = list(v[:dim])
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def pack(v):
    return struct.pack(f"<{len(v)}f", *v)


def make_embedder(args):
    if args.provider == "fake":
        return FakeEmbedder(args.dim)
    if args.provider == "gemini":
        return GeminiEmbedder(os.environ.get("GEMINI_API_KEY", ""), args.model, args.dim)
    sys.exit(f"Unknown EMBED_PROVIDER {args.provider}")


# ---------------------------------------------------------------- commands

def write_review_files(col, docs, library):
    out = library / col.id
    (out / "text").mkdir(parents=True, exist_ok=True)
    for old in (out / "text").glob("*.txt"):
        old.unlink()
    for i, d in enumerate(docs, 1):
        name = re.sub(r"[^\w.-]+", "_", f"{i:04d}_{d.label}")[:80]
        where = lambda p: (f"[p. {p.page}] " if p.page else "") + (f"[{p.section}] " if p.section else "")
        body = "\n\n".join(where(p) + p.text for p in d.paras)
        (out / "text" / f"{name}.txt").write_text(f"# {d.label} — {d.title}\nsource: {d.key}\n\n{body}\n", encoding="utf-8")
    with (out / "report.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["label", "title", "number", "kind", "source", "pages", "ocr_pages", "words", "chunks"])
        for d in docs:
            w.writerow([d.label, d.title, d.number if d.number is not None else "", d.kind, d.key, d.pages or "",
                        d.ocr_pages or "", d.words, len(d.chunks)])


def extract(col, args, ctx):
    problems = []
    print(f"\n▸ {col.id} — {col.name}", flush=True)
    docs = read_collection(col, args.sources, ctx, problems)
    write_review_files(col, docs, Path(args.library))
    words = sum(d.words for d in docs)
    chunks = sum(len(d.chunks) for d in docs)
    kinds = collections.Counter(d.kind for d in docs)
    print(f"  {len(docs)} documents ({', '.join(f'{n} {k}' for k, n in sorted(kinds.items()))}), {words:,} words, "
          f"{chunks:,} chunks (~{int(words * 1.6):,} tokens to embed incl. overlap)")
    print(f"  Review: {Path(args.library) / col.id / 'report.csv'} and text/")
    if problems:
        print(f"  {len(problems)} thing(s) to check:")
        for what, msg in problems:
            print(f"    - {what}: {msg}")
    return docs


def build(col, args, ctx, emb, cache):
    """Build library/<id>.db. Returns False, leaving any existing library as it is, when there are no documents."""
    docs = extract(col, args, ctx)
    if not docs:
        existing = Path(args.library) / f"{col.id}.db"
        print(f"  NOT BUILT: no documents found for '{col.id}'." + (f" Kept the existing {existing}." if existing.exists() else ""))
        return False
    jobs = {}
    for d in docs:
        for c in d.chunks:
            text = f"{c['section']}\n\n{c['text']}" if c["section"] else c["text"]
            c["key"] = hashlib.sha256(f"{CACHE_VERSION}|{emb.model}|{emb.dim}|{d.label}|{text}".encode()).hexdigest()
            jobs[c["key"]] = (d.label if d.label == d.title else f"{d.label} — {d.title}", text)
    have = {k for (k,) in cache.execute("SELECT key FROM emb")}
    todo = [(k, *v) for k, v in jobs.items() if k not in have]
    print(f"  Embeddings: {len(jobs) - len(todo):,} cached, {len(todo):,} to compute ({args.provider}:{emb.model}, {emb.dim}d)")
    t0 = time.time()
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        vecs = emb.embed([(t, x) for _, t, x in batch])
        cache.executemany("INSERT OR REPLACE INTO emb VALUES (?, ?)", [(k, pack(fit(v, emb.dim))) for (k, _, _), v in zip(batch, vecs)])
        cache.commit()
        print(f"    {min(i + BATCH, len(todo)):,}/{len(todo):,}  ({time.time() - t0:.0f}s)", flush=True)
        if args.pause:
            time.sleep(args.pause)

    library = Path(args.library)
    tmp = library / f"{col.id}.db.tmp"
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""
      CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
      CREATE TABLE documents (id INTEGER PRIMARY KEY, key TEXT, kind TEXT, number TEXT, title TEXT, label TEXT,
                              pages INTEGER, words INTEGER, text TEXT);
      CREATE TABLE chunks (id INTEGER PRIMARY KEY, document_id INTEGER REFERENCES documents(id), seq INTEGER,
                           page_from INTEGER, page_to INTEGER, section TEXT, words INTEGER, text TEXT, emb BLOB);
      CREATE INDEX chunks_doc ON chunks(document_id, seq);
      CREATE VIRTUAL TABLE chunks_fts USING fts5(text, title, tokenize = 'unicode61 remove_diacritics 2');
    """)
    for d in docs:
        did = db.execute("INSERT INTO documents (key, kind, number, title, label, pages, words, text) VALUES (?,?,?,?,?,?,?,?)",
                         (d.key, d.kind, None if d.number is None else str(d.number), d.title, d.label, d.pages, d.words, d.text)).lastrowid
        for seq, c in enumerate(d.chunks):
            vec = cache.execute("SELECT vec FROM emb WHERE key = ?", (c["key"],)).fetchone()[0]
            cid = db.execute("INSERT INTO chunks (document_id, seq, page_from, page_to, section, words, text, emb) VALUES (?,?,?,?,?,?,?,?)",
                             (did, seq, c["page_from"], c["page_to"], c["section"], c["words"], c["text"], vec)).lastrowid
            db.execute("INSERT INTO chunks_fts (rowid, text, title) VALUES (?,?,?)",
                       (cid, (c["section"] + "\n" if c["section"] else "") + c["text"], f"{d.label} {d.title}"))
    meta = {"collection": col.id, "name": col.name, "description": col.description.strip(), "provider": args.provider,
            "model": emb.model, "dim": str(emb.dim), "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "documents": str(len(docs)), "chunks": str(sum(len(d.chunks) for d in docs)), "schema": "1"}
    db.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
    db.commit()
    db.close()
    os.replace(tmp, library / f"{col.id}.db")
    print(f"  Wrote {library / (col.id + '.db')} — the server picks it up automatically.")
    return True


def stats(cols, args):
    library = Path(args.library)
    for col in cols:
        f = library / f"{col.id}.db"
        if not f.exists():
            print(f"{col.id}: not built yet (python ingest.py build {col.id})")
            continue
        db = sqlite3.connect(f)
        meta = dict(db.execute("SELECT key, value FROM meta"))
        words, = db.execute("SELECT SUM(words) FROM documents").fetchone()
        kinds = ", ".join(f"{n} {k}" for k, n in db.execute("SELECT kind, COUNT(*) FROM documents GROUP BY kind"))
        print(f"{col.id}: {meta['documents']} documents ({kinds}), {meta['chunks']} chunks, {words or 0:,} words, "
              f"{meta['provider']}:{meta['model']} {meta['dim']}d, built {meta['built_at']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["list", "extract", "build", "stats"])
    ap.add_argument("collections", nargs="*", help="collection ids (default: all)")
    ap.add_argument("--config", default=os.environ.get("RAG_CONFIG", "collections.yaml"))
    ap.add_argument("--sources", default=os.environ.get("SOURCES_DIR", "sources"))
    ap.add_argument("--library", default=os.environ.get("LIBRARY_DIR", "library"))
    ap.add_argument("--secrets", default=os.environ.get("SECRETS_FILE", "secrets/pdf-passwords.yaml"))
    ap.add_argument("--provider", default=os.environ.get("EMBED_PROVIDER", "gemini"))
    ap.add_argument("--model", default=os.environ.get("EMBED_MODEL", "gemini-embedding-001"))
    ap.add_argument("--dim", type=int, default=int(os.environ.get("EMBED_DIM", "768")))
    ap.add_argument("--pause", type=float, default=float(os.environ.get("EMBED_PAUSE", "0")),
                    help="seconds between embedding batches (free-tier rate limits)")
    ap.add_argument("--no-prompt", action="store_true", help="never ask for PDF passwords")
    args = ap.parse_args()

    cols = load_config(args.config)
    if args.collections:
        unknown = set(args.collections) - {c.id for c in cols}
        if unknown:
            sys.exit(f"Unknown collection(s): {', '.join(sorted(unknown))}. Known: {', '.join(c.id for c in cols)}")
        cols = [c for c in cols if c.id in args.collections]
    Path(args.library).mkdir(parents=True, exist_ok=True)

    if args.command == "list":
        for c in cols:
            root, files = source_files(c, args.sources)
            built = (Path(args.library) / f"{c.id}.db").exists()
            print(f"{c.id:<20} {c.name} — {len(files)} file(s) in {root}, {len(c.urls)} url(s), {'built' if built else 'not built'}")
        return
    if args.command == "stats":
        return stats(cols, args)

    ctx = Context(args.secrets, interactive=sys.stdin.isatty() and not args.no_prompt)
    if args.command == "extract":
        for c in cols:
            extract(c, args, ctx)
        return
    emb = make_embedder(args)
    cache = sqlite3.connect(Path(args.library) / "embed-cache.db")
    cache.execute("CREATE TABLE IF NOT EXISTS emb (key TEXT PRIMARY KEY, vec BLOB)")
    failed = [c.id for c in cols if not build(c, args, ctx, emb, cache)]
    cache.close()
    if failed:
        sys.exit(f"\nNot built, no documents found: {', '.join(failed)}")


if __name__ == "__main__":
    main()
