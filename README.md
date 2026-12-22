# Livreto

**The simplest private library for Claude and Gemini, on a cheap VPS.**

## TL;DR

Turn folders of documents and web pages into a private, searchable library that Claude, Gemini or any MCP client can use as a connector. It reads **PDF** (including scanned pages via OCR, and password-protected files), **EPUB**, **DOCX**, **DOC**, **Markdown**, **text**, **HTML** and **web pages**, and answers with passages that cite the document and page or section. You run it on your own server with **your own Gemini API key** (used only for embeddings, which costs cents).

```bash
git clone https://github.com/jpfranca-br/livreto && cd livreto
./install.sh                                    # hostname, Gemini key, admin password; starts the server
nano collections.yaml                           # describe your collections
cp -r ~/my-books/* sources/books/               # files go in sources/<collection>/
docker compose run --rm ingest extract          # free: check the text and titles in library/<collection>/
docker compose run --rm ingest build            # embeds and builds library/<collection>.db
```

Then add `https://<your-hostname>/mcp` as a custom connector in Claude (Settings → Connectors) or Gemini (add a custom MCP server), and approve with your password.

---

## How it works

```
sources/<collection>/*  ─┐
collections.yaml urls ───┴─ ingest ─► clean text ─► ~350-word chunks ─► Gemini embeddings ─► library/<collection>.db
                                                                                                   │
Claude / Gemini ──MCP──► server.mjs: query ─► embedding ─► cosine over chunks ──┐                  │
                                     └──────────────► SQLite FTS5 keywords ─────┴─► rank fusion ─► cited passages
```

- **One library per collection.** Each collection in `collections.yaml` becomes `library/<id>.db`. The server serves all of them (or the ones in `COLLECTIONS`) and reloads a library when it's rebuilt. A new collection shows up without a restart.
- **Hybrid search.** Semantic search finds ideas phrased differently, even across languages. Keyword search (SQLite FTS5, accent-insensitive) catches exact terms and names. The two rankings are merged with reciprocal rank fusion. If Gemini is unreachable, search falls back to keywords and says so.
- **Small footprint.** The server is one Node 22 file with no dependencies, using `node:sqlite`, and keeps vectors in memory: tens of thousands of chunks fit in a few hundred MB. It runs fine on a 1–2 GB VPS.
- **The AI knows what's there.** The server's instructions and tool descriptions list your collections with their descriptions, so the AI knows when to search and which collection to pick.

## Formats

| Format | Notes |
|---|---|
| PDF | Text layer read page by page. Running headers, footers and page numbers are removed, and hyphenated words and paragraphs split across pages are rejoined. Citations give page numbers. |
| Scanned PDF | Pages without a text layer are read with OCR (tesseract) when `ocr: auto` (default). `ocr: always` forces it. The Docker image has English, Portuguese and Spanish; add more with `--build-arg OCR_LANGS="eng por deu"`. |
| Password-protected PDF | Run the ingest in a terminal and it asks for the password, retries on a wrong one, and offers to remember it in `secrets/pdf-passwords.yaml` (git-ignored, mode 600). You can also write that file yourself (`"file name.pdf": password`, globs allowed). Without a password the file is skipped and listed in the report. |
| EPUB | DRM-free books. Citations give the chapter. |
| DOCX | Paragraphs, headings (as sections) and tables (rows as `a \| b`). |
| DOC | Legacy Word, through antiword or catdoc (in the image), or LibreOffice if installed. |
| Markdown, TXT | Headings become sections. Markdown front-matter `title:` is used. |
| HTML files, web pages | The main content is extracted (menus and footers dropped). `urls` in a collection can crawl a site: depth, page limit, same-folder rule. `robots.txt` is always respected. PDFs linked from crawled pages are read too. |

## Configure collections

Copy `collections.example.yaml` to `collections.yaml` (`install.sh` does it once). Each key is a collection id:

```yaml
collections:
  books:
    name: Books and articles
    description: Non-fiction about psychology and personal growth.   # told to the AI — make it useful
  lectures:
    name: Lecture series
    description: Transcripts of a numbered lecture series.
    filename_pattern: '^PL (?P<number>\d+) (?P<title>.+)$'          # number and title from the file name
    cite: 'Lecture {number}'                                          # how results are cited
    ocr_languages: eng+por
    cut_from: ['The following notices constitute']                    # drop a closing notice
  website:
    name: Product site
    urls: [https://example.com/docs/]
    crawl: {depth: 1, max_pages: 50}
```

All settings: `name`, `description`, `folder` (default: the id), `include` / `exclude` (globs), `ocr` (`auto`, `always` or `never`), `ocr_languages`, `filename_pattern`, `cite` (`{title}`, `{number}`, `{file}`), `drop_lines` (regexes), `cut_from` (regexes), `urls`, and `crawl` (`depth`, `max_pages`, `same_prefix`, `delay`). Paragraphs repeated across many documents of a collection (standard notices, letterheads) are removed automatically.

## Ingest

| Command | Cost | What it does |
|---|---|---|
| `docker compose run --rm ingest list` | free | Collections, file counts, what's built |
| `docker compose run --rm ingest extract [ids…]` | free | Reads and cleans only. Writes `library/<id>/text/*.txt` (one clean file per document, tagged with page/section) and `library/<id>/report.csv`, and lists what to check: unreadable files, missing passwords, OCR'd pages, duplicate numbers. |
| `docker compose run --rm ingest build [ids…]` | embeddings | Extract + embed + atomic swap of `library/<id>.db`. Embeddings are cached in `library/embed-cache.db`, so re-running after adding or fixing files only pays for what changed. An interrupted build resumes from the cache. If a collection has no documents, its existing library is kept and the command ends with an error. |
| `docker compose run --rm ingest add [ids…]` | embeddings, new text only | Adds what's in `sources/` to the existing library. New documents go in, changed ones (same file name) are replaced, and everything else stays **even if its file isn't on this machine**. |
| `docker compose run --rm ingest remove <id> <document>…` | free | Takes documents out of a library, by number, file name, URL or the id shown in results (`books/12`). |
| `docker compose run --rm ingest stats [ids…]` | free | What's in each built library |

**`add` or `build`?** Use `add` for a few new documents. Use `build` to make the library match `sources/` exactly, or after changing cleanup rules or the embedding model. `build` stops if more than half of the documents would disappear (`--force` to go ahead). `add` stops if a new file has a number that another file already uses: `remove` the old one first, or `--force` to keep both. Paragraphs repeated across documents are only detected among the files being read, so for a few files `add` relies on your `drop_lines` and `cut_from` rules.

No ids = every collection. Web pages are fetched again on each `extract`/`build`/`add`. Without Docker: `pip install -r ingest/requirements.txt` (plus tesseract and antiword or catdoc for those formats), then `python ingest/ingest.py build`. You can also build on your PC and copy `library/<id>.db` to the server: write it under another name and rename it there, so the server never opens a half-copied file.

**Cost:** `gemini-embedding-001` is priced per input token, and `extract` prints the token estimate. A library of ~1.5 million words came to about US$ 0.35. Each search embeds only the query.

## Tools

| Tool | Use |
|---|---|
| `search(query, collection?, documents?, limit?)` | The most relevant passages, each with its document, page or section, id and source URL. Searches every collection unless one is given. |
| `read_document(document, part?)` | A whole document in parts of ~4,000 words. `document` is an id from results (`books/12`), a number, file name, URL or part of the title. |
| `list_documents(collection, filter?)` | Documents with their ids |
| `list_collections()` | What each collection holds |

From the server: `docker compose exec livreto node server.mjs search "your question" [collection]` and `… node server.mjs collections`.

## Your own Gemini key, and privacy

Each install uses its own key from [Google AI Studio](https://aistudio.google.com/apikey), set in `.env` by `install.sh`, which tests it first. A dedicated project for this key keeps its usage separate. Document text is sent to Gemini once, at ingest. After that only search queries are sent, and the AI may write them with personal details from your conversation. On Google's free tier, Google may use what you send to improve its products. A key on a project with billing enabled avoids that. Nothing else leaves your server. Its responses go only to the MCP client you connected.

## Deploy

`install.sh` installs Docker if needed, asks for the public hostname, the port to listen on (default `127.0.0.1:8090`), the name shown to the AI, your Gemini key and an admin password (stored as a scrypt hash). It then builds both images and starts the server. Re-run it any time: it keeps your settings. `RESET_PASSWORD=1` or `RESET_KEY=1` changes the password or key.

**Upgrading from rag-mcp** (this project's old name): `git pull`, then `./install.sh`. It keeps your settings and libraries, copies the saved logins and replaces the old container, so connected clients don't need to log in again.

Expose it over HTTPS. With **Cloudflare Tunnel**, add a Public Hostname → `HTTP` → the `BIND` address. Any reverse proxy with TLS works. Don't put an extra login (such as Cloudflare Access) in front: Claude and Gemini can't pass it, and OAuth already protects the endpoint.

**Connecting.** Add `https://<hostname>/mcp` as a custom connector and leave the OAuth client fields empty. The client registers itself, a page asks for your admin password, and you click Allow. This works for Claude (web, desktop, mobile) and for Gemini, including each user's own Gemini redirect addresses. Anyone you give the URL and password to can connect too. To cut everyone off, run `docker compose exec livreto rm -f /data/oauth.json && docker compose restart`, then set a new password.

## Settings (`.env`)

See `.env.example`: `DOMAIN`, `BIND`, `SERVER_TITLE`, `GEMINI_API_KEY`, `ADMIN_PASSWORD_HASH`, and optionally `COLLECTIONS` (serve only some), `EMBED_MODEL` / `EMBED_DIM` (changing either re-embeds everything), `EMBED_PAUSE` (raise it if the free tier returns 429), and `EXTRA_REDIRECT_URIS` / `EXTRA_REDIRECT_PREFIXES` for other MCP clients.

## Tests

`tests/run.sh` needs Node 22 and Python with `ingest/requirements.txt`, tesseract (eng+por) and antiword. LibreOffice is needed only to create the `.doc` sample. No Docker or real key is required. It creates a sample of every format plus a small website, ingests them through a fake Gemini API, and checks text cleanup, OCR, passwords, `robots.txt`, OAuth (DCR, PKCE, refresh rotation, Claude and Gemini redirects), every tool, the keyword fallback, the embedding cache, API-field fallbacks and live reload.

## Copyright

Only index documents you have the right to use. `sources/`, `library/`, `secrets/`, `collections.yaml` and `.env` are git-ignored.

## About the name

*Livreto* is Portuguese for "booklet": something small that holds what you want to read.

## License

MIT
