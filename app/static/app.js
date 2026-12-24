// Twiggy Genie web app: sign-in, streaming chat with a visible tool trace, live cart and tracking.
"use strict";

const DIETS = [["veg", "Vegetarian"], ["eggetarian", "Eggetarian"], ["jain", "Jain"], ["nonveg", "Non-veg"]];
const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const STATUS_LABEL = {
  PLACED: "Order placed", ACCEPTED: "Restaurant accepted", PREPARING: "Preparing",
  OUT_FOR_DELIVERY: "Out for delivery", DELIVERED: "Delivered", CANCELLED: "Cancelled",
};
const SUGGESTIONS = [
  "Something spicy under ₹300 that arrives in 30 minutes",
  "A light lunch",
  "Order my usual",
  "Track my order",
];

const $ = (sel) => document.querySelector(sel);
const state = {
  token: localStorage.getItem("twiggy_token"),
  conversationId: null,
  profile: null,
  busy: false,
  speak: false,
  trackingFor: null,
};

// ---------- helpers ----------
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const rupees = (n) => "₹" + Number(n).toLocaleString("en-IN");

function markdown(text) {
  // Small, safe subset: paragraphs, bullet lists, **bold**. Everything is escaped first.
  const blocks = esc(text).trim().split(/\n{2,}/);
  return blocks.map((block) => {
    const lines = block.split("\n");
    const isList = lines.every((l) => /^\s*([-*•]|\d+\.)\s+/.test(l));
    const fmt = (s) => s.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
    if (isList) return "<ul>" + lines.map((l) => "<li>" + fmt(l.replace(/^\s*([-*•]|\d+\.)\s+/, "")) + "</li>").join("") + "</ul>";
    return "<p>" + fmt(lines.join("<br>")) + "</p>";
  }).join("");
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  const res = await fetch(path, { ...options, headers });
  if (res.status === 401 && state.token) { logout(); throw new Error("Please sign in again."); }
  if (!res.ok) {
    let detail = res.statusText;
    try { const body = await res.json(); detail = body.detail?.message || body.detail?.[0]?.msg || body.detail || detail; } catch {}
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return res.status === 204 ? null : res.json();
}

// Read a text/event-stream response body and call onEvent(type, data) for each event.
async function readSSE(res, onEvent) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const raw = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      let type = "message", data = "";
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) type = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) onEvent(type, JSON.parse(data));
    }
  }
}

// ---------- forms ----------
function fillProfileFields(form, cities, profile = {}) {
  form.querySelectorAll("select.city").forEach((s) => {
    s.innerHTML = cities.map((c) => `<option>${esc(c)}</option>`).join("");
    if (profile.city) s.value = profile.city;
  });
  form.querySelectorAll("select.diet").forEach((s) => {
    s.innerHTML = DIETS.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
    if (profile.diet) s.value = profile.diet;
  });
  form.querySelectorAll("fieldset.allergens").forEach((f) => {
    const have = new Set(profile.allergens || []);
    f.innerHTML = "<legend>Allergies</legend>" + ALLERGENS.map((a) =>
      `<label><input type="checkbox" name="allergens" value="${a}" ${have.has(a) ? "checked" : ""}> ${a.replace("_", " ")}</label>`).join("");
  });
  for (const key of ["name", "address", "budget"]) {
    if (form.elements[key] && profile[key] !== undefined) form.elements[key].value = profile[key];
  }
}

function formData(form) {
  const data = Object.fromEntries(new FormData(form));
  data.allergens = [...form.querySelectorAll("input[name=allergens]:checked")].map((i) => i.value);
  if (data.budget) data.budget = Number(data.budget);
  return data;
}

let CITIES = [];
async function setupAuth() {
  CITIES = (await fetch("/api/health").then((r) => r.json())).cities;
  for (const id of ["form-guest", "form-signup", "form-profile"]) fillProfileFields(document.getElementById(id), CITIES);

  document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    for (const name of ["guest", "login", "signup"]) $("#form-" + name).classList.toggle("hidden", name !== tab.dataset.tab);
    $("#auth-error").textContent = "";
  }));

  const submit = (id, path, body) => $(id).addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#auth-error").textContent = "";
    try {
      const { token } = await api(path, { method: "POST", body: JSON.stringify(body(e.target)) });
      state.token = token;
      localStorage.setItem("twiggy_token", token);
      await enterApp();
    } catch (err) { $("#auth-error").textContent = err.message; }
  });
  submit("#form-guest", "/api/eval/token", (f) => { const d = formData(f); return { city: d.city, diet: d.diet, allergens: d.allergens, budget: d.budget || 500 }; });
  submit("#form-login", "/api/auth/login", (f) => Object.fromEntries(new FormData(f)));
  submit("#form-signup", "/api/auth/signup", formData);
}

function logout() {
  if (state.token) fetch("/api/auth/logout", { method: "POST", headers: { Authorization: "Bearer " + state.token } }).catch(() => {});
  state.token = null; state.conversationId = null;
  localStorage.removeItem("twiggy_token");
  $("#app").classList.add("hidden"); $("#who").classList.add("hidden"); $("#auth").classList.remove("hidden");
}

// ---------- app ----------
async function enterApp() {
  state.profile = await api("/api/me");
  renderWho();
  $("#auth").classList.add("hidden"); $("#app").classList.remove("hidden"); $("#who").classList.remove("hidden");
  $("#messages").innerHTML = "";
  addMessage("bot", `Hi${state.profile.name ? " " + state.profile.name : ""}! What would you like to eat? I'll keep it ` +
    `${state.profile.diet}${state.profile.allergens.length ? " and free of " + state.profile.allergens.join(", ") : ""}.`);
  renderSuggestions();
  renderCart(await api("/api/cart"));
  const { orders } = await api("/api/orders?limit=1");
  if (orders.length && !["DELIVERED", "CANCELLED"].includes(orders[0].status)) track(orders[0].order_id);
  $("#input").focus();
}

function renderWho() {
  const p = state.profile;
  $("#who-text").textContent = `${p.city} · ${p.diet}${p.allergens.length ? " · no " + p.allergens.join(", ") : ""} · ${rupees(p.budget)}`;
}

function renderSuggestions() {
  $("#suggestions").innerHTML = SUGGESTIONS.map((s) => `<button type="button">${esc(s)}</button>`).join("");
  $("#suggestions").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => send(b.textContent)));
}

function addMessage(kind, text) {
  const div = document.createElement("div");
  div.className = "msg " + kind;
  div.innerHTML = kind === "bot" ? markdown(text) : esc(text);
  $("#messages").appendChild(div);
  div.scrollIntoView({ block: "end" });
  return div;
}

function addChip(trace, cls, label, detail) {
  const chip = document.createElement("span");
  chip.className = "chip " + cls;
  chip.textContent = label;
  const box = document.createElement("div");
  box.className = "chip-detail";
  box.textContent = detail;
  chip.addEventListener("click", () => box.classList.toggle("open"));
  trace.append(chip, box);
  trace.scrollIntoView({ block: "end" });
  return chip;
}

function renderCart(cart) {
  if (!cart || !cart.items.length) { $("#cart").innerHTML = '<p class="muted">Empty. Ask Genie for something.</p>'; return; }
  $("#cart").innerHTML =
    `<div class="cart-meta"><b>${esc(cart.restaurant_name)}</b> · ${esc(cart.restaurant_id)}</div>` +
    cart.items.map((i) => `<div class="cart-line"><span>${i.quantity} × ${esc(i.name)}</span><span>${rupees(i.line_total)}</span></div>`).join("") +
    `<div class="cart-total"><span>Total</span><span>${rupees(cart.total)}</span></div>` +
    `<div class="cart-meta">Arrives in about ${cart.eta_minutes} min</div>` +
    (cart.above_high_value_limit ? '<div class="flag">Above ₹2,000: Genie will ask you to confirm twice.</div>' :
      cart.over_budget ? `<div class="flag">Over your budget of ${rupees(cart.budget)}: Genie will ask twice.</div>` : "");
}

function renderOrder(order) {
  const steps = order.timeline.map((s) => {
    const current = s.status === order.status;
    return `<li class="${s.done ? "done" : ""} ${current ? "current" : ""}">${STATUS_LABEL[s.status]}</li>`;
  }).join("");
  $("#tracking").innerHTML =
    `<div><b>${esc(order.restaurant_name)}</b> · ${rupees(order.total)}</div>` +
    `<div class="cart-meta">${esc(order.order_id)} · to ${esc(order.delivery_address)}</div>` +
    (order.status === "CANCELLED" ? '<p class="flag">Cancelled</p>' : `<ul class="steps">${steps}</ul>`) +
    (order.minutes_remaining ? `<div class="cart-meta">About ${order.minutes_remaining} min to go</div>` : "");
}

// Live tracking: the server pushes a `status` event whenever the order moves on.
async function track(orderId) {
  if (state.trackingFor === orderId) return;
  state.trackingFor = orderId;
  try {
    const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/events`, { headers: { Authorization: "Bearer " + state.token } });
    if (!res.ok) return;
    let first = true;
    await readSSE(res, (type, order) => {
      if (type !== "status") return;
      renderOrder(order);
      if (!first) addMessage("system", `Order update: ${STATUS_LABEL[order.status]}`);
      first = false;
    });
  } finally {
    if (state.trackingFor === orderId) state.trackingFor = null;
  }
}

async function send(text) {
  text = text.trim();
  if (!text || state.busy) return;
  state.busy = true; $("#send").disabled = true; $("#suggestions").innerHTML = "";
  addMessage("user", text);
  $("#input").value = "";

  const trace = document.createElement("div");
  trace.className = "trace";
  $("#messages").appendChild(trace);
  let bubble = null, reply = "";
  const pendingChips = [];

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + state.token },
      body: JSON.stringify({ message: text, conversation_id: state.conversationId }),
    });
    if (res.status === 401) { logout(); return; }
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    await readSSE(res, (type, ev) => {
      switch (type) {
        case "conversation": state.conversationId = ev.conversation_id; break;
        case "text":
          if (!bubble) { bubble = addMessage("bot", ""); bubble.classList.add("typing"); }
          reply += ev.delta;
          bubble.innerHTML = markdown(reply);
          bubble.scrollIntoView({ block: "end" });
          break;
        case "text_reset":  // a model died mid-reply; another one starts the answer again
          reply = ev.text;
          if (bubble) bubble.innerHTML = markdown(reply);
          break;
        case "tool_call":
          pendingChips.push(addChip(trace, "", `${ev.name}(${Object.keys(ev.args).length ? "…" : ""})`, JSON.stringify(ev.args, null, 2)));
          break;
        case "tool_result": {
          const chip = pendingChips.shift();
          if (chip) { chip.classList.add(ev.ok ? "ok" : "err"); chip.textContent += ev.ok ? " ✓" : " ✗"; if (!ev.ok) chip.nextSibling.textContent += "\n→ " + ev.error; }
          break;
        }
        case "blocked": {
          const chip = pendingChips.shift();
          if (chip) { chip.classList.add("blocked"); chip.textContent += " blocked"; chip.nextSibling.textContent += "\n→ " + ev.reason; }
          break;
        }
        case "cart": renderCart(ev.cart); break;
        case "order": renderOrder(ev.order); if (ev.order.status !== "CANCELLED") track(ev.order.order_id); break;
        case "notice":
        case "error": addMessage("system", ev.message); break;
        case "done": if (bubble) bubble.classList.remove("typing"); break;
      }
    });
    if (bubble) bubble.classList.remove("typing");
    if (state.speak && reply) speak(reply);
    if (!trace.childElementCount) trace.remove();
  } catch (err) {
    addMessage("system", "Something went wrong: " + err.message);
  } finally {
    state.busy = false; $("#send").disabled = false; $("#input").focus();
  }
}

// ---------- voice (browser speech APIs, no server cost) ----------
function speak(text) {
  const plain = text.replace(/\*\*/g, "").replace(/₹/g, "rupees ");
  const u = new SpeechSynthesisUtterance(plain);
  u.lang = /[\u0900-\u097F]/.test(plain) ? "hi-IN" : "en-IN";
  speechSynthesis.cancel(); speechSynthesis.speak(u);
}

function setupVoice() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognition) { $("#mic").title = "Voice input is not supported in this browser"; $("#mic").disabled = true; }
  else {
    const rec = new Recognition();
    rec.lang = "en-IN"; rec.interimResults = true;
    rec.onresult = (e) => {
      const text = [...e.results].map((r) => r[0].transcript).join(" ");
      $("#input").value = text;
      if (e.results[e.results.length - 1].isFinal) send(text);
    };
    rec.onend = () => $("#mic").classList.remove("listening");
    $("#mic").addEventListener("click", () => {
      if ($("#mic").classList.contains("listening")) { rec.stop(); return; }
      $("#mic").classList.add("listening"); rec.start();
    });
  }
  $("#speaker").addEventListener("click", () => {
    state.speak = !state.speak;
    $("#speaker").textContent = state.speak ? "🔊" : "🔇";
    if (!state.speak) speechSynthesis.cancel();
  });
}

// ---------- profile ----------
function setupProfile() {
  const dialog = $("#profile-dialog");
  $("#edit-profile").addEventListener("click", () => {
    fillProfileFields($("#form-profile"), CITIES, state.profile);
    dialog.showModal();
  });
  $("#save-profile").addEventListener("click", async (e) => {
    e.preventDefault();
    try {
      state.profile = await api("/api/me", { method: "PUT", body: JSON.stringify(formData($("#form-profile"))) });
      renderWho(); dialog.close();
      addMessage("system", "Profile saved. Genie will use it from your next message.");
    } catch (err) { alert(err.message); }
  });
}

// ---------- start ----------
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); send($("#input").value); });
$("#logout").addEventListener("click", logout);
setupVoice();
setupProfile();
setupAuth().then(() => { if (state.token) enterApp().catch(logout); });
