// Livreto — your documents as a searchable library for Claude, Gemini and other MCP clients.
// Node.js 22+ server, no dependencies (node:sqlite). Run it behind Cloudflare Tunnel or any HTTPS proxy.
//
// Serves every library that ingest/ingest.py built in LIBRARY_DIR (<collection>.db), reloading them when they change.
// Search is hybrid: semantic (Gemini embeddings, cosine) + keyword (SQLite FTS5, BM25), fused with reciprocal rank fusion.
//
// Auth: OAuth 2.1 (Dynamic Client Registration + PKCE S256). The client registers itself; you approve once with
//       your admin password.
//
// Tools: list_collections, search, read_document, list_documents
//
// Routes:
//   POST /mcp                                     MCP endpoint (Bearer token required)
//   GET  /.well-known/oauth-protected-resource    RFC 9728 metadata
//   GET  /.well-known/oauth-authorization-server  RFC 8414 metadata
//   POST /register                                RFC 7591 dynamic client registration
//   GET|POST /authorize                           login / consent page
//   POST /token                                   code + refresh_token grants
//   GET  /healthz
//
// CLI: node server.mjs hash-password              reads a password on stdin, prints its hash
//      node server.mjs collections                lists the libraries it can serve
//      node server.mjs search "query" [collection] searches from the terminal, no OAuth

import http from "node:http";
import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import crypto from "node:crypto";
import { DatabaseSync } from "node:sqlite";

// ---------------------------------------------------------------- password hashing (also used by install.sh)

function hashPassword(pw) {
  const salt = crypto.randomBytes(16);
  const hash = crypto.scryptSync(pw, salt, 32, { N: 16384, r: 8, p: 1 });
  return `scrypt.${salt.toString("hex")}.${hash.toString("hex")}`;
}
function verifyPassword(pw, stored) {
  const [alg, saltHex, hashHex] = String(stored || "").split(".");
  if (alg !== "scrypt" || !saltHex || !hashHex) return false;
  const hash = crypto.scryptSync(String(pw), Buffer.from(saltHex, "hex"), 32, { N: 16384, r: 8, p: 1 });
  return crypto.timingSafeEqual(hash, Buffer.from(hashHex, "hex"));
}

if (process.argv[2] === "hash-password") {
  let input = "";
  for await (const c of process.stdin) input += c;
  const pw = input.replace(/\r?\n$/, "");
  if (pw.length < 10) {
    console.error("Password must be at least 10 characters");
    process.exit(1);
  }
  console.log(hashPassword(pw));
  process.exit(0);
}

// ---------------------------------------------------------------- config

const CLI = ["search", "collections"].includes(process.argv[2]);
const PORT = Number(process.env.PORT || 8080);
const DATA = process.env.DATA_DIR || "/data";
const OAUTH_DB = path.join(DATA, "oauth.json");
const LIBRARY_DIR = process.env.LIBRARY_DIR || "/library";
const ONLY = process.env.COLLECTIONS ? new Set(process.env.COLLECTIONS.split(",").map((s) => s.trim()).filter(Boolean)) : null;
const SERVER_TITLE = process.env.SERVER_TITLE || "Document library";
const PUBLIC_URL = (process.env.PUBLIC_URL || `http://localhost:${PORT}`).replace(/\/$/, "");
const MCP_URL = `${PUBLIC_URL}/mcp`;
const GEMINI_API_KEY = process.env.GEMINI_API_KEY || "";
const GEMINI_BASE_URL = (process.env.GEMINI_BASE_URL || "https://generativelanguage.googleapis.com").replace(/\/+$/, "");
const ADMIN_PASSWORD_HASH = process.env.ADMIN_PASSWORD_HASH;
const ACCESS_TTL = 60 * 60 * 1000; // 1 h
const REFRESH_TTL = 30 * 24 * 60 * 60 * 1000; // 30 days, rotated on use
const ALLOWED_REDIRECTS = [
  "https://claude.ai/api/mcp/auth_callback",
  "https://claude.com/api/mcp/auth_callback",
  ...String(process.env.EXTRA_REDIRECT_URIS || "").split(",").map((s) => s.trim()).filter(Boolean),
];
// Gemini registers a set of per-user redirect URIs on Google's redirect service, e.g.
// https://oauth-redirect{,-sandbox,-test}.googleusercontent.com/{r,a}/user_bound_custom-mcp-<id>. Accept that family only.
const GOOGLE_REDIRECT = /^https:\/\/oauth-redirect(-[a-z]+)?\.googleusercontent\.com\/[a-z]+\/[A-Za-z0-9_-]+$/;
const ALLOWED_REDIRECT_PREFIXES = [
  ...String(process.env.EXTRA_REDIRECT_PREFIXES || "").split(",").map((s) => s.trim()).filter(Boolean),
];

if (!CLI && !ADMIN_PASSWORD_HASH) {
  console.error("ADMIN_PASSWORD_HASH must be set");
  process.exit(1);
}

const SERVER_INFO = { name: "livreto", title: SERVER_TITLE, version: "1.0.0" };
const PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]; // legacy: initialize handshake
const MODERN = ["2026-07-28"]; // stateless: version and capabilities in every request's _meta
const K = {
  version: "io.modelcontextprotocol/protocolVersion",
  caps: "io.modelcontextprotocol/clientCapabilities",
  serverInfo: "io.modelcontextprotocol/serverInfo",
};

// ---------------------------------------------------------------- libraries (one SQLite file per collection)

const LIBS = new Map(); // id → { id, db, mtimeMs, size, meta, dim, docs: Map, ids: Int32Array, docOf: Int32Array, vecs: Float32Array }
const ID_RE = /^[a-z0-9][a-z0-9_-]{0,40}$/;
let lastScan = 0;

function loadOne(id) {
  const file = path.join(LIBRARY_DIR, `${id}.db`);
  const st = fs.statSync(file);
  const cur = LIBS.get(id);
  if (cur && cur.mtimeMs === st.mtimeMs && cur.size === st.size) return;
  const db = new DatabaseSync(file, { readOnly: true });
  const meta = Object.fromEntries(db.prepare("SELECT key, value FROM meta").all().map((r) => [r.key, r.value]));
  const dim = Number(meta.dim);
  const docs = new Map();
  for (const r of db.prepare("SELECT id, key, kind, number, title, label, pages, words FROM documents ORDER BY id").all()) docs.set(r.id, r);
  const rows = db.prepare("SELECT id, document_id, emb FROM chunks ORDER BY id").all();
  const ids = new Int32Array(rows.length);
  const docOf = new Int32Array(rows.length);
  const vecs = new Float32Array(rows.length * dim);
  rows.forEach((r, i) => {
    ids[i] = r.id;
    docOf[i] = r.document_id;
    const b = r.emb; // little-endian float32, L2-normalized
    vecs.set(new Float32Array(b.buffer.slice(b.byteOffset, b.byteOffset + dim * 4)), i * dim);
  });
  LIBS.set(id, { id, db, mtimeMs: st.mtimeMs, size: st.size, meta, dim, docs, ids, docOf, vecs });
  if (cur) cur.db.close();
  console.log(`library ${id}: ${docs.size} documents, ${rows.length} chunks, ${meta.provider}:${meta.model} (${dim}d), built ${meta.built_at}`);
}

function scan(force = false) {
  const now = Date.now();
  if (!force && now - lastScan < 2000) return;
  lastScan = now;
  let files = [];
  try {
    files = fs.readdirSync(LIBRARY_DIR).filter((f) => f.endsWith(".db") && f !== "embed-cache.db");
  } catch {}
  const ids = new Set(files.map((f) => f.slice(0, -3)).filter((id) => ID_RE.test(id) && (!ONLY || ONLY.has(id))));
  for (const [id, L] of LIBS) {
    if (!ids.has(id)) {
      L.db.close();
      LIBS.delete(id);
    }
  }
  for (const id of ids) {
    try {
      loadOne(id);
    } catch (e) {
      console.error(`library ${id}: can't load (${e.message})`);
    }
  }
}

function libs() {
  scan();
  if (!LIBS.size) throw new Error("No libraries yet: run the ingest (see README) to build one.");
  return [...LIBS.values()].sort((a, b) => a.id.localeCompare(b.id));
}

function pickLibs(collection) {
  const all = libs();
  if (collection === undefined || collection === null || collection === "") return all;
  const want = Array.isArray(collection) ? collection : [collection];
  return want.map((c) => {
    const L = LIBS.get(String(c).trim());
    if (!L) throw new Error(`No collection "${c}". Available: ${all.map((l) => l.id).join(", ")}.`);
    return L;
  });
}

// ---------------------------------------------------------------- embeddings (must match ingest.py)

function normalize(v) {
  let n = 0;
  for (const x of v) n += x * x;
  n = Math.sqrt(n) || 1;
  return Float32Array.from(v, (x) => x / n);
}

function fakeVector(text, dim) {
  const v = new Array(dim).fill(0);
  const toks = text.toLowerCase().normalize("NFKD").replace(/[\u0300-\u036f]/g, "").match(/[\p{L}\p{N}_]+/gu) || [];
  for (const t of toks) if (t.length >= 3) v[crypto.createHash("sha1").update(t).digest().readUInt32LE(0) % dim] += 1;
  return v;
}

const qcache = new Map(); // provider|model|dim|query → vector (small LRU)
let legacyApi = false;

async function embedQuery(q, meta) {
  const dim = Number(meta.dim);
  const key = `${meta.provider}|${meta.model}|${dim}|${q}`;
  if (qcache.has(key)) return qcache.get(key);
  let v;
  if (meta.provider === "fake") v = fakeVector(q, dim);
  else if (meta.provider === "gemini") {
    if (!GEMINI_API_KEY) throw new Error("GEMINI_API_KEY not set");
    const cfg = { taskType: "RETRIEVAL_QUERY", outputDimensionality: dim };
    const body = (legacy) => ({ model: `models/${meta.model}`, content: { parts: [{ text: q }] }, ...(legacy ? cfg : { embedContentConfig: cfg }) });
    const call = (legacy) =>
      fetch(`${GEMINI_BASE_URL}/v1beta/models/${meta.model}:embedContent`, {
        method: "POST",
        signal: AbortSignal.timeout(15_000),
        headers: { "x-goog-api-key": GEMINI_API_KEY, "content-type": "application/json" },
        body: JSON.stringify(body(legacy)),
      });
    let r = await call(legacyApi);
    if (r.status === 400 && !legacyApi) {
      const t = await r.text();
      if (!t.includes("embedContentConfig")) throw new Error(`Gemini HTTP 400: ${t.slice(0, 200)}`);
      legacyApi = true;
      r = await call(true);
    }
    if (!r.ok) throw new Error(`Gemini HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
    v = (await r.json()).embedding.values;
    if (v.length !== dim && !legacyApi) {
      // embedContentConfig accepted but not applied (taskType ignored too): resend as top-level fields, like ingest.
      legacyApi = true;
      r = await call(true);
      if (!r.ok) throw new Error(`Gemini HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
      v = (await r.json()).embedding.values;
    }
  } else throw new Error(`Unknown embedding provider ${meta.provider}`);
  const n = normalize(v.slice(0, dim)); // Matryoshka: first dim values, re-normalized (same as ingest's fit)
  qcache.set(key, n);
  if (qcache.size > 300) qcache.delete(qcache.keys().next().value);
  return n;
}

// ---------------------------------------------------------------- search

const RRF_K = 60;
const CANDIDATES = 50;
const fold = (x) => String(x).toLowerCase().normalize("NFKD").replace(/[\u0300-\u036f]/g, "");

function vectorScores(L, q, allowed) {
  const { dim, vecs, ids, docOf } = L;
  const out = [];
  for (let i = 0; i < ids.length; i++) {
    if (allowed && !allowed.has(docOf[i])) continue;
    let s = 0;
    const o = i * dim;
    for (let d = 0; d < dim; d++) s += vecs[o + d] * q[d];
    out.push([`${L.id}:${ids[i]}`, s]);
  }
  return out;
}

function ftsQuery(q) {
  const toks = (q.normalize("NFKC").match(/[\p{L}\p{N}]+/gu) || []).filter((t) => t.length >= 3);
  return [...new Set(toks.map((t) => t.toLowerCase()))].map((t) => `"${t}"`).join(" OR ");
}

function keywordSearch(L, q, allowed) {
  const m = ftsQuery(q);
  if (!m) return [];
  const rows = L.db
    .prepare(`SELECT f.rowid AS id, c.document_id FROM chunks_fts f JOIN chunks c ON c.id = f.rowid
              WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?`)
    .all(m, allowed ? CANDIDATES * 4 : CANDIDATES);
  return rows.filter((r) => !allowed || allowed.has(r.document_id)).slice(0, CANDIDATES).map((r) => `${L.id}:${r.id}`);
}

/** A document by "collection/id", number, source (file or URL), label or part of its title. */
function resolveDoc(ref, collection) {
  const s = String(ref ?? "").trim();
  if (!s) throw new Error("document is required");
  const m = /^([a-z0-9][a-z0-9_-]{0,40})\/(\d+)$/.exec(s);
  if (m) {
    const L = pickLibs(m[1])[0];
    const d = L.docs.get(Number(m[2]));
    if (!d) throw new Error(`No document ${s}.`);
    return [L, d];
  }
  const pool = pickLibs(collection);
  const hits = [];
  for (const L of pool) {
    const docs = [...L.docs.values()];
    const exact = docs.filter((d) => d.key === s || fold(d.label) === fold(s) || (d.number != null && fold(d.number) === fold(s.replace(/^#/, ""))));
    const found = exact.length ? exact : docs.filter((d) => fold(d.title).includes(fold(s)) || fold(d.label).includes(fold(s)));
    for (const d of found) hits.push([L, d]);
  }
  if (hits.length === 1) return hits[0];
  if (!hits.length) throw new Error(`No document matches "${s}"${collection ? ` in ${collection}` : ""}. Use list_documents.`);
  throw new Error(
    `"${s}" matches ${hits.length} documents: ${hits.slice(0, 8).map(([L, d]) => `${L.id}/${d.id} (${docName(d)})`).join("; ")}. Use the id.`,
  );
}

const docName = (d) => (d.label && d.label !== d.title ? `${d.label} — ${d.title}` : d.title);
function where(c, d) {
  const parts = [];
  if (c.page_from != null) parts.push(c.page_from === c.page_to ? `p. ${c.page_from}` : `p. ${c.page_from}–${c.page_to}`);
  const sec = c.section && d && fold(c.section) === fold(d.title) ? null : c.section?.replace(d ? new RegExp(`^${d.title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} › `) : /^$/, "");
  if (sec) parts.push(`§ ${sec}`);
  return parts.join(", ");
}

async function search(a) {
  const query = need(a.query, "query").trim();
  const limit = clamp(a.limit, 1, 25, 8);
  let pool = pickLibs(a.collection);
  let allowed = null; // collection id → Set of document ids
  if (Array.isArray(a.documents) && a.documents.length) {
    allowed = new Map();
    for (const ref of a.documents) {
      const [L, d] = resolveDoc(ref, a.collection);
      if (!allowed.has(L.id)) allowed.set(L.id, new Set());
      allowed.get(L.id).add(d.id);
    }
    pool = pool.filter((L) => allowed.has(L.id));
  }

  const notes = [];
  let vec = [];
  const byModel = new Map();
  for (const L of pool) {
    const k = `${L.meta.provider}|${L.meta.model}|${L.dim}`;
    if (!byModel.has(k)) byModel.set(k, []);
    byModel.get(k).push(L);
  }
  for (const group of byModel.values()) {
    try {
      const q = await embedQuery(query, group[0].meta);
      for (const L of group) vec.push(...vectorScores(L, q, allowed?.get(L.id)));
    } catch (e) {
      notes.push(`semantic search unavailable for ${group.map((L) => L.id).join(", ")} (${e.message}): keyword matches only`);
      console.error(`embedding failed: ${e.message}`);
    }
  }
  vec.sort((x, y) => y[1] - x[1]);
  vec = vec.slice(0, CANDIDATES).map(([k]) => k);

  const score = new Map();
  const add = (list) => list.forEach((k, r) => score.set(k, (score.get(k) || 0) + 1 / (RRF_K + r + 1)));
  add(vec);
  for (const L of pool) add(keywordSearch(L, query, allowed?.get(L.id)));
  const top = [...score.entries()].sort((x, y) => y[1] - x[1]).slice(0, limit).map(([k]) => k);
  const noteText = notes.length ? `\n(${notes.join("; ")}.)` : "";
  if (!top.length) return text(`No passages found for "${query}".${noteText}`);

  const multi = pool.length > 1;
  const out = top.map((k, i) => {
    const [cid, chunkId] = [k.slice(0, k.lastIndexOf(":")), Number(k.slice(k.lastIndexOf(":") + 1))];
    const L = LIBS.get(cid);
    const c = L.db.prepare("SELECT document_id, seq, page_from, page_to, section, text FROM chunks WHERE id = ?").get(chunkId);
    const d = L.docs.get(c.document_id);
    const loc = where(c, d);
    const src = /^https?:\/\//.test(d.key) ? `\nSource: ${d.key}` : "";
    return `[${i + 1}] ${multi ? `${L.meta.name} · ` : ""}${docName(d)}${loc ? ` (${loc})` : ""} · document ${L.id}/${d.id}${src}\n${c.text}`;
  });
  return text(`${top.length} passages for "${query}":${noteText}\n\n${out.join("\n\n---\n\n")}\n\nTo read more of a document: read_document with its id.`);
}

const PART_WORDS = 4000;

async function readDocument(a) {
  const [L, d] = resolveDoc(a.document, a.collection);
  const full = L.db.prepare("SELECT text FROM documents WHERE id = ?").get(d.id).text || "";
  const parts = [];
  let cur = [];
  let n = 0;
  for (const p of full.split(/\n\n+/)) {
    const w = p.split(/\s+/).length;
    if (cur.length && n + w > PART_WORDS) {
      parts.push(cur.join("\n\n"));
      cur = [];
      n = 0;
    }
    cur.push(p);
    n += w;
  }
  if (cur.length || !parts.length) parts.push(cur.join("\n\n"));
  const part = clamp(a.part, 1, parts.length, 1);
  const size = [d.pages ? `${d.pages} pages` : null, `${d.words} words`].filter(Boolean).join(", ");
  const more = part < parts.length ? `\n\n[Continues: read_document with part=${part + 1} of ${parts.length}]` : "\n\n[End of document]";
  return text(`${docName(d)} — ${L.meta.name} — part ${part} of ${parts.length} (${size})\nSource: ${d.key}\n\n${parts[part - 1]}${more}`);
}

async function listDocuments(a) {
  const [L] = pickLibs(a.collection ?? (libs().length === 1 ? libs()[0].id : need(a.collection, "collection")));
  const f = a.filter ? fold(a.filter) : "";
  const rows = [...L.docs.values()].filter((d) => !f || fold(d.title).includes(f) || fold(d.label).includes(f) || fold(d.key).includes(f));
  const offset = clamp(a.offset, 0, Math.max(0, rows.length - 1), 0);
  const page = rows.slice(offset, offset + 200);
  if (!rows.length) return text(`No documents in ${L.id} match "${a.filter}". Try search for topics.`);
  const more = offset + page.length < rows.length ? `\n[More: offset=${offset + page.length}]` : "";
  return text(
    `${rows.length} of ${L.docs.size} documents in ${L.meta.name} (${L.id})${f ? ` matching "${a.filter}"` : ""}:\n` +
      page.map((d) => `- ${L.id}/${d.id}: ${docName(d)} [${d.kind}${d.pages ? `, ${d.pages} pp.` : ""}, ${d.words} words]`).join("\n") +
      more,
  );
}

async function listCollections() {
  const all = libs();
  return text(
    all
      .map((L) => {
        const kinds = L.db.prepare("SELECT kind, COUNT(*) n FROM documents GROUP BY kind ORDER BY n DESC").all().map((r) => `${r.n} ${r.kind}`).join(", ");
        return `- ${L.id}: ${L.meta.name} — ${L.docs.size} documents (${kinds})${L.meta.description ? `\n  ${L.meta.description}` : ""}`;
      })
      .join("\n"),
  );
}

// ---------------------------------------------------------------- tools

const text = (s) => ({ content: [{ type: "text", text: s }] });
const toolError = (msg) => ({ content: [{ type: "text", text: msg }], isError: true });
const rpcError = (code, message) => Object.assign(new Error(message), { rpc: { code, message } });
const need = (v, what) => {
  if (v === undefined || v === null || v === "") throw new Error(`${what} is required`);
  return v;
};
const clamp = (n, lo, hi, d) => Math.min(hi, Math.max(lo, Number.isFinite(Number(n)) ? Math.trunc(Number(n)) : d));

function collectionSummary() {
  try {
    return libs()
      .map((L) => `${L.id} (${L.meta.name}${L.meta.description ? `: ${L.meta.description.slice(0, 200)}` : ""})`)
      .join("; ");
  } catch {
    return "none built yet";
  }
}

function instructions() {
  return (
    `${SERVER_TITLE}: a private library of documents. Collections: ${collectionSummary()}. ` +
    "Use search whenever the user asks about something these collections may cover, or wants to look at their own situation through them. " +
    "It finds the most relevant passages by meaning and by keyword; queries in any language work, and trying another wording or language helps when results are thin. " +
    "read_document gives a whole document in parts when depth is needed; list_documents and list_collections show what's there. " +
    "Ground answers in the retrieved passages and cite them with the document name and page or section shown. Keep what the documents say " +
    "separate from your own interpretation, and say so when they don't cover something rather than filling it in."
  );
}

const docRef = { type: "string", description: "Document id as shown in results (collection/123), or its number, file name, URL or part of its title." };

function tools() {
  const ids = (() => {
    try {
      return libs().map((L) => L.id);
    } catch {
      return [];
    }
  })();
  const colProp = {
    type: "string",
    description: `Collection id${ids.length ? ` (${ids.join(", ")})` : ""}. Leave out to use all.`,
    ...(ids.length ? { enum: ids } : {}),
  };
  return [
    {
      name: "search",
      title: "Search the library",
      description:
        `Finds the passages most relevant to a question or theme in ${SERVER_TITLE} (meaning-based plus keyword match). ` +
        `Collections: ${collectionSummary()}. Write the query as a full question or a description of the situation. ` +
        "Each result shows the document, page or section, its id for read_document, and the passage.",
      inputSchema: {
        type: "object",
        properties: {
          query: { type: "string", description: "Question, theme or situation to look up." },
          collection: colProp,
          documents: { type: "array", items: docRef, description: "Optional: only search these documents." },
          limit: { type: "integer", minimum: 1, maximum: 25, default: 8, description: "How many passages to return." },
        },
        required: ["query"],
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "read_document",
      title: "Read a document",
      description: "Full text of one document, in parts of about 4,000 words. Start with part 1; the result says if there are more.",
      inputSchema: {
        type: "object",
        properties: { document: docRef, collection: colProp, part: { type: "integer", minimum: 1, default: 1 } },
        required: ["document"],
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "list_documents",
      title: "List documents",
      description: "Documents in a collection with their ids, optionally filtered by a word in the title, number or file name.",
      inputSchema: {
        type: "object",
        properties: { collection: colProp, filter: { type: "string" }, offset: { type: "integer", minimum: 0, default: 0 } },
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "list_collections",
      title: "List collections",
      description: "The collections in this library, with what each one holds.",
      inputSchema: { type: "object", properties: {} },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
  ];
}

async function callTool(name, args) {
  const fn = { search, read_document: readDocument, list_documents: listDocuments, list_collections: listCollections }[name];
  if (!fn) throw rpcError(-32602, `Unknown tool: ${name}`);
  return fn(args || {});
}

if (CLI) {
  try {
    if (process.argv[2] === "collections") console.log((await listCollections()).content[0].text);
    else console.log((await search({ query: process.argv[3] || "", collection: process.argv[4], limit: 5 })).content[0].text);
    process.exit(0);
  } catch (e) {
    console.error(e.message);
    process.exit(1);
  }
}

// ---------------------------------------------------------------- OAuth store

const sha = (s) => crypto.createHash("sha256").update(s).digest("hex");
const rand = (n = 32) => crypto.randomBytes(n).toString("base64url");
let db = { clients: {}, access: {}, refresh: {} };
const codes = new Map(); // short-lived, memory only
const failures = []; // timestamps of failed logins

async function loadDb() {
  try {
    db = { clients: {}, access: {}, refresh: {}, ...JSON.parse(await fsp.readFile(OAUTH_DB, "utf8")) };
  } catch {}
}
let saving = Promise.resolve();
function saveDb() {
  const now = Date.now();
  for (const t of ["access", "refresh"]) for (const [k, v] of Object.entries(db[t])) if (v.exp < now) delete db[t][k];
  const snapshot = JSON.stringify(db);
  saving = saving.then(async () => {
    await fsp.writeFile(OAUTH_DB + ".tmp", snapshot, { mode: 0o600 });
    await fsp.rename(OAUTH_DB + ".tmp", OAUTH_DB);
  });
  return saving;
}

function redirectAllowed(uri) {
  if (ALLOWED_REDIRECTS.includes(uri)) return true;
  if (typeof uri === "string" && GOOGLE_REDIRECT.test(uri)) return true;
  if (ALLOWED_REDIRECT_PREFIXES.some((p) => typeof uri === "string" && uri.startsWith(p) && !/[\s#?]|\.\./.test(uri.slice(p.length)))) return true;
  try {
    const u = new URL(uri); // loopback redirects (Claude Desktop / Claude Code)
    return u.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  } catch {
    return false;
  }
}

function issueTokens(client_id, scope) {
  const access = rand();
  const refresh = rand();
  const now = Date.now();
  db.access[sha(access)] = { client_id, scope, exp: now + ACCESS_TTL };
  db.refresh[sha(refresh)] = { client_id, scope, exp: now + REFRESH_TTL };
  return { access_token: access, token_type: "Bearer", expires_in: ACCESS_TTL / 1000, refresh_token: refresh, scope };
}

function bearerOk(req) {
  const m = /^Bearer\s+(.+)$/i.exec(req.headers.authorization || "");
  if (!m) return false;
  const t = db.access[sha(m[1].trim())];
  return !!t && t.exp > Date.now() && !!db.clients[t.client_id];
}

function clientAuth(req, form) {
  let id = form.get("client_id");
  let secret = form.get("client_secret");
  const basic = /^Basic\s+(.+)$/i.exec(req.headers.authorization || "");
  if (basic) {
    const [u, p] = Buffer.from(basic[1], "base64").toString().split(":");
    id = decodeURIComponent(u || "");
    secret = decodeURIComponent(p || "");
  }
  const c = id && db.clients[id];
  if (!c) return null;
  if (c.secret_hash) {
    if (!secret || sha(secret) !== c.secret_hash) return null;
  }
  return { id, ...c };
}

const asMeta = () => ({
  issuer: PUBLIC_URL,
  authorization_endpoint: `${PUBLIC_URL}/authorize`,
  token_endpoint: `${PUBLIC_URL}/token`,
  registration_endpoint: `${PUBLIC_URL}/register`,
  response_types_supported: ["code"],
  grant_types_supported: ["authorization_code", "refresh_token"],
  code_challenge_methods_supported: ["S256"],
  token_endpoint_auth_methods_supported: ["none", "client_secret_post", "client_secret_basic"],
  scopes_supported: ["mcp"],
});
const prMeta = () => ({
  resource: MCP_URL,
  authorization_servers: [PUBLIC_URL],
  bearer_methods_supported: ["header"],
  scopes_supported: ["mcp"],
  resource_name: SERVER_TITLE,
});

// ---------------------------------------------------------------- OAuth endpoints

async function handleRegister(req, res) {
  let body;
  try {
    body = JSON.parse(await readBody(req, 64 * 1024));
  } catch {
    return send(res, 400, { error: "invalid_client_metadata", error_description: "JSON body required" }, CORS);
  }
  const uris = Array.isArray(body.redirect_uris) ? body.redirect_uris : [];
  if (!uris.length || !uris.every(redirectAllowed)) {
    console.warn(`rejected client registration from ${req.headers["user-agent"] || "?"}: redirect_uris=${JSON.stringify(uris).slice(0, 3000)}`);
    return send(res, 400, { error: "invalid_redirect_uri", error_description: "redirect_uri not allowed" }, CORS);
  }
  const method = ["client_secret_post", "client_secret_basic"].includes(body.token_endpoint_auth_method)
    ? body.token_endpoint_auth_method
    : "none";
  const client_id = rand(16);
  const secret = method === "none" ? null : rand();
  const ids = Object.keys(db.clients); // keep the store small
  if (ids.length >= 50) delete db.clients[ids.sort((a, b) => db.clients[a].created - db.clients[b].created)[0]];
  db.clients[client_id] = {
    name: String(body.client_name || "client").slice(0, 100),
    redirect_uris: uris,
    method,
    secret_hash: secret ? sha(secret) : null,
    created: Date.now(),
  };
  await saveDb();
  console.log(`registered OAuth client ${client_id} (${db.clients[client_id].name})`);
  send(
    res,
    201,
    {
      client_id,
      ...(secret ? { client_secret: secret, client_secret_expires_at: 0 } : {}),
      client_id_issued_at: Math.floor(Date.now() / 1000),
      client_name: db.clients[client_id].name,
      redirect_uris: uris,
      grant_types: ["authorization_code", "refresh_token"],
      response_types: ["code"],
      token_endpoint_auth_method: method,
    },
    CORS,
  );
}

function validateAuthorize(q) {
  const c = db.clients[q.get("client_id")];
  if (!c) return "Unknown client. Remove the connector in Claude and add it again.";
  if (!c.redirect_uris.includes(q.get("redirect_uri"))) return "redirect_uri does not match the registered client.";
  if (q.get("response_type") !== "code") return "response_type must be code.";
  if (!q.get("code_challenge") || q.get("code_challenge_method") !== "S256") return "PKCE (S256) is required.";
  return null;
}

function redirectWith(res, uri, params) {
  const u = new URL(uri);
  for (const [k, v] of Object.entries(params)) if (v != null) u.searchParams.set(k, v);
  res.writeHead(302, { location: u.toString(), "cache-control": "no-store" });
  res.end();
}

async function handleAuthorize(req, res, url) {
  const isPost = req.method === "POST";
  const q = isPost ? new URLSearchParams(await readBody(req, 16 * 1024)) : url.searchParams;
  const err = validateAuthorize(q);
  if (err) console.warn(`authorize refused: ${err} redirect_uri=${q.get("redirect_uri")}`);
  if (err) return send(res, 400, page("Can't connect", `<p>${esc(err)}</p>`), { "content-type": "text/html; charset=utf-8" });

  const client = db.clients[q.get("client_id")];
  if (!isPost) return send(res, 200, loginPage(q, client), HTML);

  if (q.get("action") === "deny") {
    return redirectWith(res, q.get("redirect_uri"), { error: "access_denied", state: q.get("state"), iss: PUBLIC_URL });
  }

  const now = Date.now();
  while (failures.length && failures[0] < now - 15 * 60_000) failures.shift();
  if (failures.length >= 10) return send(res, 429, page("Too many attempts", "<p>Try again in 15 minutes.</p>"), HTML);

  if (!verifyPassword(q.get("password") || "", ADMIN_PASSWORD_HASH)) {
    failures.push(now);
    console.warn(`failed login from ${req.headers["cf-connecting-ip"] || req.socket.remoteAddress}`);
    return send(res, 401, loginPage(q, client, "Wrong password."), HTML);
  }

  const code = rand();
  codes.set(sha(code), {
    client_id: q.get("client_id"),
    redirect_uri: q.get("redirect_uri"),
    challenge: q.get("code_challenge"),
    scope: q.get("scope") || "mcp",
    exp: now + 5 * 60_000,
  });
  console.log(`authorized client ${q.get("client_id")}`);
  redirectWith(res, q.get("redirect_uri"), { code, state: q.get("state"), iss: PUBLIC_URL });
}

async function handleToken(req, res) {
  const raw = await readBody(req, 64 * 1024);
  const form = (req.headers["content-type"] || "").includes("application/json")
    ? new URLSearchParams(Object.entries(JSON.parse(raw || "{}")))
    : new URLSearchParams(raw);
  const fail = (status, error, desc) => send(res, status, { error, error_description: desc }, { ...CORS, "cache-control": "no-store" });

  const client = clientAuth(req, form);
  if (!client) return fail(401, "invalid_client", "Unknown client or bad credentials");

  const grant = form.get("grant_type");
  if (grant === "authorization_code") {
    const key = sha(form.get("code") || "");
    const c = codes.get(key);
    codes.delete(key); // single use
    if (!c || c.exp < Date.now() || c.client_id !== client.id) return fail(400, "invalid_grant", "Invalid or expired code");
    if (form.get("redirect_uri") && form.get("redirect_uri") !== c.redirect_uri) return fail(400, "invalid_grant", "redirect_uri mismatch");
    const verifier = form.get("code_verifier") || "";
    if (crypto.createHash("sha256").update(verifier).digest("base64url") !== c.challenge) {
      return fail(400, "invalid_grant", "PKCE verification failed");
    }
    const tokens = issueTokens(client.id, c.scope);
    await saveDb();
    return send(res, 200, tokens, { ...CORS, "cache-control": "no-store" });
  }

  if (grant === "refresh_token") {
    const key = sha(form.get("refresh_token") || "");
    const r = db.refresh[key];
    if (!r || r.exp < Date.now() || r.client_id !== client.id) return fail(400, "invalid_grant", "Invalid refresh token");
    delete db.refresh[key]; // rotation
    const tokens = issueTokens(client.id, r.scope);
    await saveDb();
    return send(res, 200, tokens, { ...CORS, "cache-control": "no-store" });
  }

  return fail(400, "unsupported_grant_type", "Use authorization_code or refresh_token");
}

// ---------------------------------------------------------------- HTML

const HTML = { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "x-frame-options": "DENY" };
const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "authorization, content-type, mcp-protocol-version",
  "access-control-allow-methods": "GET, POST, OPTIONS",
};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function page(title, inner) {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${esc(title)}</title><style>
body{font:16px/1.5 system-ui,sans-serif;background:#f4f4f5;color:#18181b;display:grid;place-items:center;min-height:100vh;margin:0}
main{background:#fff;padding:32px;border-radius:14px;box-shadow:0 2px 20px #0001;width:min(380px,90vw)}
h1{font-size:20px;margin:0 0 8px}p{color:#52525b;margin:0 0 16px}
input{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d4d4d8;border-radius:8px;font-size:16px;margin-bottom:12px}
.row{display:flex;gap:8px}button{flex:1;padding:10px;border-radius:8px;border:0;font-size:15px;cursor:pointer}
.ok{background:#2563eb;color:#fff}.no{background:#e4e4e7}.err{color:#dc2626}
</style></head><body><main>${inner}</main></body></html>`;
}

function loginPage(q, client, error) {
  const hidden = ["client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state", "scope", "resource"]
    .map((k) => (q.get(k) != null ? `<input type="hidden" name="${k}" value="${esc(q.get(k))}">` : ""))
    .join("");
  const host = (() => {
    try {
      return new URL(q.get("redirect_uri")).host;
    } catch {
      return "?";
    }
  })();
  return page(
    `Connect to ${SERVER_TITLE}`,
    `<h1>Allow access?</h1>
<p><b>${esc(client.name)}</b> (${esc(host)}) wants to search ${esc(SERVER_TITLE)}.</p>
${error ? `<p class="err">${esc(error)}</p>` : ""}
<form method="post" action="/authorize">${hidden}
<input type="password" name="password" placeholder="Admin password" autocomplete="current-password" autofocus>
<div class="row"><button class="no" name="action" value="deny">Deny</button><button class="ok" name="action" value="allow">Allow</button></div>
</form>`,
  );
}


// ---------------------------------------------------------------- MCP / HTTP

async function handleRpc(msg) {
  const { id, method, params } = msg || {};
  if (id === undefined || id === null) return null;
  try {
    let result;
    switch (method) {
      case "initialize": {
        const asked = params?.protocolVersion;
        result = {
          protocolVersion: PROTOCOLS.includes(asked) ? asked : PROTOCOLS[0],
          capabilities: { tools: { listChanged: false } },
          serverInfo: SERVER_INFO,
          instructions: instructions(),
        };
        break;
      }
      case "ping":
        result = {};
        break;
      case "tools/list":
        result = { tools: tools() };
        break;
      case "tools/call":
        try {
          result = await callTool(params?.name, params?.arguments || {});
        } catch (e) {
          if (e.rpc) throw e;
          result = toolError(`Error: ${e.message}`);
        }
        break;
      default:
        throw rpcError(-32601, `Method not found: ${method}`);
    }
    return { jsonrpc: "2.0", id, result };
  } catch (e) {
    return { jsonrpc: "2.0", id, error: e.rpc || { code: -32603, message: e.message } };
  }
}


// Revision 2026-07-28 ("modern"): stateless, every request carries its version and capabilities in _meta,
// mirrored in HTTP headers. Returns { status, body } (body null for notifications).
const CACHE = { ttlMs: 300_000, cacheScope: "public" };
const decodeHeader = (v) => {
  const m = /^=\?base64\?(.*)\?=$/.exec(v || "");
  return m ? Buffer.from(m[1], "base64").toString("utf8") : v;
};

async function handleModern(msg, req) {
  const { id, method, params } = msg || {};
  const meta = params?._meta || {};
  const fail = (status, code, message, data) => ({
    status,
    body: { jsonrpc: "2.0", id: id ?? null, error: { code, message, ...(data ? { data } : {}) } },
  });
  if (id === undefined || id === null) return { status: 202, body: null }; // notifications: nothing to do

  const version = meta[K.version];
  if (!MODERN.includes(version)) {
    return fail(400, -32022, "Unsupported protocol version", { supported: [...MODERN, ...PROTOCOLS], requested: version });
  }
  if (!meta[K.caps] || typeof meta[K.caps] !== "object") {
    return fail(400, -32602, `Missing ${K.caps} in params._meta`);
  }
  const h = req.headers;
  if (h["mcp-protocol-version"] !== version) return fail(400, -32020, "Header mismatch: MCP-Protocol-Version");
  if (h["mcp-method"] !== method) return fail(400, -32020, "Header mismatch: Mcp-Method");
  const nameSource = { "tools/call": params?.name, "resources/read": params?.uri, "prompts/get": params?.name }[method];
  if (nameSource !== undefined && decodeHeader(h["mcp-name"]) !== nameSource) {
    return fail(400, -32020, "Header mismatch: Mcp-Name");
  }

  const ok = (result) => ({
    status: 200,
    body: { jsonrpc: "2.0", id, result: { resultType: "complete", ...result, _meta: { [K.serverInfo]: SERVER_INFO } } },
  });
  try {
    switch (method) {
      case "server/discover":
        return ok({
          supportedVersions: [...MODERN, ...PROTOCOLS],
          capabilities: { tools: {} },
          instructions: instructions(),
          ...CACHE,
        });
      case "tools/list":
        return ok({ tools: tools(), ...CACHE });
      case "tools/call":
        try {
          return ok(await callTool(params?.name, params?.arguments || {}));
        } catch (e) {
          if (e.rpc) return fail(400, e.rpc.code, e.rpc.message);
          return ok(toolError(`Error: ${e.message}`));
        }
      default:
        return fail(404, -32601, `Method not found: ${method}`);
    }
  } catch (e) {
    console.error(e);
    return fail(500, -32603, "Internal error");
  }
}

function send(res, status, body, headers = {}) {
  const isJson = body !== undefined && typeof body !== "string";
  res.writeHead(status, { ...(isJson ? { "content-type": "application/json" } : {}), ...headers });
  res.end(isJson ? JSON.stringify(body) : body);
}

async function readBody(req, limit = 25 * 1024 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const c of req) {
    size += c.length;
    if (size > limit) throw new Error("too large");
    chunks.push(c);
  }
  return Buffer.concat(chunks).toString("utf8");
}

const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, "http://x");
    const p = url.pathname.replace(/\/+$/, "") || "/";

    if (req.method === "OPTIONS") return send(res, 204, "", { ...CORS, "access-control-max-age": "86400" });
    if (p === "/healthz") return send(res, 200, "ok");

    // discovery (with and without the /mcp suffix, as clients differ)
    if (p === "/.well-known/oauth-protected-resource" || p === "/.well-known/oauth-protected-resource/mcp") {
      return send(res, 200, prMeta(), CORS);
    }
    if (
      p === "/.well-known/oauth-authorization-server" ||
      p === "/.well-known/oauth-authorization-server/mcp" ||
      p === "/.well-known/openid-configuration" ||
      p === "/mcp/.well-known/oauth-authorization-server"
    ) {
      return send(res, 200, asMeta(), CORS);
    }
    if (p === "/register" && req.method === "POST") return handleRegister(req, res);
    if (p === "/authorize" && (req.method === "GET" || req.method === "POST")) return handleAuthorize(req, res, url);
    if (p === "/token" && req.method === "POST") return handleToken(req, res);

    if (p === "/mcp") {
      if (!bearerOk(req)) {
        return send(res, 401, { error: "invalid_token" }, {
          ...CORS,
          "www-authenticate": `Bearer resource_metadata="${PUBLIC_URL}/.well-known/oauth-protected-resource", scope="mcp"`,
        });
      }
      if (req.method === "GET") return send(res, 405, "Method Not Allowed", { allow: "POST" });
      if (req.method === "DELETE") return send(res, 204, "");
      if (req.method !== "POST") return send(res, 405, "Method Not Allowed");

      let payload;
      try {
        payload = JSON.parse(await readBody(req));
      } catch {
        return send(res, 400, { jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } });
      }
      // Modern (2026-07-28) requests carry the protocol version in _meta and the MCP-Protocol-Version header.
      const hv = req.headers["mcp-protocol-version"];
      if (!Array.isArray(payload) && payload?.method !== "initialize" && (payload?.params?._meta?.[K.version] || hv >= "2026-07-28")) {
        const { status, body } = await handleModern(payload, req);
        return body ? send(res, status, body) : send(res, status, "");
      }
      const batch = Array.isArray(payload);
      const replies = (await Promise.all((batch ? payload : [payload]).map(handleRpc))).filter(Boolean);
      if (!replies.length) return send(res, 202, "");
      return send(res, 200, batch ? replies : replies[0]);
    }

    if (p !== "/favicon.ico") console.warn(`404 ${req.method} ${p}`);
    send(res, 404, "Not found");
  } catch (e) {
    console.error(e);
    if (!res.headersSent) send(res, 500, "Internal error");
  }
});

// ---------------------------------------------------------------- startup

await fsp.mkdir(DATA, { recursive: true });
await loadDb();
setInterval(() => {
  const now = Date.now();
  for (const [k, v] of codes) if (v.exp < now) codes.delete(k);
}, 60_000).unref();

server.requestTimeout = 2 * 60_000;
server.listen(PORT, () => {
  console.log(`livreto "${SERVER_TITLE}" on :${PORT} — ${MCP_URL} — libraries in ${LIBRARY_DIR}${ONLY ? ` (only ${[...ONLY].join(", ")})` : ""}`);
  scan(true);
  if (!LIBS.size) console.error("warning: no libraries yet — run the ingest to build one");
  else if ([...LIBS.values()].some((L) => L.meta.provider === "gemini") && !GEMINI_API_KEY)
    console.error("warning: GEMINI_API_KEY not set — search falls back to keywords only");
});
