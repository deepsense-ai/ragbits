/* ragbits v2 site: shared chrome (header, docs nav, footer), the pixel rabbit, code blocks, TOC. */
(function () {
  "use strict";

  /* ---------------- the rabbit (frames from extensions/rb2-pets/.../petSprites.ts) ---------------- */
  var EARS_UP = ["...oo....oo...", "..ofpo..ofpo..", "..ofpo..ofpo..", "..ofpo..ofpo..", "..ofpo..ofpo..", "..offo..offo..", "...offooffo..."];
  var EARS_FLARED = [".oo........oo.", ".ofpo....ofpo.", "..ofpo..ofpo..", "..ofpo..ofpo..", "..ofpo..ofpo..", "..offo..offo..", "...offooffo..."];
  var EARS_DROOPED = ["..............", "..............", "..............", "ooo........ooo", "ofpoo....oopfo", ".ooffo..offoo.", "...offooffo..."];
  var HEAD_TOP = "..offffffffo..", HEAD = ".offffffffffo.";
  var EYES_OPEN = ".offeffffeffo.", EYES_CLOSED = ".offoffffoffo.";
  var NOSE = ".offffnnffffo.", NOSE_BLUSH = ".osfffnnfffso.", NOSE_LOOK = ".offefnnfeffo.";
  var CHIN = "..offffffffo..";
  var GOG_STRAP = ".ofmmmffmmmfo.", GOG_OPEN = ".ofgegmmgegfo.", GOG_CLOSED = ".ofgogmmgogfo.";
  var BODY = [".offffffffffo.", "offsffffffsffo", "offffffffffffo"];
  var FEET_SIT = [".ofoofffffoofo", "..oo.ooooo.oo."];
  var FEET_TUCK = ["..ooffffffoo..", "....oooooo...."];
  function rabbit(ears, eyes, nose, feet, brow) {
    return ears.concat([HEAD_TOP, brow || HEAD, eyes, nose, CHIN, CHIN], BODY, feet);
  }
  var FEET_TAP = [".ofoofffffoofo", "..oo.ooooo...."];
  var FRAMES = {
    sit: rabbit(EARS_UP, EYES_OPEN, NOSE, FEET_SIT),
    blink: rabbit(EARS_UP, EYES_CLOSED, NOSE, FEET_SIT),
    hop: rabbit(EARS_FLARED, EYES_OPEN, NOSE, FEET_TUCK),
    happy: rabbit(EARS_FLARED, EYES_CLOSED, NOSE_BLUSH, FEET_SIT),
    sad: rabbit(EARS_DROOPED, EYES_OPEN, NOSE, FEET_SIT),
    dazed: rabbit(EARS_DROOPED, EYES_CLOSED, NOSE, FEET_TUCK),
    look: rabbit(EARS_UP, HEAD, NOSE_LOOK, FEET_SIT),
    lookTap: rabbit(EARS_UP, HEAD, NOSE_LOOK, FEET_TAP),
    goggles: rabbit(EARS_UP, GOG_OPEN, NOSE, FEET_SIT, GOG_STRAP),
    gogglesBlink: rabbit(EARS_UP, GOG_CLOSED, NOSE, FEET_SIT, GOG_STRAP),
    gogglesHop: rabbit(EARS_FLARED, GOG_OPEN, NOSE, FEET_TUCK, GOG_STRAP),
    gogglesHappy: rabbit(EARS_FLARED, GOG_CLOSED, NOSE_BLUSH, FEET_SIT, GOG_STRAP)
  };
  var DRIVER = {
    wind: EARS_FLARED.concat([HEAD_TOP, HEAD, EYES_OPEN, NOSE, CHIN, CHIN]),
    happy: EARS_FLARED.concat([HEAD_TOP, HEAD, EYES_CLOSED, NOSE_BLUSH, CHIN, CHIN])
  };
  /* The things the rabbit holds, rides and chases (PROP_FRAMES in petSprites.ts). */
  var PROPS = {
    book: [".ooo....ooo.", "owwwoooowwwo", "owmmwoowmmwo", "owwwwoowwwwo", "owmmwoowmmwo", "owwwwoowwwwo", "oooooooooooo"],
    bookTurning: [".ooo..o.....", "owwwooowo...", "owmmwoowwo..", "owwwwoowwwo.", "owmmwoowmmwo", "owwwwoowwwwo", "oooooooooooo"],
    bookClosed: ["ooooooo", "oppppwo", "oppppwo", "opyypwo", "oppppwo", "oppppwo", "ooooooo"],
    beaker: ["..oooo..", "..ogwo..", "..oggo..", ".oggggo.", ".ollllo.", "ollllllo", "ollwlllo", "ollllllo", ".oooooo."],
    watch: ["..ooo..", "..oyo..", ".ooooo.", "oywwwyo", "oywowyo", "oywwwyo", ".oyyyo.", "..ooo.."],
    car: ["................og......", "...............ogo......", "..ooooooooooooooooooo...", ".opppppppppppppppppppoo.", "opppppppppppppppppppppyo", "opwwwwwwwwwwwwwwwwwwwwpo", "oppppppppppppppppppppppo", "oooottttooooooooottttooo", "...tmtmt.........tmtmt..", "...ttmtt.........ttmtt..", "....ttt...........ttt..."],
    carRolling: ["................og......", "...............ogo......", "..ooooooooooooooooooo...", ".opppppppppppppppppppoo.", "opppppppppppppppppppppyo", "opwwwwwwwwwwwwwwwwwwwwpo", "oppppppppppppppppppppppo", "oooottttooooooooottttooo", "...ttmtt.........ttmtt..", "...tmtmt.........tmtmt..", "....ttt...........ttt..."],
    hat: ["oooooooooooooooo", "otttttttttttttto", "oooooooooooooooo", "...otttttttto...", "...oppppppppo...", "...otttttttto...", "...otttttttto...", "...otttttttto...", "...oooooooooo..."],
    star: ["..y..", "yyyyy", ".yyy.", ".y.y."],
    megaphone: [".......oo", ".....oopo", "ooooopppo", "owwwwpppo", "owwwwpppo", "ooooopppo", ".....oopo", ".......oo"],
    net: ["..oooo....", ".ow..wo...", "ow.ww.wo..", "ow.ww.wo..", ".ow..wo...", "..oooo....", "...od.....", "...od.....", "...od.....", "...od.....", "...od.....", "...oo....."],
    bug: ["o.....o", ".o...o.", "..ooo..", ".orrro.", "orrorro", ".orrro.", "o.o.o.o"],
    bugScurrying: ["o.....o", ".o...o.", "..ooo..", ".orrro.", "orrorro", ".orrro.", ".o.o.o."]
  };
  var HEAD_ONLY = EARS_UP.concat([HEAD_TOP, HEAD, EYES_OPEN, NOSE, CHIN]);

  /* Under the hostapp name the rabbit is the sensei: a red hachimaki with its knot trailing off the
     right edge, a long silver beard, and a black belt. Rows follow rabbit(): 8 is the brow, 11–12 the
     chin, 13–15 the body. The knot draws past the 14-column viewBox; sprite SVGs overflow visibly. */
  var BRAND = window.SITE_BRAND || { key: "ragbits", name: "ragbits", product: "Ragbits", suffix: "v2", full: "Ragbits v2", title: "Ragbits v2" };
  function sensei(rows, band) {
    var r = rows.slice();
    if (band) {
      r[8] = ".orrrrwwrrrrorr";
      r[9] = r[9].slice(0, 14) + "rr";
    }
    if (r.length > 11) r[11] = "..offmwwmffo..";
    if (r.length > 12) r[12] = "..offmwwmffo..";
    if (r.length > 15) {
      r[13] = ".offfmwwmfffo.";
      r[14] = "ottttmwwmtttto";
      r[15] = "offfffmmftftfo";
    }
    return r;
  }
  if (BRAND.key === "hostapp") {
    Object.keys(FRAMES).forEach(function (k) { FRAMES[k] = sensei(FRAMES[k], k.indexOf("goggles") !== 0); });
    DRIVER.wind = sensei(DRIVER.wind, true);
    DRIVER.happy = sensei(DRIVER.happy, true);
    HEAD_ONLY = sensei(HEAD_ONLY, true).concat(["....omwwmo....", ".....owwo.....", "......oo......"]);
  }
  var HEART = [".pp.pp.", "ppppppp", "ppppppp", ".ppppp.", "..ppp..", "...p..."];
  var PALETTE = {
    o: "var(--pet-outline)", e: "var(--pet-eye)", f: "var(--pet-fur)", s: "var(--pet-shade)",
    p: "var(--pet-accent)", n: "var(--pet-accent)", m: "#a3abbd", d: "#5b6475", g: "#bfe6ff", h: "var(--pet-heart)",
    w: "#ffffff", y: "#ffc93c", l: "var(--liquid, #3ddc97)", t: "#2d2d3a", r: "#e5233f"
  };
  var SVGNS = "http://www.w3.org/2000/svg";

  function draw(rows, palette) {
    var svg = document.createElementNS(SVGNS, "svg");
    svg.setAttribute("viewBox", "0 0 " + rows[0].length + " " + rows.length);
    svg.setAttribute("shape-rendering", "crispEdges");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    svg.style.setProperty("--cols", rows[0].length);
    svg.style.setProperty("--rows", rows.length);
    rows.forEach(function (row, y) {
      for (var x = 0; x < row.length; x++) {
        var k = row[x];
        if (k === ".") continue;
        // merge horizontal runs of one colour into one rect
        var w = 1;
        while (x + w < row.length && row[x + w] === k) w++;
        var r = document.createElementNS(SVGNS, "rect");
        r.setAttribute("x", x); r.setAttribute("y", y); r.setAttribute("width", w); r.setAttribute("height", 1.02);
        r.setAttribute("style", "fill:" + ((palette || PALETTE)[k] || PALETTE.o));
        svg.appendChild(r);
        x += w - 1;
      }
    });
    return svg;
  }

  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function mountPet(el) {
    var kind = el.getAttribute("data-pet") || "sit";
    var setFrame = function (name) {
      el.textContent = "";
      el.appendChild(draw(name === "head" ? HEAD_ONLY : FRAMES[name] || FRAMES.sit));
      el.setAttribute("data-frame", name);
    };
    setFrame(kind);
    if (kind === "head") return;
    var base = kind;
    var blinkOf = { sit: "blink", goggles: "gogglesBlink", look: "look", sad: "sad", happy: "happy" };
    var busy = false;
    if (!reduced && el.hasAttribute("data-idle")) {
      setInterval(function () {
        if (busy || document.hidden) return;
        setFrame(blinkOf[base] || "blink");
        setTimeout(function () { if (!busy) setFrame(base); }, 160);
      }, 3200 + Math.random() * 2000);
    }
    if (el.hasAttribute("data-pettable")) {
      el.setAttribute("role", "button");
      el.setAttribute("tabindex", "0");
      el.setAttribute("aria-label", "Pet the rabbit");
      var pet = function () {
        if (busy) return;
        busy = true;
        var seq = reduced ? ["happy"] : ["hop", "happy", "hop", "happy"];
        var i = 0;
        (function next() {
          if (i < seq.length) { setFrame(base.indexOf("goggles") === 0 && seq[i] === "happy" ? "gogglesHappy" : seq[i]); i++; setTimeout(next, 170); }
          else { setTimeout(function () { setFrame(base); busy = false; }, 420); }
        })();
        heart(el);
        var bubble = el.parentElement && el.parentElement.querySelector("[data-bubble]");
        if (bubble) rotateBubble(bubble);
      };
      el.addEventListener("click", pet);
      el.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pet(); } });
    }
  }

  function heart(el) {
    var h = document.createElement("span");
    h.className = "pet-heart";
    h.appendChild(draw(HEART, { p: "var(--pet-heart)" }));
    var host = el.parentElement;
    if (getComputedStyle(host).position === "static") host.style.position = "relative";
    h.style.left = el.offsetLeft + el.offsetWidth / 2 - 11 + "px";
    h.style.top = el.offsetTop - 6 + "px";
    host.appendChild(h);
    setTimeout(function () { h.remove(); }, 1200);
  }

  var LINES = [
    "@app.agent — any SDK, one wire.",
    "Every turn recorded. Replay it exactly.",
    "Installed means on. Configured means yours.",
    "Erase a conversation; extensions erase theirs too.",
    "Slack and the web, same agent, same history.",
    "Score real conversations in the console."
  ];
  var lineIdx = 0;
  function rotateBubble(b) { lineIdx = (lineIdx + 1) % LINES.length; b.textContent = LINES[lineIdx]; }

  /* ---------------- theme ---------------- */
  function getStored() { try { return localStorage.getItem("rb-theme"); } catch (e) { return null; } }
  function setStored(v) { try { if (v) localStorage.setItem("rb-theme", v); else localStorage.removeItem("rb-theme"); } catch (e) {} }
  var stored = getStored();
  if (stored === "light") document.documentElement.setAttribute("data-theme", "light");

  var ICONS = {
    light: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
    dark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>',
    menu: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 7h16M4 12h16M4 17h16"/></svg>',
    gh: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2a10 10 0 0 0-3.2 19.5c.5.1.7-.2.7-.5v-1.7c-2.8.6-3.4-1.3-3.4-1.3-.5-1.2-1.1-1.5-1.1-1.5-.9-.6.1-.6.1-.6 1 .1 1.5 1 1.5 1 .9 1.5 2.4 1.1 2.9.8.1-.7.4-1.1.7-1.3-2.2-.3-4.6-1.1-4.6-5 0-1.1.4-2 1-2.7-.1-.3-.4-1.3.1-2.7 0 0 .8-.3 2.8 1a9.6 9.6 0 0 1 5 0c1.9-1.3 2.8-1 2.8-1 .5 1.4.2 2.4.1 2.7.6.7 1 1.6 1 2.7 0 3.9-2.4 4.7-4.6 5 .4.3.7.9.7 1.9v2.8c0 .3.2.6.7.5A10 10 0 0 0 12 2z"/></svg>'
  };
  function currentMode() { return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark"; }

  /* ---------------- chrome ---------------- */
  var REPO = "https://github.com/deepsense-ai/ragbits";
  /* The shipped extensions, in the order their pages follow each other. Each has a page ext-<id>.html
     (an underscore in the id is a hyphen in the file name). */
  var EXT_GROUPS = [
    ["Who is asking", ["auth", "permissions"]],
    ["In the conversation", ["connections", "skills", "memory", "vector_store", "files", "breakdown"]],
    ["Around the chat", ["settings", "onboarding", "pets", "search", "shares", "voice"]],
    ["Hearing back", ["feedback", "bugreports"]],
    ["Quality and operations", ["annotations", "analytics", "evaluations", "experiments", "simulations", "workflows", "otel"]]
  ];
  function extPage(id) { return "ext-" + id.replace(/_/g, "-") + ".html"; }
  var EXT_ITEMS = [["extensions.html", "Overview"]];
  EXT_GROUPS.forEach(function (g) {
    EXT_ITEMS.push([null, g[0]]);
    g[1].forEach(function (id) { EXT_ITEMS.push([extPage(id), id]); });
  });
  var NAV = [
    { title: "Get started", items: [
      ["docs.html", "Overview"],
      ["tutorial-first-agent.html", "Your first agent", "Tutorial"]
    ] },
    { title: "Guides", items: [
      ["agents.html", "Setting up an agent"],
      ["app-hooks.html", "App hooks"],
      ["subagents.html", "Sub-agents"],
      ["conversation-record.html", "The conversation record"],
      ["context-limits.html", "Context limits"],
      ["evaluation.html", "Evaluation"],
      ["insights.html", "Insights"],
      ["annotation-dimensions.html", "Annotation dimensions"],
      ["analytics-datasets.html", "Analytics datasets"]
    ] },
    { title: "Channels", items: [
      ["channels.html", "Overview"],
      ["channel-slack.html", "Slack"],
      ["channel-mcp.html", "MCP"],
      ["channel-desktop.html", "Desktop app"],
      ["embed.html", "Embed the chat"]
    ] },
    /* folded: away from the extension pages the sidebar shows only the first entry */
    { title: "Extensions", folded: true, items: EXT_ITEMS },
    { title: "Build", items: [
      ["tutorial-build-extension.html", "Build an extension", "Tutorial"],
      ["extension-reference.html", "Extension reference"],
      ["chat-plugins.html", "Extend the chat UI"],
      ["themes.html", "Themes"],
      ["write-an-adapter.html", "Write an adapter"]
    ] },
    { title: "Operate", items: [
      ["operate.html", "Run a project"],
      ["operate-configure.html", "Configure a deployment"],
      ["operate-rollouts.html", "Revisions and rollouts"],
      ["operate-access.html", "Operator access"],
      ["sign-in.html", "Sign-in providers"],
      ["retention.html", "Retention and erasure"],
      ["credential-screening.html", "Credential screening"],
      ["operate-health.html", "Health and metrics"],
      ["cli.html", "CLI reference"]
    ] },
    { title: "Coding agents", items: [
      ["skills.html", "Agent skills"]
    ] }
  ];
  var here = (location.pathname.split("/").pop() || "index.html");
  if (here.indexOf(".") === -1) here = "index.html";
  var inExtensions = EXT_ITEMS.some(function (it) { return it[0] === here; });

  function header() {
    var el = document.getElementById("site-header");
    if (!el) return;
    var tutPages = ["tutorial-first-agent.html", "tutorial-build-extension.html"];
    var docsPages = [];
    NAV.forEach(function (sec) {
      if (sec.folded) return;
      sec.items.forEach(function (it) { if (tutPages.indexOf(it[0]) === -1 && it[0] !== "skills.html") docsPages.push(it[0]); });
    });
    function cur(list) { return list.indexOf(here) !== -1 ? ' aria-current="page"' : ""; }
    var isDocs = !!document.querySelector(".docs");
    el.className = "site-header";
    el.innerHTML =
      '<div class="wrap">' +
      (isDocs ? '<button class="icon-btn menu-btn" type="button" id="menu-btn" aria-label="Open navigation" aria-expanded="false">' + ICONS.menu + "</button>" : "") +
      '<a class="brand" href="index.html" aria-label="' + BRAND.name + ' v2 home"><span class="pet" data-pet="head"></span>' + BRAND.name + ' <span class="v">v2</span></a>' +
      '<nav class="site-nav" aria-label="Main">' +
      '<a href="docs.html"' + cur(docsPages) + ">Docs</a>" +
      '<a href="tutorial-first-agent.html"' + cur(tutPages) + ">Tutorials</a>" +
      '<a href="extensions.html"' + (inExtensions ? ' aria-current="page"' : "") + ">Extensions</a>" +
      '<a href="skills.html"' + cur(["skills.html"]) + ">Agent skills</a>" +
      "</nav>" +
      '<div class="header-tools">' +
      '<a class="by-ds" href="https://deepsense.ai" target="_blank" rel="noopener">by <b>deepsense.ai</b></a>' +
      '<a class="icon-btn" href="' + REPO + '" target="_blank" rel="noopener" aria-label="Source on GitHub">' + ICONS.gh + "</a>" +
      '<button class="icon-btn" type="button" id="theme-btn"></button>' +
      "</div></div>";
    var tb = document.getElementById("theme-btn");
    function paint() {
      var m = currentMode();
      tb.innerHTML = ICONS[m === "dark" ? "light" : "dark"];
      tb.setAttribute("aria-label", m === "dark" ? "Switch to light theme" : "Switch to dark theme");
      tb.title = tb.getAttribute("aria-label");
    }
    paint();
    tb.addEventListener("click", function () {
      var next = currentMode() === "dark" ? "light" : "dark";
      if (next === "dark") document.documentElement.removeAttribute("data-theme");
      else document.documentElement.setAttribute("data-theme", "light");
      setStored(next === "dark" ? null : "light");
      paint();
    });
    var mb = document.getElementById("menu-btn");
    if (mb) {
      var scrim = document.createElement("div");
      scrim.className = "mobile-scrim";
      document.body.appendChild(scrim);
      var toggle = function (open) {
        document.body.classList.toggle("nav-open", open);
        mb.setAttribute("aria-expanded", open ? "true" : "false");
      };
      mb.addEventListener("click", function () { toggle(!document.body.classList.contains("nav-open")); });
      scrim.addEventListener("click", function () { toggle(false); });
    }
  }

  function sidebar() {
    var el = document.getElementById("sidebar");
    if (!el) return;
    el.className = "sidebar";
    el.setAttribute("aria-label", "Documentation");
    var html = "";
    NAV.forEach(function (sec) {
      var open = !sec.folded || sec.items.some(function (it) { return it[0] === here; });
      html += "<h4>" + sec.title + "</h4><ul>";
      (open ? sec.items : sec.items.slice(0, 1)).forEach(function (it) {
        if (!it[0]) { html += '<li class="sub">' + it[1] + "</li>"; return; }
        html += '<li><a href="' + it[0] + '"' + (it[0] === here ? ' aria-current="page"' : "") + ">" + it[1] +
          (it[2] ? '<span class="badge">' + it[2] + "</span>" : "") + "</a></li>";
      });
      if (!open) html += '<li><a class="more" href="' + sec.items[0][0] + '#catalog">All ' + sec.items.filter(function (it) { return it[0]; }).length + " pages →</a></li>";
      html += "</ul>";
    });
    html += '<div class="sidebar-pet"><span class="pet" data-pet="look" data-idle data-pettable></span><span>Stuck? The skills page<br>teaches your coding agent.</span></div>';
    el.innerHTML = html;
    var cur = el.querySelector('[aria-current="page"]');
    if (cur && cur.offsetTop > el.clientHeight - 80) el.scrollTop = cur.offsetTop - el.clientHeight / 2;
  }

  /* An extension page's Previous / Next, from the order in EXT_GROUPS: <div class="next" data-ext-next></div>. */
  function extNext() {
    var el = document.querySelector("[data-ext-next]");
    if (!el) return;
    var pages = EXT_ITEMS.filter(function (it) { return it[0]; });
    var i = pages.map(function (it) { return it[0]; }).indexOf(here);
    if (i === -1) return;
    var prev = pages[i - 1], next = pages[i + 1];
    el.innerHTML = (prev ? '<a href="' + prev[0] + '"><small>Previous</small>' + (i === 1 ? "Extensions overview" : prev[1]) + "</a>" : "") +
      (next ? '<a class="fwd" href="' + next[0] + '"><small>Next</small>' + next[1] + " →</a>"
            : '<a class="fwd" href="tutorial-build-extension.html"><small>Next</small>Tutorial: build an extension →</a>');
  }

  function footer() {
    var el = document.getElementById("site-footer");
    if (!el) return;
    el.className = "site-footer";
    el.innerHTML =
      '<div class="wrap"><div><span class="ds">deepsense.ai</span> · ' + BRAND.name + ' v2. Python packages ship under the working name <code>ragbits</code>.' +
      '<span class="brand-switch" aria-label="Site name">' + Object.keys(window.SITE_BRANDS || {}).map(function (k) {
        return '<a href="?brand=' + k + '"' + (k === BRAND.key ? ' aria-current="true"' : "") + ">" + k + "</a>";
      }).join("") + "</span></div>" +
      '<nav aria-label="Footer"><a href="docs.html">Docs</a><a href="tutorial-first-agent.html">Tutorials</a><a href="extensions.html">Extensions</a><a href="skills.html">Agent skills</a>' +
      '<a href="' + REPO + '" target="_blank" rel="noopener">GitHub</a><a href="https://deepsense.ai" target="_blank" rel="noopener">deepsense.ai</a></nav></div>';
  }

  /* ---------------- article helpers ---------------- */
  function slug(s) { return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""); }

  /* The installer is served by this website (bin/serve_website.py, ADR 0277), so a command that
     fetches it names the origin this page came from. Pages write the origin as `<site>`; opened
     from disk there is no origin to name, and the placeholder stays. */
  function siteOrigin() {
    if (!/^https?:$/.test(location.protocol)) return;
    document.querySelectorAll("code, [data-install]").forEach(function (el) {
      if (el.children.length === 0 && el.textContent.indexOf("<site>") !== -1) {
        el.textContent = el.textContent.split("<site>").join(location.origin);
      }
    });
  }

  function codeBlocks() {
    document.querySelectorAll("pre[data-lang]").forEach(function (pre) {
      if (pre.parentElement.classList.contains("code")) return;
      var box = document.createElement("div");
      box.className = "code";
      var bar = document.createElement("div");
      bar.className = "bar";
      var file = pre.getAttribute("data-file");
      bar.innerHTML = (file ? '<span class="file">' + file + "</span>" : "<span>" + pre.getAttribute("data-lang") + "</span>") + '<button type="button">Copy</button>';
      pre.parentNode.insertBefore(box, pre);
      box.appendChild(bar);
      box.appendChild(pre);
      var code = pre.querySelector("code") || pre;
      var lang = pre.getAttribute("data-lang");
      if (window.hljs && lang !== "text") {
        code.classList.add("language-" + (lang === "toml" ? "ini" : lang === "tsx" ? "typescript" : lang));
        try { window.hljs.highlightElement(code); } catch (e) {}
      }
      var btn = bar.querySelector("button");
      btn.addEventListener("click", function () {
        var text = code.innerText;
        var done = function () { btn.textContent = "Copied"; setTimeout(function () { btn.textContent = "Copy"; }, 1400); };
        try {
          navigator.clipboard.writeText(text).then(done, function () { selectText(code); btn.textContent = "Press ⌘/Ctrl+C"; });
        } catch (e) { selectText(code); btn.textContent = "Press ⌘/Ctrl+C"; }
      });
    });
  }
  function selectText(node) {
    var r = document.createRange(); r.selectNodeContents(node);
    var s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
  }

  function toc() {
    var art = document.querySelector(".article");
    var el = document.getElementById("toc");
    if (!art) return;
    var hs = art.querySelectorAll("h2, h3");
    var items = [];
    hs.forEach(function (h) {
      if (!h.id) h.id = slug(h.textContent);
      var a = document.createElement("a");
      a.className = "anchor"; a.href = "#" + h.id; a.textContent = "#"; a.setAttribute("aria-label", "Link to this section");
      h.appendChild(a);
      if (h.tagName === "H2") items.push(h);
    });
    if (!el || !items.length) return;
    el.className = "toc";
    el.setAttribute("aria-label", "On this page");
    el.innerHTML = '<div class="eyebrow">On this page</div><ol>' + items.map(function (h) {
      return '<li><a href="#' + h.id + '">' + h.firstChild.textContent + "</a></li>";
    }).join("") + "</ol>";
    var links = el.querySelectorAll("a");
    if ("IntersectionObserver" in window) {
      var obs = new IntersectionObserver(function (entries) {
        entries.forEach(function (en) {
          if (en.isIntersecting) {
            links.forEach(function (l) { l.classList.toggle("active", l.getAttribute("href") === "#" + en.target.id); });
          }
        });
      }, { rootMargin: "-70px 0px -70% 0px" });
      items.forEach(function (h) { obs.observe(h); });
    }
  }

  function skillViewers() {
    document.querySelectorAll("details[data-skill]").forEach(function (d) {
      var loaded = false;
      d.addEventListener("toggle", function () {
        if (!d.open || loaded) return;
        loaded = true;
        var path = d.getAttribute("data-skill");
        var pre = d.querySelector("pre code");
        var tries = [path, "../" + path];
        (function attempt(i) {
          if (i >= tries.length) {
            pre.textContent = "Could not load " + path + " here. Open it on GitHub: " + REPO + "/blob/main/" + path;
            return;
          }
          fetch(tries[i]).then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
            .then(function (t) { pre.textContent = t; })
            .catch(function () { attempt(i + 1); });
        })(0);
      });
    });
  }

  /* ---------------- the landing tour: the rabbit walks through the product ---------------- */
  function sp(rows, cls) {
    var s = document.createElement("span");
    s.className = "sp " + (cls || "");
    if (rows) s.appendChild(draw(rows));
    return s;
  }
  function swap(el, rows) { el.replaceChildren(draw(rows)); }

  var HOP_F = ["hop", "sit"], GHOP_F = ["gogglesHop", "goggles"];
  /* Each scene: where the rabbit stands (x, % of the stage), what it carries (mode), its beats,
     and the caption. A beat holds a frame (or frames to alternate) for `ms`; the optional keys
     move the rabbit (x) or the bug (bx), set the book, set a pose CSS reacts to, or throw an fx. */
  var SCENES = {
    chat: { x: 14, mode: "plain", tab: "web chat", url: "helpdesk.acme.dev/c/4182",
      beats: [
        { f: "sit", ms: 500 }, { f: ["look", "lookTap"], ms: 2600 }, { f: "blink", ms: 140 },
        { f: "look", ms: 900 }, { f: "happy", ms: 1300, fx: "heart" }, { f: "sit", ms: 700 }
      ] },
    memory: { x: 74, mode: "book", tab: "memory", url: "helpdesk.acme.dev/c/4182?panel=memory",
      beats: [
        { f: "look", book: "open", ms: 1300 }, { f: "look", book: "turn", ms: 420 }, { f: "look", book: "open", ms: 1100 },
        { f: "blink", ms: 140 }, { f: "look", book: "turn", ms: 420 }, { f: "look", book: "open", ms: 900 },
        { f: "happy", book: "shut", ms: 1300, fx: "heart" }
      ] },
    feedback: { x: 18, mode: "net", tab: "feedback", url: "helpdesk.acme.dev/c/4182#m-7",
      beats: [
        { f: "sit", ms: 400, bx: 42, pose: "bug-in" },
        { f: HOP_F, ms: 1300, x: 50, bx: 68 },
        { f: "hop", ms: 500, x: 60, pose: "swoop" },
        { f: "happy", ms: 1400, pose: "caught" },
        { f: "look", ms: 800, pose: "caught" },
        { f: "look", ms: 800, bx: 104, pose: "escape" },
        { f: "sad", ms: 900 }, { f: "sit", ms: 500 }
      ] },
    analytics: { x: 82, mode: "lab", tab: "console", url: "console.acme.dev/analytics",
      beats: [
        { f: "goggles", ms: 1700 }, { f: "gogglesBlink", ms: 140 }, { f: "goggles", ms: 1100 },
        { f: "goggles", ms: 900, pose: "jiggle" }, { f: "gogglesHop", ms: 900, pose: "poof", fx: "poof" },
        { f: "gogglesHappy", ms: 1500, fx: "heart" }
      ] },
    connections: { x: 50, mode: "car", tab: "connections", url: "helpdesk.acme.dev/settings/connections",
      beats: [
        { f: "hop", ms: 0, x: -14, instant: true },
        { f: "hop", ms: 950, x: 50, pose: "roll" },
        { f: "hop", ms: 320, pose: "skid", fx: "dust" },
        { f: "happy", ms: 2300, fx: "heart" },
        { f: "hop", ms: 500, pose: "rev" },
        { f: "hop", ms: 850, x: 116, pose: "roll", fx: "dust" }
      ] },
    slack: { x: 22, mode: "mega", tab: "#support", url: "acme.slack.com/archives/support",
      beats: [
        { f: "sit", ms: 900 }, { f: "hop", ms: 600, pose: "shout" }, { f: "sit", ms: 700 },
        { f: "hop", ms: 600, pose: "shout" }, { f: "blink", ms: 140 }, { f: "happy", ms: 1500, fx: "heart" },
        { f: "sit", ms: 700 }
      ] },
    replay: { x: 46, mode: "watch", tab: "turn record", url: "console.acme.dev/turns/t_8f21",
      beats: [
        { f: ["look", "lookTap"], ms: 3200 }, { f: "hop", ms: 800, pose: "ring", fx: "bang" },
        { f: "happy", ms: 1500, fx: "heart" }, { f: "sit", ms: 700 }
      ] }
  };

  function tour(root) {
    var screens = Array.prototype.slice.call(root.querySelectorAll(".scr"));
    var keys = screens.map(function (s) { return s.getAttribute("data-key"); });
    var floor = root.querySelector(".tour-floor");
    var steps = root.querySelector(".tour-steps");
    var cap = root.querySelector(".tour-cap");
    var tab = root.querySelector("[data-tab]"), url = root.querySelector("[data-url]");

    /* the actor and everything it can carry */
    var actor = document.createElement("div");
    actor.className = "actor";
    actor.setAttribute("aria-hidden", "true");
    var body = sp(FRAMES.sit, "body");
    var driver = sp(DRIVER.wind, "driver");
    var car = sp(PROPS.car, "car");
    var lines = document.createElement("span"); lines.className = "lines"; lines.innerHTML = "<i></i><i></i><i></i>";
    var book = sp(PROPS.book, "p-book");
    var net = document.createElement("span"); net.className = "p-net"; net.appendChild(sp(PROPS.net, "net-sp"));
    var netted = sp(PROPS.bug, "netted"); net.appendChild(netted);
    var beaker = document.createElement("span"); beaker.className = "p-beaker";
    beaker.appendChild(sp(PROPS.beaker)); beaker.insertAdjacentHTML("beforeend", '<span class="bubbles"><i></i><i></i><i></i></span><span class="smoke"><i></i><i></i><i></i><i></i><i></i></span>');
    var watch = document.createElement("span"); watch.className = "p-watch";
    watch.appendChild(sp(PROPS.watch)); watch.insertAdjacentHTML("beforeend", '<i class="hand"></i>');
    var mega = document.createElement("span"); mega.className = "p-mega";
    mega.appendChild(sp(PROPS.megaphone)); mega.insertAdjacentHTML("beforeend", '<span class="waves"><i></i><i></i><i></i></span>');
    var fx = document.createElement("span"); fx.className = "fx";
    [body, driver, car, lines, book, net, beaker, watch, mega, fx].forEach(function (n) { actor.appendChild(n); });
    var bug = sp(PROPS.bug, "floor-bug");
    floor.appendChild(bug);
    floor.appendChild(actor);

    var idx = -1, timers = [], alt = null, roll = null, scurry = null, visible = true, pending = false;
    var x = SCENES[keys[0]].x;
    function later(fn, ms) { timers.push(setTimeout(fn, ms)); }
    function stop() {
      timers.forEach(clearTimeout); timers = [];
      clearInterval(alt); clearInterval(roll); clearInterval(scurry);
    }
    function frameOf(name) {
      if (actor.getAttribute("data-mode") === "lab" && FRAMES["goggles" + name.charAt(0).toUpperCase() + name.slice(1)]) {
        return FRAMES["goggles" + name.charAt(0).toUpperCase() + name.slice(1)];
      }
      return FRAMES[name] || FRAMES.sit;
    }
    function setFrame(name) {
      swap(body, frameOf(name));
      swap(driver, name === "happy" ? DRIVER.happy : DRIVER.wind);
    }
    function moveTo(nx, ms) {
      actor.style.transitionDuration = (ms || 0) + "ms";
      actor.style.setProperty("--x", nx);
      x = nx;
    }
    function moveBug(nx, ms) {
      bug.style.transitionDuration = (ms || 0) + "ms";
      bug.style.setProperty("--x", nx);
    }
    function throwFx(kind) {
      var n = document.createElement("span");
      n.className = "fx-" + kind;
      if (kind === "heart") n.appendChild(draw(HEART, { p: "var(--pet-heart)" }));
      else if (kind === "bang") n.textContent = "!";
      else if (kind === "dust") n.innerHTML = "<i></i><i></i><i></i><i></i><i></i>";
      else if (kind === "poof") n.innerHTML = "";
      fx.appendChild(n);
      setTimeout(function () { n.remove(); }, 1400);
    }
    function apply(b) {
      clearInterval(alt);
      if (Array.isArray(b.f)) {
        var k = 0; setFrame(b.f[0]);
        if (!reduced) alt = setInterval(function () { k = (k + 1) % b.f.length; setFrame(b.f[k]); }, 230);
      } else setFrame(b.f);
      if (b.x !== undefined) moveTo(b.x, b.instant || reduced ? 0 : b.ms);
      if (b.bx !== undefined) moveBug(b.bx, reduced ? 0 : b.ms);
      if (b.book) swap(book, b.book === "turn" ? PROPS.bookTurning : b.book === "shut" ? PROPS.bookClosed : PROPS.book);
      actor.setAttribute("data-pose", b.pose || "");
      floor.setAttribute("data-pose", b.pose || "");
      clearInterval(roll);
      if (b.pose === "roll" && !reduced) {
        var r = false;
        roll = setInterval(function () { r = !r; swap(car, r ? PROPS.carRolling : PROPS.car); }, 70);
      }
      if (b.fx && !reduced) throwFx(b.fx);
    }

    /* the screen's own timeline: [data-on="ms|ms"] adds lit/s1/s2…, [data-type] types, [data-count] counts */
    function playScreen(scr, offset) {
      scr.querySelectorAll("[data-on]").forEach(function (el) {
        el.classList.remove("lit", "s1", "s2", "s3");
        el.getAttribute("data-on").split("|").forEach(function (t, i) {
          var go = function () { el.classList.add("lit", "s" + (i + 1)); };
          if (reduced) go(); else later(go, offset + +t);
        });
      });
      scr.querySelectorAll("[data-type]").forEach(function (el) {
        if (!el.hasAttribute("data-full")) el.setAttribute("data-full", el.textContent);
        var full = el.getAttribute("data-full");
        if (reduced) { el.textContent = full; return; }
        el.textContent = ""; el.classList.remove("typing");
        later(function () {
          var i = 0; el.classList.add("typing");
          (function tick() {
            i += 2; el.textContent = full.slice(0, i);
            if (i < full.length) timers.push(setTimeout(tick, 24));
            else el.classList.remove("typing");
          })();
        }, offset + +el.getAttribute("data-type"));
      });
      scr.querySelectorAll("[data-count]").forEach(function (el) {
        var to = +el.getAttribute("data-count"), dec = +(el.getAttribute("data-dec") || 0);
        var pre = el.getAttribute("data-pre") || "", suf = el.getAttribute("data-suf") || "";
        var fmt = function (v) { return pre + (dec ? v.toFixed(dec) : Math.round(v).toLocaleString("en-US")) + suf; };
        if (reduced) { el.textContent = fmt(to); return; }
        var from = +(el.getAttribute("data-from") || 0);
        el.textContent = fmt(from);
        later(function () {
          var t0 = performance.now();
          (function tick(now) {
            var p = Math.min(1, (now - t0) / 1100), e = 1 - Math.pow(1 - p, 3);
            el.textContent = fmt(from + (to - from) * e);
            if (p < 1) requestAnimationFrame(tick);
          })(t0);
        }, offset + +(el.getAttribute("data-at") || 0));
      });
    }

    function play(i) {
      stop();
      idx = i;
      var key = keys[i], cfg = SCENES[key];
      screens.forEach(function (s, j) { s.classList.toggle("on", j === i); s.setAttribute("aria-hidden", j === i ? "false" : "true"); });
      tab.textContent = cfg.tab; url.textContent = cfg.url;
      root.setAttribute("data-scene", key);
      steps.querySelectorAll("button").forEach(function (b, j) {
        b.setAttribute("aria-selected", j === i ? "true" : "false");
        b.classList.remove("run");
      });
      var btn = steps.querySelectorAll("button")[i];
      var src = cap.querySelector('[data-cap="' + key + '"]');
      cap.querySelector(".cap-n").textContent = String(i + 1).padStart(2, "0") + " / " + String(keys.length).padStart(2, "0") + " · " + src.getAttribute("data-kicker");
      cap.querySelector(".cap-t").textContent = src.getAttribute("data-title");
      cap.querySelector(".cap-d").textContent = src.textContent;

      bug.hidden = key !== "feedback";
      clearInterval(scurry);
      if (key === "feedback") {
        moveBug(-10, 0);
        if (!reduced) { var sc = false; scurry = setInterval(function () { sc = !sc; swap(bug, sc ? PROPS.bugScurrying : PROPS.bug); }, 110); }
      }

      var beats = cfg.beats.slice(), t = 0, move = 0;
      if (cfg.mode !== "car") {
        if (x > 100 || x < 0) moveTo(-10, 0);
        actor.setAttribute("data-mode", cfg.mode);
        if (Math.abs(x - cfg.x) > 1 && !reduced) {
          move = 950;
          beats.unshift({ f: cfg.mode === "lab" ? GHOP_F : HOP_F, ms: move, x: cfg.x, pose: "hopping" });
        } else moveTo(cfg.x, 0);
      } else actor.setAttribute("data-mode", "car");

      if (reduced) {
        // one still picture per scene: the last pose, everything revealed
        var last = cfg.beats[cfg.beats.length - 2] || cfg.beats[0];
        apply({ f: Array.isArray(last.f) ? last.f[0] : last.f, book: last.book });
        actor.setAttribute("data-mode", cfg.mode === "car" ? "plain" : cfg.mode);
        moveTo(cfg.x, 0);
        if (key === "feedback") moveBug(80, 0);
        playScreen(screens[i], 0);
        return;
      }
      void btn.offsetWidth;
      var total = beats.reduce(function (a, b) { return a + b.ms; }, 0);
      btn.style.setProperty("--dur", total + "ms");
      btn.classList.add("run");
      beats.forEach(function (b) { var at = t; later(function () { apply(b); }, at); t += b.ms; });
      playScreen(screens[i], move);
      later(next, t);
    }
    function next() {
      if (!visible || document.hidden) { pending = true; return; }
      play((idx + 1) % keys.length);
    }

    steps.addEventListener("click", function (e) {
      var b = e.target.closest("button");
      if (!b) return;
      play(+b.getAttribute("data-i"));
    });
    steps.addEventListener("keydown", function (e) {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      var n = (idx + (e.key === "ArrowRight" ? 1 : keys.length - 1)) % keys.length;
      play(n);
      steps.querySelectorAll("button")[n].focus();
    });
    var resume = function () { if (pending && visible && !document.hidden) { pending = false; play((idx + 1) % keys.length); } };
    if ("IntersectionObserver" in window) {
      new IntersectionObserver(function (en) { visible = en[0].isIntersecting; resume(); }, { threshold: 0.15 }).observe(root);
    }
    document.addEventListener("visibilitychange", resume);
    moveTo(SCENES[keys[0]].x, 0);
    play(0);
  }

  /* A pet that loops a few beats on its own: the sign-in hat trick. */
  var LOOPS = {
    hat: [
      { pose: "down", f: "sit", ms: 1400 }, { pose: "peek", f: "sit", ms: 900 }, { pose: "twitch", f: "sit", ms: 500 },
      { pose: "up", f: "hop", ms: 350 }, { pose: "up", f: "sit", ms: 700 }, { pose: "up", f: "blink", ms: 140 },
      { pose: "up", f: "sit", ms: 600 }, { pose: "up", f: "happy", ms: 900 }, { pose: "down", f: "sit", ms: 600 }
    ],
    lab: [
      { pose: "idle", f: "goggles", ms: 2400 }, { pose: "idle", f: "gogglesBlink", ms: 140 }, { pose: "idle", f: "goggles", ms: 1900 }
    ],
    nap: [{ pose: "sleep", f: "dazed", ms: 60000 }]
  };
  function loopPet(el) {
    var beats = LOOPS[el.getAttribute("data-loop")];
    var body = el.querySelector(".body") || el.appendChild(sp(null, "body"));
    var i = 0;
    (function step() {
      var b = beats[i];
      swap(body, FRAMES[b.f]);
      el.setAttribute("data-pose", b.pose);
      if (reduced) return;
      i = (i + 1) % beats.length;
      setTimeout(step, b.ms);
    })();
  }

  function propSprites() {
    document.querySelectorAll("[data-prop]").forEach(function (el) {
      el.classList.add("sp");
      el.appendChild(draw(PROPS[el.getAttribute("data-prop")]));
    });
  }

  /* One agent in, every screen out: the gateway's ring of extensions turns one step at a time, the
     card under it says what that one gives you, and wires fan out from the gateway to every channel. */
  function arch(root) {
    var orbit = root.querySelector("[data-orbit]"), chips = [].slice.call(orbit.querySelectorAll(".ochip"));
    var get = root.querySelector(".get"), gb = get.querySelector("b"), gs = get.querySelector("span");
    var fan = root.querySelector(".afan"), svg = fan.querySelector("svg");
    var cards = [].slice.call(root.querySelectorAll(".ch"));
    var NS = "http://www.w3.org/2000/svg", STEP = 360 / chips.length, DUR = 2800;
    var idx = 0, rot = 0, timer = null, hold = false, visible = false;

    function size() { orbit.style.setProperty("--rr", (orbit.clientWidth * 0.4) + "px"); }
    function show(i, auto) {
      // turn the shortest way so chip i sits at the top, under the spoke
      var target = -i * STEP, d = ((target - rot) % 360 + 540) % 360 - 180;
      rot += d; idx = i;
      orbit.style.setProperty("--rot", rot + "deg");
      chips.forEach(function (c, k) { c.classList.toggle("on", k === i); });
      gb.textContent = chips[i].textContent;
      gs.textContent = chips[i].getAttribute("data-desc");
      get.href = chips[i].getAttribute("data-href");
      get.classList.remove("swap", "run"); void get.offsetWidth;
      if (!reduced) get.classList.add("swap");
      if (auto) { get.style.setProperty("--dur", DUR + "ms"); get.classList.add("run"); }
    }
    function schedule() {
      clearTimeout(timer);
      get.classList.remove("run");
      if (reduced || hold || !visible || document.hidden) return;
      void get.offsetWidth; get.style.setProperty("--dur", DUR + "ms"); get.classList.add("run");
      timer = setTimeout(function () { show((idx + 1) % chips.length, true); schedule(); }, DUR);
    }
    function wire() {
      // vertical: from the gateway's bottom centre down to the top of each channel column
      svg.replaceChildren();
      if (getComputedStyle(svg).display === "none") return;
      var fr = fan.getBoundingClientRect(), w = fr.width, h = fr.height, x0 = w / 2;
      svg.setAttribute("viewBox", "0 0 " + w + " " + h);
      var xs = [];
      cards.forEach(function (c) {
        var cr = c.getBoundingClientRect(), x = Math.round(cr.left + cr.width / 2 - fr.left);
        if (xs.indexOf(x) === -1) xs.push(x);
      });
      xs.forEach(function (x1, k) {
        var p = document.createElementNS(NS, "path");
        p.setAttribute("d", "M" + x0 + " 0 C" + x0 + " " + (h * 0.6) + " " + x1 + " " + (h * 0.4) + " " + x1 + " " + h);
        p.id = "fan-" + k;
        svg.appendChild(p);
        if (reduced) return;
        var dot = document.createElementNS(NS, "circle"), m = document.createElementNS(NS, "animateMotion"), mp = document.createElementNS(NS, "mpath");
        dot.setAttribute("r", "3");
        m.setAttribute("dur", "1.8s"); m.setAttribute("repeatCount", "indefinite"); m.setAttribute("begin", (k * 0.6) + "s");
        mp.setAttribute("href", "#fan-" + k);
        m.appendChild(mp); dot.appendChild(m); svg.appendChild(dot);
      });
    }
    chips.forEach(function (c, i) {
      c.addEventListener("mouseenter", function () { show(i, false); });
      c.addEventListener("focus", function () { show(i, false); });
      c.addEventListener("click", function () { show(i, false); });
    });
    [orbit, get].forEach(function (el) {
      el.addEventListener("mouseenter", function () { hold = true; schedule(); });
      el.addEventListener("mouseleave", function () { hold = false; schedule(); });
    });
    orbit.addEventListener("focusin", function () { hold = true; schedule(); });
    orbit.addEventListener("focusout", function () { hold = false; schedule(); });
    window.addEventListener("resize", function () { size(); wire(); });
    document.addEventListener("visibilitychange", schedule);
    size(); show(0, false); wire();
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(wire);
    if (!("IntersectionObserver" in window)) { root.classList.add("in"); visible = true; schedule(); return; }
    if (!reduced) root.classList.add("armed");
    new IntersectionObserver(function (en) {
      visible = en[0].isIntersecting;
      if (visible) { root.classList.add("in"); wire(); }
      schedule();
    }, { threshold: 0.05 }).observe(root);
    var sides = new IntersectionObserver(function (en) {
      en.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("seen"); sides.unobserve(e.target); } });
    }, { threshold: 0.2 });
    root.querySelectorAll(".aside").forEach(function (a) { sides.observe(a); });
  }

  /* Screenshot gallery: a tab per feature, one framed screenshot at a time. It advances on its own
     while in view, until someone picks a tab. */
  function shots(root) {
    var tabs = [].slice.call(root.querySelectorAll('[role="tab"]'));
    var imgs = [].slice.call(root.querySelectorAll(".shots-imgs img"));
    var url = root.querySelector("[data-shot-url]");
    var DUR = 5200, idx = 0, timer = null, auto = !reduced, visible = false;
    function show(i) {
      var n = +tabs[i].getAttribute("data-i");
      idx = i;
      tabs.forEach(function (t, k) {
        t.setAttribute("aria-selected", k === i ? "true" : "false");
        t.tabIndex = k === i ? 0 : -1;
        t.classList.remove("run");
      });
      imgs.forEach(function (im, k) { im.classList.toggle("on", k === n); });
      url.textContent = imgs[n].getAttribute("data-url");
      if (auto && visible) { void tabs[i].offsetWidth; tabs[i].style.setProperty("--dur", DUR + "ms"); tabs[i].classList.add("run"); }
    }
    function schedule() {
      clearTimeout(timer);
      if (!auto || !visible || document.hidden) { tabs[idx].classList.remove("run"); return; }
      show(idx);
      timer = setTimeout(function () { show((idx + 1) % tabs.length); schedule(); }, DUR);
    }
    function pick(i) { auto = false; clearTimeout(timer); show(i); }
    tabs.forEach(function (t, i) { t.addEventListener("click", function () { pick(i); }); });
    root.querySelector('[role="tablist"]').addEventListener("keydown", function (e) {
      var d = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
      if (!d) return;
      e.preventDefault();
      var n = (idx + d + tabs.length) % tabs.length;
      pick(n); tabs[n].focus();
      tabs[n].scrollIntoView({ block: "nearest", inline: "nearest" });
    });
    document.addEventListener("visibilitychange", schedule);
    show(0);
    if ("IntersectionObserver" in window) {
      new IntersectionObserver(function (en) { visible = en[0].isIntersecting; schedule(); }, { threshold: 0.3 }).observe(root);
    }
  }

  /* Quick start: the terminal types itself out the first time it scrolls into view. */
  function quickstart(root) {
    if (reduced || !("IntersectionObserver" in window)) { root.classList.add("in"); return; }
    root.classList.add("armed");
    var o = new IntersectionObserver(function (en) {
      if (en[0].isIntersecting) { root.classList.add("in"); o.disconnect(); }
    }, { threshold: 0.35 });
    o.observe(root);
  }

  /* The name: the tab title and every [data-brand-text="product|suffix|full|title|name"] on the page. */
  function brandText() {
    document.title = document.title.replace(/ragbits v2/i, BRAND.title);
    document.querySelectorAll("[data-brand-text]").forEach(function (el) {
      var v = BRAND[el.getAttribute("data-brand-text")];
      if (v) el.textContent = v;
    });
  }

  function init() {
    brandText();
    header();
    sidebar();
    extNext();
    footer();
    siteOrigin();
    codeBlocks();
    toc();
    skillViewers();
    document.querySelectorAll("[data-pet]").forEach(mountPet);
    propSprites();
    document.querySelectorAll("[data-loop]").forEach(loopPet);
    document.querySelectorAll("[data-tour]").forEach(tour);
    document.querySelectorAll("[data-arch]").forEach(arch);
    document.querySelectorAll("[data-shots]").forEach(shots);
    document.querySelectorAll("[data-qs]").forEach(quickstart);
    document.querySelectorAll(".install .copy").forEach(function (b) {
      b.addEventListener("click", function () {
        var t = b.parentElement.querySelector("span");
        try { navigator.clipboard.writeText(t.textContent).then(function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1400); }, function () { selectText(t); }); }
        catch (e) { selectText(t); }
      });
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
