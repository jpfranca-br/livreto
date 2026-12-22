// Fake Gemini embeddings API for tests. Bag-of-words hashing, so similar texts get similar vectors.
//   POST /__fail    body "1" → every call returns 503, "0" → back to normal
//   POST /__legacy  body "1" → reject embedContentConfig like an older API surface
//   POST /__ignore  body "1" → accept embedContentConfig but silently ignore it (3072 dims), like the live API did
//   GET  /__calls   recorded requests
import http from "node:http";
import crypto from "node:crypto";

const calls = [];
let failing = false;
let legacy = false;
let ignore = false;

function vec(text, dim) {
  const v = new Array(dim).fill(0);
  const toks = text.toLowerCase().normalize("NFKD").replace(/[\u0300-\u036f]/g, "").match(/[\p{L}\p{N}_]+/gu) || [];
  for (const t of toks) if (t.length >= 3) v[crypto.createHash("sha1").update(t).digest().readUInt32LE(0) % dim] += 1;
  v[0] += 0.01; // never all-zero
  return v;
}

function one(r, res) {
  const cfg = ignore ? {} : r.embedContentConfig || {};
  if (legacy && r.embedContentConfig) throw Object.assign(new Error('Invalid JSON payload received. Unknown name "embedContentConfig": Cannot find field.'), { status: 400 });
  const dim = cfg.outputDimensionality ?? r.outputDimensionality ?? 3072;
  const title = cfg.title ?? r.title ?? "";
  if (!r.content?.parts?.[0]?.text) throw Object.assign(new Error("content.parts[0].text required"), { status: 400 });
  return { values: vec(`${title} ${r.content.parts[0].text}`, dim) };
}

http
  .createServer(async (req, res) => {
    let raw = "";
    for await (const c of req) raw += c;
    const send = (s, b) => (res.writeHead(s, { "content-type": "application/json" }), res.end(JSON.stringify(b)));
    if (req.url === "/__calls") return send(200, calls);
    if (req.url === "/__fail") return (failing = raw === "1"), send(200, { failing });
    if (req.url === "/__legacy") return (legacy = raw === "1"), send(200, { legacy });
    if (req.url === "/__ignore") return (ignore = raw === "1"), send(200, { ignore });
    let body = {};
    try {
      body = JSON.parse(raw || "{}");
    } catch {}
    calls.push({ method: req.method, path: req.url, key: req.headers["x-goog-api-key"], body });
    if (req.headers["x-goog-api-key"] !== "test-gemini-key") return send(403, { error: { message: "API key not valid" } });
    if (failing) return send(503, { error: { message: "overloaded" } });
    try {
      if (req.url.endsWith(":batchEmbedContents")) {
        if (!Array.isArray(body.requests) || body.requests.length > 100) return send(400, { error: { message: "1..100 requests" } });
        return send(200, { embeddings: body.requests.map((r) => one(r)) });
      }
      if (req.url.endsWith(":embedContent")) return send(200, { embedding: one(body) });
      send(404, { error: { message: "not found" } });
    } catch (e) {
      send(e.status || 500, { error: { code: e.status || 500, message: e.message } });
    }
  })
  .listen(9557);
