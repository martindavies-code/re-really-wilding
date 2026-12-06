import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { signToken, ALLOWED_EMAILS } from "../src/index.js";

const SITE = "https://owner.github.io/repo/";
const ORIGIN = "https://owner.github.io";
const WORKER = "https://rrw-api.example.workers.dev";
const env = {
  GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "csecret", SESSION_SECRET: "s".repeat(40),
  GITHUB_TOKEN: "ghp_SECRET_TOKEN", GITHUB_REPO: "owner/repo", SITE_URL: SITE,
};
const call = (path, init) => worker.fetch(new Request(WORKER + path, init), env);
const session = (email, extra) => signToken({ typ: "session", email, name: "Test", exp: Math.floor(Date.now() / 1000) + 600, ...extra }, env.SESSION_SECRET);

function mockFetch(handler) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => { calls.push({ url: String(url), init }); return handler(String(url), init); };
  return { calls, restore: () => { globalThis.fetch = original; } };
}

async function loginFlow(email, verified = true) {
  const r = await call("/auth/login");
  assert.equal(r.status, 302);
  const loc = new URL(r.headers.get("location"));
  assert.equal(loc.origin + loc.pathname, "https://accounts.google.com/o/oauth2/v2/auth");
  assert.equal(loc.searchParams.get("redirect_uri"), WORKER + "/auth/callback");
  const nonce = /rrw_state=([^;]+)/.exec(r.headers.get("set-cookie"))[1];
  const m = mockFetch((url) => url.includes("oauth2.googleapis.com")
    ? Response.json({ access_token: "at" })
    : Response.json({ email, email_verified: verified, name: "Test User" }));
  try {
    const cb = await call(`/auth/callback?code=abc&state=${encodeURIComponent(loc.searchParams.get("state"))}`, { headers: { cookie: `rrw_state=${nonce}` } });
    return { cb, nonce, state: loc.searchParams.get("state") };
  } finally { m.restore(); }
}

test("allowlist is exactly the two emails", () => {
  assert.deepEqual(ALLOWED_EMAILS, ["martin.davies@gmail.com", "alistair.johnston@gmail.com"]);
});

test("allowed Google account gets a session via URL fragment and security headers", async () => {
  const { cb } = await loginFlow("Alistair.Johnston@gmail.com");
  assert.equal(cb.status, 302);
  assert.equal(cb.headers.get("x-content-type-options"), "nosniff");
  assert.equal(cb.headers.get("x-frame-options"), "DENY");
  assert.equal(cb.headers.get("referrer-policy"), "no-referrer");
  const loc = new URL(cb.headers.get("location"));
  assert.equal(loc.origin + loc.pathname, SITE);
  const token = new URLSearchParams(loc.hash.slice(1)).get("session");
  assert.ok(token);
  const me = await call("/api/me", { headers: { authorization: `Bearer ${token}`, origin: ORIGIN } });
  assert.equal(me.status, 200);
  assert.equal(me.headers.get("access-control-allow-origin"), ORIGIN);
  assert.equal(me.headers.get("x-content-type-options"), "nosniff");
  assert.deepEqual(await me.json(), { email: "alistair.johnston@gmail.com", name: "Test User" });
});

test("other Google accounts and unverified emails are refused", async () => {
  for (const [email, verified] of [["someone@gmail.com", true], ["martin.davies@gmail.com", false]]) {
    const { cb } = await loginFlow(email, verified);
    const hash = new URLSearchParams(new URL(cb.headers.get("location")).hash.slice(1));
    assert.equal(hash.get("error"), "not_allowed");
    assert.equal(hash.get("session"), null);
  }
});

test("callback rejects missing cookie, wrong nonce, tampered state, and handles upstream timeout", async () => {
  const r = await call("/auth/login");
  const state = new URL(r.headers.get("location")).searchParams.get("state");
  const nonce = /rrw_state=([^;]+)/.exec(r.headers.get("set-cookie"))[1];
  for (const [st, ck] of [[state, ""], [state, "rrw_state=wrong"], [state + "x", `rrw_state=${nonce}`]]) {
    const cb = await call(`/auth/callback?code=abc&state=${encodeURIComponent(st)}`, { headers: ck ? { cookie: ck } : {} });
    assert.equal(new URLSearchParams(new URL(cb.headers.get("location")).hash.slice(1)).get("error"), "bad_state");
  }
  const m = mockFetch(() => { throw new DOMException("Timed out", "TimeoutError"); });
  try {
    const cb = await call(`/auth/callback?code=abc&state=${encodeURIComponent(state)}`, { headers: { cookie: `rrw_state=${nonce}` } });
    assert.equal(new URLSearchParams(new URL(cb.headers.get("location")).hash.slice(1)).get("error"), "upstream_timeout");
  } finally { m.restore(); }
});

test("API requires a valid, unexpired, allowlisted, bounded-length session", async () => {
  const good = await session("martin.davies@gmail.com");
  const expired = await session("martin.davies@gmail.com", { exp: 1 });
  const stranger = await session("stranger@gmail.com");
  const wrongType = await signToken({ typ: "state", email: "martin.davies@gmail.com", exp: 9999999999 }, env.SESSION_SECRET);
  const oversized = "a".repeat(5000);
  for (const t of [null, "garbage", good + "x", expired, stranger, wrongType, oversized]) {
    const r = await call("/api/repo", { headers: t ? { authorization: `Bearer ${t}` } : {} });
    assert.equal(r.status, 401, String(t).slice(0, 20));
    const body = await r.json();
    assert.equal(body.error, "Not signed in");
    assert.equal(body.message, "Not signed in");
  }
  const m = mockFetch(() => Response.json({ permissions: { push: true }, default_branch: "main" }));
  try {
    assert.equal((await call("/api/repo", { headers: { authorization: `Bearer ${good}` } })).status, 200);
  } finally { m.restore(); }
});

test("proxy injects the GitHub token, never leaks it, and handles 504 timeouts", async () => {
  const good = await session("martin.davies@gmail.com");
  const m = mockFetch(() => new Response("GIF89a", { status: 200, headers: { "content-type": "application/octet-stream" } }));
  try {
    const r = await call("/api/repo/contents/media/clip_4.gif?ref=data&_=123", {
      headers: { authorization: `Bearer ${good}`, accept: "application/vnd.github.raw+json", origin: ORIGIN },
    });
    assert.equal(r.status, 200);
    assert.equal(await r.text(), "GIF89a");
    const c = m.calls[0];
    assert.equal(c.url, "https://api.github.com/repos/owner/repo/contents/media/clip_4.gif?ref=data");
    assert.equal(c.init.headers.Authorization, "Bearer ghp_SECRET_TOKEN");
    assert.equal(c.init.headers.Accept, "application/vnd.github.raw+json");
    assert.ok(![...r.headers.values()].join("|").includes("ghp_SECRET_TOKEN"));
  } finally { m.restore(); }

  const m2 = mockFetch(() => { throw new DOMException("Timed out", "TimeoutError"); });
  try {
    const r = await call("/api/repo/actions/runs?per_page=8", { headers: { authorization: `Bearer ${good}` } });
    assert.equal(r.status, 504);
  } finally { m2.restore(); }
});

test("proxy blocks everything outside the strict allowlist and branch/path rules", async () => {
  const good = await session("martin.davies@gmail.com");
  const h = { authorization: `Bearer ${good}`, origin: ORIGIN };
  const m = mockFetch(() => Response.json({}));
  try {
    const cases = [
      ["PUT", "/api/repo/contents/.github/workflows/hunt.yml", "{}"],
      ["PUT", "/api/repo/contents/../secrets", "{}"],
      ["GET", "/api/repo/contents/state.json?ref=main"],
      ["GET", "/api/repo/contents/state.json"],
      ["PUT", "/api/repo/contents/state.json", JSON.stringify({ branch: "main", content: "e30=", message: "x" })],
      ["PUT", "/api/repo/contents/media/clip_1.gif", JSON.stringify({ branch: "data", content: "e30=", message: "x" })],
      ["PUT", "/api/repo/contents/raw/clip_1.mp4", JSON.stringify({ branch: "main", content: "e30=", message: "x" })],
      ["GET", "/api/repo/contents/raw/clip_1.mp4?ref=data"],
      ["POST", "/api/repo/git/trees", JSON.stringify({ tree: [{ path: ".github/workflows/evil.yml", mode: "100644", type: "blob", sha: "x" }] })],
      ["GET", "/api/repo/actions/secrets"],
      ["POST", "/api/repo/actions/workflows/evil.yml/dispatches", JSON.stringify({ ref: "main" })],
      ["POST", "/api/repo/actions/workflows/hunt.yml/dispatches", JSON.stringify({ ref: "data" })],
      ["POST", "/api/repo/git/refs", JSON.stringify({ ref: "refs/heads/main", sha: "x" })],
      ["DELETE", "/api/repo/contents/state.json"],
      ["GET", "/api/repo/collaborators"],
      ["GET", "/api/repo/contents/state.json?ref=data&foo=bar"],
    ];
    for (const [method, path, body] of cases) {
      const r = await call(path, { method, headers: h, body });
      assert.ok([403, 405].includes(r.status), `${method} ${path} -> ${r.status}`);
    }
    assert.equal(m.calls.length, 0, "nothing should reach GitHub");

    const okState = await call("/api/repo/contents/state.json", {
      method: "PUT",
      headers: h,
      body: JSON.stringify({ branch: "data", content: "e30=", message: "review" }),
    });
    const okRaw = await call("/api/repo/contents/raw/clip_1.mp4", {
      method: "PUT",
      headers: h,
      body: JSON.stringify({ branch: "data", content: "AAAA", message: "upload" }),
    });
    const okTree = await call("/api/repo/git/trees", {
      method: "POST",
      headers: h,
      body: JSON.stringify({ tree: [{ path: "state.json", mode: "100644", type: "blob", sha: "x" }] }),
    });
    const ok1 = await call("/api/repo/actions/workflows/render.yml/dispatches", { method: "POST", headers: h, body: JSON.stringify({ ref: "main", inputs: {} }) });
    const okCheckKeys = await call("/api/repo/actions/workflows/check-keys.yml/dispatches", { method: "POST", headers: h, body: JSON.stringify({ ref: "main", inputs: {} }) });
    const ok2 = await call("/api/repo/git/refs", { method: "POST", headers: h, body: JSON.stringify({ ref: "refs/heads/data", sha: "x" }) });
    const ok3 = await call("/api/repo/actions/runs?per_page=8", { headers: h });
    assert.deepEqual([okState.status, okRaw.status, okTree.status, ok1.status, okCheckKeys.status, ok2.status, ok3.status], [200, 200, 200, 200, 200, 200, 200]);
    assert.equal(m.calls[6].url, "https://api.github.com/repos/owner/repo/actions/runs?per_page=8");
  } finally { m.restore(); }
});

test("CORS only for the site origin, cross-origin writes blocked, preflight works, unconfigured fails closed", async () => {
  const bad = await call("/api/me", { headers: { origin: "https://evil.example" } });
  assert.equal(bad.headers.get("access-control-allow-origin"), null);
  const badWrite = await call("/api/repo/actions/workflows/render.yml/dispatches", {
    method: "POST",
    headers: { origin: "https://evil.example", authorization: `Bearer ${await session("martin.davies@gmail.com")}` },
    body: JSON.stringify({ ref: "main" }),
  });
  assert.equal(badWrite.status, 403);
  const pre = await call("/api/repo", { method: "OPTIONS", headers: { origin: ORIGIN } });
  assert.equal(pre.status, 204);
  assert.equal(pre.headers.get("access-control-allow-origin"), ORIGIN);
  assert.match(pre.headers.get("access-control-allow-headers"), /Authorization/);
  const r = await worker.fetch(new Request(WORKER + "/auth/login"), { ...env, GITHUB_TOKEN: "" });
  assert.equal(r.status, 500);
});
