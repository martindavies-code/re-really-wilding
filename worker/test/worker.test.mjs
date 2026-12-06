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

test("allowed Google account gets a session via URL fragment", async () => {
  const { cb } = await loginFlow("Alistair.Johnston@gmail.com");
  assert.equal(cb.status, 302);
  const loc = new URL(cb.headers.get("location"));
  assert.equal(loc.origin + loc.pathname, SITE);
  const token = new URLSearchParams(loc.hash.slice(1)).get("session");
  assert.ok(token);
  const me = await call("/api/me", { headers: { authorization: `Bearer ${token}`, origin: ORIGIN } });
  assert.equal(me.status, 200);
  assert.equal(me.headers.get("access-control-allow-origin"), ORIGIN);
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

test("callback rejects missing cookie, wrong nonce and tampered state", async () => {
  const r = await call("/auth/login");
  const state = new URL(r.headers.get("location")).searchParams.get("state");
  const nonce = /rrw_state=([^;]+)/.exec(r.headers.get("set-cookie"))[1];
  for (const [st, ck] of [[state, ""], [state, "rrw_state=wrong"], [state + "x", `rrw_state=${nonce}`]]) {
    const cb = await call(`/auth/callback?code=abc&state=${encodeURIComponent(st)}`, { headers: ck ? { cookie: ck } : {} });
    assert.equal(new URLSearchParams(new URL(cb.headers.get("location")).hash.slice(1)).get("error"), "bad_state");
  }
});

test("API requires a valid, unexpired, allowlisted session", async () => {
  const good = await session("martin.davies@gmail.com");
  const expired = await session("martin.davies@gmail.com", { exp: 1 });
  const stranger = await session("stranger@gmail.com");
  const wrongType = await signToken({ typ: "state", email: "martin.davies@gmail.com", exp: 9999999999 }, env.SESSION_SECRET);
  for (const t of [null, "garbage", good + "x", expired, stranger, wrongType]) {
    const r = await call("/api/repo", { headers: t ? { authorization: `Bearer ${t}` } : {} });
    assert.equal(r.status, 401, String(t).slice(0, 20));
  }
  const m = mockFetch(() => Response.json({ permissions: { push: true }, default_branch: "main" }));
  try {
    assert.equal((await call("/api/repo", { headers: { authorization: `Bearer ${good}` } })).status, 200);
  } finally { m.restore(); }
});

test("proxy injects the GitHub token and never leaks it", async () => {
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
});

test("proxy blocks everything outside the allowlist", async () => {
  const good = await session("martin.davies@gmail.com");
  const h = { authorization: `Bearer ${good}` };
  const m = mockFetch(() => Response.json({}));
  try {
    const cases = [
      ["PUT", "/api/repo/contents/.github/workflows/hunt.yml", "{}"],
      ["PUT", "/api/repo/contents/../secrets", "{}"],
      ["GET", "/api/repo/contents/state.json?ref=main"],
      ["GET", "/api/repo/contents/state.json"],
      ["GET", "/api/repo/actions/secrets"],
      ["POST", "/api/repo/actions/workflows/evil.yml/dispatches", "{}"],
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

    const ok1 = await call("/api/repo/actions/workflows/render.yml/dispatches", { method: "POST", headers: h, body: JSON.stringify({ ref: "main", inputs: {} }) });
    const ok2 = await call("/api/repo/git/refs", { method: "POST", headers: h, body: JSON.stringify({ ref: "refs/heads/data", sha: "x" }) });
    const ok3 = await call("/api/repo/actions/runs?per_page=8", { headers: h });
    assert.deepEqual([ok1.status, ok2.status, ok3.status], [200, 200, 200]);
    assert.equal(m.calls[2].url, "https://api.github.com/repos/owner/repo/actions/runs?per_page=8");
  } finally { m.restore(); }
});

test("CORS only for the site origin; preflight works; unconfigured gateway fails closed", async () => {
  const bad = await call("/api/me", { headers: { origin: "https://evil.example" } });
  assert.equal(bad.headers.get("access-control-allow-origin"), null);
  const pre = await call("/api/repo", { method: "OPTIONS", headers: { origin: ORIGIN } });
  assert.equal(pre.status, 204);
  assert.equal(pre.headers.get("access-control-allow-origin"), ORIGIN);
  assert.match(pre.headers.get("access-control-allow-headers"), /Authorization/);
  const r = await worker.fetch(new Request(WORKER + "/auth/login"), { ...env, GITHUB_TOKEN: "" });
  assert.equal(r.status, 500);
});
