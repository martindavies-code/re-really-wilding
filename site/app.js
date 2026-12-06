/* Re-Really Wilding SPA. No dependencies, no build step. */
(function () {
  "use strict";

  var API = "https://api.github.com";
  var LS_TOKEN = "rrw.token";
  var LS_REPO = "rrw.repo";
  var LS_SESSION = "rrw.session";
  var MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
  var ACTIVE_RUN_STATES = ["queued", "in_progress", "waiting", "requested", "pending"];
  var TABS = [
    { id: "pending_review", label: "Pending Review", statuses: ["pending_review"] },
    { id: "approved", label: "Approved", statuses: ["approved"] },
    { id: "rejected", label: "Rejected", statuses: ["rejected"] },
    { id: "published", label: "Published", statuses: ["published"] },
    { id: "failed", label: "Failed", statuses: ["failed"] },
    { id: "queued", label: "Queued (Unrendered)", statuses: ["candidate", "uploaded_pending_ai"] }
  ];

  var S = {
    token: "", repo: "", me: null, mode: "pat", apiBase: "", session: "", configRepo: "", defaultBranch: "main",
    state: emptyState(), sha: null, stateMissing: false, stateText: "",
    tab: "pending_review", shows: [], runs: [], activeRunIds: {},
    drafts: {}, gifs: {}, pollUntil: 0, pollTimer: null, queue: Promise.resolve()
  };

  // ------------------------------------------------------------ helpers
  function $(id) { return document.getElementById(id); }

  function h(tag, props) {
    var el = document.createElement(tag);
    props = props || {};
    Object.keys(props).forEach(function (k) {
      var v = props[k];
      if (v === undefined || v === null || v === false) return;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.indexOf("on") === 0) el.addEventListener(k.slice(2), v);
      else if (k === "value") el.value = v;
      else el.setAttribute(k, v === true ? "" : v);
    });
    for (var i = 2; i < arguments.length; i++) {
      var c = arguments[i];
      if (c === null || c === undefined || c === false) continue;
      el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return el;
  }

  function emptyState() { return { schema_version: 1, next_clip_id: 1, videos: {}, clips: [] }; }

  function sortKeys(v) {
    if (Array.isArray(v)) return v.map(sortKeys);
    if (v && typeof v === "object") {
      var out = {};
      Object.keys(v).sort().forEach(function (k) { out[k] = sortKeys(v[k]); });
      return out;
    }
    return v;
  }
  function serializeState(st) { return JSON.stringify(sortKeys(st), null, 2) + "\n"; }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }

  function bytesToB64(bytes) {
    var CHUNK = 0x8000, bin = "";
    for (var i = 0; i < bytes.length; i += CHUNK) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
    return btoa(bin);
  }
  function utf8ToB64(text) { return bytesToB64(new TextEncoder().encode(text)); }
  function b64ToBytes(b64) {
    var bin = atob(b64.replace(/\s/g, "")), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  function b64ToUtf8(b64) { return new TextDecoder("utf-8").decode(b64ToBytes(b64)); }
  function fileToB64(file) {
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function () { resolve(String(r.result).split(",")[1] || ""); };
      r.onerror = function () { reject(r.error || new Error("Could not read file")); };
      r.readAsDataURL(file);
    });
  }

  function normalizeTags(list) {
    var seen = {}, out = [];
    list.forEach(function (t) {
      var s = String(t).trim().replace(/^#+/, "").trim().replace(/\s+/g, " ").toLowerCase();
      if (s && !seen[s]) { seen[s] = true; out.push(s); }
    });
    return out;
  }
  function parseTagCsv(text) { return normalizeTags(String(text || "").split(",")); }

  function fmtBytes(n) { return n >= 1048576 ? (n / 1048576).toFixed(2) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; }
  function round1(n) { return Math.round(n * 10) / 10; }
  function relTime(iso) {
    var diff = (new Date(iso).getTime() - Date.now()) / 1000;
    var rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
    var units = [["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1]];
    for (var i = 0; i < units.length; i++) {
      if (Math.abs(diff) >= units[i][1] || units[i][0] === "second") return rtf.format(Math.round(diff / units[i][1]), units[i][0]);
    }
    return "";
  }
  function nowIso() { return new Date().toISOString().replace(/\.\d+Z$/, "Z"); }

  function toast(msg, kind) {
    var el = h("div", { class: "toast " + (kind || ""), text: msg });
    $("toasts").appendChild(el);
    setTimeout(function () { el.remove(); }, kind === "error" ? 9000 : 5000);
  }

  function ApiError(status, message, data) { this.name = "ApiError"; this.status = status; this.message = message; this.data = data; }
  ApiError.prototype = Object.create(Error.prototype);
  function ConflictHandled() { this.name = "ConflictHandled"; this.message = "conflict"; }
  ConflictHandled.prototype = Object.create(Error.prototype);

  function report(err) {
    if (err instanceof ConflictHandled) return;
    console.error(err);
    if (S.mode === "proxy" && err instanceof ApiError && err.status === 401) { signOut("Your session expired. Please sign in again."); return; }
    toast(err && err.message ? err.message : String(err), "error");
  }
  function guarded(fn) { return function (ev) { Promise.resolve().then(function () { return fn(ev); }).catch(report); }; }

  // ------------------------------------------------------------ GitHub API
  function repoPath() { return "/repos/" + S.repo; }
  function contentPath(p) { return repoPath() + "/contents/" + p.split("/").map(encodeURIComponent).join("/"); }

  async function gh(path, opts, token) {
    opts = opts || {};
    var proxied = S.mode === "proxy" && !token;
    var headers = { "Accept": opts.accept || "application/vnd.github+json" };
    var url;
    if (proxied) {
      // Google sign-in mode: the gateway holds the GitHub token; we send only our session.
      headers["Authorization"] = "Bearer " + S.session;
      url = path === "/user" ? S.apiBase + "/api/me" : S.apiBase + "/api/repo" + path.replace(/^\/repos\/[^/]+\/[^/]+/, "");
    } else {
      headers["Authorization"] = "Bearer " + (token || S.token);
      headers["X-GitHub-Api-Version"] = "2022-11-28";
      url = API + path;
    }
    var body;
    if (opts.body !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(opts.body); }
    var res = await fetch(url, { method: opts.method || "GET", headers: headers, body: body, cache: "no-store" });
    if (!res.ok) {
      var data = null;
      try { data = await res.json(); } catch (e) { /* no body */ }
      throw new ApiError(res.status, (data && data.message) || res.statusText || ("HTTP " + res.status), data);
    }
    if (opts.as === "blob") return res.blob();
    if (opts.as === "text") return res.text();
    if (res.status === 204) return null;
    var out = await res.json();
    if (proxied && path === "/user") out = { login: String(out.email || "").split("@")[0] || out.name, email: out.email, name: out.name };
    return out;
  }

  // ------------------------------------------------------------ state I/O
  async function loadState() {
    var url = contentPath("state.json") + "?ref=data&_=" + Date.now();
    try {
      var meta = await gh(url);
      var text;
      if (meta.content && meta.encoding === "base64") text = b64ToUtf8(meta.content);
      else text = await gh(url, { accept: "application/vnd.github.raw+json", as: "text" });
      var parsed = JSON.parse(text);
      parsed.clips = parsed.clips || [];
      parsed.videos = parsed.videos || {};
      S.state = parsed; S.sha = meta.sha; S.stateMissing = false;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) { S.state = emptyState(); S.sha = null; S.stateMissing = true; }
      else throw e;
    }
    S.stateText = serializeState(S.state);
  }

  function mutateState(fn, message, retries) {
    var run = S.queue.then(function () { return doMutate(fn, message, retries || 0); });
    S.queue = run.catch(function () { /* keep the queue alive */ });
    return run;
  }

  async function doMutate(fn, message, retries) {
    if (S.stateMissing) throw new Error("The data branch does not exist yet. Bootstrap it first.");
    for (var attempt = 0; ; attempt++) {
      var draft = clone(S.state);
      fn(draft);
      var previous = S.state;
      S.state = draft; render(); // optimistic
      try {
        var res = await gh(contentPath("state.json"), {
          method: "PUT",
          body: { message: message, content: utf8ToB64(serializeState(draft)), sha: S.sha, branch: "data" }
        });
        S.sha = res.content.sha; S.stateText = serializeState(draft);
        return draft;
      } catch (e) {
        S.state = previous;
        if (e instanceof ApiError && (e.status === 409 || (e.status === 422 && /sha/i.test(e.message)))) {
          await loadState(); render();
          if (attempt < retries) continue;
          toast("Someone else updated state.json first. Reloaded the latest copy; please retry.", "warn");
          throw new ConflictHandled();
        }
        await loadState().catch(function () { /* ignore */ });
        render();
        throw e;
      }
    }
  }

  async function bootstrapDataBranch() {
    var blob = await gh(repoPath() + "/git/blobs", { method: "POST", body: { content: serializeState(emptyState()), encoding: "utf-8" } });
    var tree = await gh(repoPath() + "/git/trees", { method: "POST", body: { tree: [{ path: "state.json", mode: "100644", type: "blob", sha: blob.sha }] } });
    var commit = await gh(repoPath() + "/git/commits", { method: "POST", body: { message: "Bootstrap data branch", tree: tree.sha, parents: [] } });
    await gh(repoPath() + "/git/refs", { method: "POST", body: { ref: "refs/heads/data", sha: commit.sha } });
    await loadState(); render();
    toast("data branch created.", "ok");
  }

  // ------------------------------------------------------------ media
  function gifUrl(clip) {
    var key = clip.gif_relpath + "#v" + clip.render_version;
    if (!S.gifs[key]) {
      var p = gh(contentPath(clip.gif_relpath) + "?ref=data", { accept: "application/vnd.github.raw+json", as: "blob" })
        .then(function (b) { return URL.createObjectURL(new Blob([b], { type: "image/gif" })); });
      S.gifs[key] = p;
      p.catch(function () { delete S.gifs[key]; });
    }
    return S.gifs[key];
  }

  var observer = ("IntersectionObserver" in window) ? new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      if (!en.isIntersecting) return;
      observer.unobserve(en.target);
      en.target.__load();
    });
  }, { rootMargin: "200px" }) : null;

  function previewFor(clip) {
    var box = h("div", { class: "preview" });
    if (!clip.gif_relpath) { box.textContent = "Not rendered yet"; return box; }
    box.textContent = "Loading preview…";
    box.__load = function () {
      gifUrl(clip).then(function (url) {
        box.textContent = "";
        box.appendChild(h("img", { src: url, alt: "Clip " + clip.id + " preview", loading: "lazy" }));
      }).catch(function (e) { box.textContent = "Preview failed: " + e.message; });
    };
    if (observer) observer.observe(box); else box.__load();
    return box;
  }

  // ------------------------------------------------------------ workflows
  async function dispatch(file, inputs, label) {
    var clean = {};
    Object.keys(inputs).forEach(function (k) { clean[k] = String(inputs[k]); });
    await gh(repoPath() + "/actions/workflows/" + file + "/dispatches", { method: "POST", body: { ref: S.defaultBranch, inputs: clean } });
    toast(label + " started. Watch the Activity bar.", "ok");
    S.pollUntil = Date.now() + 45000;
    setTimeout(guarded(refreshRuns), 2500);
  }
  function me() { return S.me ? S.me.login : ""; }

  async function refreshRuns() {
    var data = await gh(repoPath() + "/actions/runs?per_page=8");
    S.runs = data.workflow_runs || [];
    var nowActive = {}, finished = false;
    S.runs.forEach(function (r) { if (ACTIVE_RUN_STATES.indexOf(r.status) >= 0) nowActive[r.id] = true; });
    Object.keys(S.activeRunIds).forEach(function (id) { if (!nowActive[id]) finished = true; });
    S.activeRunIds = nowActive;
    renderRuns();
    if (finished) {
      await loadState();
      if (S.stateText !== S.lastRenderedText) render();
    }
    clearTimeout(S.pollTimer);
    if (Object.keys(nowActive).length || Date.now() < S.pollUntil) S.pollTimer = setTimeout(guarded(refreshRuns), 6000);
  }

  function renderRuns() {
    var ul = $("runs");
    ul.textContent = "";
    if (!S.runs.length) ul.appendChild(h("li", { class: "empty", text: "No workflow runs yet." }));
    S.runs.forEach(function (r) {
      var label = r.status === "completed" ? (r.conclusion || "completed") : r.status;
      ul.appendChild(h("li", null,
        h("strong", { text: (r.name || "workflow") + " #" + r.run_number }), " ",
        h("span", { class: "badge " + label, text: label.replace("_", " ") }),
        h("span", { class: "when", text: relTime(r.created_at) }),
        h("a", { href: r.html_url, target: "_blank", rel: "noopener noreferrer", text: "View log" })
      ));
    });
  }

  // ------------------------------------------------------------ rendering
  function clipsFor(tab) {
    var set = {};
    tab.statuses.forEach(function (s) { set[s] = true; });
    return S.state.clips.filter(function (c) { return set[c.status]; });
  }

  function render() {
    S.lastRenderedText = serializeState(S.state);
    var banner = $("banner");
    if (S.stateMissing) {
      banner.hidden = false;
      banner.textContent = "No data branch found. Bootstrap it here, or run any Hunt/Render action once. ";
      banner.appendChild(h("button", { class: "btn small primary", type: "button", onclick: guarded(bootstrapDataBranch), text: "Bootstrap data Branch" }));
    } else banner.hidden = true;

    var tabs = $("tabs");
    tabs.textContent = "";
    TABS.forEach(function (t) {
      tabs.appendChild(h("button", {
        class: "tab", role: "tab", type: "button", "aria-selected": t.id === S.tab ? "true" : "false",
        onclick: function () { S.tab = t.id; render(); }, text: t.label + " (" + clipsFor(t).length + ")"
      }));
    });
    $("queue-count").textContent = String(clipsFor(TABS[5]).length);

    var grid = $("grid");
    grid.textContent = "";
    var tab = TABS.filter(function (t) { return t.id === S.tab; })[0];
    var clips = clipsFor(tab).slice().sort(function (a, b) { return b.id - a.id; });
    if (!clips.length) grid.appendChild(h("p", { class: "empty", text: "Nothing here yet." }));
    clips.forEach(function (c) { grid.appendChild(card(c)); });
  }

  function getDraft(clip) {
    var d = S.drafts[clip.id];
    if (!d || d.version !== clip.render_version) {
      d = S.drafts[clip.id] = {
        version: clip.render_version,
        reaction: (clip.reaction_tags || []).join(", "), show: (clip.show_tags || []).join(", "),
        caption: clip.caption_text || "", start: clip.local_start_sec, end: clip.local_end_sec
      };
    }
    return d;
  }

  function numberField(clip, d, key, label) {
    var input = h("input", { type: "number", step: "0.1", min: "0", max: String(clip.raw_duration_sec || ""), value: String(d[key]), "aria-label": label });
    function set(v) {
      var max = clip.raw_duration_sec || Infinity;
      v = Math.min(Math.max(0, v), max);
      d[key] = round1(v); input.value = String(d[key]);
    }
    input.addEventListener("input", function () { var v = parseFloat(input.value); if (!isNaN(v)) d[key] = v; });
    return h("div", { class: "row" },
      h("span", { text: label }),
      h("button", { class: "btn small", type: "button", onclick: function () { set((parseFloat(input.value) || 0) - 0.5); }, text: "-0.5s" }),
      input,
      h("button", { class: "btn small", type: "button", onclick: function () { set((parseFloat(input.value) || 0) + 0.5); }, text: "+0.5s" })
    );
  }

  function card(clip) {
    var d = getDraft(clip);
    var video = S.state.videos[clip.video_id];
    var dur = clip.gif_relpath ? round1(clip.local_end_sec - clip.local_start_sec) + "s" : null;
    var src;
    if (clip.source_type === "upload") src = h("span", { class: "badge", text: "Uploaded Clip" });
    else {
      var sec = Math.floor(clip.source_start_sec);
      var base = (video && video.url) || ("https://www.youtube.com/watch?v=" + encodeURIComponent(clip.video_id));
      src = h("a", { class: "badge", href: base + (base.indexOf("?") >= 0 ? "&" : "?") + "t=" + sec + "s", target: "_blank", rel: "noopener noreferrer", text: "YouTube @ " + sec + "s" });
    }
    var attrib = [];
    if (clip.submitted_by) attrib.push("Added by " + clip.submitted_by);
    if (clip.reviewed_by) attrib.push("Last edited by " + clip.reviewed_by);

    var reaction = h("input", { type: "text", value: d.reaction, "aria-label": "Reaction tags", placeholder: "shocked, what, awkward" });
    var show = h("input", { type: "text", value: d.show, "aria-label": "Show and archive tags", placeholder: "the really wild show, bbc" });
    var caption = h("input", { type: "text", value: d.caption, "aria-label": "Caption overlay", placeholder: "Caption overlay" });
    reaction.addEventListener("input", function () { d.reaction = reaction.value; });
    show.addEventListener("input", function () { d.show = show.value; });
    caption.addEventListener("input", function () { d.caption = caption.value; });

    var el = h("article", { class: "card", "data-clip": String(clip.id) },
      previewFor(clip),
      h("div", null,
        h("span", { class: "badge", text: clip.show_name }),
        dur ? h("span", { class: "badge", text: dur }) : null,
        clip.file_size_bytes ? h("span", { class: "badge", text: fmtBytes(clip.file_size_bytes) }) : null,
        clip.loop_quality_score ? h("span", { class: "badge", text: clip.loop_quality_score + "/10" }) : null,
        src,
        h("span", { class: "badge", text: "#" + clip.id })
      ),
      attrib.length ? h("div", { class: "attrib", text: attrib.join(" · ") }) : null,
      clip.description ? h("div", { class: "attrib", text: clip.description }) : null
    );

    if (clip.status === "failed") el.appendChild(h("div", { class: "err", text: clip.error_message || "Failed" }));
    if (clip.status === "candidate" || clip.status === "uploaded_pending_ai") {
      el.appendChild(h("div", { class: "attrib", text: "Waiting for Render Next Batch." + (clip.rationale ? " " + clip.rationale : "") }));
      return el;
    }
    if (clip.status === "failed") return el;

    el.appendChild(h("label", null, "Reaction tags (chat discovery)", reaction));
    el.appendChild(h("label", null, "Show / archive tags", show));
    el.appendChild(h("div", { class: "actions" },
      h("button", { class: "btn small", type: "button", text: "Save Tags", onclick: guarded(function () { return saveTags(clip.id, false); }) }),
      h("button", { class: "btn small", type: "button", text: "Copy All Tags (Tenor)", onclick: guarded(function () { return copyTags(d); }) })
    ));

    if (clip.raw_clip_relpath) {
      el.appendChild(h("label", null, "Caption overlay", caption));
      el.appendChild(numberField(clip, d, "start", "Start"));
      el.appendChild(numberField(clip, d, "end", "End"));
      el.appendChild(h("button", { class: "btn small primary", type: "button", text: "Apply Trim & Caption (GitHub Action)", onclick: guarded(function () { return applyTrim(clip, d); }) }));
    } else if (clip.status !== "published") {
      el.appendChild(h("div", { class: "attrib", text: "Raw source removed; trim and caption are locked." }));
    }

    var actions = h("div", { class: "actions" });
    if (clip.status === "pending_review") {
      actions.appendChild(h("button", { class: "btn ok", type: "button", text: "Approve", onclick: guarded(function () { return saveTags(clip.id, "approved"); }) }));
      actions.appendChild(h("button", { class: "btn bad", type: "button", text: "Reject", onclick: guarded(function () { return setStatus(clip.id, "rejected"); }) }));
    } else if (clip.status === "approved" || clip.status === "rejected") {
      actions.appendChild(h("button", { class: "btn", type: "button", text: "Move Back to Pending", onclick: guarded(function () { return setStatus(clip.id, "pending_review"); }) }));
    } else if (clip.status === "published" && clip.giphy_url) {
      actions.appendChild(h("a", { href: clip.giphy_url, target: "_blank", rel: "noopener noreferrer", text: "View on GIPHY" }));
    }
    el.appendChild(actions);
    return el;
  }

  // ------------------------------------------------------------ clip actions
  function findClip(st, id) { return st.clips.filter(function (c) { return c.id === id; })[0]; }

  async function saveTags(id, newStatus) {
    var clip = findClip(S.state, id), d = getDraft(clip);
    var reaction = parseTagCsv(d.reaction), show = parseTagCsv(d.show);
    var msg = newStatus ? "review: approve clip #" + id + " by @" + me() : "review: edit tags clip #" + id + " by @" + me();
    await mutateState(function (st) {
      var c = findClip(st, id);
      if (!c) throw new Error("Clip #" + id + " no longer exists");
      c.reaction_tags = reaction; c.show_tags = show; c.updated_at = nowIso();
      if (newStatus) { c.status = newStatus; c.reviewed_by = me(); c.reviewed_at = nowIso(); }
    }, msg);
    delete S.drafts[id];
    render();
    toast(newStatus ? "Clip #" + id + " approved." : "Tags saved.", "ok");
  }

  async function setStatus(id, status) {
    var verb = { rejected: "reject", pending_review: "requeue" }[status] || status;
    await mutateState(function (st) {
      var c = findClip(st, id);
      if (!c) throw new Error("Clip #" + id + " no longer exists");
      c.status = status; c.reviewed_by = me(); c.reviewed_at = nowIso(); c.updated_at = nowIso();
    }, "review: " + verb + " clip #" + id + " by @" + me());
    render();
  }

  async function copyTags(d) {
    var text = normalizeTags(parseTagCsv(d.reaction).concat(parseTagCsv(d.show))).join(", ");
    try { await navigator.clipboard.writeText(text); }
    catch (e) {
      var ta = h("textarea", { style: "position:fixed;opacity:0" }); ta.value = text;
      document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    toast("Copied " + text.split(", ").length + " tags.", "ok");
  }

  async function applyTrim(clip, d) {
    var start = parseFloat(d.start), end = parseFloat(d.end);
    if (isNaN(start) || isNaN(end) || end - start < 0.5) { toast("Trim window must be at least 0.5s.", "warn"); return; }
    await dispatch("render.yml", {
      mode: "rerender_clip", limit: "5", retry_failed: "false", clip_id: clip.id,
      local_start_sec: start, local_end_sec: end, caption_text: d.caption, triggered_by: me()
    }, "Re-render of clip #" + clip.id);
  }

  // ------------------------------------------------------------ workbench
  function inRange(el, lo, hi, dflt) {
    var v = parseInt(el.value, 10);
    return isNaN(v) ? dflt : Math.min(hi, Math.max(lo, v));
  }
  function bindForm(id, fn) {
    $(id).addEventListener("submit", function (ev) {
      ev.preventDefault();
      var btns = $(id).querySelectorAll("button");
      btns.forEach(function (b) { b.disabled = true; });
      Promise.resolve().then(fn).catch(report).then(function () { btns.forEach(function (b) { b.disabled = false; }); });
    });
  }
  function bindButton(id, fn) {
    $(id).addEventListener("click", function () {
      var b = $(id); b.disabled = true;
      Promise.resolve().then(fn).catch(report).then(function () { b.disabled = false; });
    });
  }

  async function uploadClip() {
    var file = $("up-file").files[0];
    if (!file) throw new Error("Choose a file first.");
    if (!/\.(mp4|webm)$/i.test(file.name)) throw new Error("Only .mp4 or .webm files are accepted.");
    if (file.size > MAX_UPLOAD_BYTES) throw new Error("File is larger than 20 MB (" + fmtBytes(file.size) + ").");
    var show = $("up-show").value.trim() || "Custom";
    var tags = parseTagCsv($("up-tags").value);
    await loadState();
    if (S.stateMissing) throw new Error("Bootstrap the data branch first.");
    var newId = S.state.next_clip_id;
    var rel = "raw/clip_" + newId + ".mp4";
    toast("Uploading " + fmtBytes(file.size) + "…");
    await gh(contentPath(rel), {
      method: "PUT",
      body: { message: "upload: clip #" + newId + " by @" + me(), content: await fileToB64(file), branch: "data" }
    });
    var vid = "upload_" + newId, ts = nowIso();
    await mutateState(function (st) {
      if (findClip(st, newId)) throw new Error("Clip id " + newId + " was taken by someone else; please upload again.");
      st.videos[vid] = { video_id: vid, show_name: show, title: file.name, channel: "", url: "", duration_sec: 0, added_by: me(), created_at: ts };
      st.clips.push({
        id: newId, video_id: vid, show_name: show, source_type: "upload", source_start_sec: 0, source_end_sec: 0,
        raw_clip_relpath: rel, raw_duration_sec: 0, local_start_sec: 0, local_end_sec: 0, gif_relpath: "",
        file_size_bytes: 0, render_version: 0, loop_quality_score: 0, rationale: "", description: "",
        reaction_tags: [], show_tags: tags, caption_text: "", status: "uploaded_pending_ai", error_message: "",
        submitted_by: me(), reviewed_by: "", reviewed_at: "", giphy_id: "", giphy_url: "", created_at: ts, updated_at: ts
      });
      st.next_clip_id = Math.max(st.next_clip_id, newId + 1);
    }, "upload: register clip #" + newId + " by @" + me(), 3);
    await dispatch("render.yml", { mode: "batch", limit: "5", retry_failed: "false", triggered_by: me() }, "Render of uploaded clip #" + newId);
    $("f-upload").reset();
    $("up-show").value = show;
  }

  async function downloadTenorPack() {
    var approved = S.state.clips.filter(function (c) { return c.status === "approved" && c.gif_relpath; });
    if (!approved.length) { toast("No approved clips to export.", "warn"); return; }
    toast("Fetching " + approved.length + " GIF(s)…");
    var files = [], manifest = [], csv = ["clip_id,file,tags"];
    for (var i = 0; i < approved.length; i++) {
      var c = approved[i];
      var blob = await gh(contentPath(c.gif_relpath) + "?ref=data", { accept: "application/vnd.github.raw+json", as: "blob" });
      var name = "clip_" + c.id + ".gif";
      files.push({ name: name, data: new Uint8Array(await blob.arrayBuffer()) });
      var tags = normalizeTags((c.reaction_tags || []).concat(c.show_tags || []));
      var v = S.state.videos[c.video_id];
      manifest.push({ clip_id: c.id, file: name, tags: tags, show_name: c.show_name, caption: c.caption_text, description: c.description, source_url: v ? v.url : "" });
      csv.push([c.id, name, '"' + tags.join(", ").replace(/"/g, '""') + '"'].join(","));
    }
    var enc = new TextEncoder();
    files.unshift({ name: "manifest.json", data: enc.encode(JSON.stringify(manifest, null, 2) + "\n") },
      { name: "tags.csv", data: enc.encode(csv.join("\r\n") + "\r\n") });
    var url = URL.createObjectURL(window.buildStoreZip(files));
    var a = h("a", { href: url, download: "re_really_wilding_tenor_pack.zip" });
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
    toast("Tenor pack downloaded.", "ok");
  }

  function wireWorkbench() {
    bindForm("f-hunt-show", function () {
      return dispatch("hunt.yml", { mode: "show", show_name: $("hs-show").value, query: "", youtube_url: "", default_tags: "", limit: inRange($("hs-limit"), 1, 10, 3), triggered_by: me() }, "Hunt");
    });
    bindForm("f-hunt-custom", function () {
      return dispatch("hunt.yml", { mode: "custom", show_name: $("hc-show").value.trim() || "Custom", query: $("hc-query").value.trim(), youtube_url: "", default_tags: $("hc-tags").value, limit: inRange($("hc-limit"), 1, 10, 3), triggered_by: me() }, "Custom search");
    });
    bindForm("f-hunt-url", function () {
      return dispatch("hunt.yml", { mode: "url", show_name: $("hu-show").value.trim() || "Custom", query: "", youtube_url: $("hu-url").value.trim(), default_tags: $("hu-tags").value, limit: "1", triggered_by: me() }, "URL import");
    });
    bindForm("f-upload", uploadClip);
    bindForm("f-render", function () {
      return dispatch("render.yml", { mode: "batch", limit: inRange($("rq-limit"), 1, 10, 5), retry_failed: $("rq-retry").checked, triggered_by: me() }, "Render");
    });
    bindButton("b-tenor", downloadTenorPack);
    bindButton("b-giphy-dry", function () { return dispatch("publish.yml", { mode: "giphy_dry_run", triggered_by: me() }, "GIPHY dry run"); });
    bindButton("b-giphy-live", function () {
      if (!window.confirm("Upload all approved clips to GIPHY now? This cannot be undone.")) return null;
      return dispatch("publish.yml", { mode: "giphy_live", triggered_by: me() }, "GIPHY upload");
    });
    bindButton("b-cleanup", function () { return dispatch("publish.yml", { mode: "cleanup_raw", triggered_by: me() }, "Raw MP4 cleanup"); });
  }

  async function loadShows() {
    try {
      var res = await fetch("./shows.json", { cache: "no-store" });
      S.shows = await res.json();
    } catch (e) { S.shows = []; toast("Could not load shows.json", "warn"); }
    var sel = $("hs-show");
    sel.textContent = "";
    S.shows.forEach(function (s) { sel.appendChild(h("option", { value: s.name, text: s.name })); });
  }

  // ------------------------------------------------------------ auth
  function detectRepo() {
    var host = window.location.hostname;
    if (!/\.github\.io$/i.test(host)) return "";
    var owner = host.split(".")[0];
    var first = window.location.pathname.split("/").filter(Boolean)[0];
    return owner + "/" + (first && !/\.html?$/i.test(first) ? first : owner + ".github.io");
  }

  function signOut(message) {
    localStorage.removeItem(LS_TOKEN); localStorage.removeItem(LS_REPO); localStorage.removeItem(LS_SESSION);
    S.token = ""; S.session = ""; S.me = null;
    clearTimeout(S.pollTimer);
    showGate(message || "");
  }

  function showGate(message) {
    $("app").hidden = true; $("signout").hidden = true; $("gate").hidden = false;
    $("whoami").textContent = ""; $("repo-label").textContent = "";
    $("gate-repo").value = localStorage.getItem(LS_REPO) || detectRepo();
    $("gate-error").textContent = message || "";
    $("gate-google-error").textContent = message || "";
    var proxy = S.mode === "proxy";
    $("gate-google").hidden = !proxy;
    $("gate-form").hidden = proxy;
    if (proxy) $("gate-google-btn").setAttribute("href", S.apiBase + "/auth/login");
  }

  async function submitGate(ev) {
    ev.preventDefault();
    var repo = $("gate-repo").value.trim(), token = $("gate-token").value.trim();
    var err = $("gate-error"); err.textContent = "";
    if (!/^[\w.-]+\/[\w.-]+$/.test(repo)) { err.textContent = "Repository must look like owner/repo."; return; }
    try {
      await gh("/user", {}, token);
      var info = await gh("/repos/" + repo, {}, token);
      if (!info.permissions || info.permissions.push !== true) throw new Error("This token cannot push to " + repo + ". It needs Contents: Read and write on that repository (and you must be a collaborator).");
      localStorage.setItem(LS_TOKEN, token); localStorage.setItem(LS_REPO, repo);
      $("gate-token").value = "";
      await start();
    } catch (e) {
      err.textContent = e instanceof ApiError && e.status === 401 ? "GitHub rejected the token (401)." : e.message;
    }
  }

  async function start() {
    if (S.mode === "proxy") {
      S.session = localStorage.getItem(LS_SESSION) || "";
      S.repo = S.configRepo || detectRepo() || "site/repo";
      if (!S.session) { showGate(); return; }
    } else {
      S.token = localStorage.getItem(LS_TOKEN) || ""; S.repo = localStorage.getItem(LS_REPO) || "";
      if (!S.token || !S.repo) { showGate(); return; }
    }
    try {
      S.me = await gh("/user");
      var info = await gh(repoPath());
      if (!info.permissions || !info.permissions.push) throw new ApiError(403, "No push permission on " + S.repo, null);
      S.defaultBranch = info.default_branch || "main";
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signOut("Your token was rejected (401). Please sign in again."); return; }
      // Anything else (rate limit, network, 403/404): keep the saved token and offer a retry.
      $("app").hidden = true; $("gate").hidden = true; $("signout").hidden = false;
      var b = $("banner"); b.hidden = false;
      b.textContent = "Could not reach GitHub (" + (e && e.message ? e.message : e) + "). Your saved token was kept. ";
      b.appendChild(h("button", { class: "btn small primary", type: "button", text: "Retry", onclick: function () { b.hidden = true; start().catch(report); } }));
      return;
    }
    $("gate").hidden = true; $("app").hidden = false; $("signout").hidden = false;
    $("whoami").textContent = "@" + S.me.login; $("repo-label").textContent = S.repo;
    await loadShows();
    await loadState();
    render();
    await refreshRuns();
  }

  async function loadConfig() {
    try {
      var res = await fetch("./config.json", { cache: "no-store" });
      var cfg = await res.json();
      if (cfg.apiBase) { S.apiBase = String(cfg.apiBase).replace(/\/+$/, ""); S.mode = "proxy"; }
      if (cfg.repo) S.configRepo = String(cfg.repo);
    } catch (e) { /* no config: fall back to personal-access-token mode */ }
  }

  // The gateway redirects back with #session=... (or #error=...). Store it and clean the URL.
  function captureHash() {
    var hash = window.location.hash.replace(/^#/, "");
    if (!hash) return "";
    var params = new URLSearchParams(hash);
    var session = params.get("session"), error = params.get("error");
    if (!session && !error) return "";
    history.replaceState(null, "", window.location.pathname + window.location.search);
    if (session) { localStorage.setItem(LS_SESSION, session); return ""; }
    var messages = {
      not_allowed: "That Google account is not allowed to use this site.",
      google_denied: "Google sign-in was cancelled.",
      bad_state: "Sign-in could not be verified. Please try again."
    };
    return messages[error] || "Sign-in failed (" + error + ").";
  }

  document.addEventListener("DOMContentLoaded", function () {
    $("gate-form").addEventListener("submit", function (ev) { submitGate(ev).catch(report); });
    $("signout").addEventListener("click", function () { signOut(); });
    wireWorkbench();
    loadConfig().then(function () {
      var problem = captureHash();
      if (problem) { showGate(problem); return null; }
      return start();
    }).catch(function (e) { report(e); });
  });
})();
