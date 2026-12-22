const $ = (s) => document.querySelector(s),
  role = document.body.dataset.role,
  dialog = $("dialog");
const esc = (s) =>
  String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const money = (n) => "₹" + n.toLocaleString("en-IN"),
  fields = (f) => Object.fromEntries(new FormData(f));
let timer;
function toast(msg) {
  const t = $("#toast");
  (dialog.open ? dialog : document.body).append(t);
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (t.hidden = true), 5500);
}
function modal(html) {
  $("#content").innerHTML = html;
  dialog.showModal();
}
async function api(path, body, method = body ? "POST" : "GET") {
  const res = await fetch("/api/" + path, {
    method,
    headers: {
      "Content-Type": "application/json",
      "X-CSRF": $("meta[name=csrf]").content,
    },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw Error(data.error || "Please try again.");
  return data;
}
function bind(el, fn, type = "click") {
  if (!el) return;
  el.addEventListener(type, async (e) => {
    e.preventDefault();
    const button = type === "submit" ? e.submitter : el;
    if (button) button.disabled = true;
    try {
      await fn(e);
    } catch (err) {
      toast(err.message);
    } finally {
      if (button) button.disabled = false;
    }
  });
}
bind($("#logout"), async () => {
  await api("auth/logout", {});
  sessionStorage.clear();
  location.href = "/";
});
const auth = $("#auth");
if (auth) {
  let register = false, reset = false;
  bind($("#reset"), () => {
    if (reset) return location.reload();
    reset = true;
    auth.elements.password.minLength = 10;
    register = false;
    auth.elements.name.required = false;
    auth.elements.name.parentElement.hidden = true;
    $("#toggle").hidden = true;
    $("#title").textContent = "Reset password";
    auth.elements.password.value = "";
    auth.elements.password.autocomplete = "new-password";
    auth.elements.password.parentElement.firstChild.textContent = "New password";
    $("#submit").textContent = "Email reset code";
    $("#reset").textContent = "Back to sign in";
  });
  bind($("#again"), () => location.reload());
  bind($("#verify"), () => enter("verify", fields($("#verify"))), "submit");
  bind($("#toggle"), () => {
    register = !register;
    auth.elements.password.minLength = register ? 10 : 9;
    auth.elements.password.autocomplete = register ? "new-password" : "current-password";
    auth.elements.name.required = register;
    auth.elements.name.parentElement.hidden = !register;
    $("#title").textContent = register ? "Create an account" : "Welcome back";
    $("#submit").textContent = register ? "Register" : "Sign in";
    $("#toggle").textContent = register
      ? "Sign in instead"
      : "Create an account";
  });
  async function enter(action, data) {
    const u = await api("auth/" + action, data);
    if (u.otp) {
      auth.reset();
      auth.hidden = $("#toggle").hidden = $("#reset").hidden = true;
      $("#title").textContent = "Check your email";
      $("#destination").textContent = (reset ? "If this account exists, look for a code at " : "We sent a code to ") + data.email + ". It expires in 5 minutes. Wait 60 seconds before requesting another.";
      const next = $("#verify").elements.new_password;
      next.parentElement.hidden = next.disabled = !u.change;
      next.required = u.change;
      $("#verify").hidden = false;
      $("#verify").elements.code.focus();
      return;
    }
    location.href =
      u.role === "admin" ? "/manage" : u.role !== "guest" ? "/stays" : sessionStorage.search ? "/#rooms" : "/";
  }
  bind(
    auth,
    () => enter(reset ? "reset" : register ? "register" : "login", fields(auth)),
    "submit",
  );
  document
    .querySelectorAll("[data-demo]")
    .forEach((b) => bind(b, () => enter("demo", { role: b.dataset.demo })));
}
const search = $("#search");
if (search) {
  const a = search.elements.arrival,
    b = search.elements.departure;
  function dates() {
    if (!a.value) return;
    b.min = new Date(a.valueAsNumber + 86400000).toISOString().slice(0, 10);
    if (b.value < b.min) b.value = b.min;
  }
  const prev = JSON.parse(sessionStorage.search || "null");
  if (prev && prev.arrival >= a.min) {
    for (const k in prev) search.elements[k].value = prev[k];
    dates();
  }
  search.oninput = () => {
    dates();
    $("#cards").textContent = "Check availability for your new dates.";
    $("#summary").textContent = "";
  };
  let generation = 0;
  async function find(scroll) {
    const q = fields(search),
      seq = ++generation;
    sessionStorage.search = JSON.stringify(q);
    const cards = $("#cards");
    cards.textContent = "Checking rooms…";
    const rooms = await api("rooms?" + new URLSearchParams(q));
    if (
      seq !== generation ||
      JSON.stringify(fields(search)) !== JSON.stringify(q)
    )
      return;
    const nights = (b.valueAsNumber - a.valueAsNumber) / 86400000;
    $("#summary").textContent =
      rooms.length +
      " available · " +
      nights +
      " night" +
      (nights === 1 ? "" : "s");
    cards.innerHTML =
      rooms
        .map(
          (r) =>
            `<article><img src="/static/images/${r.image}.jpg" alt="${esc(r.name)}"><div><small>ROOM ${esc(r.id)} &nbsp; / &nbsp; SLEEPS ${r.capacity}</small><h3>${esc(r.name)}</h3><p>${esc(r.details)}</p><div class="line"><span><b>${money(r.rate)}</b> / night</span><button>Reserve →</button></div></div></article>`,
        )
        .join("") || "<p>Try fewer guests or different dates.</p>";
    cards.querySelectorAll("button").forEach((btn, i) =>
      bind(btn, () => {
        const r = rooms[i];
        modal(
          `<small>REVIEW YOUR STAY</small><h2>${esc(r.name)}</h2><p>${q.arrival} → ${q.departure}</p><p>${q.guests} guest(s) · ${nights} night(s)</p><hr><h3>${money(r.total)} total</h3><p>Pay at the hotel. Cancel before check-in.</p>${role ? '<button id="book">Confirm booking</button>' : '<a class="btn" href="/login">Sign in to reserve</a>'}`,
        );
        bind($("#book"), async () => {
          const stay = await api("stays", { ...q, room: r.id, rate: r.rate });
          sessionStorage.notice =
            "Confirmed · " + stay.id + " · " + stay.notice;
          location.href = "/stays";
        });
      }),
    );
    if (scroll) $("#rooms").scrollIntoView({ behavior: "smooth" });
  }
  bind(search, () => find(true), "submit");
  find(false).catch((e) => ($("#cards").textContent = e.message));
}
if ($("#list")) {
  if (sessionStorage.notice) {
    toast(sessionStorage.notice);
    sessionStorage.removeItem("notice");
  }
  let stays = [];
  function render() {
    const term = $("#filter").value.toLowerCase();
    const results = stays.filter((b) =>
      [b.id, b.name, b.room, b.status, b.guest, b.email]
        .join(" ")
        .toLowerCase()
        .includes(term),
    );
    $("#stats").textContent =
      stays.length +
      " reservations · " +
      stays.filter((b) => b.status === "Checked in").length +
      " checked in";
    $("#list").innerHTML =
      results
        .map((b) => {
          const check =
            role !== "guest" &&
            b.arrival <= document.body.dataset.today &&
            b.departure > document.body.dataset.today;
          const actions =
            b.status === "Confirmed"
              ? [...(check ? ["Checked in"] : []), "Cancelled"]
              : b.status === "Checked in" && role !== "guest"
                ? ["Checked out"]
                : [];
          return `<div class="row"><div><small>${b.status.toUpperCase()} · ${b.id}</small><h3>${esc(b.name)} · ${esc(b.room)}</h3>${b.arrival} → ${b.departure} · ${b.guests} guest(s) · ${money(b.total)}<p>${esc(b.guest)} · ${esc(b.email)}</p></div><div>${actions.map((s) => `<button class="outline" data-id="${b.id}" data-status="${s}">${{ Cancelled: "Cancel", "Checked in": "Check in", "Checked out": "Check out" }[s]}</button>`).join("")}</div></div>`;
        })
        .join("") || "<p>No reservations found.</p>";
    document.querySelectorAll("[data-status]").forEach((btn) =>
      bind(btn, async () => {
        if (!confirm(btn.textContent + " reservation " + btn.dataset.id + "?"))
          return;
        const b = await api(
          "stays/" + btn.dataset.id,
          { status: btn.dataset.status },
          "PATCH",
        );
        toast(b.status + " · " + b.notice);
        await refresh();
      }),
    );
  }
  let refreshing = false;
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      stays = await api("stays");
      render();
      if ($("#occupancy-cards")) {
        try {
          const o = await api("occupancy");
          const labels = [["Rooms",o.total_rooms],["Occupied",o.occupied_rooms],["Available tonight",o.available_tonight],["Arrivals today",o.arrivals_today],["Departures due",o.departures_due]];
          $("#occupancy-cards").innerHTML = labels.map(([label,value]) => '<div class="occupancy-card"><strong>'+esc(value)+'</strong><small>'+esc(label)+'</small></div>').join("");
          $("#occupancy-time").textContent = "Updated " + new Date().toLocaleTimeString() + " · refreshes every 30 seconds";
        } catch(err) {
          $("#occupancy-cards").textContent = "Occupancy unavailable. " + err.message;
          $("#occupancy-time").textContent = "";
        }
      }
    } finally {
      refreshing = false;
    }
  }
  $("#filter").oninput = render;
  refresh().catch((e) => toast(e.message));
  setInterval(() => {
    if (!document.hidden) refresh().catch((e) => toast(e.message));
  }, 30000);
}
if ($("#inventory")) {
  function edit(r = {}) {
    modal(
      `<h2>${r.id ? "Edit" : "Add"} room</h2><form id="editor">${[
        ["id", "Room number"],
        ["name", "Room name"],
        ["details", "Amenities"],
        ["capacity", "Guests", 8],
        ["rate", "Nightly rate (₹)", 999999],
        ["image", "Photo (1–6)", 6],
      ]
        .map(
          ([k, l, max]) =>
            `<label>${l}<input name="${k}" value="${esc(r[k] ?? "")}" ${k === "id" && r.id ? "readonly" : ""} ${max ? 'type="number" min="1" max="' + max + '"' : ""} required></label>`,
        )
        .join("")}<button>Save room</button></form>`,
    );
    bind(
      $("#editor"),
      async () => {
        await api(
          "rooms" + (r.id ? "/" + r.id : ""),
          fields($("#editor")),
          r.id ? "PATCH" : "POST",
        );
        dialog.close();
        await load();
        toast("Room saved");
      },
      "submit",
    );
  }
  bind($("#add"), () => edit());
  async function load() {
    const rooms = await api("rooms?all=1");
    $("#inventory").innerHTML = rooms
      .map(
        (r) =>
          `<div class="row"><div>${esc(r.id)} · ${esc(r.name)} · ${money(r.rate)}</div><div><button class="outline edit">Edit</button><button class="link delete">Delete</button></div></div>`,
      )
      .join("");
    document
      .querySelectorAll(".edit")
      .forEach((b, i) => bind(b, () => edit(rooms[i])));
    document.querySelectorAll(".delete").forEach((b, i) =>
      bind(b, async () => {
        if (confirm("Delete this room?")) {
          await api("rooms/" + rooms[i].id, {}, "DELETE");
          await load();
        }
      }),
    );
    const users = await api("users"),
      box = $("#users");
    box.innerHTML = users
      .map(
        (u) =>
          `<div class="row">${esc(u.name)} · ${esc(u.id)}<select aria-label="Role" ${u.id === box.dataset.self || u.id.endsWith("@demo.invalid") ? "disabled" : ""}>${["guest", "staff", "admin"].map((r) => `<option ${u.role === r ? "selected" : ""}>${r}</option>`).join("")}</select></div>`,
      )
      .join("");
    box.querySelectorAll("select").forEach((b, i) =>
      bind(
        b,
        async () => {
          try {
            if (
              confirm("Change role for " + users[i].id + " to " + b.value + "?")
            ) {
              await api(
                "users/" + encodeURIComponent(users[i].id),
                { role: b.value },
                "PATCH",
              );
              toast("Role saved");
              users[i].role = b.value;
            }
          } finally {
            b.value = users[i].role;
          }
        },
        "change",
      ),
    );
  }
  load().catch((e) => toast(e.message));
}
