"""add, remove and the build guard, on a small numbered collection (offline, fake embeddings). Run by tests/run.sh."""
import hashlib, os, shutil, sqlite3, subprocess, sys, unicodedata
from pathlib import Path

root = Path(sys.argv[1]) / "addremove"
src, lib = root / "sources" / "talks", root / "library"
src.mkdir(parents=True); lib.mkdir()
(root / "c.yaml").write_text("collections:\n  talks:\n    name: Talks\n    filename_pattern: '^T (?P<number>\\d+) (?P<title>.+)$'\n    cite: 'T {number}'\n")
DB = lib / "talks.db"
INGEST = Path(__file__).resolve().parent.parent / "ingest" / "ingest.py"
fails = 0


def run(*a, dim=64):
    r = subprocess.run([sys.executable, str(INGEST), "--config", root / "c.yaml", "--sources", root / "sources", "--library", lib,
                        "--secrets", root / "none.yaml", "--no-prompt", "--provider", "fake", "--dim", str(dim), *a], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n{info}"))


def q(sql, *a):
    db = sqlite3.connect(DB)
    try:
        return db.execute(sql, a).fetchall()
    finally:
        db.close()


def docs():
    return {r[0]: r[1:] for r in q("SELECT number, id, key, text FROM documents")}


def sha():
    return hashlib.sha256(DB.read_bytes()).hexdigest()


def write(n, title, word):
    p = src / f"T {n} {title}.md"
    p.write_text(f"{word} is the subject of this talk. " + "Some more words to make a paragraph. " * 12, encoding="utf-8")
    return p


def consistent():
    d, = q("SELECT COUNT(*) FROM documents")[0]; c, = q("SELECT COUNT(*) FROM chunks")[0]; f, = q("SELECT COUNT(*) FROM chunks_fts")[0]
    orphans, = q("SELECT COUNT(*) FROM chunks WHERE document_id NOT IN (SELECT id FROM documents)")[0]
    unindexed, = q("SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT rowid FROM chunks_fts)")[0]
    m = dict(q("SELECT key, value FROM meta"))
    return c == f and not orphans and not unindexed and m["documents"] == str(d) and m["chunks"] == str(c) \
        and q("PRAGMA integrity_check") == [("ok",)] and not list(lib.glob("*.tmp"))


hits = lambda w: [r[0] for r in q("SELECT d.number FROM chunks_fts f JOIN chunks c ON c.id = f.rowid JOIN documents d ON d.id = c.document_id WHERE chunks_fts MATCH ?", w)]

for n, w in enumerate(["apple", "banana", "cherry", "date", "elder", "fig"], 1):
    write(n, "Ação" if n == 1 else f"Talk{n}", w)
code, out = run("add")
check("add without a library does a first build", code == 0 and len(docs()) == 6 and consistent(), out)
base = docs()

# only one new file on this machine: the other documents stay
for f in src.iterdir():
    f.unlink()
write(7, "New", "grape")
before = sha()
code, out = run("build")
check("build refuses to drop most of the library", code == 1 and sha() == before and "NOT BUILT" in out, out)
code, out = run("add")
now = docs()
check("add keeps documents whose files aren't here", code == 0 and len(now) == 7 and all(now[k] == v for k, v in base.items()) and consistent(), out)
check("an added document is searchable", hits("grape") == ["7"] and hits("banana") == ["2"])

before = sha()
code, out = run("add")
check("add with nothing new leaves the library alone", code == 0 and sha() == before and "Nothing to add" in out, out)

# same file name, new text: replaced, same id. NFD spelling of an accented name is the same file.
write(2, "Talk2", "blueberry")
p = write(1, "Ação", "apple"); p.rename(src / unicodedata.normalize("NFD", p.name))
code, out = run("add")
now = docs()
check("a changed document is replaced and keeps its id", code == 0 and len(now) == 7 and now["2"][0] == base["2"][0] and hits("blueberry") == ["2"] and hits("banana") == [] and consistent(), out)
check("accents encoded differently are the same file", "0 new, 1 changed, 2 already there, 4 kept" in out, out)

write(3, "Renamed", "coconut")
before = sha()
code, out = run("add")
check("add stops when a number is used by another file", code == 1 and sha() == before and "T 3 Talk3.md" in out, out)
code, out = run("remove", "talks", "3", "99")
check("remove changes nothing if one document isn't found", code == 1 and sha() == before, out)
code, out = run("remove", "talks", "3")
check("remove by number", code == 0 and "3" not in docs() and hits("cherry") == [] and consistent(), out)
code, out = run("add")
check("then the renamed file can be added", code == 0 and hits("coconut") == ["3"] and consistent(), out)
write(3, "Another", "currant")
code, out = run("add", "--force")
check("add --force keeps both", code == 0 and sorted(hits("coconut") + hits("currant")) == ["3", "3"], out)
before = sha()
code, out = run("remove", "talks", "3")
check("remove refuses an ambiguous number", code == 1 and sha() == before and "matches 2" in out, out)
did = q("SELECT id FROM documents WHERE key = 'T 3 Another.md'")[0][0]
code, out = run("remove", "talks", f"talks/{did}", "T 5 Talk5.md")
check("remove by result id and by file name", code == 0 and hits("currant") == [] and hits("elder") == [] and consistent() and "Still in the sources" in out, out)
(src / "T 3 Another.md").unlink()

before = sha()
code, out = run("add", dim=32)
check("add refuses a different embedding setting", code == 1 and sha() == before and "built with" in out, out)
code, out = run("remove", "talks", *docs())
check("remove refuses to empty a library", code == 1 and sha() == before, out)
code, out = run("build")
check("build still works when at least half of the documents are there", code == 0 and len(docs()) == 4 and consistent(), out)
for f in list(src.iterdir())[1:]:
    f.unlink()
code, out = run("build", "--force")
check("build --force replaces the library", code == 0 and len(docs()) == 1 and consistent(), out)
sys.exit(1 if fails else 0)
