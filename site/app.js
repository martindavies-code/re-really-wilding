/* Re-Really Wilding SPA — Amiga Deluxe Paint Studio. No dependencies, no build step. */
(function () {
  "use strict";

  var API = "https://api.github.com";
  var LS_TOKEN = "rrw.token";
  var LS_REPO = "rrw.repo";
  var LS_SESSION = "rrw.session";
  var LS_ONBOARD_HIDDEN = "rrw.onboard.hidden";
  var LS_ONBOARD_EXPORTED = "rrw.onboard.exported";
  var MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
  var ACTIVE_RUN_STATES = ["queued", "in_progress", "waiting", "requested", "pending"];
  var TABS = [
    { id: "pending_review", label: "Review", fullLabel: "Pending Review", statuses: ["pending_review"], color: "#0055aa", lightText: false },
    { id: "approved", label: "Approved", fullLabel: "Approved", statuses: ["approved"], color: "#1b7a3d", lightText: false },
    { id: "rejected", label: "Rejected", fullLabel: "Rejected", statuses: ["rejected"], color: "#b5262e", lightText: false },
    { id: "published", label: "Published", fullLabel: "Published", statuses: ["published"], color: "#4c3ca8", lightText: false },
    { id: "failed", label: "Failed", fullLabel: "Failed", statuses: ["failed"], color: "#8f1d24", lightText: false },
    { id: "queued", label: "Queued", fullLabel: "Queued (Unrendered)", statuses: ["candidate", "uploaded_pending_ai"], color: "#ff8800", lightText: true }
  ];

  var S = {
    token: "", repo: "", me: null, mode: "pat", apiBase: "", session: "", configRepo: "", defaultBranch: "main",
    state: emptyState(), sha: null, stateMissing: false, stateText: "", lastRenderedText: "",
    tab: "pending_review", activeTool: "hunt-show", paused: false,
    filterShow: "", filterSearch: "", filterSort: "newest",
    shows: [], runs: [], activeRunIds: {},
    drafts: {}, gifs: {}, gifUrls: {}, studioClipId: null, droppedFile: null,
    onboardDismissed: false, onboardExported: false, onboardSelectedStep: null, wizardStep: 1, lastOnboardDoneCount: -1, spotlightTimer: null,
    pollUntil: 0, pollTimer: null, queue: Promise.resolve()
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

  function announce(msg, urgent) {
    if (typeof document.ariaNotify === "function") {
      try { document.ariaNotify(msg); return; } catch (e) { /* fall back to live region */ }
    }
    var target = $(urgent ? "sr-assertive" : "sr-polite");
    if (target) { target.textContent = ""; target.textContent = msg; }
  }

  function toast(msg, kind) {
    var dismiss = h("button", {
      type: "button", class: "wb-btn tiny", "aria-label": "Dismiss notification", text: "×",
      onclick: function () { removeToast(); }
    });
    var el = h("div", { class: "toast bevel-out " + (kind || "") }, h("span", { text: msg }), dismiss);
    var timer = null;
    function removeToast() {
      if (timer) clearTimeout(timer);
      el.remove();
    }
    if (kind !== "error") {
      var arm = function () {
        if (timer) clearTimeout(timer);
        timer = setTimeout(removeToast, 5000);
      };
      var hold = function () { if (timer) { clearTimeout(timer); timer = null; } };
      el.addEventListener("mouseenter", hold);
      el.addEventListener("mouseleave", arm);
      el.addEventListener("focusin", hold);
      el.addEventListener("focusout", arm);
      arm();
    }
    $("toasts").appendChild(el);
    announce(msg, kind === "error");
  }

  function svgEl(tag, attrs, children) {
    var el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    attrs = attrs || {};
    Object.keys(attrs).forEach(function (k) { el.setAttribute(k, String(attrs[k])); });
    (children || []).forEach(function (c) { if (c) el.appendChild(c); });
    return el;
  }

  function px(root, x, y, w, h, fill) {
    root.appendChild(svgEl("rect", { x: x, y: y, width: w, height: h, fill: fill }));
  }

  function gordonHead(root, ox, oy, happy) {
    // Ears with inner tan
    px(root, ox + 5, oy + 3, 6, 7, "#0d1117");
    px(root, ox + 6, oy + 4, 4, 5, "#8b5a2b");
    px(root, ox + 7, oy + 5, 2, 3, "#d4a373");
    px(root, ox + 21, oy + 3, 6, 7, "#0d1117");
    px(root, ox + 22, oy + 4, 4, 5, "#8b5a2b");
    px(root, ox + 23, oy + 5, 2, 3, "#d4a373");
    // Hair tuft
    px(root, ox + 12, oy + 2, 3, 3, "#8b5a2b");
    px(root, ox + 15, oy + 1, 3, 4, "#b87a3d");
    px(root, ox + 18, oy + 2, 2, 3, "#8b5a2b");
    // Fluffy brown head + outline
    px(root, ox + 6, oy + 5, 20, 19, "#0d1117");
    px(root, ox + 7, oy + 6, 18, 17, "#8b5a2b");
    px(root, ox + 9, oy + 7, 14, 3, "#b87a3d");
    // Expressive eyes + glint
    px(root, ox + 9, oy + 10, 5, 5, "#ffffff");
    px(root, ox + 18, oy + 10, 5, 5, "#ffffff");
    px(root, ox + 11, oy + 11, 3, 3, "#0d1117");
    px(root, ox + 19, oy + 11, 3, 3, "#0d1117");
    px(root, ox + 11, oy + 11, 1, 1, "#ffffff");
    px(root, ox + 19, oy + 11, 1, 1, "#ffffff");
    if (happy) {
      px(root, ox + 8, oy + 15, 2, 2, "#ff8800");
      px(root, ox + 22, oy + 15, 2, 2, "#ff8800");
    }
    // Muzzle + button nose + mouth
    px(root, ox + 9, oy + 15, 14, 7, "#e6c39c");
    px(root, ox + 14, oy + 14, 4, 3, "#0d1117");
    px(root, ox + 15, oy + 14, 1, 1, "#aeb5bf");
    px(root, ox + 11, oy + 18, 10, 1, "#0d1117");
    // Signature twin buck teeth
    px(root, ox + 13, oy + 19, 6, 4, "#0d1117");
    px(root, ox + 13, oy + 19, 2.5, 3.5, "#ffffff");
    px(root, ox + 16.5, oy + 19, 2.5, 3.5, "#ffffff");
    // Amiga blue & orange CBBC scarf
    px(root, ox + 6, oy + 24, 20, 7, "#0d1117");
    px(root, ox + 7, oy + 25, 18, 5, "#0055aa");
    px(root, ox + 10, oy + 25, 3, 5, "#ff8800");
    px(root, ox + 19, oy + 25, 3, 5, "#ff8800");
    px(root, ox + 14, oy + 26, 4, 4, "#ff8800");
  }

  function gordonAvatar() {
    var root = svgEl("svg", { viewBox: "0 0 32 32", width: "44", height: "44", "aria-hidden": "true" });
    px(root, 0, 29, 32, 3, "#5a381e");
    gordonHead(root, 0, 0, true);
    return root;
  }

  function gordonIllustration(stepId) {
    var root = svgEl("svg", { viewBox: "0 0 48 48", width: "76", height: "76", "aria-hidden": "true" });
    px(root, 0, 42, 48, 6, "#5a381e");
    px(root, 0, 41, 48, 1, "#d4a373");
    gordonHead(root, -1, 10, stepId >= 3);
    if (stepId === 1) {
      px(root, 27, 8, 18, 15, "#aeb5bf");
      px(root, 29, 10, 14, 10, "#0055aa");
      px(root, 32, 4, 2, 4, "#ffffff");
      px(root, 38, 4, 2, 4, "#ffffff");
      root.appendChild(svgEl("circle", { cx: "36", cy: "31", r: "6", fill: "#ff8800", stroke: "#ffffff", "stroke-width": "1.5" }));
      px(root, 40, 35, 5, 3, "#ffffff");
    } else if (stepId === 2) {
      px(root, 27, 10, 18, 18, "#aeb5bf");
      px(root, 29, 12, 14, 14, "#0d1117");
      root.appendChild(svgEl("polygon", { points: "33,15 41,19 33,23", fill: "#ff8800" }));
      px(root, 27, 31, 18, 4, "#ff8800");
    } else if (stepId === 3) {
      px(root, 28, 8, 17, 15, "#0055aa");
      px(root, 29, 20, 15, 2, "#ffffff");
      px(root, 29, 26, 15, 11, "#1b7a3d");
      root.appendChild(svgEl("path", { d: "M32 32 L35 35 L41 28", fill: "none", stroke: "#ffffff", "stroke-width": "2.5" }));
    } else {
      px(root, 28, 25, 17, 11, "#4c3ca8");
      px(root, 30, 27, 13, 3, "#ffffff");
      px(root, 34, 12, 5, 11, "#ff8800");
      root.appendChild(svgEl("polygon", { points: "36.5,5 44,13 29,13", fill: "#ff8800" }));
    }
    return root;
  }

  function jumpToTool(toolId, focusId) {
    selectTool(toolId);
    if (window.innerWidth < 1024) openDrawer();
    var panel = $("tool-panels");
    if (panel) {
      panel.classList.remove("spotlight-pulse");
      void panel.offsetWidth;
      panel.classList.add("spotlight-pulse");
      clearTimeout(S.spotlightTimer);
      S.spotlightTimer = setTimeout(function () { panel.classList.remove("spotlight-pulse"); }, 1800);
    }
    setTimeout(function () {
      var target = focusId ? $(focusId) : null;
      if (target) {
        try { target.focus(); } catch (e) { /* ignore */ }
        if (typeof target.scrollIntoView === "function") target.scrollIntoView({ block: "nearest" });
      }
    }, 30);
  }

  function getOnboardingModel() {
    var clips = S.state.clips || [];
    var total = clips.length;
    var queued = 0, rendered = 0, pending = 0, approved = 0, published = 0;
    clips.forEach(function (c) {
      if (c.status === "candidate" || c.status === "uploaded_pending_ai") queued++;
      if (c.gif_relpath) rendered++;
      if (c.status === "pending_review") pending++;
      if (c.status === "approved") approved++;
      if (c.status === "published") published++;
    });

    var s1Actions = S.stateMissing
      ? [{ label: "Bootstrap data Branch", primary: true, run: guarded(bootstrapDataBranch) }]
      : [
          { label: "Hunt a Show", primary: true, run: function () { jumpToTool("hunt-show", "hs-show"); } },
          { label: "Paste URL", primary: false, run: function () { jumpToTool("hunt-url", "hu-url"); } },
          { label: "Upload MP4", primary: false, run: function () { jumpToTool("upload", "up-file"); } }
        ];

    var s2Actions = [{
      label: queued > 0 ? ("Open Render Queue (" + queued + ")") : "Open Render Tool",
      primary: true,
      run: function () { jumpToTool("render", "rq-limit"); }
    }];
    if (queued > 0) {
      s2Actions.push({ label: "View Queued Tab", primary: false, run: function () { switchTab("queued", true); } });
    }

    var s3Actions = [{
      label: pending > 0 ? "Review First Clip" : "Go to Review Tab",
      primary: true,
      run: function () {
        var first = clips.filter(function (c) { return c.status === "pending_review"; })[0];
        switchTab("pending_review", false);
        if (first) openStudio(first.id);
      }
    }];
    if (approved > 0) {
      s3Actions.push({ label: "View Approved (" + approved + ")", primary: false, run: function () { switchTab("approved", true); } });
    }

    var s4Actions = [
      { label: "Open Publish Tools", primary: true, run: function () { jumpToTool("publish", "b-giphy-dry"); } },
      { label: "Tenor ZIP Pack", primary: false, run: function () { jumpToTool("tenor", "b-tenor"); } }
    ];

    var steps = [
      {
        id: 1, title: "Dig Up Clips", shortTitle: "Dig Up",
        shortDone: total + " in the burrow", shortTodo: S.stateMissing ? "Build the burrow" : "Raid the telly vault",
        summary: S.stateMissing
          ? "*Squeak!* Welcome to the Broom Cupboard! First click Bootstrap data Branch so I have somewhere to stash our clips."
          : "*Squeak!* Welcome! Pick a classic UK telly show, paste a YouTube link, or drop a local .mp4/.webm into the burrow.",
        bullets: [
          "Hunt Show digs up preset telly queries and queues up to 4 AI-picked moments per tape.",
          "Paste URL grabs a single YouTube video or Short straight off the telly.",
          "Upload lets you drag-and-drop any .mp4 or .webm up to 20 MB."
        ],
        done: !S.stateMissing && total > 0, actions: s1Actions
      },
      {
        id: 2, title: "Cook the GIFs", shortTitle: "Cook GIFs",
        shortDone: rendered + " sizzling", shortTodo: queued > 0 ? (queued + " in the queue") : "Fire up FFmpeg",
        summary: queued > 0
          ? ("*Squeak!* " + queued + " clip(s) queued in the burrow! Hit Render Next Batch so Gemini picks the loop and FFmpeg cooks each GIF.")
          : "Once you've bagged a few clips, run Render Next Batch so Gemini trims out the best reaction loop.",
        bullets: [
          "Everything cooks inside GitHub Actions — watch the Jobs light turn orange then green.",
          "Tick 'Retry failed clips first' if a grumpy YouTube tape needed another chew."
        ],
        done: rendered > 0, actions: s2Actions
      },
      {
        id: 3, title: "Trim & Approve", shortTitle: "Approve",
        shortDone: (approved + published) + " approved", shortTodo: pending > 0 ? (pending + " need a squeak") : "Check Clip Studio",
        summary: pending > 0
          ? ("Ooh! " + pending + " freshly cooked GIF(s) ready for inspection. Open Clip Studio to tweak tags, test captions, nudge trim, and Approve!")
          : "Click any clip card to inspect its loop, polish reaction/show tags, preview a caption, and stamp Approve.",
        bullets: [
          "Hotkeys in Clip Studio: Left/Right hops clips, A approves, R rejects!",
          "Only Approved clips make it onto Tenor packs and GIPHY broadcasts."
        ],
        done: (approved + published) > 0, actions: s3Actions
      },
      {
        id: 4, title: "Broadcast It!", shortTitle: "Broadcast",
        shortDone: published > 0 ? (published + " live on GIPHY") : "Tenor pack bagged",
        shortTodo: approved > 0 ? (approved + " ready for air") : "GIPHY or Tenor ZIP",
        summary: approved > 0
          ? ("Smashing! " + approved + " Approved GIF(s) ready to go on air. Grab a Tenor ZIP pack or run a GIPHY Dry-Run first!")
          : "Ship Approved GIFs by bagging a Tenor ZIP (manifest.json + tags.csv) or beaming them straight to GIPHY.",
        bullets: [
          "GIPHY allows 10 uploads a day — always test with GIPHY Dry-Run before going live.",
          "Tenor ZIP packs every Approved GIF with ready-to-paste tags for tenor.com."
        ],
        done: published > 0 || S.onboardExported, actions: s4Actions
      }
    ];

    var doneCount = 0, nextStepId = 4, foundNext = false;
    steps.forEach(function (st) {
      if (st.done) doneCount++;
      else if (!foundNext) { nextStepId = st.id; foundNext = true; }
    });
    return { steps: steps, doneCount: doneCount, nextStepId: nextStepId };
  }

  function renderOnboarding() {
    var strip = $("onboarding-strip");
    var model = getOnboardingModel();
    if (S.lastOnboardDoneCount >= 0 && model.doneCount > S.lastOnboardDoneCount) {
      announce("Onboarding progress: " + model.doneCount + " of 4 steps complete.", false);
    }
    S.lastOnboardDoneCount = model.doneCount;
    strip.hidden = S.onboardDismissed;
    if (!S.onboardDismissed) {
      $("onboard-progress").value = model.doneCount;
      $("onboard-summary").textContent = model.doneCount === 4 ? "4 / 4 · Top Gopher!" : (model.doneCount + " / 4 done");
      var activeId = S.onboardSelectedStep || model.nextStepId;
      var activeStep = model.steps[activeId - 1] || model.steps[0];

      var list = $("onboard-steps");
      list.textContent = "";
      model.steps.forEach(function (st) {
        var isNext = !st.done && st.id === model.nextStepId;
        var isSel = st.id === activeStep.id;
        var cls = "onboard-step bevel-out" + (st.done ? " is-done" : (isNext ? " is-next" : ""));
        var badgeText = st.done ? "Done" : (isNext ? "Next" : "Step " + st.id);
        var btn = h("button", {
          type: "button", class: cls, "data-step": String(st.id),
          "aria-current": isSel ? "step" : null,
          onclick: function () { S.onboardSelectedStep = st.id; renderOnboarding(); }
        },
          h("div", { class: "onboard-step-head" },
            h("span", { class: "step-num", text: st.done ? "✓" : String(st.id) }),
            h("span", { class: "step-state", text: badgeText })
          ),
          h("span", { class: "step-title", text: st.title }),
          h("span", { class: "step-sub", text: st.done ? st.shortDone : st.shortTodo })
        );
        list.appendChild(h("li", null, btn));
      });

      var bar = $("onboard-actionbar");
      bar.textContent = "";
      bar.appendChild(h("div", { class: "gordon-row" },
        h("div", { class: "gordon-portrait bevel-out" }, gordonAvatar()),
        h("div", { class: "gordon-bubble" },
          h("strong", { class: "gordon-speaker", text: "Gordon (Step " + activeStep.id + "):" }),
          activeStep.summary
        )
      ));
      var ctas = h("div", { class: "onboard-ctas" });
      activeStep.actions.forEach(function (act) {
        ctas.appendChild(h("button", {
          type: "button", class: "wb-btn tiny" + (act.primary ? " primary" : ""), text: act.label,
          onclick: act.run
        }));
      });
      bar.appendChild(ctas);
    }
    if ($("onboarding-dialog").open) renderWizard(model);
  }

  function toggleOnboardingBar(hidden, withToast) {
    S.onboardDismissed = Boolean(hidden);
    try { localStorage.setItem(LS_ONBOARD_HIDDEN, S.onboardDismissed ? "1" : "0"); } catch (e) { /* ignore */ }
    renderOnboarding();
    if (withToast && S.onboardDismissed) {
      toast("*Squeak!* Gordon's popped back into the Broom Cupboard. Click Ask Gordon anytime to call him out.", "ok");
    }
  }

  function renderWizard(model) {
    model = model || getOnboardingModel();
    var stepNum = Math.max(1, Math.min(4, S.wizardStep || model.nextStepId));
    S.wizardStep = stepNum;
    var step = model.steps[stepNum - 1];
    $("wizard-title").textContent = "Gordon's Broom Cupboard · Step " + step.id + " of 4";
    $("wizard-progress").value = step.id;

    var stepper = $("wizard-stepper");
    stepper.textContent = "";
    model.steps.forEach(function (st) {
      stepper.appendChild(h("button", {
        type: "button",
        class: "wizard-pill" + (st.done ? " is-done" : ""),
        "aria-current": st.id === step.id ? "step" : null,
        onclick: function () { S.wizardStep = st.id; renderWizard(model); }
      }, String(st.id) + ". " + st.shortTitle));
    });

    var content = $("wizard-content");
    content.textContent = "";
    var primaryAct = step.actions[0];
    var statusText = step.done ? "Gopher-Approved (" + step.shortDone + ")" : (step.id === model.nextStepId ? "Gordon recommends next" : "Coming up next");
    var bullets = h("ul", { class: "wizard-bullets" });
    step.bullets.forEach(function (b) { bullets.appendChild(h("li", { text: b })); });

    var startBtn = h("button", {
      type: "button", class: "wb-btn primary",
      text: "Let's Go: " + primaryAct.label + " →",
      onclick: function () { closeModal($("onboarding-dialog")); primaryAct.run(); }
    });

    content.appendChild(h("div", { class: "wizard-art bevel-out" }, gordonIllustration(step.id)));
    content.appendChild(h("div", { class: "tool-stack" },
      h("div", { class: "badge-row" },
        h("h2", { text: step.id + ". " + step.title }),
        h("span", { class: "badge " + (step.done ? "st-approved" : (step.id === model.nextStepId ? "st-candidate" : "")), text: statusText })
      ),
      h("p", { class: "wizard-speech", text: step.summary }),
      bullets,
      h("div", { class: "card-actions" }, startBtn)
    ));

    $("wizard-prev").disabled = step.id === 1;
    $("wizard-next").textContent = step.id === 4 ? "Done · Start Digging!" : "Next Squeak →";
    $("wizard-toggle-bar").textContent = S.onboardDismissed ? "Show Gordon's Bar" : "Hide Gordon's Bar";
  }

  function openWizard(stepId) {
    var model = getOnboardingModel();
    S.wizardStep = stepId || model.nextStepId;
    renderWizard(model);
    openModal($("onboarding-dialog"));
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

  // ------------------------------------------------------------ dialogs
  function openModal(dialog) {
    if (!dialog) return;
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
  }
  function closeModal(dialog) {
    if (!dialog) return;
    if (typeof dialog.close === "function") {
      if (dialog.open) dialog.close();
    } else {
      dialog.removeAttribute("open");
    }
  }

  function installDialogFallbacks() {
    if (typeof HTMLDialogElement !== "undefined" && !("closedBy" in HTMLDialogElement.prototype)) {
      var outside = function (e, d) {
        var r = d.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      document.querySelectorAll('dialog[closedby="any"]').forEach(function (dialog) {
        var pressedOutside = false;
        dialog.addEventListener("pointerdown", function (e) { pressedOutside = outside(e, dialog); });
        dialog.addEventListener("pointerup", function (e) { if (pressedOutside && outside(e, dialog)) closeModal(dialog); });
      });
    }
  }

  function confirmAction(title, message, okLabel, okClass) {
    return new Promise(function (resolve) {
      var dialog = $("confirm-dialog");
      $("confirm-title").textContent = title;
      $("confirm-message").textContent = message;
      var okBtn = $("confirm-ok");
      okBtn.textContent = okLabel || "Proceed";
      okBtn.className = "wb-btn " + (okClass || "warn");
      dialog.returnValue = "";
      function onClose() {
        dialog.removeEventListener("close", onClose);
        var val = dialog.returnValue;
        dialog.returnValue = "";
        resolve(val === "confirm");
      }
      dialog.addEventListener("close", onClose);
      openModal(dialog);
    });
  }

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
    var fetchOpts = { method: opts.method || "GET", headers: headers, body: body, cache: "no-store" };
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
      fetchOpts.signal = AbortSignal.timeout(opts.timeoutMs || 30000);
    }
    var res = await fetch(url, fetchOpts);
    if (!res.ok) {
      var data = null;
      try { data = await res.json(); } catch (e) { /* no body */ }
      throw new ApiError(res.status, (data && (data.message || data.error)) || res.statusText || ("HTTP " + res.status), data);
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

  // ------------------------------------------------------------ media & pause support
  function revokeOtherVersions(relpath, keepKey) {
    Object.keys(S.gifUrls).forEach(function (k) {
      if (k !== keepKey && k.indexOf(relpath + "#v") === 0) {
        URL.revokeObjectURL(S.gifUrls[k]);
        delete S.gifUrls[k];
        delete S.gifs[k];
      }
    });
  }
  function revokeAllGifs() {
    Object.keys(S.gifUrls).forEach(function (k) { URL.revokeObjectURL(S.gifUrls[k]); });
    S.gifUrls = {};
    S.gifs = {};
  }

  function gifUrl(clip) {
    var key = clip.gif_relpath + "#v" + clip.render_version;
    revokeOtherVersions(clip.gif_relpath, key);
    if (!S.gifs[key]) {
      var p = gh(contentPath(clip.gif_relpath) + "?ref=data", { accept: "application/vnd.github.raw+json", as: "blob" })
        .then(function (b) {
          var url = URL.createObjectURL(new Blob([b], { type: "image/gif" }));
          S.gifUrls[key] = url;
          return url;
        });
      S.gifs[key] = p;
      p.catch(function () { delete S.gifs[key]; });
    }
    return S.gifs[key];
  }

  function renderGifInto(container, clip) {
    container.textContent = "";
    if (!clip.gif_relpath) {
      container.appendChild(h("span", { class: "preview-status", text: "Not rendered yet" }));
      return;
    }
    var status = h("span", { class: "preview-status", text: "Loading preview…" });
    container.appendChild(status);
    var load = function () {
      gifUrl(clip).then(function (url) {
        container.textContent = "";
        var img = h("img", { src: url, alt: "Clip #" + clip.id + " (" + clip.show_name + ")", loading: "lazy" });
        if (S.paused) {
          img.addEventListener("load", function () {
            if (!S.paused || !container.isConnected) return;
            var canvas = document.createElement("canvas");
            canvas.width = img.naturalWidth || 320;
            canvas.height = img.naturalHeight || 240;
            canvas.setAttribute("aria-label", "Paused preview of clip #" + clip.id);
            var ctx = canvas.getContext("2d");
            if (ctx) {
              ctx.drawImage(img, 0, 0);
              container.textContent = "";
              container.appendChild(canvas);
            }
          });
        }
        container.appendChild(img);
      }).catch(function (e) {
        container.textContent = "";
        container.appendChild(h("span", { class: "preview-status", text: "Preview failed: " + e.message }));
      });
    };
    if (observer) {
      container.__load = load;
      observer.observe(container);
    } else {
      load();
    }
  }

  var observer = ("IntersectionObserver" in window) ? new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      if (!en.isIntersecting) return;
      observer.unobserve(en.target);
      if (typeof en.target.__load === "function") en.target.__load();
    });
  }, { rootMargin: "200px" }) : null;

  // ------------------------------------------------------------ workflows
  async function dispatch(file, inputs, label) {
    var clean = {};
    Object.keys(inputs).forEach(function (k) { clean[k] = String(inputs[k]); });
    await gh(repoPath() + "/actions/workflows/" + file + "/dispatches", { method: "POST", body: { ref: S.defaultBranch, inputs: clean } });
    toast(label + " started. Watch Jobs for progress.", "ok");
    S.pollUntil = Date.now() + 45000;
    setTimeout(guarded(refreshRuns), 2500);
  }
  function me() { return S.me ? S.me.login : ""; }

  async function refreshRuns() {
    var data = await gh(repoPath() + "/actions/runs?per_page=8");
    S.runs = data.workflow_runs || [];
    var nowActive = {}, finished = false, activeCount = 0;
    S.runs.forEach(function (r) {
      if (ACTIVE_RUN_STATES.indexOf(r.status) >= 0) {
        nowActive[r.id] = true;
        activeCount++;
      }
    });
    Object.keys(S.activeRunIds).forEach(function (id) { if (!nowActive[id]) finished = true; });
    S.activeRunIds = nowActive;
    renderRuns(activeCount);
    if (finished) {
      await loadState();
      if (S.stateText !== S.lastRenderedText) render();
    }
    clearTimeout(S.pollTimer);
    if (activeCount || Date.now() < S.pollUntil) S.pollTimer = setTimeout(guarded(refreshRuns), 6000);
  }

  function renderRuns(activeCount) {
    var dot = $("jobs-dot"), label = $("jobs-label");
    var latest = S.runs[0];
    if (activeCount > 0) {
      dot.className = "job-dot running";
      label.textContent = "Jobs: " + activeCount + " running";
    } else if (latest && latest.conclusion === "failure") {
      dot.className = "job-dot failed";
      label.textContent = "Jobs: last failed";
    } else {
      dot.className = "job-dot";
      label.textContent = "Jobs: idle";
    }

    var ul = $("runs");
    ul.textContent = "";
    if (!S.runs.length) { ul.appendChild(h("li", { class: "attrib", text: "No workflow runs yet." })); return; }
    S.runs.forEach(function (r) {
      var st = r.status === "completed" ? (r.conclusion || "completed") : r.status;
      var icon = st === "success" ? "✓ " : (st === "failure" || st === "cancelled" ? "✕ " : "● ");
      ul.appendChild(h("li", null,
        h("div", null,
          h("strong", { text: (r.name || "workflow") + " #" + r.run_number }), " ",
          h("span", { class: "badge " + st, text: icon + st.replace("_", " ") }),
          h("div", { class: "attrib", text: relTime(r.created_at) })
        ),
        h("a", { class: "wb-btn tiny", href: r.html_url, target: "_blank", rel: "noopener noreferrer", text: "View log" })
      ));
    });
  }

  // ------------------------------------------------------------ filtering & counts
  function clipsFor(tab) {
    var set = {};
    tab.statuses.forEach(function (s) { set[s] = true; });
    return S.state.clips.filter(function (c) { return set[c.status]; });
  }

  function filteredClips(tab) {
    var q = S.filterSearch.trim().toLowerCase();
    var list = clipsFor(tab).filter(function (c) {
      if (S.filterShow && c.show_name !== S.filterShow) return false;
      if (!q) return true;
      var hay = [
        "#" + c.id, c.show_name, c.description, c.caption_text, c.rationale,
        (c.reaction_tags || []).join(" "), (c.show_tags || []).join(" ")
      ].join(" ").toLowerCase();
      return hay.indexOf(q) >= 0;
    }).slice();

    if (S.filterSort === "loop") {
      list.sort(function (a, b) { return (b.loop_quality_score - a.loop_quality_score) || (b.id - a.id); });
    } else if (S.filterSort === "size") {
      list.sort(function (a, b) { return ((a.file_size_bytes || 1e12) - (b.file_size_bytes || 1e12)) || (b.id - a.id); });
    } else {
      list.sort(function (a, b) { return b.id - a.id; });
    }
    return list;
  }

  function syncShowFilterOptions() {
    var sel = $("filter-show"), current = S.filterShow;
    var seen = {}, names = [];
    S.shows.forEach(function (s) { if (!seen[s.name]) { seen[s.name] = true; names.push(s.name); } });
    S.state.clips.forEach(function (c) { if (c.show_name && !seen[c.show_name]) { seen[c.show_name] = true; names.push(c.show_name); } });
    names.sort();
    sel.textContent = "";
    sel.appendChild(h("option", { value: "", text: "All shows" }));
    names.forEach(function (n) { sel.appendChild(h("option", { value: n, text: n })); });
    sel.value = seen[current] ? current : "";
    S.filterShow = sel.value;
    $("filter-clear").hidden = !(S.filterShow || S.filterSearch || S.filterSort !== "newest");
  }

  // ------------------------------------------------------------ rendering
  function switchTab(tabId, focusTab) {
    S.tab = tabId;
    render();
    if (focusTab) {
      var btn = $("tabs").querySelector('[data-tab="' + tabId + '"]');
      if (btn) btn.focus();
    }
  }

  function render() {
    S.lastRenderedText = serializeState(S.state);
    var banner = $("banner");
    if (S.stateMissing) {
      banner.hidden = false;
      banner.textContent = "No data branch found yet. Create it here or run any Hunt/Render action once. ";
      banner.appendChild(h("button", { class: "wb-btn tiny primary", type: "button", onclick: guarded(bootstrapDataBranch), text: "Bootstrap data Branch" }));
    } else {
      banner.hidden = true;
    }

    var counts = {};
    TABS.forEach(function (t) { counts[t.id] = clipsFor(t).length; });
    $("library-readout").hidden = false;
    $("library-readout").textContent = S.state.clips.length + " clips · " + counts.queued + " queued";
    $("queue-count").textContent = String(counts.queued);
    $("tool-queue-badge").textContent = String(counts.queued);
    $("tool-approved-badge").textContent = String(counts.approved);
    $("drawer-badge").textContent = String(counts.queued);
    $("drawer-badge").hidden = counts.queued === 0;

    // Tabs with roving tabindex
    var tabs = $("tabs");
    tabs.textContent = "";
    TABS.forEach(function (t) {
      var selected = t.id === S.tab;
      var btn = h("button", {
        class: "tab", role: "tab", type: "button", "data-tab": t.id,
        "aria-selected": selected ? "true" : "false",
        tabindex: selected ? "0" : "-1",
        onclick: function () { switchTab(t.id, false); }
      },
        h("span", { class: "swatch-dot", style: "background:" + t.color, "aria-hidden": "true" }),
        t.label + " (" + counts[t.id] + ")"
      );
      tabs.appendChild(btn);
    });

    // DPaint Palette Swatch Bar
    var swatches = $("palette-swatches");
    swatches.textContent = "";
    TABS.forEach(function (t) {
      swatches.appendChild(h("button", {
        type: "button",
        class: "swatch-btn" + (t.lightText ? " light-text" : ""),
        style: "background:" + t.color,
        "aria-label": t.fullLabel + ": " + counts[t.id] + " clips",
        title: t.fullLabel + " (" + counts[t.id] + ")",
        text: String(counts[t.id]),
        onclick: function () { switchTab(t.id, false); closeDrawer(); }
      }));
    });

    syncShowFilterOptions();
    renderOnboarding();

    var grid = $("grid");
    grid.textContent = "";
    var tab = TABS.filter(function (t) { return t.id === S.tab; })[0];
    var clips = filteredClips(tab);
    if (!clips.length) {
      grid.appendChild(emptyStateFor(tab, counts));
      return;
    }
    clips.forEach(function (c) { grid.appendChild(card(c)); });
  }

  function emptyStateFor(tab, counts) {
    var box = h("div", { class: "empty-state bevel-out" });
    if (S.filterShow || S.filterSearch) {
      box.appendChild(h("strong", { text: "No clips match the current filter." }));
      box.appendChild(h("button", {
        type: "button", class: "wb-btn", text: "Clear Filters",
        onclick: function () { S.filterShow = ""; S.filterSearch = ""; S.filterSort = "newest"; $("filter-search").value = ""; $("filter-sort").value = "newest"; render(); }
      }));
      return box;
    }
    if (tab.id === "pending_review" && counts.queued > 0) {
      box.appendChild(h("strong", { text: counts.queued + " clip(s) are queued in the burrow and ready to cook." }));
      box.appendChild(h("p", { class: "attrib", text: "*Squeak!* Run Render Next Batch so Gemini picks the looping reaction and FFmpeg builds the GIF." }));
      box.appendChild(h("button", { type: "button", class: "wb-btn primary", text: "Open Render Tool", onclick: function () { selectTool("render"); openDrawer(); } }));
      return box;
    }
    if (tab.id === "pending_review" && !S.state.clips.length) {
      box.appendChild(h("strong", { text: "The burrow's empty — no clips in the library yet!" }));
      box.appendChild(h("p", { class: "attrib", text: "*Squeak!* Help Gordon start by hunting a classic UK TV show, pasting a YouTube URL, or uploading a local .mp4/.webm clip." }));
      box.appendChild(h("div", { class: "card-actions" },
        h("button", { type: "button", class: "wb-btn primary", text: "Hunt a Show", onclick: function () { selectTool("hunt-show"); openDrawer(); } }),
        h("button", { type: "button", class: "wb-btn", text: "Paste YouTube URL", onclick: function () { selectTool("hunt-url"); openDrawer(); } }),
        h("button", { type: "button", class: "wb-btn", text: "Upload Clip", onclick: function () { selectTool("upload"); openDrawer(); } })
      ));
      return box;
    }
    box.appendChild(h("strong", { text: "No clips in " + tab.fullLabel + "." }));
    return box;
  }

  function getDraft(clip) {
    var d = S.drafts[clip.id];
    if (!d || d.version !== clip.render_version) {
      d = S.drafts[clip.id] = {
        version: clip.render_version,
        reaction: (clip.reaction_tags || []).join(", "), show: (clip.show_tags || []).join(", "),
        caption: clip.caption_text || "", start: clip.local_start_sec, end: clip.local_end_sec,
        savedReaction: (clip.reaction_tags || []).join(", "), savedShow: (clip.show_tags || []).join(", ")
      };
    }
    return d;
  }

  function isDirtyTags(d) {
    return parseTagCsv(d.reaction).join(",") !== parseTagCsv(d.savedReaction).join(",") ||
      parseTagCsv(d.show).join(",") !== parseTagCsv(d.savedShow).join(",");
  }

  function sourceBadge(clip, video) {
    if (clip.source_type === "upload") return h("span", { class: "badge", text: "Uploaded Clip" });
    var sec = Math.floor(clip.source_start_sec);
    var base = (video && video.url) || ("https://www.youtube.com/watch?v=" + encodeURIComponent(clip.video_id));
    return h("a", {
      class: "badge", href: base + (base.indexOf("?") >= 0 ? "&" : "?") + "t=" + sec + "s",
      target: "_blank", rel: "noopener noreferrer", text: "YouTube @" + sec + "s"
    });
  }

  function card(clip) {
    var d = getDraft(clip);
    var video = S.state.videos[clip.video_id];
    var dur = clip.gif_relpath ? round1(clip.local_end_sec - clip.local_start_sec) + "s" : null;
    var attrib = [];
    if (clip.submitted_by) attrib.push("Added by " + clip.submitted_by);
    if (clip.reviewed_by) attrib.push("Edited by " + clip.reviewed_by);

    var previewBtn = h("button", {
      type: "button", class: "preview-btn bevel-in",
      "aria-label": "Open Clip #" + clip.id + " in Clip Studio",
      onclick: function () { openStudio(clip.id); }
    });
    renderGifInto(previewBtn, clip);

    var dirty = h("span", { class: "dirty-note", text: isDirtyTags(d) ? "Unsaved tag edits" : "" });
    var reactId = "react-" + clip.id, showId = "show-" + clip.id;
    var reaction = h("input", { id: reactId, type: "text", value: d.reaction, placeholder: "shocked, what, awkward" });
    var show = h("input", { id: showId, type: "text", value: d.show, placeholder: "the really wild show, bbc" });
    var syncDirty = function () { dirty.textContent = isDirtyTags(d) ? "Unsaved tag edits" : ""; };
    reaction.addEventListener("input", function () { d.reaction = reaction.value; syncDirty(); });
    show.addEventListener("input", function () { d.show = show.value; syncDirty(); });

    var el = h("article", { class: "card bevel-out", "data-clip": String(clip.id) },
      previewBtn,
      h("div", { class: "badge-row" },
        h("span", { class: "badge st-" + clip.status, text: "#" + clip.id }),
        h("span", { class: "badge", text: clip.show_name }),
        dur ? h("span", { class: "badge", text: dur }) : null,
        clip.file_size_bytes ? h("span", { class: "badge", text: fmtBytes(clip.file_size_bytes) }) : null,
        clip.loop_quality_score ? h("span", { class: "badge", text: clip.loop_quality_score + "/10" }) : null,
        sourceBadge(clip, video)
      ),
      attrib.length ? h("div", { class: "attrib", text: attrib.join(" · ") }) : null,
      clip.description ? h("div", { class: "attrib", text: clip.description }) : null
    );

    if (clip.status === "failed") {
      el.appendChild(h("div", { class: "err-box", text: "✕ " + (clip.error_message || "Failed") }));
      return el;
    }
    if (clip.status === "candidate" || clip.status === "uploaded_pending_ai") {
      el.appendChild(h("div", { class: "attrib", text: "Waiting for Render Next Batch." + (clip.rationale ? " " + clip.rationale : "") }));
      return el;
    }

    el.appendChild(h("label", { for: reactId }, "Reaction tags (chat discovery)", reaction));
    el.appendChild(h("label", { for: showId }, "Show / archive tags", show));
    el.appendChild(dirty);

    var actions = h("div", { class: "card-actions" });
    actions.appendChild(h("button", { class: "wb-btn tiny", type: "button", text: "Save Tags", onclick: guarded(function () { return saveTags(clip.id, false); }) }));
    actions.appendChild(h("button", { class: "wb-btn tiny", type: "button", text: "Copy Tags", onclick: guarded(function () { return copyTags(d); }) }));
    actions.appendChild(h("button", { class: "wb-btn tiny primary", type: "button", text: clip.raw_clip_relpath ? "Trim & Caption" : "Inspect", onclick: function () { openStudio(clip.id); } }));

    if (clip.status === "pending_review") {
      actions.appendChild(h("button", { class: "wb-btn ok", type: "button", text: "✓ Approve", onclick: guarded(function () { return saveTags(clip.id, "approved"); }) }));
      actions.appendChild(h("button", { class: "wb-btn bad", type: "button", text: "✕ Reject", onclick: guarded(function () { return setStatus(clip.id, "rejected"); }) }));
    } else if (clip.status === "approved" || clip.status === "rejected") {
      actions.appendChild(h("button", { class: "wb-btn", type: "button", text: "Back to Review", onclick: guarded(function () { return setStatus(clip.id, "pending_review"); }) }));
    } else if (clip.status === "published" && clip.giphy_url) {
      actions.appendChild(h("a", { class: "wb-btn primary", href: clip.giphy_url, target: "_blank", rel: "noopener noreferrer", text: "View on GIPHY" }));
    }
    el.appendChild(actions);
    return el;
  }

  // ------------------------------------------------------------ Clip Studio Modal
  function openStudio(clipId) {
    S.studioClipId = clipId;
    renderStudio();
    openModal($("clip-studio"));
  }

  function renderStudio() {
    var clip = findClip(S.state, S.studioClipId);
    if (!clip) { closeModal($("clip-studio")); return; }
    var tab = TABS.filter(function (t) { return t.id === S.tab; })[0];
    var list = filteredClips(tab);
    var idx = -1;
    for (var i = 0; i < list.length; i++) { if (list[i].id === clip.id) { idx = i; break; } }
    $("studio-prev").disabled = idx <= 0;
    $("studio-next").disabled = idx < 0 || idx >= list.length - 1;
    $("studio-title").textContent = "Clip Studio · #" + clip.id + " (" + clip.show_name + ")";

    var d = getDraft(clip);
    var body = $("studio-body");
    body.textContent = "";

    var stage = h("div", { class: "studio-stage bevel-in" });
    var previewWrap = h("div", { style: "width:100%;height:100%;display:flex;align-items:center;justify-content:center;" });
    renderGifInto(previewWrap, clip);
    var capOverlay = h("div", { class: "caption-preview", text: d.caption });
    stage.appendChild(previewWrap);
    stage.appendChild(capOverlay);

    var left = h("div", { class: "tool-stack" },
      stage,
      h("div", { class: "badge-row" },
        h("span", { class: "badge st-" + clip.status, text: clip.status.replace("_", " ") }),
        h("span", { class: "badge", text: round1(clip.local_end_sec - clip.local_start_sec) + "s / raw " + round1(clip.raw_duration_sec) + "s" }),
        clip.file_size_bytes ? h("span", { class: "badge", text: fmtBytes(clip.file_size_bytes) }) : null,
        clip.loop_quality_score ? h("span", { class: "badge", text: "Loop " + clip.loop_quality_score + "/10" }) : null
      ),
      clip.description ? h("p", { class: "attrib", text: clip.description }) : null
    );

    var reactIn = h("input", { id: "st-react", type: "text", value: d.reaction, placeholder: "shocked, what, awkward" });
    var showIn = h("input", { id: "st-show", type: "text", value: d.show, placeholder: "show tags" });
    reactIn.addEventListener("input", function () { d.reaction = reactIn.value; });
    showIn.addEventListener("input", function () { d.show = showIn.value; });

    var right = h("div", { class: "tool-stack" },
      h("label", { for: "st-react" }, "Reaction tags", reactIn),
      h("label", { for: "st-show" }, "Show / archive tags", showIn)
    );

    if (clip.raw_clip_relpath) {
      var capIn = h("input", { id: "st-cap", type: "text", value: d.caption, placeholder: "Optional bottom caption" });
      capIn.addEventListener("input", function () { d.caption = capIn.value; capOverlay.textContent = d.caption; });
      var trimWin = h("div", { class: "trim-window" });
      var trimBar = h("div", { class: "trim-bar", "aria-hidden": "true" }, trimWin);
      var updateBar = function () {
        var max = clip.raw_duration_sec || Math.max(d.end, 1);
        var leftPct = Math.max(0, Math.min(100, (d.start / max) * 100));
        var widthPct = Math.max(2, Math.min(100 - leftPct, ((d.end - d.start) / max) * 100));
        trimWin.style.left = leftPct + "%";
        trimWin.style.width = widthPct + "%";
      };
      updateBar();

      var nudge = function (key, lbl) {
        var inp = h("input", { id: "st-" + key, type: "number", step: "0.1", min: "0", max: String(clip.raw_duration_sec || ""), value: String(d[key]), "aria-label": lbl });
        var set = function (v) {
          var max = clip.raw_duration_sec || Infinity;
          d[key] = round1(Math.min(Math.max(0, v), max));
          inp.value = String(d[key]);
          updateBar();
        };
        inp.addEventListener("input", function () { var v = parseFloat(inp.value); if (!isNaN(v)) { d[key] = v; updateBar(); } });
        return h("div", { class: "nudge-row" },
          h("span", { class: "attrib", text: lbl }),
          h("button", { type: "button", class: "wb-btn tiny", text: "-0.5s", onclick: function () { set((parseFloat(inp.value) || 0) - 0.5); } }),
          inp,
          h("button", { type: "button", class: "wb-btn tiny", text: "+0.5s", onclick: function () { set((parseFloat(inp.value) || 0) + 0.5); } })
        );
      };

      right.appendChild(h("label", { for: "st-cap" }, "Caption overlay (live preview on left)", capIn));
      right.appendChild(trimBar);
      right.appendChild(nudge("start", "Start"));
      right.appendChild(nudge("end", "End"));
      right.appendChild(h("button", {
        type: "button", class: "wb-btn primary full", text: "Apply Trim & Caption (GitHub Action)",
        onclick: guarded(function () { return applyTrim(clip, d).then(function () { closeModal($("clip-studio")); }); })
      }));
    } else if (clip.status !== "published") {
      right.appendChild(h("p", { class: "attrib", text: "Raw source removed; trim and caption are locked." }));
    }

    var btns = h("div", { class: "card-actions" },
      h("button", { type: "button", class: "wb-btn", text: "Save Tags", onclick: guarded(function () { return saveTags(clip.id, false).then(renderStudio); }) }),
      h("button", { type: "button", class: "wb-btn", text: "Copy Tags", onclick: guarded(function () { return copyTags(d); }) })
    );
    if (clip.status === "pending_review") {
      btns.appendChild(h("button", { type: "button", class: "wb-btn ok", text: "✓ Approve", onclick: guarded(function () { return saveTags(clip.id, "approved").then(stepNextOrClose); }) }));
      btns.appendChild(h("button", { type: "button", class: "wb-btn bad", text: "✕ Reject", onclick: guarded(function () { return setStatus(clip.id, "rejected").then(stepNextOrClose); }) }));
    } else if (clip.status === "approved" || clip.status === "rejected") {
      btns.appendChild(h("button", { type: "button", class: "wb-btn", text: "Back to Review", onclick: guarded(function () { return setStatus(clip.id, "pending_review").then(stepNextOrClose); }) }));
    }
    right.appendChild(btns);

    body.appendChild(h("div", { class: "studio-grid" }, left, right));
  }

  function stepNextOrClose() {
    var tab = TABS.filter(function (t) { return t.id === S.tab; })[0];
    var list = filteredClips(tab);
    if (list.length) { S.studioClipId = list[0].id; renderStudio(); }
    else closeModal($("clip-studio"));
  }

  function stepStudio(delta) {
    var tab = TABS.filter(function (t) { return t.id === S.tab; })[0];
    var list = filteredClips(tab);
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === S.studioClipId) {
        var next = list[i + delta];
        if (next) { S.studioClipId = next.id; renderStudio(); }
        return;
      }
    }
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
    toast("Clip #" + id + " moved to " + status.replace("_", " ") + ".", "ok");
  }

  async function copyTags(d) {
    var text = normalizeTags(parseTagCsv(d.reaction).concat(parseTagCsv(d.show))).join(", ");
    try { await navigator.clipboard.writeText(text); }
    catch (e) {
      var ta = h("textarea", { style: "position:fixed;opacity:0" }); ta.value = text;
      document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    toast("Copied " + (text ? text.split(", ").length : 0) + " tags.", "ok");
  }

  async function applyTrim(clip, d) {
    var start = parseFloat(d.start), end = parseFloat(d.end);
    if (isNaN(start) || isNaN(end) || end - start < 0.5) { toast("Trim window must be at least 0.5s.", "warn"); return; }
    await dispatch("render.yml", {
      mode: "rerender_clip", limit: "5", retry_failed: "false", clip_id: clip.id,
      local_start_sec: start, local_end_sec: end, caption_text: d.caption, triggered_by: me()
    }, "Re-render of clip #" + clip.id);
  }

  // ------------------------------------------------------------ workbench & drawer
  function selectTool(toolId) {
    S.activeTool = toolId;
    document.querySelectorAll(".tool-tile").forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-tool") === toolId ? "true" : "false");
    });
    document.querySelectorAll(".tool-pane").forEach(function (pane) {
      pane.hidden = pane.getAttribute("data-pane") !== toolId;
    });
  }

  function openDrawer() {
    if (window.innerWidth >= 1024) return;
    $("toolbox-aside").classList.add("drawer-open");
    $("drawer-backdrop").hidden = false;
    $("btn-tools-drawer").setAttribute("aria-expanded", "true");
    $("btn-close-drawer").focus();
  }
  function closeDrawer() {
    $("toolbox-aside").classList.remove("drawer-open");
    $("drawer-backdrop").hidden = true;
    $("btn-tools-drawer").setAttribute("aria-expanded", "false");
  }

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

  function setUploadFile(file) {
    S.droppedFile = file || null;
    if (!file) { $("up-file-label").textContent = "Drop .mp4/.webm here or click to choose"; return; }
    if (!/\.(mp4|webm)$/i.test(file.name)) {
      $("up-file-label").textContent = "Invalid file type (" + file.name + ") — choose .mp4 or .webm";
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      $("up-file-label").textContent = "Too large (" + fmtBytes(file.size) + " > 20 MB)";
      return;
    }
    $("up-file-label").textContent = file.name + " (" + fmtBytes(file.size) + ")";
  }

  async function uploadClip() {
    var file = $("up-file").files[0] || S.droppedFile;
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
      timeoutMs: 90000,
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
    setUploadFile(null);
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
    S.onboardExported = true;
    try { localStorage.setItem(LS_ONBOARD_EXPORTED, "1"); } catch (e) { /* ignore */ }
    renderOnboarding();
    toast("Tenor pack downloaded.", "ok");
  }

  function wireWorkbench() {
    document.querySelectorAll(".tool-tile").forEach(function (btn) {
      btn.addEventListener("click", function () { selectTool(btn.getAttribute("data-tool")); });
    });

    var dz = $("up-dropzone"), fileIn = $("up-file");
    fileIn.addEventListener("change", function () { setUploadFile(fileIn.files[0]); });
    ["dragenter", "dragover"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.add("dragover"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.remove("dragover"); });
    });
    dz.addEventListener("drop", function (e) {
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) {
        try { var dt = new DataTransfer(); dt.items.add(f); fileIn.files = dt.files; } catch (err) { /* fallback via S.droppedFile */ }
        setUploadFile(f);
      }
    });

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
    bindButton("b-giphy-live", async function () {
      var approvedCount = S.state.clips.filter(function (c) { return c.status === "approved"; }).length;
      if (!approvedCount) { toast("No approved clips to upload.", "warn"); return; }
      var ok = await confirmAction(
        "Publish to GIPHY",
        "Upload up to 10 of your " + approvedCount + " approved clip(s) live to GIPHY? This cannot be undone.",
        "Upload Live",
        "warn"
      );
      if (!ok) return;
      return dispatch("publish.yml", { mode: "giphy_live", triggered_by: me() }, "GIPHY upload");
    });
    bindButton("b-cleanup", async function () {
      var ok = await confirmAction(
        "Clean Up Raw MP4s",
        "Delete raw MP4 source files for approved, rejected, and published clips from the latest commit? Trim and caption editing on those clips will be locked.",
        "Delete Raw MP4s",
        "warn"
      );
      if (!ok) return;
      return dispatch("publish.yml", { mode: "cleanup_raw", triggered_by: me() }, "Raw MP4 cleanup");
    });
    bindButton("b-check-keys", function () {
      return dispatch("check-keys.yml", {}, "API key probe");
    });
  }

  function wireUiControls() {
    $("btn-jobs").addEventListener("click", function () { openModal($("jobs-dialog")); });
    $("btn-refresh-runs").addEventListener("click", guarded(refreshRuns));
    $("btn-help").addEventListener("click", function () { openWizard(null); });
    $("btn-onboard-tour").addEventListener("click", function () { openWizard(null); });
    $("btn-onboard-hide").addEventListener("click", function () { toggleOnboardingBar(true, true); });
    $("wizard-close").addEventListener("click", function () { closeModal($("onboarding-dialog")); });
    $("wizard-prev").addEventListener("click", function () {
      if (S.wizardStep > 1) { S.wizardStep--; renderWizard(); }
    });
    $("wizard-next").addEventListener("click", function () {
      if (S.wizardStep < 4) { S.wizardStep++; renderWizard(); }
      else closeModal($("onboarding-dialog"));
    });
    $("wizard-toggle-bar").addEventListener("click", function () { toggleOnboardingBar(!S.onboardDismissed, false); });
    $("onboarding-dialog").addEventListener("keydown", function (e) {
      var tag = e.target && e.target.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === "ArrowLeft" && S.wizardStep > 1) { e.preventDefault(); S.wizardStep--; renderWizard(); }
      else if (e.key === "ArrowRight" && S.wizardStep < 4) { e.preventDefault(); S.wizardStep++; renderWizard(); }
    });
    $("btn-tools-drawer").addEventListener("click", openDrawer);
    $("btn-close-drawer").addEventListener("click", closeDrawer);
    $("drawer-backdrop").addEventListener("click", closeDrawer);
    $("btn-pause-gifs").addEventListener("click", function () {
      S.paused = !S.paused;
      $("btn-pause-gifs").textContent = S.paused ? "Play GIFs" : "Pause GIFs";
      $("btn-pause-gifs").setAttribute("aria-pressed", S.paused ? "true" : "false");
      render();
    });

    $("filter-show").addEventListener("change", function () { S.filterShow = $("filter-show").value; render(); });
    $("filter-search").addEventListener("input", function () { S.filterSearch = $("filter-search").value; render(); });
    $("filter-sort").addEventListener("change", function () { S.filterSort = $("filter-sort").value; render(); });
    $("filter-clear").addEventListener("click", function () {
      S.filterShow = ""; S.filterSearch = ""; S.filterSort = "newest";
      $("filter-show").value = ""; $("filter-search").value = ""; $("filter-sort").value = "newest";
      render();
    });

    $("tabs").addEventListener("keydown", function (e) {
      var idx = -1;
      for (var i = 0; i < TABS.length; i++) { if (TABS[i].id === S.tab) { idx = i; break; } }
      if (idx < 0) return;
      if (e.key === "ArrowRight") { e.preventDefault(); switchTab(TABS[(idx + 1) % TABS.length].id, true); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); switchTab(TABS[(idx + TABS.length - 1) % TABS.length].id, true); }
      else if (e.key === "Home") { e.preventDefault(); switchTab(TABS[0].id, true); }
      else if (e.key === "End") { e.preventDefault(); switchTab(TABS[TABS.length - 1].id, true); }
    });

    $("studio-prev").addEventListener("click", function () { stepStudio(-1); });
    $("studio-next").addEventListener("click", function () { stepStudio(1); });
    $("clip-studio").addEventListener("keydown", function (e) {
      var tag = e.target && e.target.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === "ArrowLeft") { e.preventDefault(); stepStudio(-1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); stepStudio(1); }
      else if ((e.key === "a" || e.key === "A") && S.studioClipId) {
        var c = findClip(S.state, S.studioClipId);
        if (c && c.status === "pending_review") guarded(function () { return saveTags(c.id, "approved").then(stepNextOrClose); })();
      } else if ((e.key === "r" || e.key === "R") && S.studioClipId) {
        var c2 = findClip(S.state, S.studioClipId);
        if (c2 && c2.status === "pending_review") guarded(function () { return setStatus(c2.id, "rejected").then(stepNextOrClose); })();
      }
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && $("toolbox-aside").classList.contains("drawer-open")) closeDrawer();
    });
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
    revokeAllGifs();
    $("toasts").textContent = "";
    showGate(message || "");
  }

  function showGate(message) {
    closeModal($("onboarding-dialog"));
    $("app").hidden = true;
    ["signout", "btn-jobs", "btn-help", "btn-tools-drawer", "whoami", "repo-label", "library-readout"].forEach(function (id) {
      $(id).hidden = true;
    });
    $("gate-repo").value = localStorage.getItem(LS_REPO) || detectRepo();
    $("gate-error").textContent = message || "";
    $("gate-google-error").textContent = message || "";
    var proxy = S.mode === "proxy";
    $("gate-google").hidden = !proxy;
    $("gate-form").hidden = proxy;
    if (proxy) $("gate-google-btn").setAttribute("href", S.apiBase + "/auth/login");
    openModal($("gate"));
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
      closeModal($("gate"));
      $("app").hidden = true; $("signout").hidden = false;
      var b = $("banner"); b.hidden = false;
      b.textContent = "Could not reach GitHub (" + (e && e.message ? e.message : e) + "). Your saved credentials were kept. ";
      b.appendChild(h("button", { class: "wb-btn tiny primary", type: "button", text: "Retry", onclick: function () { b.hidden = true; start().catch(report); } }));
      return;
    }
    closeModal($("gate"));
    $("app").hidden = false;
    ["signout", "btn-jobs", "btn-help", "btn-tools-drawer", "whoami", "repo-label"].forEach(function (id) {
      $(id).hidden = false;
    });
    $("whoami").textContent = "@" + S.me.login;
    $("repo-label").textContent = S.repo;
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
      bad_state: "Sign-in could not be verified. Please try again.",
      upstream_timeout: "Google sign-in timed out. Please try again."
    };
    return messages[error] || "Sign-in failed (" + error + ").";
  }

  document.addEventListener("DOMContentLoaded", function () {
    installDialogFallbacks();
    try {
      S.onboardDismissed = localStorage.getItem(LS_ONBOARD_HIDDEN) === "1";
      S.onboardExported = localStorage.getItem(LS_ONBOARD_EXPORTED) === "1";
    } catch (e) { /* ignore storage restrictions */ }
    $("gate-form").addEventListener("submit", function (ev) { submitGate(ev).catch(report); });
    $("signout").addEventListener("click", function () { signOut(); });
    wireWorkbench();
    wireUiControls();
    loadConfig().then(function () {
      var problem = captureHash();
      if (problem) { showGate(problem); return null; }
      return start();
    }).catch(function (e) { report(e); });
  });
})();
