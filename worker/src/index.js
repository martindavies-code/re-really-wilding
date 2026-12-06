/**
 * Re-Really Wilding access gateway (Cloudflare Worker).
 *
 * - Signs people in with Google OAuth (authorization-code flow, server side).
 * - Only the emails in ALLOWED_EMAILS get a session.
 * - Holds the GitHub token as a secret and proxies a strict allowlist of GitHub
 *   API calls for signed-in users, so the browser never sees the token.
 *
 * Secrets / settings (environment bindings):
 *   GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SESSION_SECRET (random, 32+ chars),
 *   GITHUB_TOKEN (fine-grained PAT: Contents RW + Actions RW, this repo only),
 *   GITHUB_REPO ("owner/repo"), SITE_URL (the GitHub Pages URL).
 */

export const ALLOWED_EMAILS = ["martin.davies@gmail.com", "alistair.johnston@gmail.com"];

const SESSION_TTL_SEC = 30 * 24 * 3600;
const STATE_TTL_SEC = 600;
const MAX_TOKEN_LENGTH = 4096;
const MAX_JSON_PUT_BYTES = 5 * 1024 * 1024;
const MAX_RAW_PUT_BYTES = 28 * 1024 * 1024;
const OAUTH_TIMEOUT_MS = 15_000;
const API_TIMEOUT_MS = 30_000;
const UPLOAD_TIMEOUT_MS = 60_000;
const REQUIRED_ENV = [
  "GOOGLE_CLIENT_ID",
  "GOOGLE_CLIENT_SECRET",
  "SESSION_SECRET",
  "GITHUB_TOKEN",
  "GITHUB_REPO",
  "SITE_URL",
];
const GITHUB_ACCEPTS = [
  "application/vnd.github+json",
  "application/vnd.github.raw+json",
  "application/vnd.github.raw",
];
const SECURITY_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "X-Frame-Options": "DENY",
};

const enc = new TextEncoder();
const dec = new TextDecoder();

// ---------------------------------------------------------------- crypto helpers
function b64urlEncode(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function b64urlDecode(text) {
  const b64 = text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4);
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
async function hmacKey(secret) {
  return crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}
export async function signToken(payload, secret) {
  const body = b64urlEncode(enc.encode(JSON.stringify(payload)));
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(secret), enc.encode(body));
  return `${body}.${b64urlEncode(new Uint8Array(sig))}`;
}
export async function verifyToken(token, secret, expectedType) {
  if (typeof token !== "string" || token.length === 0 || token.length > MAX_TOKEN_LENGTH) return null;
  const parts = token.split(".");
  if (parts.length !== 2) return null;
  let ok = false;
  try {
    ok = await crypto.subtle.verify("HMAC", await hmacKey(secret), b64urlDecode(parts[1]), enc.encode(parts[0]));
  } catch {
    return null;
  }
  if (!ok) return null;
  let payload;
  try {
    payload = JSON.parse(dec.decode(b64urlDecode(parts[0])));
  } catch {
    return null;
  }
  if (!payload || payload.typ !== expectedType || typeof payload.exp !== "number" || payload.exp < Date.now() / 1000) {
    return null;
  }
  return payload;
}
async function safeEqual(a, b) {
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(ha, hb);
  }
  const x = new Uint8Array(ha);
  const y = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

// ---------------------------------------------------------------- response helpers
function siteOrigin(env) {
  return new URL(env.SITE_URL).origin;
}
function corsHeaders(request, env) {
  const origin = request.headers.get("origin");
  const headers = { Vary: "Origin", ...SECURITY_HEADERS };
  if (origin && env.SITE_URL && origin === siteOrigin(env)) headers["Access-Control-Allow-Origin"] = origin;
  return headers;
}
function json(body, status, request, env, extra) {
  const payload =
    body && typeof body === "object" && !Array.isArray(body) && typeof body.error === "string" && !body.message
      ? { ...body, message: body.error }
      : body;
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...corsHeaders(request, env), ...(extra || {}) },
  });
}
function getCookie(request, name) {
  const header = request.headers.get("cookie") || "";
  for (const part of header.split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return v.join("=");
  }
  return "";
}
function cookie(value, maxAge) {
  return `rrw_state=${value}; Max-Age=${maxAge}; Path=/auth; HttpOnly; Secure; SameSite=Lax`;
}
function redirectToSite(env, params, clearCookie) {
  const target = new URL(env.SITE_URL);
  target.hash = new URLSearchParams(params).toString();
  const headers = new Headers({ Location: target.toString(), "Cache-Control": "no-store", ...SECURITY_HEADERS });
  if (clearCookie) headers.append("Set-Cookie", cookie("", 0));
  return new Response(null, { status: 302, headers });
}
function isTimeoutError(err) {
  return Boolean(err && typeof err === "object" && (err.name === "TimeoutError" || err.name === "AbortError"));
}

// ---------------------------------------------------------------- auth routes
async function login(request, env, url) {
  const nonce = crypto.randomUUID();
  const state = await signToken({ typ: "state", nonce, exp: Math.floor(Date.now() / 1000) + STATE_TTL_SEC }, env.SESSION_SECRET);
  const google = new URL("https://accounts.google.com/o/oauth2/v2/auth");
  google.search = new URLSearchParams({
    client_id: env.GOOGLE_CLIENT_ID,
    redirect_uri: `${url.origin}/auth/callback`,
    response_type: "code",
    scope: "openid email profile",
    state,
    prompt: "select_account",
  }).toString();
  const headers = new Headers({ Location: google.toString(), "Cache-Control": "no-store", ...SECURITY_HEADERS });
  headers.append("Set-Cookie", cookie(nonce, STATE_TTL_SEC));
  return new Response(null, { status: 302, headers });
}

async function callback(request, env, url) {
  const params = url.searchParams;
  if (params.get("error")) return redirectToSite(env, { error: "google_denied" }, true);
  const state = await verifyToken(params.get("state"), env.SESSION_SECRET, "state");
  const nonceCookie = getCookie(request, "rrw_state");
  if (!state || !nonceCookie || !(await safeEqual(String(state.nonce), nonceCookie))) {
    return redirectToSite(env, { error: "bad_state" }, true);
  }
  const code = params.get("code");
  if (!code) return redirectToSite(env, { error: "no_code" }, true);

  let tokenRes;
  let infoRes;
  try {
    tokenRes = await fetch("https://oauth2.googleapis.com/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        code,
        client_id: env.GOOGLE_CLIENT_ID,
        client_secret: env.GOOGLE_CLIENT_SECRET,
        redirect_uri: `${url.origin}/auth/callback`,
        grant_type: "authorization_code",
      }).toString(),
      signal: AbortSignal.timeout(OAUTH_TIMEOUT_MS),
    });
    if (!tokenRes.ok) return redirectToSite(env, { error: "token_exchange_failed" }, true);
    const tokens = await tokenRes.json();
    if (!tokens || typeof tokens.access_token !== "string" || !tokens.access_token) {
      return redirectToSite(env, { error: "token_exchange_failed" }, true);
    }
    infoRes = await fetch("https://openidconnect.googleapis.com/v1/userinfo", {
      headers: { Authorization: `Bearer ${tokens.access_token}` },
      signal: AbortSignal.timeout(OAUTH_TIMEOUT_MS),
    });
  } catch (err) {
    if (isTimeoutError(err)) return redirectToSite(env, { error: "upstream_timeout" }, true);
    throw err;
  }

  if (!infoRes.ok) return redirectToSite(env, { error: "userinfo_failed" }, true);
  const info = await infoRes.json();
  const email = String(info.email || "").toLowerCase();
  const verified = info.email_verified === true || info.email_verified === "true";
  if (!verified || !ALLOWED_EMAILS.includes(email)) {
    console.log(JSON.stringify({ msg: "login denied", email }));
    return redirectToSite(env, { error: "not_allowed" }, true);
  }
  const session = await signToken(
    { typ: "session", email, name: String(info.name || email), exp: Math.floor(Date.now() / 1000) + SESSION_TTL_SEC },
    env.SESSION_SECRET,
  );
  console.log(JSON.stringify({ msg: "login ok", email }));
  return redirectToSite(env, { session }, true);
}

async function requireSession(request, env) {
  const m = /^Bearer (.+)$/.exec(request.headers.get("authorization") || "");
  if (!m) return null;
  const payload = await verifyToken(m[1], env.SESSION_SECRET, "session");
  if (!payload || !ALLOWED_EMAILS.includes(payload.email)) return null; // allowlist re-checked on every call
  return payload;
}

// ---------------------------------------------------------------- GitHub proxy
const isDataRef = (b) => Boolean(b && b.ref === "refs/heads/data");
const isDataContentPut = (b) =>
  Boolean(b && b.branch === "data" && typeof b.content === "string" && typeof b.message === "string");
const isStateTree = (b) =>
  Boolean(b && Array.isArray(b.tree) && b.tree.length > 0 && b.tree.every((e) => e && e.path === "state.json"));
function checkDispatchBody(b, env) {
  const defaultBranch = env.GITHUB_DEFAULT_BRANCH || "main";
  if (!b || b.ref !== defaultBranch) return false;
  if (b.inputs === undefined) return true;
  if (typeof b.inputs !== "object" || b.inputs === null || Array.isArray(b.inputs)) return false;
  const entries = Object.entries(b.inputs);
  if (entries.length > 12) return false;
  return entries.every(([, val]) => typeof val === "string" && val.length <= 2000);
}

const RULES = [
  { re: /^$/, methods: ["GET"] },
  { re: /^\/contents\/state\.json$/, methods: ["GET"], dataRef: true },
  { re: /^\/contents\/state\.json$/, methods: ["PUT"], json: true, maxBytes: MAX_JSON_PUT_BYTES, check: isDataContentPut },
  { re: /^\/contents\/media\/clip_\d+\.gif$/, methods: ["GET"], dataRef: true },
  {
    re: /^\/contents\/raw\/clip_\d+\.mp4$/,
    methods: ["PUT"],
    json: true,
    maxBytes: MAX_RAW_PUT_BYTES,
    timeoutMs: UPLOAD_TIMEOUT_MS,
    check: isDataContentPut,
  },
  { re: /^\/git\/blobs$/, methods: ["POST"], json: true, maxBytes: MAX_JSON_PUT_BYTES },
  { re: /^\/git\/trees$/, methods: ["POST"], json: true, maxBytes: MAX_JSON_PUT_BYTES, check: isStateTree },
  { re: /^\/git\/commits$/, methods: ["POST"], json: true, maxBytes: MAX_JSON_PUT_BYTES },
  { re: /^\/git\/refs$/, methods: ["POST"], json: true, maxBytes: MAX_JSON_PUT_BYTES, check: isDataRef },
  { re: /^\/actions\/runs$/, methods: ["GET"] },
  {
    re: /^\/actions\/workflows\/(hunt|render|publish|check-keys)\.yml\/dispatches$/,
    methods: ["POST"],
    json: true,
    maxBytes: MAX_JSON_PUT_BYTES,
    check: checkDispatchBody,
  },
];

async function proxy(request, env, url, rest) {
  const pathRules = RULES.filter((r) => r.re.test(rest));
  if (!pathRules.length) return json({ error: "Path not allowed" }, 403, request, env);
  const rule = pathRules.find((r) => r.methods.includes(request.method));
  if (!rule) return json({ error: "Method not allowed" }, 405, request, env);

  const maxBytes = rule.maxBytes || MAX_JSON_PUT_BYTES;
  if (Number(request.headers.get("content-length") || 0) > maxBytes) {
    return json({ error: "Body too large" }, 413, request, env);
  }

  const query = new URLSearchParams();
  for (const [k, v] of url.searchParams) {
    if (k === "ref" && v === "data" && rule.dataRef) query.set(k, v);
    else if (k === "per_page" && /^\d{1,2}$/.test(v) && rest === "/actions/runs") query.set(k, v);
    else if (k === "_" && /^\d{1,16}$/.test(v)) continue; // client cache-buster, not forwarded
    else return json({ error: `Query parameter not allowed: ${k}` }, 403, request, env);
  }
  if (rule.dataRef && request.method === "GET" && query.get("ref") !== "data") {
    return json({ error: "ref=data is required" }, 403, request, env);
  }

  let body;
  if (request.method !== "GET") {
    body = await request.text();
    if (enc.encode(body).byteLength > maxBytes) {
      return json({ error: "Body too large" }, 413, request, env);
    }
    if (rule.json) {
      let parsed;
      try {
        parsed = JSON.parse(body);
      } catch {
        return json({ error: "Invalid JSON" }, 400, request, env);
      }
      if (rule.check && !rule.check(parsed, env)) return json({ error: "Request not allowed" }, 403, request, env);
    }
  }

  const accept = request.headers.get("accept") || "";
  const headers = {
    Authorization: `Bearer ${env.GITHUB_TOKEN}`,
    Accept: GITHUB_ACCEPTS.includes(accept) ? accept : "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "re-really-wilding-gateway",
  };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const qs = query.toString();
  let upstream;
  try {
    upstream = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}${rest}${qs ? `?${qs}` : ""}`, {
      method: request.method,
      headers,
      body,
      signal: AbortSignal.timeout(rule.timeoutMs || API_TIMEOUT_MS),
    });
  } catch (err) {
    if (isTimeoutError(err)) return json({ error: "Upstream GitHub timeout" }, 504, request, env);
    throw err;
  }
  const out = new Headers({ "Cache-Control": "no-store", ...corsHeaders(request, env) });
  const type = upstream.headers.get("content-type");
  if (type) out.set("Content-Type", type);
  return new Response(upstream.status === 204 ? null : upstream.body, { status: upstream.status, headers: out });
}

// ---------------------------------------------------------------- router
async function route(request, env) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "") || "/";

  if (request.method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: {
        ...corsHeaders(request, env),
        "Access-Control-Allow-Methods": "GET, PUT, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept",
        "Access-Control-Max-Age": "86400",
      },
    });
  }
  const missing = REQUIRED_ENV.filter((k) => !env[k]);
  if (missing.length) return json({ error: `Gateway not configured: missing ${missing.join(", ")}` }, 500, request, env);

  if (request.method !== "GET") {
    const origin = request.headers.get("origin");
    if (origin && origin !== siteOrigin(env)) {
      return json({ error: "Cross-origin write forbidden" }, 403, request, env);
    }
  }

  if (path === "/auth/login" && request.method === "GET") return login(request, env, url);
  if (path === "/auth/callback" && request.method === "GET") return callback(request, env, url);

  if (path === "/api/me" || path === "/api/repo" || path.startsWith("/api/repo/")) {
    const session = await requireSession(request, env);
    if (!session) return json({ error: "Not signed in" }, 401, request, env);
    if (path === "/api/me") return json({ email: session.email, name: session.name }, 200, request, env);
    return proxy(request, env, url, path.slice("/api/repo".length));
  }
  return json({ error: "Not found" }, 404, request, env);
}

export default {
  async fetch(request, env) {
    try {
      return await route(request, env);
    } catch (error) {
      console.error(JSON.stringify({ msg: "unhandled error", error: error instanceof Error ? error.message : String(error) }));
      return json({ error: "Internal server error" }, 500, request, env);
    }
  },
};
