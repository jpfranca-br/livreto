import base64, hashlib, json, re, secrets, sys, time, urllib.parse, urllib.request, urllib.error

B = "http://localhost:8098"
M = "http://localhost:9557"
EXPECTED_TOOLS = ["search", "read_document", "list_documents", "list_collections"]
CB = "https://claude.ai/api/mcp/auth_callback"

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
op = urllib.request.build_opener(NoRedirect)

def req(method, path, data=None, headers=None, form=False):
    h = dict(headers or {})
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode(); h["content-type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode(); h["content-type"] = "application/json"
    r = urllib.request.Request(B + path, data=body, headers=h, method=method)
    try:
        resp = op.open(r); return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra);
    if not cond: sys.exit(1)

# 1. unauthenticated MCP -> 401 with resource_metadata
s, h, _ = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
check("401 without token", s == 401 and "resource_metadata" in h.get("www-authenticate", h.get("WWW-Authenticate", "")))

# 2. discovery
s, _, b = req("GET", "/.well-known/oauth-protected-resource"); prm = json.loads(b)
check("PRM", s == 200 and prm["resource"].endswith("/mcp"))
s, _, b = req("GET", "/.well-known/oauth-authorization-server"); asm = json.loads(b)
check("AS metadata", s == 200 and "S256" in asm["code_challenge_methods_supported"])

# 3. DCR: bad redirect rejected, good accepted
s, _, _ = req("POST", "/register", {"redirect_uris": ["https://evil.com/cb"]})
check("DCR rejects foreign redirect", s == 400)
G = "user_bound_custom-mcp-abc123"
s, _, _ = req("POST", "/register", {"redirect_uris": [f"https://oauth-redirect{h}.googleusercontent.com/{p}/{G}" for h in ("-sandbox", "-test", "") for p in ("r", "a")], "client_name": "Gemini"})
check("DCR accepts any Gemini redirect", s == 201)
s, _, _ = req("POST", "/register", {"redirect_uris": ["https://oauth-redirect.googleusercontent.com.evil.com/r/x"]})
check("DCR rejects look-alike Google host", s == 400)
s, _, _ = req("POST", "/register", {"redirect_uris": ["https://oauth-redirect.googleusercontent.com/r/../x"]})
check("DCR rejects path tricks", s == 400)
s, _, _ = req("POST", "/register", {"redirect_uris": ["https://evil.googleusercontent.com/r/x"]})
check("DCR rejects other googleusercontent hosts", s == 400)
s, _, b = req("POST", "/register", {"redirect_uris": [CB], "client_name": "Claude", "token_endpoint_auth_method": "client_secret_post"})
reg = json.loads(b); cid, csec = reg["client_id"], reg.get("client_secret")
check("DCR ok", s == 201 and csec)

# 4. authorize page
ver = secrets.token_urlsafe(48)
chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode()
q = {"response_type": "code", "client_id": cid, "redirect_uri": CB, "code_challenge": chal,
     "code_challenge_method": "S256", "state": "xyz", "scope": "mcp", "resource": B + "/mcp"}
s, _, b = req("GET", "/authorize?" + urllib.parse.urlencode(q))
check("login page", s == 200 and "Admin password" in b)
s, _, b = req("GET", "/authorize?" + urllib.parse.urlencode({**q, "redirect_uri": "https://evil.com/cb"}))
check("authorize rejects mismatched redirect", s == 400)

s, _, b = req("POST", "/authorize", {**q, "password": "wrong", "action": "allow"}, form=True)
check("wrong password", s == 401 and "Wrong password" in b)
s, _, b = req("POST", "/authorize", {**q, "password": "x", "action": "deny"}, form=True)
check("deny redirects with error", s == 302)

s, h, _ = req("POST", "/authorize", {**q, "password": "correct horse battery", "action": "allow"}, form=True)
loc = h.get("Location") or h.get("location")
qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
check("allow -> code", s == 302 and loc.startswith(CB) and qs["state"] == ["xyz"])
code = qs["code"][0]

# 5. token: bad verifier fails, good works, code single-use
tok = {"grant_type": "authorization_code", "code": code, "redirect_uri": CB, "client_id": cid, "client_secret": csec, "code_verifier": "nope"}
s, _, _ = req("POST", "/token", tok, form=True)
check("bad PKCE rejected (code burned)", s == 400)
# need a fresh code
s, h, _ = req("POST", "/authorize", {**q, "password": "correct horse battery", "action": "allow"}, form=True)
code = urllib.parse.parse_qs(urllib.parse.urlparse(h.get("Location") or h.get("location")).query)["code"][0]
s, _, b = req("POST", "/token", {**tok, "code": code, "code_verifier": ver}, form=True)
t = json.loads(b); check("token issued", s == 200 and t["access_token"] and t["refresh_token"])
s, _, _ = req("POST", "/token", {**tok, "code": code, "code_verifier": ver}, form=True)
check("code is single-use", s == 400)
s, _, _ = req("POST", "/token", {**tok, "code": code, "client_secret": "bad", "code_verifier": ver}, form=True)
check("bad client secret rejected", s == 401)

# 6. refresh (rotation)
s, _, b = req("POST", "/token", {"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid, "client_secret": csec}, form=True)
t2 = json.loads(b); check("refresh works", s == 200 and t2["access_token"] != t["access_token"])
s, _, _ = req("POST", "/token", {"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid, "client_secret": csec}, form=True)
check("old refresh token revoked", s == 400)

H = {"authorization": "Bearer " + t2["access_token"]}
def rpc(method, params=None, i=1):
    s, _, b = req("POST", "/mcp", {"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}, H)
    return s, json.loads(b) if b else None

s, r = rpc("initialize", {"protocolVersion": "2025-06-18"}); check("initialize with bearer", s == 200 and r["result"]["serverInfo"]["name"] == "livreto")
s, r = rpc("tools/list"); names = [x["name"] for x in r["result"]["tools"]]
check("tools", names == EXPECTED_TOOLS, str(names))

# 7. tools against the test libraries (built through the mock Gemini)
def call(name, args=None):
    s, r = rpc("tools/call", {"name": name, "arguments": args or {}})
    assert s == 200, (s, r)
    return r["result"]["content"][0]["text"], r["result"].get("isError") is True
def calls():
    return json.loads(urllib.request.urlopen(M + "/__calls").read())
def first(t):
    return t.split("[1] ", 1)[1].split("\n", 1)[0] if "[1] " in t else ""

t_, e = call("list_collections")
check("list_collections", not e and "- books: Livros e documentos" in t_ and "- lectures: Palestras de teste — 4 documents (4 pdf)" in t_ and "- site:" in t_, t_)
s, r = rpc("tools/list")
sch = [t for t in r["result"]["tools"] if t["name"] == "search"][0]
check("search tool lists collections in its schema", sch["inputSchema"]["properties"]["collection"]["enum"] == ["books", "lectures", "site"], json.dumps(sch)[:300])
s, r = rpc("initialize", {"protocolVersion": "2025-06-18"})
check("instructions name the collections", "lectures (Palestras de teste" in r["result"]["instructions"] and "Test Library" in r["result"]["instructions"])

n0 = len(calls())
t_, e = call("search", {"query": "máscara e eu inferior", "limit": 4})
check("search across collections ranks the right document first", not e and first(t_).startswith("Palestras de teste · PL 180 — A Máscara e o Eu Inferior (p. ") and "4 passages" in t_, t_[:400])
c = calls()[n0:]
check("one RETRIEVAL_QUERY embedding per search", len(c) == 1 and c[0]["body"]["embedContentConfig"]["taskType"] == "RETRIEVAL_QUERY", json.dumps(c)[:300])
t_, e = call("search", {"query": "eros ponte alma união", "collection": "lectures", "limit": 3})
check("scanned PDF searchable (OCR)", not e and first(t_).startswith("PL 44 — As Forças do Amor, Eros e Sexo (p. 1)"), t_[:300])
t_, e = call("search", {"query": "eu superior verdade centro realidade", "collection": "lectures", "limit": 3})
check("password-protected PDF searchable", not e and first(t_).startswith("PL 200 — O Eu Superior"), t_[:300])
t_, e = call("search", {"query": "liquidação recebível agenda prazo Pix Visa", "collection": "books", "limit": 3})
check("DOCX with sections", not e and first(t_).startswith("Manual de Pagamentos (§ Liquidação"), t_[:300])
t_, e = call("search", {"query": "coragem ousadia confiança", "collection": "books", "limit": 3})
check("EPUB with chapters", not e and first(t_).startswith("O Livro da Coragem (§ Capítulo 2: A Coragem)"), t_[:300])
t_, e = call("search", {"query": "contrato cláusula rescisão", "collection": "books", "limit": 3})
check("DOC", not e and first(t_).startswith("contrato"), t_[:300])
t_, e = call("search", {"query": "imagem conclusão errada infância", "collection": "books", "limit": 3})
check("Markdown with front-matter title", not e and first(t_).startswith("Notas de Estudo"), t_[:300])
t_, e = call("search", {"query": "estrela galáxia telescópio", "collection": "site", "limit": 3})
check("web page with source URL", not e and first(t_).startswith("Página B sobre astronomia") and "Source: http://127.0.0.1:8765/b.html" in t_, t_[:300])
t_, e = call("search", {"query": "relatório anual meta", "collection": "site", "limit": 3})
check("PDF linked from a web page", not e and first(t_).startswith("doc (p. 1)"), t_[:300])
t_, e = call("search", {"query": "segredo privada", "collection": "site"})
check("robots.txt-disallowed page not indexed", "private.html" not in t_ and "Privada" not in t_, t_[:300])
t_, e = call("search", {"query": "amor eros", "documents": ["PL 44"]})
check("search limited to one document", not e and "PL 44" in t_ and "PL 12 " not in t_, t_[:300])
t_, e = call("search", {"query": "x", "collection": "nope"})
check("unknown collection is an error", e and "Available: books, lectures, site" in t_, t_)

t_, e = call("read_document", {"document": "PL 12"})
check("read_document part 1", not e and t_.startswith("PL 12 — O Relacionamento Amoroso — Palestras de teste — part 1 of 1") and "[End of document]" in t_ and "avisos constituem" not in t_ and "Foundation" not in t_, t_[:200] + t_[-300:])
t_, e = call("read_document", {"document": "manual.docx"})
check("read_document by file name", not e and t_.startswith("Manual de Pagamentos — Livros e documentos") and "Pix | D+0" in t_, t_[:200])
t_, e = call("read_document", {"document": "amor"})
check("ambiguous title asks for the id", e and "matches" in t_ and "Use the id" in t_, t_)
t_, e = call("list_documents", {"collection": "books"})
check("list_documents", not e and "6 of 6 documents in Livros e documentos" in t_ and "books/" in t_ and "[epub" in t_ and "[doc," in t_, t_)
t_, e = call("list_documents")
check("list_documents needs a collection when there are several", e and "collection is required" in t_, t_)

urllib.request.urlopen(urllib.request.Request(M + "/__fail", data=b"1", method="POST"))
t_, e = call("search", {"query": "orgulho e culpa", "collection": "lectures"})
check("keyword fallback when Gemini fails", not e and "keyword matches only" in t_ and "PL 180" in t_, t_[:300])
urllib.request.urlopen(urllib.request.Request(M + "/__fail", data=b"0", method="POST"))

# 8. MCP 2026-07-28 (stateless, _meta + headers)
MV = "2026-07-28"
def modern(method, params=None, i=100, headers=None, version=MV, name=None, caps=True):
    meta = {"io.modelcontextprotocol/protocolVersion": version, "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"}}
    if caps: meta["io.modelcontextprotocol/clientCapabilities"] = {}
    p = dict(params or {}); p["_meta"] = meta
    hh = dict(H); hh.update({"MCP-Protocol-Version": version, "Mcp-Method": method, "Accept": "application/json, text/event-stream"})
    if name is not None: hh["Mcp-Name"] = name
    hh.update(headers or {})
    s, _, b = req("POST", "/mcp", {"jsonrpc": "2.0", "id": i, "method": method, "params": p}, hh)
    return s, json.loads(b) if b else None

s, r = modern("server/discover")
res = r["result"]
check("modern discover", s == 200 and res["resultType"] == "complete" and "2026-07-28" in res["supportedVersions"] and res["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "livreto", json.dumps(res)[:300])
s, r = modern("tools/list")
check("modern tools/list", s == 200 and [t["name"] for t in r["result"]["tools"]] == EXPECTED_TOOLS)
s, r = modern("tools/call", {"name": "list_collections", "arguments": {}}, name="list_collections")
check("modern tools/call", s == 200 and r["result"]["resultType"] == "complete" and "lectures" in r["result"]["content"][0]["text"])
s, r = modern("tools/call", {"name": "list_collections", "arguments": {}}, name="other")
check("modern Mcp-Name mismatch -> 400 -32020", s == 400 and r["error"]["code"] == -32020)
s, r = modern("tools/list", version="2099-01-01")
check("unsupported version -> 400 -32022", s == 400 and r["error"]["code"] == -32022)
s, r = modern("skills/list")
check("no skills endpoint", s == 404)

# 9. garbage token
s, _, _ = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"authorization": "Bearer garbage"})
check("garbage token 401", s == 401)
import os
if os.environ.get("TOKEN_FILE"): open(os.environ["TOKEN_FILE"], "w").write(t2["access_token"])
print("ALL GOOD")
