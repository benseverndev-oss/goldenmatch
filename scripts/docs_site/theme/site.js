// Golden Suite docs: theme toggle, mobile nav, heading anchors, copy buttons,
// code tabs, TOC scroll-spy and search. No dependencies, no network calls
// except fetching this site's own search index on first use.
(() => {
  "use strict";
  const doc = document.documentElement;
  const base = document.body.dataset.base || "";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

  // ---- theme
  $(".theme")?.addEventListener("click", () => {
    const next = doc.dataset.theme === "dark" ? "light" : "dark";
    doc.dataset.theme = next;
    try { localStorage.setItem("theme", next); } catch (e) { /* private mode */ }
  });

  // ---- mobile nav
  const menu = $(".menu");
  menu?.addEventListener("click", () => {
    const open = document.body.classList.toggle("nav-open");
    menu.setAttribute("aria-expanded", String(open));
  });
  $(".sidebar")?.addEventListener("click", (e) => {
    if (e.target.closest("a")) document.body.classList.remove("nav-open");
  });
  $('.sidebar a[aria-current="page"]')?.scrollIntoView({ block: "center" });

  // ---- heading anchors
  $$(".prose h2[id], .prose h3[id], .prose h4[id]").forEach((h) => {
    const a = document.createElement("a");
    a.className = "anchor";
    a.href = "#" + h.id;
    a.setAttribute("aria-label", "Link to this section");
    a.textContent = "#";
    h.prepend(a);
  });

  // ---- copy buttons
  $$(".code .copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const block = btn.closest(".code");
      const pre = $(".code-panel:not([hidden]) pre", block) || $("pre", block);
      try {
        await navigator.clipboard.writeText(pre.innerText.replace(/\n$/, ""));
        btn.textContent = "Copied";
      } catch (e) {
        btn.textContent = "Copy failed";
      }
      setTimeout(() => { btn.textContent = "Copy"; }, 1500);
    });
  });

  // ---- code tabs (CodeGroup). The chosen label sticks across groups and pages,
  // so picking "npm" once shows npm everywhere.
  const pickTab = (group, label) => {
    const tabs = $$('[role="tab"]', group);
    const i = tabs.findIndex((t) => t.textContent === label);
    if (i < 0) return false;
    const panels = $$(".code-panel", group);
    tabs.forEach((t, j) => t.setAttribute("aria-selected", String(j === i)));
    panels.forEach((p, j) => { p.hidden = j !== i; });
    return true;
  };
  const groups = $$(".code-group");
  let saved = null;
  try { saved = localStorage.getItem("codeTab"); } catch (e) { /* ignore */ }
  groups.forEach((g) => {
    if (saved) pickTab(g, saved);
    $$('[role="tab"]', g).forEach((t) => t.addEventListener("click", () => {
      groups.forEach((other) => pickTab(other, t.textContent));
      try { localStorage.setItem("codeTab", t.textContent); } catch (e) { /* ignore */ }
    }));
  });

  // ---- TOC scroll-spy
  const tocLinks = $$(".toc a");
  if (tocLinks.length && "IntersectionObserver" in window) {
    const byId = new Map(tocLinks.map((a) => [decodeURIComponent(a.hash.slice(1)), a]));
    const visible = new Set();
    const heads = $$(".prose h2[id], .prose h3[id]").filter((h) => byId.has(h.id));
    const io = new IntersectionObserver((entries) => {
      entries.forEach((e) => (e.isIntersecting ? visible.add(e.target) : visible.delete(e.target)));
      let current = heads.find((h) => visible.has(h));
      if (!current) {
        current = heads.filter((h) => h.getBoundingClientRect().top < 120).pop();
      }
      tocLinks.forEach((a) => a.classList.remove("active"));
      if (current) byId.get(current.id)?.classList.add("active");
    }, { rootMargin: "-64px 0px -65% 0px" });
    heads.forEach((h) => io.observe(h));
  }

  // ---- search
  const dlg = $(".search");
  const input = $(".search input");
  const list = $(".search-results");
  let index = null;
  let loading = null;
  let sel = -1;

  const load = () => {
    if (index) return Promise.resolve(index);
    if (!loading) {
      loading = fetch(base + "/_assets/search.json")
        .then((r) => r.json())
        .then((data) => {
          index = data.map((p) => ({
            ...p,
            tl: p.t.toLowerCase(),
            dl: p.d.toLowerCase(),
            kl: p.k.toLowerCase(),
            bl: p.b.toLowerCase(),
            hl: p.h.map(([id, text]) => [id, text, text.toLowerCase()]),
          }));
          return index;
        });
    }
    return loading;
  };

  const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const mark = (text, terms) => {
    let out = esc(text);
    terms.forEach((t) => {
      const re = new RegExp("(" + t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "gi");
      out = out.replace(re, "<mark>$1</mark>");
    });
    return out;
  };
  const snippet = (p, terms) => {
    const at = terms.map((t) => p.bl.indexOf(t)).filter((i) => i >= 0).sort((a, b) => a - b)[0];
    if (at === undefined) return p.d;
    const start = Math.max(0, at - 60);
    return (start > 0 ? "…" : "") + p.b.slice(start, start + 180) + "…";
  };

  const search = (q) => {
    const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return [];
    const hits = [];
    for (const p of index) {
      let score = 0;
      let ok = true;
      for (const t of terms) {
        let s = 0;
        if (p.tl.includes(t)) s += p.tl.startsWith(t) ? 14 : 10;
        if (p.hl.some(([, , low]) => low.includes(t))) s += 5;
        if (p.kl.includes(t)) s += 4;
        if (p.dl.includes(t)) s += 3;
        if (p.bl.includes(t)) s += 1 + Math.min(3, p.bl.split(t).length - 2);
        if (!s) { ok = false; break; }
        score += s;
      }
      if (!ok) continue;
      // Deep-link to the heading that matches the most terms, if any does.
      let anchor = null;
      let best = 0;
      for (const h of p.hl) {
        const n = terms.filter((t) => h[2].includes(t)).length;
        if (n > best) { best = n; anchor = h; }
      }
      hits.push({ p, score, anchor });
    }
    return hits.sort((a, b) => b.score - a.score).slice(0, 12);
  };

  const render = () => {
    const q = input.value.trim();
    sel = -1;
    if (!q) { list.innerHTML = ""; return; }
    const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
    const hits = search(q);
    if (!hits.length) {
      list.innerHTML = '<li class="r-empty">No results for “' + esc(q) + "”</li>";
      return;
    }
    list.innerHTML = hits.map(({ p, anchor }, i) => {
      const href = p.u + (anchor ? "#" + anchor[0] : "");
      const where = anchor ? p.t + " › " + anchor[1] : p.u.slice(base.length + 1).replace(/\/$/, "").replace(/\//g, " › ") || "Home";
      return '<li><a role="option" id="sr-' + i + '" href="' + esc(href) + '">' +
        '<div class="r-path">' + esc(where) + "</div>" +
        '<div class="r-title">' + mark(p.t, terms) + "</div>" +
        '<div class="r-snip">' + mark(snippet(p, terms), terms) + "</div></a></li>";
    }).join("");
  };

  const move = (d) => {
    const items = $$("a", list);
    if (!items.length) return;
    sel = (sel + d + items.length) % items.length;
    items.forEach((a, i) => a.setAttribute("aria-selected", String(i === sel)));
    items[sel].scrollIntoView({ block: "nearest" });
  };

  const open = () => {
    dlg.hidden = false;
    input.value = "";
    list.innerHTML = "";
    input.focus();
    load().then(render).catch(() => {
      list.innerHTML = '<li class="r-empty">Search is unavailable right now.</li>';
    });
  };
  const close = () => { dlg.hidden = true; };

  $(".search-open")?.addEventListener("click", open);
  dlg?.addEventListener("click", (e) => { if (e.target === dlg) close(); });
  input?.addEventListener("input", () => { if (index) render(); });
  input?.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
    else if (e.key === "Enter") {
      const items = $$("a", list);
      const target = items[sel >= 0 ? sel : 0];
      if (target) { e.preventDefault(); location.href = target.href; }
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && dlg && !dlg.hidden) { close(); return; }
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "");
    if (!typing && (e.key === "/" || ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k"))) {
      e.preventDefault();
      open();
    }
  });
})();
