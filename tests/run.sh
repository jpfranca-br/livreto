#!/usr/bin/env bash
# End-to-end test with a fake Gemini API and a local test website. Needs: Node 22+, Python 3 with
# pymupdf, python-docx, trafilatura and pyyaml, tesseract (eng+por), antiword; LibreOffice only to create the .doc sample.
# Covers every format (PDF, scanned PDF via OCR, password PDF, EPUB, DOCX, DOC, MD, TXT, HTML, web crawl + robots.txt),
# OAuth (DCR, PKCE, refresh rotation, Claude and Gemini redirects), every tool, keyword fallback, the embedding
# cache, the API-field fallbacks, and live reload of a new collection.
set -euo pipefail
cd "$(dirname "$0")/.."

TMP="$(mktemp -d)"
cleanup() { kill "${MOCK_PID:-}" "${SRV_PID:-}" "${WEB_PID:-}" 2>/dev/null || true; rm -rf "$TMP"; }
trap cleanup EXIT
export GEMINI_API_KEY=test-gemini-key GEMINI_BASE_URL=http://localhost:9557
ok() { echo "PASS $*"; }

node tests/mock_gemini.mjs > "$TMP/mock.log" 2>&1 & MOCK_PID=$!
python3 tests/make_fixtures.py "$TMP" >/dev/null
python3 -m http.server 8765 --bind 127.0.0.1 --directory "$TMP/site" >/dev/null 2>&1 & WEB_PID=$!
mkdir -p "$TMP/secrets" && printf '"PW 200 O Eu Superior.pdf": segredo\n' > "$TMP/secrets/pdf-passwords.yaml"
cat > "$TMP/collections.yaml" <<'YAML'
collections:
  lectures:
    name: Palestras de teste
    description: Palestras numeradas.
    ocr_languages: por+eng
    filename_pattern: '^PW (?P<number>\d+) (?P<title>.+)$'
    cite: 'PL {number}'
    cut_from: ['Os seguintes avisos constituem orienta']
    drop_lines: ['Pathwork\W*Foundation\s*\((An )?Unedited Lecture\)']
  books:
    name: Livros e documentos
    description: Mistura de formatos.
  site:
    name: Site de teste
    folder: none
    urls: ['http://127.0.0.1:8765/index.html']
    crawl: {depth: 1, max_pages: 10, delay: 0}
YAML
sleep 0.5
ING=(python3 ingest/ingest.py --config "$TMP/collections.yaml" --sources "$TMP/sources" --library "$TMP/library" --secrets "$TMP/secrets/pdf-passwords.yaml" --no-prompt)

# first build against an API that silently ignores embedContentConfig: ingest must notice and resend top-level fields
curl -fsS -X POST -d 1 localhost:9557/__ignore >/dev/null
"${ING[@]}" build > "$TMP/ingest1.log" 2>&1 || { cat "$TMP/ingest1.log"; exit 1; }
curl -fsS -X POST -d 0 localhost:9557/__ignore >/dev/null
grep -q "switching to top-level fields" "$TMP/ingest1.log" && ok "ingest notices an ignored embedContentConfig" || { cat "$TMP/ingest1.log"; exit 1; }
grep -q "4 documents (4 pdf)" "$TMP/ingest1.log" && ok "password PDF unlocked from secrets file" || { cat "$TMP/ingest1.log"; exit 1; }
grep -q "read 1 page(s) with OCR" "$TMP/ingest1.log" && ok "scanned PDF read with OCR" || { cat "$TMP/ingest1.log"; exit 1; }
grep -q "private.html: skipped: disallowed by robots.txt" "$TMP/ingest1.log" && ok "robots.txt respected" || { cat "$TMP/ingest1.log"; exit 1; }
! grep -rq "Foundation\|Página [0-9]\|avisos constituem\|rodapé do site\|menu home" "$TMP"/library/*/text/ && ok "headers, footers, notices and page chrome removed"
python3 - "$TMP/library" <<'PY'
import sqlite3, sys, glob
bad = [f for f in glob.glob(sys.argv[1] + "/*.db") if "embed-cache" not in f and sqlite3.connect(f).execute("select count(*) from chunks where length(emb) != 768*4").fetchone()[0]]
print(("FAIL vector size in " + ", ".join(bad)) if bad else "PASS every stored vector has 768 dims"); sys.exit(1 if bad else 0)
PY

HASH="$(printf 'correct horse battery' | node --no-warnings server.mjs hash-password)"
DATA_DIR="$TMP/data" PORT=8098 PUBLIC_URL=http://localhost:8098 ADMIN_PASSWORD_HASH="$HASH" LIBRARY_DIR="$TMP/library" SERVER_TITLE="Test Library" \
  node --no-warnings server.mjs > "$TMP/server.log" 2>&1 & SRV_PID=$!
for i in $(seq 1 30); do curl -fsS localhost:8098/healthz >/dev/null 2>&1 && break; sleep 0.3; done

TOKEN_FILE="$TMP/token" python3 tests/oauth_flow.py || { echo "--- server log"; cat "$TMP/server.log"; exit 1; }

# a new collection, built alone against an "older" API surface: server picks it up live; others aren't touched
curl -fsS -X POST -d 1 localhost:9557/__legacy >/dev/null
mkdir -p "$TMP/sources/extra" && printf '# Receitas\n\nO pão de fermentação natural precisa de levain ativo e farinha forte.\n' > "$TMP/sources/extra/receitas.md"
printf '  extra:\n    name: Extra\n' >> "$TMP/collections.yaml"
before="$(stat -c %Y "$TMP/library/books.db")"
"${ING[@]}" build extra > "$TMP/ingest2.log" 2>&1 || { cat "$TMP/ingest2.log"; exit 1; }
[ "$before" = "$(stat -c %Y "$TMP/library/books.db")" ] && ok "building one collection leaves the others alone"
"${ING[@]}" build lectures > "$TMP/ingest3.log" 2>&1 && grep -qE "Embeddings: [0-9]+ cached, 0 to compute" "$TMP/ingest3.log" && ok "rebuild reuses cached embeddings"
sleep 2.2
python3 - "$TMP/token" <<'PY'
import json, sys, urllib.request
tok = open(sys.argv[1]).read().strip()
def call(name, args):
    r = urllib.request.Request("http://localhost:8098/mcp", method="POST", headers={"authorization": "Bearer " + tok, "content-type": "application/json"},
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}).encode())
    return json.loads(urllib.request.urlopen(r).read())["result"]["content"][0]["text"]
t = call("list_collections", {})
ok1 = "- extra: Extra — 1 documents (1 md)" in t
print(("PASS" if ok1 else "FAIL") + " new collection appears without a restart")
t = call("search", {"query": "pão fermentação levain", "limit": 2})
ok2 = t.split("[1] ", 1)[1].startswith("Extra · Receitas") and "keyword matches only" not in t
print(("PASS" if ok2 else "FAIL") + " query embedding falls back to legacy fields"); sys.exit(0 if ok1 and ok2 else 1)
PY
# sources gone: build must fail and keep the good library, yet still build the other collections
before="$(sha256sum < "$TMP/library/extra.db")"; lect="$(stat -c %Y.%i "$TMP/library/lectures.db")"
rm "$TMP/sources/extra/receitas.md"
if "${ING[@]}" build extra lectures > "$TMP/ingest4.log" 2>&1; then echo "FAIL empty build should exit with an error"; exit 1; fi
[ "$before" = "$(sha256sum < "$TMP/library/extra.db")" ] && grep -q "Kept the existing" "$TMP/ingest4.log" && ok "build without documents keeps the existing library" || { echo "FAIL empty build replaced the library"; cat "$TMP/ingest4.log"; exit 1; }
[ "$lect" != "$(stat -c %Y.%i "$TMP/library/lectures.db")" ] && ok "other collections still build" || { echo "FAIL other collections were not built"; exit 1; }
python3 tests/add_remove.py "$TMP" || exit 1
echo "ALL TESTS PASSED"
