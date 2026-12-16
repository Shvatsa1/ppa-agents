// The Excel workspace: the workbook preview on the right, the agent panel on the left. Plain JavaScript; the
// server draws the sheet (partials/sheet.html), this file only selects, scrolls, edits and remembers.
(function () {
  "use strict";
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const split = () => $("#split");
  const wrap = () => $("#xg-wrap");
  const pos = {};                 // sheet -> {top, left, ref}: where you were, kept across refreshes
  let want = null;                // "sheet!cell" to select once that sheet is drawn
  let wantSheet = "";             // sheet asked for by a tab
  let typing = null;              // characters typed over a cell, waiting for its form
  let cardFor = "";

  const deal = () => split() && split().dataset.deal;
  const bare = (ref) => { const i = ref.lastIndexOf("!"); return [ref.slice(0, i), ref.slice(i + 1)]; };
  window.sheetName = () => wantSheet || (wrap() ? wrap().dataset.sheet : (want ? bare(want)[0] : ""));

  // ---------------------------------------------------------------- selecting a cell
  function tdOf(ref) { const w = wrap(); return w && ref ? w.querySelector('td[data-r="' + ref + '"]') : null; }
  function current() { const w = wrap(); return w ? $("td.sel", w) : null; }

  function select(td, opts) {
    opts = opts || {};
    const w = wrap();
    if (!w || !td) return;
    $$("td.sel, th.on", w).forEach((x) => x.classList.remove("sel", "on"));
    td.classList.add("sel");
    const ref = td.dataset.r, m = /^([A-Z]+)(\d+)$/.exec(ref);
    const rh = $('th[data-row="' + m[2] + '"]', w), ch = $('th[data-col="' + m[1] + '"]', w);
    if (rh) rh.classList.add("on");
    if (ch) ch.classList.add("on");
    $("#fx-ref").textContent = ref;
    $("#fx-val").textContent = td.dataset.f || (td.dataset.v !== undefined ? td.dataset.v : td.textContent) || "";
    (pos[w.dataset.sheet] = pos[w.dataset.sheet] || {}).ref = ref;
    if (opts.scroll) reveal(w, td, opts.centre);
    if (!opts.quiet) card(td);
  }

  function reveal(w, td, centre) {
    const b = w.getBoundingClientRect(), r = td.getBoundingClientRect();
    const lab = $("td.lab", w), hd = $("tr.hdrow", w);
    const left = b.left + 44 + (lab ? lab.offsetWidth : 0), top = b.top + 24 + (hd ? hd.offsetHeight : 0);
    if (centre && (r.top < top || r.bottom > b.bottom - 20)) w.scrollTop += r.top - b.top - w.clientHeight / 2;
    else if (r.top < top) w.scrollTop -= top - r.top + 2;
    else if (r.bottom > b.bottom - 14) w.scrollTop += r.bottom - b.bottom + 18;
    if (td.classList.contains("lab")) return;
    if (r.left < left) w.scrollLeft -= left - r.left + 2;
    else if (r.right > b.right - 14) w.scrollLeft += r.right - b.right + (centre ? 120 : 18);
  }

  let cardTimer;
  function card(td) {
    clearTimeout(cardTimer);
    const sheet = wrap().dataset.sheet, ref = td.dataset.r, linked = /(^| )k-/.test(td.className);
    if (!linked && !td.dataset.f) { closeCard(); return; }
    cardTimer = setTimeout(() => {
      cardFor = sheet + "!" + ref;
      htmx.ajax("GET", "/deals/" + deal() + "/cell?sheet=" + encodeURIComponent(sheet) + "&ref=" + ref,
        { target: "#cell-card", swap: "innerHTML" });
    }, 90);                       // holding an arrow key asks for the last cell only
  }
  function closeCard() {
    cardFor = "";
    typing = null;
    const c = $("#cell-card");
    if (c) c.innerHTML = "";
  }

  function go(ref) {
    if (!ref || !split()) return;
    if (window.wbGoto) { window.wbGoto(ref); return; }      // the editable grid (ui/src/embed.jsx) has the sheet
    const [sheet, cell] = bare(ref);
    if (wrap() && wrap().dataset.sheet === sheet) { select(tdOf(cell), { scroll: true, centre: true }); wrap().focus({ preventScroll: true }); }
    else { want = ref; open(sheet); }
  }
  function open(sheet) {
    remember();
    wantSheet = sheet;
    htmx.ajax("GET", "/deals/" + deal() + "/sheet?name=" + encodeURIComponent(sheet), { target: "#sheet", swap: "innerHTML" });
  }
  function remember() {
    const w = wrap();
    if (w) Object.assign(pos[w.dataset.sheet] = pos[w.dataset.sheet] || {}, { top: w.scrollTop, left: w.scrollLeft });
  }

  document.addEventListener("click", (e) => {
    if (!split()) return;
    const go_ = e.target.closest("[data-goto]");
    if (go_) { e.preventDefault(); go(go_.dataset.goto); return; }
    const tab = e.target.closest("[data-sheet-tab]");
    if (tab) { closeCard(); open(tab.dataset.sheetTab); return; }
    if (e.target.closest("[data-close-cell]")) { closeCard(); return; }
    const show = e.target.closest("[data-show-card]");
    if (show) {
      const c = $$(".acard").find((x) => x.dataset.card === show.dataset.showCard);
      if (c) { const box = c.closest("[data-later-box]"); if (box) box.open = true; c.open = true; c.scrollIntoView({ block: "start", behavior: "smooth" }); }
      return;
    }
    if (e.target.closest("[data-fold-panel], [data-unfold-panel]")) { fold(!split().classList.contains("folded")); return; }
    const lt = e.target.closest("[data-later]");
    if (lt) { aside(lt.closest(".acard")); return; }
    const td = e.target.closest("#xg-wrap td[data-r]");
    if (td) { typing = null; select(td); wrap().focus({ preventScroll: true }); }
  });

  // ---------------------------------------------------------------- keyboard, as in Excel
  function step(td, dr, dc) {
    const w = wrap(), r = td.getBoundingClientRect();
    if (dc) {
      let n = dc > 0 ? td.nextElementSibling : td.previousElementSibling;
      return n && n.matches("td[data-r]") ? n : null;
    }
    const col = /^[A-Z]+/.exec(td.dataset.r)[0];
    let tr = td.parentElement;
    for (let i = 0; i < 400; i++) {
      tr = dr > 0 ? tr.nextElementSibling : tr.previousElementSibling;
      if (!tr) return null;
      const t = $('td[data-r^="' + col + '"]', tr);
      const hit = $$("td[data-r]", tr).find((x) => /^[A-Z]+/.exec(x.dataset.r)[0] === col);
      if (hit) return hit;
      if (!t && i > 20) return null;
    }
    return null;
  }

  function beginEdit(td, text) {
    if (td.classList.contains("k-total") || (td.dataset.f && !td.classList.contains("k-input"))) {
      window.toast("This cell holds a template formula, so it stays locked. Change the figures that feed it.");
      return;
    }
    if (td.classList.contains("k-client")) { window.toast("This is the client's own file, so it stays as sent. Change the figure on Master Data or the FSA sheet."); return; }
    if (!/(^| )k-(input|line)/.test(td.className)) { window.toast("Only client figures can be changed."); return; }
    typing = text;
    if (cardFor === wrap().dataset.sheet + "!" + td.dataset.r && $("#figure-form")) fillForm();
    else { clearTimeout(cardTimer); select(td); }
  }
  function fillForm() {
    const f = $("#figure-form");
    if (!f || typing === null) return;
    fold(false);
    const v = f.elements.value;
    v.value = typing;
    typing = null;
    v.focus();
    v.setSelectionRange(v.value.length, v.value.length);
    f.scrollIntoView({ block: "nearest" });
  }

  document.addEventListener("keydown", (e) => {
    const w = wrap();
    if (!w || document.activeElement !== w || e.metaKey || e.ctrlKey || e.altKey) return;
    const td = current();
    const move = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1], Tab: [0, e.shiftKey ? -1 : 1] }[e.key];
    if (move && td) {
      const n = step(td, move[0], move[1]);
      if (n || e.key !== "Tab") e.preventDefault();
      if (n) select(n, { scroll: true });
      return;
    }
    if (!td) return;
    if (typing !== null && /^[0-9.,()\-]$/.test(e.key)) { typing += e.key; e.preventDefault(); return; }   // form still opening
    if (/^[0-9.\-(]$/.test(e.key)) { e.preventDefault(); beginEdit(td, e.key); }
    else if (e.key === "F2" || e.key === "Enter") { e.preventDefault(); beginEdit(td, td.dataset.v || td.textContent.trim()); }
    else if (e.key === "Escape") closeCard();
  });
  document.addEventListener("dblclick", (e) => {
    const td = e.target.closest("#xg-wrap td[data-r]");
    if (td) beginEdit(td, td.dataset.v || td.textContent.trim());
  });

  // ---------------------------------------------------------------- keeping your place across refreshes
  document.addEventListener("htmx:beforeSwap", (e) => { if (e.detail.target && e.detail.target.id === "sheet") remember(); });
  document.addEventListener("htmx:afterSwap", (e) => {
    const t = e.detail.target;
    if (!t) return;
    if (t.id === "cell-card") {
      const ap = $(".ap");
      if (typing !== null) fillForm();
      else if (ap && cardFor) ap.scrollTop = 0;
      return;
    }
    if (t.id !== "sheet") return;
    const w = wrap();
    wantSheet = "";
    if (!w) return;
    const first = t.dataset.gotoFirst;
    if (first) { want = first; t.dataset.gotoFirst = ""; if (bare(first)[0] !== w.dataset.sheet) { open(bare(first)[0]); return; } }
    const p = pos[w.dataset.sheet] || {};
    const hd = $("tr.hdrow", w);
    if (p.top !== undefined) { w.scrollTop = p.top; w.scrollLeft = p.left; }
    else if (hd && hd.previousElementSibling) w.scrollTop = Math.max(0, hd.offsetTop - 24 - hd.previousElementSibling.offsetHeight);
    if (want && bare(want)[0] === w.dataset.sheet) { select(tdOf(bare(want)[1]), { scroll: true, centre: true }); want = null; }
    else if (p.ref) select(tdOf(p.ref), { quiet: cardFor !== w.dataset.sheet + "!" + p.ref || editingCard() });
    w.addEventListener("scroll", remember, { passive: true });
  });
  function editingCard() {        // do not redraw the card under someone who is typing in it
    const f = $("#figure-form");
    return !!(f && (f.contains(document.activeElement) && (f.elements.value.value || f.elements.reason.value)));
  }

  // A run started from the panel: the sheet stays readable, marked as updating, until the run ends.
  document.addEventListener("agents-changed", () => {
    const w = wrap(), h = $(".xhint");
    if (w) w.classList.add("stale");
    if (h) h.textContent = "Updating the workbook…";
    if (cardFor && current()) card(current());      // its buttons wait for the run too
  });

  // ---------------------------------------------------------------- panel: fold, set aside, remember
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem("ppa:" + deal() + ":" + k)) || {}; } catch (_) { return {}; } },
    set(k, v) { try { localStorage.setItem("ppa:" + deal() + ":" + k, JSON.stringify(v)); } catch (_) { /* private window */ } },
  };
  function fold(on) {
    split().classList.toggle("folded", on);
    let b = $("[data-unfold-panel]");
    if (on && !b) {
      b = document.createElement("button");
      b.type = "button";
      b.className = "ap-unfold";
      b.dataset.unfoldPanel = "";
      b.textContent = "Agent panel";
      split().prepend(b);
    }
    if (b) {
      const n = $("#agent-panel [data-open-cards] [data-count]");
      b.textContent = "Agent panel" + (n && n.textContent !== "0" ? " · " + n.textContent + " waiting" : "");
    }
  }
  function aside(c) {
    const s = store.get("later");
    if (s[c.dataset.card]) delete s[c.dataset.card];
    else s[c.dataset.card] = 1;
    c.open = !s[c.dataset.card];
    store.set("later", s);
    const o = store.get("open");
    o[c.dataset.card] = c.open ? 1 : 0;
    store.set("open", o);
    arrange();
  }
  function arrange() {
    const panel = $("#agent-panel");
    if (!panel || !split()) return;
    const later = store.get("later"), opened = store.get("open");
    $$("details[data-card], details[data-fold]", panel).forEach((d) => {
      const k = d.dataset.card || "fold:" + d.dataset.fold;
      if (k in opened) d.open = !!opened[k];
    });
    // one agent's section at a time: its cards stay in its own lists
    const parts = $$(".ap-agent", panel);
    (parts.length ? parts : [panel]).forEach((sec) => {
      const box = $("[data-later-box]", sec), openSec = $("[data-open-cards]", sec);
      if (!box || !openSec) return;
      $$(".acard", sec).forEach((c) => {
        const away = !!later[c.dataset.card];
        const b = $("[data-later] span", c);
        if (b) b.textContent = away ? "Bring back" : "Later";
        if (away && c.parentElement !== box.lastElementChild) box.lastElementChild.appendChild(c);
        if (!away && c.parentElement !== openSec) openSec.insertBefore(c, $("[data-all-clear]", openSec));
      });
      const nOpen = $$(".acard", openSec).length, nAway = $$(".acard", box).length;
      $("[data-count]", openSec).textContent = nOpen;
      $("[data-count]", box).textContent = nAway;
      box.hidden = !nAway;
      $("[data-all-clear]", openSec).hidden = nOpen + nAway > 0;
    });
    // the agent picked last time stays picked when the panel refreshes
    const pick = $("[data-agent-pick]", panel), was = store.get("agent").name;
    if (pick && was && $$("option", pick).some((o) => o.value === was)) { pick.value = was; show(was); }
    if (split().classList.contains("folded")) fold(true);
  }
  function show(name) {
    $$("#agent-panel .ap-agent").forEach((x) => { x.hidden = x.dataset.agent !== name; });
  }
  document.addEventListener("change", (e) => {
    if (!e.target.matches("[data-agent-pick]")) return;
    show(e.target.value);
    store.set("agent", { name: e.target.value });
  });
  document.addEventListener("click", (e) => {          // remember only what the person folded, not what we set
    const sum = e.target.closest("#agent-panel summary");
    if (!sum) return;
    const d = sum.parentElement, k = d.dataset.card || (d.dataset.fold ? "fold:" + d.dataset.fold : "");
    if (!k) return;
    const s = store.get("open");
    s[k] = d.open ? 0 : 1;
    store.set("open", s);
  });
  if (window.htmx) htmx.onLoad((el) => { if (el.id === "agent-panel" || (el.querySelector && el.querySelector("#agent-panel"))) arrange(); });
})();
