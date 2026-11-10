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
  var FRAMES = {
    sit: rabbit(EARS_UP, EYES_OPEN, NOSE, FEET_SIT),
    blink: rabbit(EARS_UP, EYES_CLOSED, NOSE, FEET_SIT),
    hop: rabbit(EARS_FLARED, EYES_OPEN, NOSE, FEET_TUCK),
    happy: rabbit(EARS_FLARED, EYES_CLOSED, NOSE_BLUSH, FEET_SIT),
    sad: rabbit(EARS_DROOPED, EYES_OPEN, NOSE, FEET_SIT),
    look: rabbit(EARS_UP, HEAD, NOSE_LOOK, FEET_SIT),
    goggles: rabbit(EARS_UP, GOG_OPEN, NOSE, FEET_SIT, GOG_STRAP),
    gogglesBlink: rabbit(EARS_UP, GOG_CLOSED, NOSE, FEET_SIT, GOG_STRAP),
    gogglesHappy: rabbit(EARS_FLARED, GOG_CLOSED, NOSE_BLUSH, FEET_SIT, GOG_STRAP)
  };
  var HEAD_ONLY = EARS_UP.concat([HEAD_TOP, HEAD, EYES_OPEN, NOSE, CHIN]);
  var HEART = [".pp.pp.", "ppppppp", "ppppppp", ".ppppp.", "..ppp..", "...p..."];
  var PALETTE = {
    o: "var(--pet-outline)", e: "var(--pet-eye)", f: "var(--pet-fur)", s: "var(--pet-shade)",
    p: "var(--pet-accent)", n: "var(--pet-accent)", m: "#a3abbd", g: "#bfe6ff", h: "var(--pet-heart)"
  };
  var SVGNS = "http://www.w3.org/2000/svg";

  function draw(rows, palette) {
    var svg = document.createElementNS(SVGNS, "svg");
    svg.setAttribute("viewBox", "0 0 " + rows[0].length + " " + rows.length);
    svg.setAttribute("shape-rendering", "crispEdges");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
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
  if (stored === "light" || stored === "dark") document.documentElement.setAttribute("data-theme", stored);

  var ICONS = {
    system: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>',
    light: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
    dark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>',
    menu: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 7h16M4 12h16M4 17h16"/></svg>',
    gh: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2a10 10 0 0 0-3.2 19.5c.5.1.7-.2.7-.5v-1.7c-2.8.6-3.4-1.3-3.4-1.3-.5-1.2-1.1-1.5-1.1-1.5-.9-.6.1-.6.1-.6 1 .1 1.5 1 1.5 1 .9 1.5 2.4 1.1 2.9.8.1-.7.4-1.1.7-1.3-2.2-.3-4.6-1.1-4.6-5 0-1.1.4-2 1-2.7-.1-.3-.4-1.3.1-2.7 0 0 .8-.3 2.8 1a9.6 9.6 0 0 1 5 0c1.9-1.3 2.8-1 2.8-1 .5 1.4.2 2.4.1 2.7.6.7 1 1.6 1 2.7 0 3.9-2.4 4.7-4.6 5 .4.3.7.9.7 1.9v2.8c0 .3.2.6.7.5A10 10 0 0 0 12 2z"/></svg>'
  };
  function currentMode() { return document.documentElement.getAttribute("data-theme") || "system"; }

  /* ---------------- chrome ---------------- */
  var REPO = "https://github.com/deepsense-ai/ragbits";
  var NAV = [
    { title: "Get started", items: [
      ["docs.html", "Overview"],
      ["tutorial-first-agent.html", "Your first agent", "Tutorial"]
    ] },
    { title: "Guides", items: [
      ["agents.html", "Setting up an agent"],
      ["channels.html", "Channels"],
      ["extensions.html", "Available extensions"],
      ["evaluation.html", "Evaluation"]
    ] },
    { title: "Build", items: [
      ["tutorial-build-extension.html", "Build an extension", "Tutorial"],
      ["extension-reference.html", "Extension reference"]
    ] },
    { title: "Coding agents", items: [
      ["skills.html", "Agent skills"]
    ] }
  ];
  var here = (location.pathname.split("/").pop() || "index.html");
  if (here.indexOf(".") === -1) here = "index.html";

  function header() {
    var el = document.getElementById("site-header");
    if (!el) return;
    var docsPages = ["docs.html", "agents.html", "channels.html", "extensions.html", "evaluation.html", "extension-reference.html"];
    var tutPages = ["tutorial-first-agent.html", "tutorial-build-extension.html"];
    function cur(list) { return list.indexOf(here) !== -1 ? ' aria-current="page"' : ""; }
    var isDocs = !!document.querySelector(".docs");
    el.className = "site-header";
    el.innerHTML =
      '<div class="wrap">' +
      (isDocs ? '<button class="icon-btn menu-btn" type="button" id="menu-btn" aria-label="Open navigation" aria-expanded="false">' + ICONS.menu + "</button>" : "") +
      '<a class="brand" href="index.html" aria-label="ragbits v2 home"><span class="pet" data-pet="head"></span>ragbits <span class="v">v2</span></a>' +
      '<nav class="site-nav" aria-label="Main">' +
      '<a href="docs.html"' + cur(docsPages) + ">Docs</a>" +
      '<a href="tutorial-first-agent.html"' + cur(tutPages) + ">Tutorials</a>" +
      '<a href="extensions.html"' + (here === "extensions.html" ? ' aria-current="page"' : "") + ">Extensions</a>" +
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
      tb.innerHTML = ICONS[m];
      tb.setAttribute("aria-label", "Theme: " + m + " (click to change)");
      tb.title = "Theme: " + m;
    }
    paint();
    tb.addEventListener("click", function () {
      var order = ["system", "light", "dark"];
      var next = order[(order.indexOf(currentMode()) + 1) % 3];
      if (next === "system") document.documentElement.removeAttribute("data-theme");
      else document.documentElement.setAttribute("data-theme", next);
      setStored(next === "system" ? null : next);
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
      html += "<h4>" + sec.title + "</h4><ul>";
      sec.items.forEach(function (it) {
        html += '<li><a href="' + it[0] + '"' + (it[0] === here ? ' aria-current="page"' : "") + ">" + it[1] +
          (it[2] ? '<span class="badge">' + it[2] + "</span>" : "") + "</a></li>";
      });
      html += "</ul>";
    });
    html += '<div class="sidebar-pet"><span class="pet" data-pet="look" data-idle data-pettable></span><span>Stuck? The skills page<br>teaches your coding agent.</span></div>';
    el.innerHTML = html;
  }

  function footer() {
    var el = document.getElementById("site-footer");
    if (!el) return;
    el.className = "site-footer";
    el.innerHTML =
      '<div class="wrap"><div><span class="ds">deepsense.ai</span> · ragbits v2. Python packages ship under the working name <code>ragbits</code>.</div>' +
      '<nav aria-label="Footer"><a href="docs.html">Docs</a><a href="tutorial-first-agent.html">Tutorials</a><a href="extensions.html">Extensions</a><a href="skills.html">Agent skills</a>' +
      '<a href="' + REPO + '" target="_blank" rel="noopener">GitHub</a><a href="https://deepsense.ai" target="_blank" rel="noopener">deepsense.ai</a></nav></div>';
  }

  /* ---------------- article helpers ---------------- */
  function slug(s) { return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""); }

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

  function filters() {
    var bar = document.querySelector("[data-filter]");
    if (!bar) return;
    var cards = document.querySelectorAll("[data-tags]");
    bar.addEventListener("click", function (e) {
      var b = e.target.closest("button");
      if (!b) return;
      bar.querySelectorAll("button").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
      var f = b.getAttribute("data-f");
      cards.forEach(function (c) { c.hidden = f !== "all" && c.getAttribute("data-tags").split(" ").indexOf(f) === -1; });
    });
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

  function init() {
    header();
    sidebar();
    footer();
    codeBlocks();
    toc();
    filters();
    skillViewers();
    document.querySelectorAll("[data-pet]").forEach(mountPet);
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
