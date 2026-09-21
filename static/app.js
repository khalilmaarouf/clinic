/* Dental clinic reception — frontend. No framework. Arabic RTL. */
"use strict";

const $ = (s) => document.querySelector(s);

/* ---------------- tiny helpers ---------------- */
const esc = (s) =>
  String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

async function api(method, url, body) {
  const r = await fetch(url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await r.json(); } catch (_) {}
  if (r.status === 401) { location.href = "/"; throw new Error("انتهت الجلسة"); }
  if (!r.ok) {
    const e = new Error(data.error || "خطأ في الخادم");
    e.http = r.status;
    throw e;
  }
  return data;
}

const money = (n) => Number(n || 0).toLocaleString("en-US", { maximumFractionDigits: 2 });

let toastTimer = null;
function toast(msg, type) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (type ? " " + type : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3200);
}

function showLoading(on) { $("#loading").hidden = !on; }

/* ---------------- dates (client-local, ISO yyyy-mm-dd) ---------------- */
function parseISO(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d);
}
function toISO(dt) {
  const p = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())}`;
}
const todayISO = () => toISO(new Date());
function shiftISO(iso, n) {
  const d = parseISO(iso);
  d.setDate(d.getDate() + n);
  return toISO(d);
}
const DAYS_AR = ["الأحد", "الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت"];
function weekStartISO(iso) { // week starts Sunday
  const d = parseISO(iso);
  d.setDate(d.getDate() - d.getDay());
  return toISO(d);
}
function dayLabel(iso) {
  const d = parseISO(iso);
  return `${DAYS_AR[d.getDay()]} ${d.getDate()}/${d.getMonth() + 1}`;
}
function shortDow(iso) {
  return DAYS_AR[parseISO(iso).getDay()];
}
function endLabel(start, dur) {
  const [h, m] = start.split(":").map(Number);
  const t = h * 60 + m + (dur || 0);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(Math.floor(t / 60) % 24)}:${p(t % 60)}`;
}
function ageLabel(dob) {
  if (!dob) return "";
  const b = parseISO(dob);
  if (isNaN(b)) return "";
  const now = new Date();
  let y = now.getFullYear() - b.getFullYear();
  const m = now.getMonth() - b.getMonth();
  if (m < 0 || (m === 0 && now.getDate() < b.getDate())) y--;
  return y > 0 && y < 130 ? ` (${y} سنة)` : "";
}
function waDigits(ph) {
  let d = String(ph || "").replace(/[^\d]/g, "");
  if (/^05\d{8}$/.test(d)) d = "966" + d.slice(1); // local -> international
  return d;
}

/* ---------------- app state ---------------- */
let META = null;
let STATUSES = [];      // [{key, ar}]
let DOCTORS = [];
let SERVICES = [];      // [{id,name,duration_min}]
let CLINIC = "عيادة الأسنان";
let allPatients = [];
let CACHE = {};         // appointment objects by id
let USER = null;        // who is signed in (name, role)
let CAN = {};           // what that role may do, answered by the server
let ROLES = [];         // [{key, ar}] for the account form
let USERS = [];         // accounts (settings, admin only)
let SUB = null;         // subscription state of this installation
let SCOPE = { own_only: false, doctor_id: null };  // how wide this role's world is
const can = (c) => !!CAN[c];

const state = {
  tab: "home",
  board: todayISO(),
  weekStart: weekStartISO(todayISO()),
  month: todayISO().slice(0, 7) + "-01",
  openPatient: null, // id shown in file modal
  openVisit: null,   // appointment id shown in the visit modal
};

const NEXT = { scheduled: "arrived", arrived: "waiting", waiting: "with_doctor", with_doctor: "completed" };
const stAr = (k) => (STATUSES.find((s) => s.key === k) || {}).ar || k;
const putCache = (arr) => (arr || []).forEach((a) => (CACHE[a.id] = a));

/* ================================================================
   API fetch helpers
================================================================ */
async function getMeta() {
  const d = await api("GET", "/api/meta");
  META = d;
  CLINIC = d.clinic_name;
  STATUSES = d.statuses || [];
  DOCTORS = d.doctors || [];
  SERVICES = d.services || [];
  USER = d.user || null;
  CAN = d.can || {};
  SUB = d.subscription || null;
  SCOPE = d.scope || { own_only: false, doctor_id: null };
  $("#clinicName").textContent = CLINIC;
  // default board to the day the sample data is anchored on (server "today")
  const anchor = (d.is_demo && d.demo_today) || d.server_today;
  if (anchor) state.board = anchor;
  state.weekStart = weekStartISO(state.board);
  populateStaticSelects();
  applyRole();
  applyScope();
  renderSubscription();
  renderPending(d);
}

/* A clinic that arrived through the public signup form runs on sample data
   until the owner approves it. Say so plainly at the top of every screen —
   the doctor must know why «بدء بياناتي الحقيقية» refuses, before he tries
   it in front of a patient. */
function renderPending(d) {
  const el = $("#pendingBanner");
  if (!el) return;
  if (!d || !d.pending) { el.hidden = true; return; }
  el.innerHTML =
    "<b>عيادتك قيد المراجعة.</b> كل ما تراه الآن بيانات تجريبية للعرض — " +
    "يمكنك التنقّل في النظام وتجربة الأدوار. زر «بدء بياناتي الحقيقية» " +
    "يُفتح بعد الموافقة، وسنتواصل معك على الرقم الذي سجّلت به.";
  el.hidden = false;
}

/* A doctor works in their own column: the server confines every read to it,
   so the pickers are locked to match — the UI never offers a choice the API
   would silently override. */
function applyScope() {
  const sel = $("#afDoctor");
  if (sel) {
    sel.disabled = !!SCOPE.own_only;
    if (SCOPE.own_only && SCOPE.doctor_id != null) sel.value = String(SCOPE.doctor_id);
  }
  const dist = $("#homeDistPanel");   // “today across all doctors” — meaningless for one
  if (dist) dist.hidden = !!SCOPE.own_only;
}

/* ================================================================
   SUBSCRIPTION — trial countdown, activation, demo lock preview
================================================================ */
function fmtDateAr(iso) {
  const [y, m, d] = (iso || "").split("-");
  return d ? `${d}/${m}/${y}` : iso || "—";
}

function subDaysText(s) {
  if (s.locked) return s.reason === "suspended" ? "موقوف" : "منتهي";
  if (s.days_left === 0) return "ينتهي اليوم";
  return `${s.days_left} يوم`;
}

function renderSubscription() {
  const s = SUB;

  // topbar warning — late enough that acting on it is urgent, early enough
  // that it is not permanent wallpaper
  const banner = $("#subBanner");
  if (banner) {
    if (s && !s.locked && s.days_left <= 5) {
      banner.textContent = s.is_trial
        ? `فترة التجربة تنتهي خلال ${s.days_left} يوم — فعّل الاشتراك من الإعدادات.`
        : `الاشتراك ينتهي خلال ${s.days_left} يوم — جدّده من الإعدادات.`;
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
  }

  const line = $("#subLine");
  if (!line || !s) return;
  const until = fmtDateAr(s.until);
  if (s.locked) {
    line.textContent = s.reason === "suspended"
      ? "اشتراك النظام موقوف — تواصل مع الدعم."
      : `انتهى الاشتراك بتاريخ ${until}. أدخل كود التفعيل للمتابعة.`;
  } else if (s.is_trial) {
    line.textContent = `فترة تجريبية — ${subDaysText(s)} متبقية (حتى ${until}).`;
  } else {
    line.textContent = `اشتراك فعّال حتى ${until} — ${subDaysText(s)} متبقية.`;
  }
  $("#subInstance").textContent = s.instance_id || "—";

  const pv = $("#subPreviewWrap");
  if (pv) {
    // the switch only exists on a sample install; hide it once real data starts
    pv.hidden = !(s.preview || (META && META.is_demo));
    const btn = pv.querySelector('[data-act="preview-lock"]');
    if (btn) {
      btn.textContent = s.preview
        ? "إلغاء المعاينة والعودة إلى النظام"
        : "معاينة الشاشة المقفلة";
      btn.dataset.on = s.preview ? "0" : "1";
    }
  }
}

const subFormEl = $("#subForm");
if (subFormEl) {
  subFormEl.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const box = $("#subMsg");
    box.hidden = true;
    try {
      const d = await api("POST", "/api/subscription/activate",
                          { code: $("#subCode").value });
      $("#subCode").value = "";
      toast(`تم التفعيل حتى ${fmtDateAr(d.subscription.until)}`, "ok");
      await getMeta();
      renderSettings();
    } catch (e) {
      box.textContent = e.message;
      box.hidden = false;
    }
  });
}

/* The server decides what each role may do (PERMS in server.py) and reports it
   in /api/meta; the UI only reflects that answer, so the two can never drift.
   Markup carries the rule: data-need="clinical" shows only for roles that have
   it, data-need-not="money_write" hides for the roles that don't. */
function applyRole() {
  const u = USER || {};
  const who = $("#whoami");
  if (who) who.textContent = u.name ? `${u.name} · ${u.role_ar || ""}` : "";
  const st = document.querySelector('.tab[data-tab="settings"]');
  if (st) st.textContent = can("settings") ? "الإعدادات" : "حسابي";
  document.querySelectorAll("[data-need]").forEach((el) => {
    el.hidden = !can(el.dataset.need);
  });
  document.querySelectorAll("[data-need-not]").forEach((el) => {
    el.hidden = can(el.dataset.needNot);
  });
}

async function loadPatients() {
  const d = await api("GET", "/api/patients");
  allPatients = d.patients || [];
}

function loadDayAppts(iso) {
  return api("GET", "/api/appointments?date=" + iso).then((d) => {
    const arr = d.appointments || [];
    putCache(arr);
    return arr;
  });
}
function loadWeekAppts(from, to) {
  return api("GET", `/api/appointments?from=${from}&to=${to}`).then((d) => {
    const arr = d.appointments || [];
    putCache(arr);
    return arr;
  });
}

/* ================================================================
   select builders
================================================================ */
function populateStaticSelects() {
  // doctors
  const selD = $("#afDoctor");
  selD.innerHTML =
    '<option value="">— اختر الطبيب —</option>' +
    DOCTORS.map((x) => `<option value="${x.id}">${esc(x.name)}${x.specialty ? " · " + esc(x.specialty) : ""}</option>`).join("");
  // services
  const selS = $("#afService");
  selS.innerHTML =
    '<option value="">— اختر الخدمة —</option>' +
    SERVICES.map(
      (x) =>
        `<option value="${x.id}" data-dur="${x.duration_min}" data-name="${esc(x.name)}" data-price="${x.price || 0}">` +
        `${esc(x.name)} (${x.duration_min} د${Number(x.price) > 0 ? " · " + x.price : ""})</option>`
    ).join("");
  selS.addEventListener("change", () => {
    const opt = selS.selectedOptions[0];
    $("#afDur").textContent = opt && opt.dataset.dur ? opt.dataset.dur + " دقيقة" : "—";
  });
  // statuses (appointment form)
  $("#afStatus").innerHTML = STATUSES.map(
    (s) => `<option value="${s.key}">${esc(s.ar)}</option>`
  ).join("");
  $("#afStatus").value = "scheduled";
}

function fillPatientSelect() {
  $("#afPatient").innerHTML =
    '<option value="">— اختر مريضاً —</option>' +
    allPatients
      .slice()
      .sort((a, b) => a.name.localeCompare(b.name, "ar"))
      .map((p) => `<option value="${p.id}">${esc(p.name)}${p.phone ? " · " + esc(p.phone) : ""}</option>`)
      .join("");
}

function statusSelect(key, id) {
  return `<select class="st-select st-${key}" data-chg="status" data-id="${id}">` +
    STATUSES.map((s) => `<option value="${s.key}"${s.key === key ? " selected" : ""}>${esc(s.ar)}</option>`).join("") +
    `</select>`;
}
const badge = (k) => `<span class="badge st-${k}">${esc(stAr(k))}</span>`;

/* ================================================================
   TABS
================================================================ */
function setTab(t) {
  state.tab = t;
  document.querySelectorAll(".view").forEach((v) => (v.hidden = true));
  document.querySelectorAll(".tab").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === t)
  );
  $("#view-" + t).hidden = false;
  if (t === "home") renderHome();
  else if (t === "day") renderDay();
  else if (t === "week") renderWeek();
  else if (t === "money") renderMoney();
  else if (t === "settings") renderSettings();
  else renderPatients();
}

/* ================================================================
   HOME DASHBOARD
================================================================ */
function moneyRowHtml(rev) {
  return [
    { l: "مستحق اليوم", v: rev.charged, k: "" },
    { l: "مقبوض اليوم", v: rev.paid, k: "in" },
    { l: "باقي على المرضى", v: rev.unpaid_all_time, k: "due" },
  ]
    .map((x) => `<div class="money-card ${x.k}"><div class="m-label">${x.l}</div>
      <div class="m-val">${money(x.v)}<small>ل.س</small></div></div>`)
    .join("");
}

async function renderHome() {
  showLoading(true);
  const iso = state.board || todayISO();
  try {
    const [arr, stats] = await Promise.all([
      loadDayAppts(iso),
      api("GET", "/api/stats?date=" + iso),
    ]);
    const c = {};
    STATUSES.forEach((s) => (c[s.key] = 0));
    arr.forEach((a) => (c[a.status] = (c[a.status] || 0) + 1));

    const hour = new Date().getHours();
    const greet = hour < 12 ? "صباح الخير" : hour < 17 ? "نهارك سعيد" : "مساء الخير";
    $("#homeGreeting").textContent = greet + " 👋";
    $("#homeSub").textContent = `${CLINIC} · ${dayLabel(iso)} · ${arr.length} موعد اليوم`;

    const cards = [
      { n: arr.length, l: "مواعيد اليوم", k: "brand" },
      { n: c.arrived + c.waiting, l: "في الانتظار", k: "wait" },
      { n: c.with_doctor, l: "عند الطبيب", k: "doc" },
      { n: c.completed, l: "مكتملة", k: "ok" },
      { n: c.cancelled + c.no_show, l: "ملغي / لم يحضر", k: "bad" },
      { n: allPatients.length, l: "إجمالي المرضى", k: "brand" },
    ];
    $("#homeStats").innerHTML = cards
      .map((x) => `<div class="stat-card ${x.k}"><div class="stat-num ${x.k}">${x.n}</div><div class="stat-label">${x.l}</div></div>`)
      .join("");
    $("#homeMoney").innerHTML = moneyRowHtml(stats.revenue || {});

    const now = arr
      .filter((a) => ["arrived", "waiting", "with_doctor"].includes(a.status))
      .sort((a, b) => (a.time < b.time ? -1 : 1));
    $("#homeNow").innerHTML = now.length
      ? now
          .map(
            (a) => `<div class="mini-row">
              <span class="mr-time">${esc(a.time)}</span>
              <span class="mr-name" data-act="patient" data-id="${a.patient_id}">${esc(a.patient_name)}</span>
              <span class="mr-doc">${a.doctor_name ? esc(a.doctor_name) : ""}</span>
              ${statusSelect(a.status, a.id)}
            </div>`
          )
          .join("")
      : '<div class="pt-empty">لا أحد في الانتظار الآن</div>';

    const total = arr.length || 1;
    $("#homeDoctors").innerHTML =
      DOCTORS.map((d) => {
        const n = arr.filter((a) => a.doctor_id === d.id).length;
        const pct = Math.round((n / total) * 100);
        return `<div class="dist-row"><span class="dr-name">${esc(d.name)}</span>
          <span class="dr-bar"><i style="width:${pct}%"></i></span>
          <span class="dr-num">${n}</span></div>`;
      }).join("") || '<div class="pt-empty">لا أطباء</div>';
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   DAY BOARD
================================================================ */
async function renderDay() {
  showLoading(true);
  const iso = state.board;
  $("#dayPicker").value = iso;
  $("#dayTitle").textContent = dayLabel(iso);
  try {
    const arr = await loadDayAppts(iso);
    // chips
    const counts = {};
    STATUSES.forEach((s) => (counts[s.key] = 0));
    arr.forEach((a) => (counts[a.status] = (counts[a.status] || 0) + 1));
    $("#dayChips").innerHTML = STATUSES.filter((s) => counts[s.key] > 0)
      .map((s) => `<div class="chip"><span class="num st-${s.key}">${counts[s.key]}</span>${esc(s.ar)}</div>`)
      .join("") || "";
    // cards
    arr.sort((a, b) => (a.time < b.time ? -1 : 1));
    const board = $("#dayBoard");
    if (!arr.length) {
      board.innerHTML =
        `<div class="empty">لا توجد مواعيد لهذا اليوم<br><br>` +
        `<button class="btn primary" data-act="new-appt" data-date="${iso}">+ إضافة موعد</button></div>`;
    } else {
      board.innerHTML = arr.map(apptCardHtml).join("");
    }
  } catch (e) {
    toast(e.message, "err");
    $("#dayBoard").innerHTML = '<div class="empty">تعذّر تحميل اليوم</div>';
  } finally {
    showLoading(false);
  }
}

function apptCardHtml(a) {
  const terminal = ["completed", "cancelled", "no_show"].includes(a.status);
  const next = NEXT[a.status];
  const notes = a.notes ? `<div class="appt-notes">${esc(a.notes)}</div>` : "";
  const allergy = a.patient_allergies
    ? `<div class="appt-alert">⚠ حساسية: ${esc(a.patient_allergies)}</div>` : "";
  const treat = a.treatment || a.diagnosis
    ? `<div class="treat-line"><b>العلاج</b> ${esc(a.treatment || a.diagnosis)}${a.tooth ? " · سن " + esc(a.tooth) : ""}</div>`
    : "";
  const bill = Number(a.cost) > 0
    ? `<div class="treat-money">الكلفة ${money(a.cost)} · مدفوع ${money(a.paid)} · باقي ${money(a.cost - a.paid)}</div>`
    : "";
  return `<div class="appt-card st-${a.status}${terminal ? " dim" : ""}">
    <div class="appt-time"><span class="t">${esc(a.time)}</span><span class="e">حتى ${endLabel(a.time, a.duration_min)}</span></div>
    <div class="appt-main">
      <div class="appt-name" data-act="patient" data-id="${a.patient_id}">${esc(a.patient_name)}</div>
      <div class="appt-sub">${a.service ? esc(a.service) + " · " : ""}${a.doctor_name ? esc(a.doctor_name) : "بدون طبيب"}${a.checkin_at ? " · حضور " + esc(a.checkin_at) : ""}</div>
      ${allergy}${notes}${treat}${bill}
    </div>
    <div class="appt-actions">
      ${statusSelect(a.status, a.id)}
      <div class="appt-rowbtns">
        ${next ? `<button class="btn primary sm" data-act="advance" data-id="${a.id}" data-next="${next}">${esc(stAr(next))}</button>` : ""}
        <button class="btn ghost sm" data-act="visit" data-id="${a.id}">الزيارة</button>
        <button class="btn ghost sm" data-act="wa" data-id="${a.id}">واتساب</button>
        <button class="btn ghost sm" data-act="edit-appt" data-id="${a.id}">تعديل</button>
      </div>
    </div>
  </div>`;
}

/* ================================================================
   WEEK CALENDAR
================================================================ */
async function renderWeek() {
  showLoading(true);
  const from = state.weekStart;
  const to = shiftISO(from, 6);
  $("#weekTitle").textContent = `${dayLabel(from)} — ${dayLabel(to)}`;
  const tISO = todayISO();
  try {
    const arr = await loadWeekAppts(from, to);
    const byDate = {};
    arr.forEach((a) => {
      (byDate[a.date] = byDate[a.date] || []).push(a);
    });
    let cols = "";
    for (let i = 0; i < 7; i++) {
      const iso = shiftISO(from, i);
      const list = (byDate[iso] || []).sort((a, b) => (a.time < b.time ? -1 : 1));
      const isToday = iso === tISO;
      const isPast = iso < tISO;
      const d = parseISO(iso);
      const chips =
        list.map(
          (a) => `<div class="wchip st-${a.status}" data-act="edit-appt" data-id="${a.id}" title="${esc(a.patient_name)}">
              <span class="wt">${esc(a.time)}</span> <span class="wn">${esc(a.patient_name)}</span>
            </div>`
        ).join("") ||
        '<div class="pt-empty" style="padding:8px">لا مواعيد</div>';
      cols += `<div class="day-col${isToday ? " today" : ""}${isPast && !isToday ? " pastday" : ""}">
        <div class="day-head">
          <span class="dow">${shortDow(iso)}</span>
          <span class="dnum">${d.getDate()}/${d.getMonth() + 1}</span>
          <div class="day-add"><button data-act="new-appt" data-date="${iso}" title="إضافة موعد">＋</button></div>
        </div>
        <div class="day-body">${chips}</div>
      </div>`;
    }
    $("#weekGrid").innerHTML = cols;
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   PATIENTS
================================================================ */
async function renderPatients() {
  showLoading(true);
  try {
    await loadPatients();
    fillPatientSelect();
    applyPatientFilter();
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

function applyPatientFilter() {
  const q = $("#patientSearch").value.trim().toLowerCase();
  const list = allPatients.filter(
    (p) => !q || p.name.toLowerCase().includes(q) || String(p.phone).includes(q)
  );
  $("#patientCount").textContent = `${list.length} مريض`;
  const box = $("#patientsList");
  if (!list.length) {
    box.innerHTML = '<div class="empty">لا يوجد مرضى مطابقون</div>';
    return;
  }
  box.innerHTML = list
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name, "ar"))
    .map(
      (p) => `<div class="pat-row">
        <div class="pat-main" data-act="patient" data-id="${p.id}">
          <div class="pat-name">${esc(p.name)}</div>
          <div class="pat-meta">${p.phone ? '<span class="ph">' + esc(p.phone) + "</span>" : "بدون جوال"}${p.gender ? " · " + esc(p.gender) : ""}</div>
        </div>
        <button class="btn primary sm" data-act="pt-book" data-id="${p.id}">+ موعد</button>
        <button class="btn ghost sm" data-act="patient-edit" data-id="${p.id}">تعديل</button>
      </div>`
    )
    .join("");
}

/* ================================================================
   PATIENT FILE MODAL
================================================================ */
async function openPatient(id) {
  state.openPatient = id;
  showLoading(true);
  try {
    const d = await api("GET", `/api/patients/${id}`);
    const p = d.patient;
    state.openPatientData = d;
    $("#ptTitle").textContent = p.name;
    $("#ptEditBtn").hidden = false;
    $("#ptEditBtn").dataset.id = id;
    $("#pt-book").dataset.id = id;
    const info = [];
    if (p.phone) info.push(`<div class="kv"><b>الجوال</b><span class="ph">${esc(p.phone)}</span></div>`);
    if (p.dob) info.push(`<div class="kv"><b>تاريخ الميلاد</b>${esc(p.dob)}${ageLabel(p.dob)}</div>`);
    if (p.gender) info.push(`<div class="kv"><b>الجنس</b>${esc(p.gender)}</div>`);
    info.push(`<div class="kv"><b>عدد الزيارات السابقة</b>${d.past.length}</div>`);
    const t = d.totals || {};
    if (Number(t.charged) > 0) {
      info.push(`<div class="kv"><b>الحساب</b>مطلوب ${money(t.charged)} · مدفوع ${money(t.paid)} · <span class="due">باقي ${money(t.due)}</span></div>`);
    }
    if (p.notes) info.push(`<div class="kv"><b>ملاحظات</b>${esc(p.notes)}</div>`);
    $("#ptInfo").innerHTML = info.join("");

    // The medical record is the doctor's screen. For the front desk these three
    // blocks are marked data-need="clinical" and never shown — and the server
    // already sent them empty, so there is nothing here to reveal.
    if (can("clinical")) {
      const med = [
        { l: "حساسية", v: p.allergies, alert: true },
        { l: "أمراض مزمنة", v: p.chronic },
        { l: "أدوية حالية", v: p.med_notes },
      ].filter((x) => x.v);
      $("#ptMed").innerHTML = med.length
        ? med.map((x) => `<div class="med-item${x.alert ? " alert" : ""}"><b>${x.l}</b>${esc(x.v)}</div>`).join("")
        : '<div class="med-item med-wide"><b>التاريخ المرضي</b>لا يوجد — أضفه من زر «تعديل»</div>';

      const rx = d.prescriptions || [];
      $("#ptRxBtn").dataset.id = id;
      $("#ptRx").innerHTML = rx.length
        ? rx.map(rxCardHtml).join("")
        : '<div class="pt-empty">لا وصفات — اضغط "+ وصفة" لكتابة واحدة</div>';

      const atts = d.attachments || [];
      $("#ptAttBtn").dataset.id = id;
      $("#ptAtt").innerHTML = atts.length
        ? atts.map(attCardHtml).join("")
        : '<div class="pt-empty">لا مرفقات — ارفع صورة الأشعة أو التقرير من الزر أعلاه</div>';
    }

    const enrich = (arr) => {
      (arr || []).forEach((a) => {
        a.patient_name = p.name;
        a.patient_phone = p.phone;
        putCache(a);
      });
    };
    enrich(d.upcoming);
    enrich(d.past);

    const up = d.upcoming || [];
    $("#ptUpcoming").innerHTML = up.length
      ? up.map((a) => patientApptHtml(a, true)).join("")
      : '<div class="pt-empty">لا مواعيد قادمة — اضغط "+ موعد" للحجز</div>';

    const past = d.past || [];
    $("#ptPast").innerHTML = past.length
      ? past.map((a) => patientApptHtml(a, false)).join("")
      : '<div class="pt-empty">لا سجل سابق</div>';

    $("#modalPatient").hidden = false;
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

function patientApptHtml(a, live) {
  const when = `<span class="when">${dayLabel(a.date)}<br>${esc(a.time)}</span>`;
  const what = `<div class="what">${a.service ? esc(a.service) : "موعد"}<small>${a.doctor_name ? esc(a.doctor_name) : ""}</small></div>`;
  const st = badge(a.status);
  const clinical = [];
  if (a.diagnosis) clinical.push(`<b>التشخيص</b> ${esc(a.diagnosis)}`);
  if (a.treatment) clinical.push(`<b>العلاج</b> ${esc(a.treatment)}`);
  if (a.tooth) clinical.push(`<b>السن</b> ${esc(a.tooth)}`);
  const cl = clinical.length ? `<div class="treat-line">${clinical.join(" · ")}</div>` : "";
  const bi = Number(a.cost) > 0
    ? `<div class="treat-money">مطلوب ${money(a.cost)} · مدفوع ${money(a.paid)} · باقي ${money(a.cost - a.paid)}</div>`
    : "";
  if (!live) {
    return `<div class="pt-appt">${when}<div class="what-wrap">${what}${cl}${bi}</div>${st}
      <button class="btn ghost sm" data-act="visit" data-id="${a.id}">الزيارة</button></div>`;
  }
  return `<div class="pt-appt">${when}${what}
    ${statusSelect(a.status, a.id)}
    <button class="btn ghost sm" data-act="visit" data-id="${a.id}">الزيارة</button>
    <button class="btn ghost sm" data-act="wa" data-id="${a.id}">واتساب</button>
    <button class="btn ghost sm" data-act="edit-appt" data-id="${a.id}">تعديل</button>
  </div>`;
}

function rxCardHtml(r) {
  return `<div class="rx-card">
    <div class="rx-top">
      <span class="rx-date">${dayLabel(r.date)}${r.doctor_name ? " · " + esc(r.doctor_name) : ""}</span>
      <span class="rx-actions">
        <button class="btn ghost tiny" data-act="rx-wa" data-id="${r.id}">واتساب</button>
        <button class="btn ghost tiny" data-act="rx-print" data-id="${r.id}">طباعة</button>
        <button class="btn ghost tiny" data-act="rx-del" data-id="${r.id}">حذف</button>
      </span>
    </div>
    <div class="rx-items">${esc(r.items)}</div>
    ${r.notes ? `<div class="rx-notes">${esc(r.notes)}</div>` : ""}
  </div>`;
}

/* ================================================================
   PATIENT ADD / EDIT MODAL
================================================================ */
function openPatientForm(id) {
  const title = $("#ptAddTitle");
  $("#ptAddForm").reset();
  $("#pafId").value = "";
  if (id) {
    const p = allPatients.find((x) => x.id == id);
    title.textContent = "تعديل بيانات المريض";
    $("#pafId").value = id;
    $("#pafName").value = p.name;
    $("#pafPhone").value = p.phone || "";
    $("#pafDob").value = p.dob || "";
    $("#pafGender").value = p.gender || "";
    $("#pafNotes").value = p.notes || "";
    $("#pafAllergies").value = p.allergies || "";
    $("#pafChronic").value = p.chronic || "";
    $("#pafMeds").value = p.med_notes || "";
  } else {
    title.textContent = "إضافة مريض";
  }
  $("#modalPtAdd").hidden = false;
  $("#pafName").focus();
}

async function savePatientForm(ev) {
  ev.preventDefault();
  const id = $("#pafId").value;
  const body = {
    name: $("#pafName").value.trim(),
    phone: $("#pafPhone").value.trim(),
    dob: $("#pafDob").value,
    gender: $("#pafGender").value,
  };
  if (can("clinical")) {
    // the front desk registers the patient; the medical history is the doctor's
    body.notes = $("#pafNotes").value.trim();
    body.allergies = $("#pafAllergies").value.trim();
    body.chronic = $("#pafChronic").value.trim();
    body.med_notes = $("#pafMeds").value.trim();
  }
  if (!body.name) return toast("الاسم مطلوب", "err");
  showLoading(true);
  try {
    if (id) await api("PATCH", `/api/patients/${id}`, body);
    else await api("POST", "/api/patients", body);
    $("#modalPtAdd").hidden = true;
    toast(id ? "تم حفظ التعديل" : "تمت إضافة المريض", "ok");
    await renderPatients();
    if (id) await openPatient(id);
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   APPOINTMENT MODAL (new / edit)
================================================================ */
function resetApptForm() {
  $("#apptForm").reset();
  $("#afId").value = "";
  $("#apptError").hidden = true;
  $("#afNewToggle").checked = false;
  $("#afNewFields").hidden = true;
  $("#afNewName").value = "";
  $("#afNewPhone").value = "";
  $("#afStatus").value = "scheduled";
  $("#afNotes").value = "";
  $("#apptModalTitle").textContent = "موعد جديد";
  $("#apptSaveBtn").textContent = "حجز الموعد";
  $("#afDoctor").selectedIndex = DOCTORS.length ? 1 : 0; // first doctor
  applyScope();  // …unless this is a doctor, whose own column is the only one
  $("#afService").value = "";
  $("#afDur").textContent = "—";
  $("#afPatient").disabled = false;
  $("#afNewToggle").closest(".check").hidden = false;
}

function openApptModal(opts = {}) {
  resetApptForm();
  const date = opts.date || state.board || todayISO();
  $("#afDate").value = date;
  $("#afTime").value = opts.time || "09:00";
  if (opts.patient_id) {
    $("#afPatient").value = String(opts.patient_id);
  }
  if (opts.doctor_id) $("#afDoctor").value = String(opts.doctor_id);
  if (opts.service) {
    const svc = SERVICES.find((s) => s.name === opts.service);
    if (svc) { $("#afService").value = String(svc.id); $("#afDur").textContent = svc.duration_min + " دقيقة"; }
    else $("#afNotes").value = opts.service;
  }
  $("#modalAppt").hidden = false;
  $("#afTime").focus();
}

function openEditAppt(id) {
  const a = CACHE[id];
  if (!a) return toast("تعذّر فتح الموعد", "err");
  resetApptForm();
  $("#apptModalTitle").textContent = "تعديل موعد";
  $("#apptSaveBtn").textContent = "حفظ التعديل";
  $("#afId").value = id;
  // patient read-only
  const opt = allPatients.find((p) => p.id == a.patient_id);
  if (opt) $("#afPatient").value = String(opt.id);
  else {
    $("#afPatient").innerHTML = `<option value="${a.patient_id}">${esc(a.patient_name)}</option>`;
    $("#afPatient").value = String(a.patient_id);
  }
  $("#afPatient").disabled = true;
  $("#afNewToggle").closest(".check").hidden = true;
  $("#afDoctor").value = a.doctor_id ? String(a.doctor_id) : "";
  const svc = SERVICES.find((s) => s.name === a.service);
  if (svc) { $("#afService").value = String(svc.id); $("#afDur").textContent = svc.duration_min + " دقيقة"; }
  else if (a.service) {
    $("#afService").insertAdjacentHTML("afterbegin", `<option value="" data-dur="${a.duration_min}" selected>${esc(a.service)} (${a.duration_min} د)</option>`);
    $("#afDur").textContent = a.duration_min + " دقيقة";
  } else $("#afService").value = "";
  $("#afDate").value = a.date;
  $("#afTime").value = a.time;
  $("#afStatus").value = a.status;
  $("#afNotes").value = a.notes || "";
  $("#modalAppt").hidden = false;
}

async function saveApptForm(ev) {
  ev.preventDefault();
  const id = $("#afId").value;
  const isEdit = !!id;
  const errBox = $("#apptError");
  errBox.hidden = true;
  const svcOpt = $("#afService").selectedOptions[0];
  const service =
    svcOpt && svcOpt.value
      ? svcOpt.dataset.name || svcOpt.textContent.replace(/\s*\(.*\)$/, "").trim()
      : "";
  const duration = svcOpt && svcOpt.value ? parseInt(svcOpt.dataset.dur || "30", 10) : 30;

  const body = {
    doctor_id: $("#afDoctor").value ? Number($("#afDoctor").value) : null,
    service,
    duration_min: duration,
    date: $("#afDate").value,
    time: $("#afTime").value,
    notes: $("#afNotes").value.trim(),
    status: $("#afStatus").value,
  };
  // a new booking inherits the service price, so the visit screen opens
  // with the right amount already filled in
  if (!isEdit) {
    const svc = SERVICES.find((s) => s.name === service);
    body.cost = svc ? Number(svc.price || 0) : 0;
  }

  if (isEdit) {
    const a = CACHE[id];
    if (!service && a && a.service) body.service = a.service;
    if (!service && a && a.duration_min) body.duration_min = a.duration_min;
  } else {
    const isNew = $("#afNewToggle").checked;
    const pid = $("#afPatient").value;
    if (isNew) {
      const nm = $("#afNewName").value.trim();
      if (!nm) return toast("اكتب اسم المريض الجديد", "err");
      body.patient = { name: nm, phone: $("#afNewPhone").value.trim() };
    } else if (!pid) {
      return toast("اختر المريض أو فعّل «مريض جديد»", "err");
    } else {
      body.patient_id = Number(pid);
    }
  }
  if (!body.date || !body.time) return toast("حدّد التاريخ والوقت", "err");

  showLoading(true);
  try {
    if (isEdit) await api("PATCH", `/api/appointments/${id}`, body);
    else await api("POST", "/api/appointments", body);
    $("#modalAppt").hidden = true;
    toast(isEdit ? "تم حفظ التعديل" : "تم حجز الموعد", "ok");
    refreshAfterApptChange();
  } catch (e) {
    if (e.http === 400 && e.message) {
      errBox.textContent = e.message;
      errBox.hidden = false;
    } else toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

async function setStatus(apptId, status) {
  showLoading(true);
  try {
    await api("PATCH", `/api/appointments/${apptId}`, { status });
    toast("تم تحديث الحالة: " + stAr(status), "ok");
    refreshAfterApptChange();
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

function refreshAfterApptChange(keepVisit) {
  if (state.openPatient) openPatient(state.openPatient);
  if (state.tab === "home") renderHome();
  else if (state.tab === "day") renderDay();
  else if (state.tab === "week") renderWeek();
  else if (state.tab === "money") renderMoney();
  else if (state.tab !== "settings") renderPatients();
  // keep the visit modal in sync (it may be open above the refreshed view)
  if (keepVisit && state.openVisit && CACHE[state.openVisit]) {
    const a = CACHE[state.openVisit];
    $("#vfDiag").value = a.diagnosis || "";
    $("#vfTreat").value = a.treatment || "";
    $("#vfTooth").value = a.tooth || "";
    $("#vfNotes").value = a.notes || "";
    $("#vfCost").value = a.cost || 0;
    $("#vfPaid").value = a.paid || 0;
    visitDue();
    renderVisitAtt(a);
    $("#modalVisit").hidden = false;
  }
}

/* ================================================================
   WHATSAPP REMINDER MODAL (editable message)
================================================================ */
function refreshWaLink() {
  const a = $("#waText").value;
  // patient id we stored
  const waPid = CACHE_PHONE; // phone of opened reminder
  const digits = waDigits(waPid);
  const link = $("#waLink");
  if (digits) {
    link.href = "https://wa.me/" + digits + "?text=" + encodeURIComponent(a);
    link.removeAttribute("target");
    link.setAttribute("target", "_blank");
    link.style.pointerEvents = "auto";
    link.style.opacity = "1";
  }
}
let CACHE_PHONE = "";
function openWa(id) {
  const a = CACHE[id];
  if (!a) return toast("تعذّر فتح التذكير", "err");
  CACHE_PHONE = a.patient_phone;
  $("#waPatient").textContent = a.patient_name + (a.patient_phone ? " (" + a.patient_phone + ")" : "");
  const lines = [
    `مرحباً ${a.patient_name} 👋`, "",
    `${CLINIC} تذكّرك بموعدك:`,
    `📅 ${dayLabel(a.date)} — الساعة ${a.time}`,
    a.doctor_name ? `👨‍⚕️ الطبيب: ${a.doctor_name}` : "",
    a.service ? `🩺 الخدمة: ${a.service}` : "",
    "", "في حال تعذّر الحضور نرجو إبلاغنا مسبقاً.",
    "شكراً لكم 🌸",
  ];
  $("#waText").value = lines.join("\n");
  refreshWaLink();
  $("#modalWa").hidden = false;
  $("#waText").focus();
}

/* ================================================================
   ATTACHMENTS (X-rays / photos / reports)
================================================================ */
const KIND_AR = { xray: "أشعة", photo: "صورة سريرية", report: "تقرير", other: "ملف" };
const fmtSize = (b) =>
  b > 1048576 ? (b / 1048576).toFixed(1) + " م.ب" : Math.max(1, Math.round(b / 1024)) + " ك.ب";
const attUrl = (id) => "/api/attachments/" + id + "/file";

function attCardHtml(f) {
  const isImg = String(f.mime || "").startsWith("image/");
  return `<div class="att-card">
    <div class="att-thumb" data-act="att-open" data-id="${f.id}">
      ${isImg ? `<img src="${attUrl(f.id)}" alt="" loading="lazy">` : '<div class="att-doc">PDF</div>'}
    </div>
    <div class="att-meta">
      <div class="att-title">${esc(f.title || KIND_AR[f.kind] || "مرفق")}</div>
      <div class="att-sub">${esc(KIND_AR[f.kind] || "")} · ${dayLabel(f.date)} · ${fmtSize(f.size || 0)}</div>
      <div class="att-actions">
        <button class="btn ghost tiny" data-act="att-open" data-id="${f.id}">عرض</button>
        <a class="btn ghost tiny" href="${attUrl(f.id)}" download="${esc(f.filename || "file")}">تنزيل</a>
        <button class="btn ghost tiny" data-act="att-del" data-id="${f.id}">حذف</button>
      </div>
    </div>
  </div>`;
}

function openAttForm(patientId, apptId) {
  $("#attForm").reset();
  $("#attError").hidden = true;
  $("#attPatient").value = patientId;
  $("#attAppt").value = apptId || "";
  $("#attDate").value = (META && META.server_today) || todayISO();
  $("#modalAtt").hidden = false;
}

async function uploadAttachment(ev) {
  ev.preventDefault();
  const pid = $("#attPatient").value;
  const file = $("#attFile").files[0];
  const errBox = $("#attError");
  errBox.hidden = true;
  if (!file) { errBox.textContent = "اختر ملفاً"; errBox.hidden = false; return; }
  if (file.size > 20 * 1024 * 1024) {
    errBox.textContent = "حجم الملف كبير — الحد 20 ميغابايت";
    errBox.hidden = false;
    return;
  }
  const q = new URLSearchParams({
    kind: $("#attKind").value,
    title: $("#attTitle").value.trim(),
    date: $("#attDate").value,
    name: file.name,
  });
  if ($("#attAppt").value) q.set("appointment_id", $("#attAppt").value);
  const btn = $("#attSave");
  btn.disabled = true;
  btn.textContent = "… جارٍ الرفع";
  try {
    const r = await fetch(`/api/patients/${pid}/attachments?` + q.toString(), {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || "تعذّر رفع الملف");
    $("#modalAtt").hidden = true;
    toast("تم رفع الملف", "ok");
    if (String(state.openPatient) === String(pid)) await openPatient(pid);
  } catch (e) {
    errBox.textContent = e.message;
    errBox.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = "رفع";
  }
}

function showAttachment(id) {
  const list = (state.openPatientData && state.openPatientData.attachments) || [];
  const f = list.find((x) => x.id === id);
  if (!f) return;
  const isImg = String(f.mime || "").startsWith("image/");
  $("#viewTitle").textContent = (f.title || KIND_AR[f.kind] || "مرفق") + " — " + dayLabel(f.date);
  $("#viewBody").innerHTML = isImg
    ? `<img class="att-full" src="${attUrl(id)}" alt="">`
    : `<iframe class="att-frame" src="${attUrl(id)}"></iframe>`;
  $("#modalView").hidden = false;
}

async function deleteAttachment(id) {
  if (!confirm("حذف هذا المرفق نهائياً؟")) return;
  showLoading(true);
  try {
    await api("DELETE", `/api/attachments/${id}`);
    toast("تم حذف المرفق", "ok");
    if (state.openPatient) await openPatient(state.openPatient);
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

/* ================================================================
   VISIT MODAL — attendance + clinical record + payment
================================================================ */
function visitDue() {
  const c = Number($("#vfCost").value || 0);
  const p = Number($("#vfPaid").value || 0);
  const d = Math.round((c - p) * 100) / 100;
  const box = $("#vfDue");
  box.textContent = money(d);
  box.style.color = d > 0 ? "#b45309" : "#166534";
  // doctors read the visit money but do not set it — that is the desk's job
  const ro = $("#vfMoneyRO");
  if (ro) {
    ro.textContent = `مطلوب ${money(c)} · مدفوع ${money(p)} · باقي ${money(d)} ل.س`;
  }
}

function openVisit(id) {
  const a = CACHE[id];
  if (!a) return toast("تعذّر فتح الزيارة", "err");
  state.openVisit = id;
  $("#visitForm").reset();
  $("#visitError").hidden = true;
  $("#vfId").value = id;
  $("#visitTitle").textContent = "زيارة: " + a.patient_name;
  $("#visitHead").innerHTML = `
    <div><b>${esc(a.patient_name)}</b> — ${dayLabel(a.date)} الساعة ${esc(a.time)}</div>
    <div class="vh-sub">${a.service ? esc(a.service) + " · " : ""}${a.doctor_name ? esc(a.doctor_name) : "بدون طبيب"}</div>
    ${a.patient_allergies ? `<div class="vh-sub" style="color:#b91c1c;font-weight:700">⚠ حساسية: ${esc(a.patient_allergies)}</div>` : ""}
    <div class="vh-sub">من ملفه: <span data-act="patient" data-id="${a.patient_id}" style="text-decoration:underline;cursor:pointer">افتح الملف الكامل</span></div>`;
  if (can("clinical")) {
    $("#vfDiag").value = a.diagnosis || "";
    $("#vfTreat").value = a.treatment || "";
    $("#vfTooth").value = a.tooth || "";
    $("#vfNotes").value = a.notes || "";
  }
  $("#vfCost").value = a.cost || 0;
  $("#vfPaid").value = a.paid || 0;
  visitDue();
  renderVisitAtt(a);
  $("#modalVisit").hidden = false;
}

function renderVisitAtt(a) {
  const btn = (act, label, on) =>
    `<button type="button" class="att-chip${on ? " on" : ""}" data-act="${act}" data-id="${a.id}">${label}</button>`;
  const parts = [];
  parts.push(btn("att-in", a.checkin_at ? `حضر ${a.checkin_at}` : "تسجيل حضور", !!a.checkin_at));
  parts.push(btn("att-seat", a.status === "with_doctor" ? "عند الطبيب الآن" : "بدء العلاج", a.status === "with_doctor"));
  parts.push(btn("att-out", a.checkout_at ? `انصرف ${a.checkout_at}` : "إنهاء الزيارة", !!a.checkout_at));
  parts.push(`<span class="att-chip">الحالة: ${esc(stAr(a.status))}</span>`);
  $("#visitAtt").innerHTML = parts.join("");
}

const nowHHMM = () => {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}`;
};

async function attendance(apptId, kind) {
  const body = {};
  if (kind === "in") { body.checkin_at = nowHHMM(); body.status = "waiting"; }
  else if (kind === "seat") { body.status = "with_doctor"; }
  else if (kind === "out") { body.checkout_at = nowHHMM(); body.status = "completed"; }
  showLoading(true);
  try {
    const d = await api("PATCH", `/api/appointments/${apptId}`, body);
    CACHE[apptId] = d.appointment;
    renderVisitAtt(d.appointment);
    toast(kind === "in" ? "تم تسجيل الحضور" : kind === "seat" ? "بدأ العلاج" : "تم إنهاء الزيارة", "ok");
    refreshAfterApptChange(true);
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

async function saveVisit(ev) {
  ev.preventDefault();
  const id = Number($("#vfId").value);
  const errBox = $("#visitError");
  errBox.hidden = true;
  // one visit screen, two records: the doctor writes the clinical half, the
  // desk writes the money half. Each sends only its own.
  const body = {};
  if (can("clinical")) {
    body.diagnosis = $("#vfDiag").value.trim();
    body.treatment = $("#vfTreat").value.trim();
    body.tooth = $("#vfTooth").value.trim();
    body.notes = $("#vfNotes").value.trim();
  }
  if (can("money_write")) {
    body.cost = Number($("#vfCost").value || 0);
    body.paid = Number($("#vfPaid").value || 0);
  }
  showLoading(true);
  try {
    const d = await api("PATCH", `/api/appointments/${id}`, body);
    CACHE[id] = d.appointment;
    $("#modalVisit").hidden = true;
    toast("تم حفظ الزيارة", "ok");
    refreshAfterApptChange(true);
  } catch (e) {
    errBox.textContent = e.message;
    errBox.hidden = false;
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   PRESCRIPTIONS
================================================================ */
// common dental prescriptions — type two letters, pick the line, done
const COMMON_MEDS = [
  "أموكسيسيلين 500 ملغ — كبسولة كل 8 ساعات لمدة 5 أيام",
  "أموكسيسيلين + كلافولانيك 1 غ — حبة كل 12 ساعة لمدة 5 أيام",
  "أزيثرومايسين 500 ملغ — حبة يومياً لمدة 3 أيام",
  "سيفاليكسين 500 ملغ — كبسولة كل 6 ساعات لمدة 5 أيام",
  "كليندامايسين 300 ملغ — كبسولة كل 8 ساعات لمدة 5 أيام",
  "ميترونيدازول 250 ملغ — حبة كل 8 ساعات لمدة 5 أيام",
  "إيبوبروفين 400 ملغ — حبة عند الألم بعد الطعام",
  "باراسيتامول 500 ملغ — حبة كل 6 ساعات عند اللزوم",
  "ديكلوفيناك 50 ملغ — حبة كل 8 ساعات بعد الطعام",
  "نابروكسين 500 ملغ — حبة كل 12 ساعة بعد الطعام",
  "ترامادول 50 ملغ — حبة عند الألم الشديد",
  "أوميبرازول 20 ملغ — حبة صباحاً قبل الطعام",
  "ميتوكلوبراميد 10 ملغ — حبة عند الغثيان",
  "كلورهيكسيدين 0.12% غسول فموي — مرتين يومياً لمدة أسبوع",
  "فلورايد جل — مرة يومياً قبل النوم",
  "بنسلين V 500 ملغ — حبة كل 6 ساعات لمدة 5 أيام",
  "ليدوكايين 2% موضعي — للاستخدام في العيادة",
  "بينزوكايين جل موضعي — دهن عند اللزوم",
  "بروفينيد جل — دهن على اللثة مرتين يومياً",
];

function openRx(patientId, apptId) {
  const dl = $("#rxMeds");
  if (dl && !dl.children.length) {
    dl.innerHTML = COMMON_MEDS.map((m) => `<option value="${esc(m)}"></option>`).join("");
  }
  $("#rxForm").reset();
  $("#rxError").hidden = true;
  $("#rfPatient").value = patientId;
  $("#rfAppt").value = apptId || "";
  $("#rfDoctor").innerHTML = DOCTORS.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  if (CACHE[apptId] && CACHE[apptId].doctor_id) $("#rfDoctor").value = String(CACHE[apptId].doctor_id);
  $("#rfDate").value = (META && META.server_today) || todayISO();
  $("#modalRx").hidden = false;
  $("#rfItems").focus();
}

async function saveRx(ev) {
  ev.preventDefault();
  const pid = $("#rfPatient").value;
  const errBox = $("#rxError");
  errBox.hidden = true;
  const body = {
    items: $("#rfItems").value.trim(),
    notes: $("#rfNotes").value.trim(),
    date: $("#rfDate").value,
    doctor_id: $("#rfDoctor").value ? Number($("#rfDoctor").value) : null,
    appointment_id: $("#rfAppt").value ? Number($("#rfAppt").value) : null,
  };
  if (!body.items) { errBox.textContent = "اكتب الأدوية"; errBox.hidden = false; return; }
  showLoading(true);
  try {
    await api("POST", `/api/patients/${pid}/prescriptions`, body);
    $("#modalRx").hidden = true;
    toast("تم حفظ الوصفة", "ok");
    if (state.openPatient == pid) await openPatient(pid);
  } catch (e) {
    errBox.textContent = e.message;
    errBox.hidden = false;
  } finally {
    showLoading(false);
  }
}

function rxText(r, patientName) {
  return [
    `${CLINIC} — وصفة طبية`, "",
    `المريض: ${patientName}`,
    `التاريخ: ${r.date}`,
    r.doctor_name ? `الطبيب: ${r.doctor_name}` : "",
    "", "الأدوية:",
    r.items,
    r.notes ? "\nتعليمات: " + r.notes : "",
  ].filter((x) => x !== "").join("\n");
}

async function rxAction(kind, rid) {
  const d = (state.openPatientData && state.openPatientData.prescriptions) || [];
  let r = d.find((x) => x.id === rid);
  if (!r) {
    // fall back: prescription came from another view — read it off the DOM card
    const card = document.querySelector(`[data-act="rx-wa"][data-id="${rid}"]`)?.closest(".rx-card");
    r = { id: rid, date: "", items: card ? card.querySelector(".rx-items").textContent : "", notes: "", doctor_name: "" };
  }
  const p = state.openPatientData ? state.openPatientData.patient : { name: "", phone: "" };
  if (kind === "wa") {
    const digits = waDigits(p.phone);
    if (!digits) return toast("لا يوجد جوال لهذا المريض", "err");
    window.open("https://wa.me/" + digits + "?text=" + encodeURIComponent(rxText(r, p.name)), "_blank");
    return;
  }
  if (kind === "print") {
    const w = window.open("", "_blank");
    if (!w) return toast("اسمح بالنوافذ المنبثقة للطباعة", "err");
    const c = (state.openPatientData && state.openPatientData.clinic) ||
              (META && META.clinic) || { name: CLINIC };
    const contact = [c.address, c.phone ? "هاتف: " + c.phone : ""].filter(Boolean).join(" — ");
    w.document.write(`<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
      <title>وصفة — ${esc(p.name)}</title>
      <style>
        @page{margin:18mm}
        body{font-family:"Segoe UI",Tahoma,sans-serif;line-height:1.9;color:#111}
        .head{display:flex;justify-content:space-between;align-items:flex-start;
              border-bottom:3px solid #0d9488;padding-bottom:10px;margin-bottom:18px}
        h1{color:#0d9488;font-size:22px;margin:0}
        .contact{color:#64748b;font-size:12px;margin-top:4px}
        .rx{font-size:28px;font-weight:800;color:#0f766e;letter-spacing:1px}
        .kv{color:#334155;font-size:14px;margin-bottom:4px}
        .kv b{color:#0f766e}
        .items{white-space:pre-wrap;font-size:16px;border:1px solid #e2e8f0;border-radius:8px;
               padding:16px;margin-top:16px;min-height:120px}
        .n{color:#475569;margin-top:14px;font-size:14px}
        .foot{margin-top:28px;color:#94a3b8;font-size:12px;text-align:center;
              border-top:1px solid #e2e8f0;padding-top:10px}
      </style></head><body>
      <div class="head">
        <div><h1>${esc(c.name || CLINIC)}</h1>
          ${contact ? `<div class="contact">${esc(contact)}</div>` : ""}</div>
        <div class="rx">Rx</div>
      </div>
      <div class="kv"><b>المريض:</b> ${esc(p.name)}${p.dob ? " — " + esc(p.dob) : ""}${p.phone ? " — " + esc(p.phone) : ""}</div>
      <div class="kv"><b>التاريخ:</b> ${esc(r.date)}${r.doctor_name ? " — <b>الطبيب:</b> " + esc(r.doctor_name) : ""}</div>
      ${p.allergies ? `<div class="kv" style="color:#b91c1c"><b>حساسية:</b> ${esc(p.allergies)}</div>` : ""}
      <div class="items">${esc(r.items)}</div>
      ${r.notes ? `<div class="n"><b>تعليمات:</b> ${esc(r.notes)}</div>` : ""}
      <div class="foot">${esc(c.footer || "")}</div>
      </body></html>`);
    w.document.close();
    w.focus();
    setTimeout(() => w.print(), 250);
    return;
  }
  if (kind === "del") {
    if (!confirm("حذف هذه الوصفة؟")) return;
    showLoading(true);
    try {
      await api("DELETE", `/api/prescriptions/${rid}`);
      toast("تم حذف الوصفة", "ok");
      if (state.openPatient) await openPatient(state.openPatient);
    } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
  }
}

/* ================================================================
   MONEY VIEW
================================================================ */
async function renderMoney() {
  showLoading(true);
  const m = state.month; // yyyy-mm-01
  const [y, mo] = m.split("-").map(Number);
  const from = m;
  const to = toISO(new Date(y, mo, 0));
  $("#moneyTitle").textContent = `${mo}/${y}`;
  try {
    const d = await api("GET", `/api/appointments?from=${from}&to=${to}`);
    const arr = (d.appointments || []).filter((a) => Number(a.cost) > 0 || Number(a.paid) > 0);
    putCache(arr);
    const charged = arr.reduce((s, a) => s + Number(a.cost || 0), 0);
    const paid = arr.reduce((s, a) => s + Number(a.paid || 0), 0);
    const due = arr.reduce((s, a) => s + Math.max(0, Number(a.cost || 0) - Number(a.paid || 0)), 0);
    $("#moneyTotals").innerHTML = [
      { l: "إجمالي الأعمال", v: charged, k: "" },
      { l: "المقبوض", v: paid, k: "in" },
      { l: "غير المدفوع", v: due, k: "due" },
    ].map((x) => `<div class="money-card ${x.k}"><div class="m-label">${x.l}</div>
        <div class="m-val">${money(x.v)}<small>ل.س</small></div></div>`).join("");

    const rows = arr
      .sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0))
      .map((a) => {
        const rest = Number(a.cost || 0) - Number(a.paid || 0);
        return `<div class="mini-row">
          <span class="mr-time">${dayLabel(a.date)}</span>
          <span class="mr-name" data-act="patient" data-id="${a.patient_id}">${esc(a.patient_name)}</span>
          <span class="mr-doc">${a.service ? esc(a.service) : ""}</span>
          <span class="mr-money">${money(a.cost)}${rest > 0 ? ` · <b class="due">باقي ${money(rest)}</b>` : ' · <b class="paid">مسدّد</b>'}</span>
          <button class="btn ghost sm" data-act="visit" data-id="${a.id}">الزيارة</button>
        </div>`;
      }).join("");
    $("#moneyList").innerHTML = rows || '<div class="pt-empty">لا حركات مالية هذا الشهر</div>';
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   SETTINGS
================================================================ */
async function renderSettings() {
  const demo = !!(META && META.is_demo);
  $("#setDataNote").textContent = demo
    ? "النظام يعمل الآن على بيانات تجريبية (أسماء ومواعيد وهمية). اضغط الزر لتشغيله على بيانات عيادتك الحقيقية — سيُحذف كل ما هو تجريبي نهائياً."
    : "النظام يعمل على بياناتك الحقيقية. لا شيء تجريبي محفوظ في النظام.";
  $("#setRealPanel").hidden = !demo;

  const c = (META && META.clinic) || {};
  $("#ciName").value = c.name || "";
  $("#ciPhone").value = c.phone || "";
  $("#ciAddress").value = c.address || "";
  $("#ciFooter").value = c.footer || "";

  const now = new Date();
  const from = toISO(new Date(now.getFullYear(), now.getMonth(), 1));
  const to = toISO(new Date(now.getFullYear(), now.getMonth() + 1, 0));
  $("#expMonth").href = `/api/export/appointments.csv?from=${from}&to=${to}`;

  $("#setDoctors").innerHTML = DOCTORS.map(
    (d) => `<div class="set-row">
      <input class="doc-name" data-id="${d.id}" value="${esc(d.name)}" placeholder="د. …">
      <input class="doc-spec" data-id="${d.id}" value="${esc(d.specialty || "")}" placeholder="الاختصاص">
      <button class="btn ghost tiny" data-act="doc-save" data-id="${d.id}">حفظ</button>
      <button class="btn ghost tiny" data-act="doc-del" data-id="${d.id}">حذف</button>
    </div>`
  ).join("") || '<div class="pt-empty">لا أطباء</div>';

  $("#setServices").innerHTML = SERVICES.map(
    (s) => `<div class="set-row">
      <span class="sr-main">${esc(s.name)}</span>
      <input class="svc-dur" type="number" min="5" max="600" value="${s.duration_min}" data-id="${s.id}" dir="ltr" title="المدة بالدقائق">
      <input class="svc-price" type="number" min="0" step="any" value="${s.price || 0}" data-id="${s.id}" dir="ltr" title="السعر">
      <button class="btn ghost tiny" data-act="svc-save" data-id="${s.id}">حفظ</button>
      <button class="btn ghost tiny" data-act="svc-del" data-id="${s.id}">حذف</button>
    </div>`
  ).join("") || '<div class="pt-empty">لا خدمات</div>';

  const me = USER || {};
  $("#pinWho").textContent =
    `الرمز الذي ستغيّره يخص حسابك الحالي: ${me.name || ""} (${me.role_ar || ""}).`;

  renderSubscription();

  if (can("settings")) {
    try {
      await loadUsers();
    } catch (_) { /* the panel simply stays empty */ }
  }
}

/* ================================================================
   ACCOUNTS (settings, admin only)
================================================================ */
function fillUserSelects() {
  const rs = $("#usrRole");
  if (rs) {
    rs.innerHTML = ROLES.map((r) => `<option value="${r.key}">${esc(r.ar)}</option>`).join("");
  }
  const ds = $("#usrDoctor");
  if (ds) {
    ds.innerHTML = '<option value="">— بدون —</option>' +
      DOCTORS.map((d) => `<option value="${d.id}">${esc(d.name)}</option>`).join("");
  }
}

function userRowHtml(u) {
  const sub = [u.role_ar, u.doctor_name, u.active ? "" : "موقوف"].filter(Boolean).join(" · ");
  return `<div class="set-row user-row">
    <span class="sr-main">${esc(u.name)}<small>${esc(sub)}</small></span>
    <input class="usr-pin" data-id="${u.id}" placeholder="رمز جديد" dir="ltr" inputmode="numeric" autocomplete="off">
    <button class="btn ghost tiny" data-act="usr-pin" data-id="${u.id}">حفظ الرمز</button>
    <button class="btn ghost tiny" data-act="usr-toggle" data-id="${u.id}" data-active="${u.active ? 1 : 0}">${u.active ? "إيقاف" : "تفعيل"}</button>
    <button class="btn ghost tiny" data-act="usr-del" data-id="${u.id}" data-name="${esc(u.name)}">حذف</button>
  </div>`;
}

function renderUsers() {
  const box = $("#setUsers");
  if (!box) return;
  box.innerHTML = USERS.length
    ? USERS.map(userRowHtml).join("")
    : '<div class="pt-empty">لا حسابات</div>';
  fillUserSelects();
}

async function loadUsers() {
  const d = await api("GET", "/api/users");
  USERS = d.users || [];
  ROLES = d.roles || [];
  renderUsers();
}

async function addUser(ev) {
  ev.preventDefault();
  const body = {
    name: $("#usrName").value.trim(),
    pin: $("#usrPin").value.trim(),
    role: $("#usrRole").value,
    phone: $("#usrPhone").value.trim(),
  };
  const doc = $("#usrDoctor").value;
  if (doc) body.doctor_id = Number(doc);
  if (!body.name) return toast("الاسم مطلوب", "err");
  if (body.pin.length < 4) return toast("الرمز 4 خانات على الأقل", "err");
  showLoading(true);
  try {
    await api("POST", "/api/users", body);
    $("#userForm").reset();
    await loadUsers();
    toast("تمت إضافة الحساب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function saveUserPin(id) {
  const inp = document.querySelector(`.usr-pin[data-id="${id}"]`);
  const pin = inp ? inp.value.trim() : "";
  if (pin.length < 4) return toast("الرمز 4 خانات على الأقل", "err");
  showLoading(true);
  try {
    await api("PATCH", `/api/users/${id}`, { pin });
    inp.value = "";
    toast("تم تغيير الرمز", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function toggleUser(id, active) {
  showLoading(true);
  try {
    await api("PATCH", `/api/users/${id}`, { active: !active });
    await loadUsers();
    toast(active ? "تم إيقاف الحساب" : "تم تفعيل الحساب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function deleteUser(id, name) {
  if (!confirm(`حذف حساب «${name}»؟ لن يستطيع الدخول بعد ذلك.`)) return;
  showLoading(true);
  try {
    await api("DELETE", `/api/users/${id}`);
    await loadUsers();
    toast("تم حذف الحساب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function refreshCatalogue() {
  const d = await api("GET", "/api/meta");
  META = d;
  DOCTORS = d.doctors || [];
  SERVICES = d.services || [];
  populateStaticSelects();
  await renderSettings();
}

async function saveDoctor(ev) {
  ev.preventDefault();
  const name = $("#docName").value.trim();
  if (!name) return toast("اسم الطبيب مطلوب", "err");
  showLoading(true);
  try {
    await api("POST", "/api/doctors", { name, specialty: $("#docSpec").value.trim() });
    $("#docForm").reset();
    await refreshCatalogue();
    toast("تمت إضافة الطبيب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function saveDoctorRow(id) {
  const name = document.querySelector(`.doc-name[data-id="${id}"]`).value.trim();
  const spec = document.querySelector(`.doc-spec[data-id="${id}"]`).value.trim();
  if (!name) return toast("اسم الطبيب مطلوب", "err");
  showLoading(true);
  try {
    await api("PATCH", `/api/doctors/${id}`, { name, specialty: spec });
    await refreshCatalogue();
    toast("تم حفظ الطبيب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function deleteDoctor(id) {
  if (!confirm("حذف الطبيب؟ مواعيده تبقى لكن بدون طبيب محدّد.")) return;
  showLoading(true);
  try {
    const d = await api("DELETE", `/api/doctors/${id}`);
    await refreshCatalogue();
    toast(d.unassigned ? `تم الحذف — ${d.unassigned} موعد صار بدون طبيب` : "تم حذف الطبيب", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function saveService(ev) {
  ev.preventDefault();
  const name = $("#svcName").value.trim();
  if (!name) return toast("اسم الخدمة مطلوب", "err");
  showLoading(true);
  try {
    await api("POST", "/api/services", {
      name,
      duration_min: Number($("#svcDur").value || 30),
      price: Number($("#svcPrice").value || 0),
    });
    $("#svcForm").reset();
    $("#svcDur").value = 30;
    $("#svcPrice").value = 0;
    await refreshCatalogue();
    toast("تمت إضافة الخدمة", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function saveServiceRow(id) {
  const dur = document.querySelector(`.svc-dur[data-id="${id}"]`);
  const price = document.querySelector(`.svc-price[data-id="${id}"]`);
  const s = SERVICES.find((x) => x.id === id);
  if (!s) return;
  showLoading(true);
  try {
    await api("PATCH", `/api/services/${id}`, {
      name: s.name,
      duration_min: Number(dur.value || 30),
      price: Number(price.value || 0),
    });
    await refreshCatalogue();
    toast("تم حفظ الخدمة", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function deleteService(id) {
  if (!confirm("حذف هذه الخدمة؟")) return;
  showLoading(true);
  try {
    await api("DELETE", `/api/services/${id}`);
    await refreshCatalogue();
    toast("تم حذف الخدمة", "ok");
  } catch (e) { toast(e.message, "err"); } finally { showLoading(false); }
}

async function saveClinicInfo(ev) {
  ev.preventDefault();
  showLoading(true);
  try {
    const d = await api("POST", "/api/clinic-info", {
      name: $("#ciName").value.trim(),
      phone: $("#ciPhone").value.trim(),
      address: $("#ciAddress").value.trim(),
      footer: $("#ciFooter").value.trim(),
    });
    META.clinic = d.clinic;
    META.clinic_name = d.clinic.name;
    CLINIC = d.clinic.name || CLINIC;
    $("#clinicName").textContent = CLINIC;
    toast("تم حفظ بيانات العيادة", "ok");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

async function restoreBackup(file) {
  if (!file) return;
  if (!confirm("الاسترجاع يستبدل كل البيانات الحالية بالنسخة المختارة. متأكد؟")) {
    $("#restoreFile").value = "";
    return;
  }
  showLoading(true);
  try {
    const text = await file.text();
    const parsed = JSON.parse(text);
    const d = await api("POST", "/api/restore", { ...parsed, confirm: true });
    await getMeta();
    await loadPatients();
    fillPatientSelect();
    await renderSettings();
    toast(`تم الاسترجاع — ${d.tables.patients || 0} مريض`, "ok");
  } catch (e) {
    toast("تعذّر الاسترجاع: " + e.message, "err");
  } finally {
    $("#restoreFile").value = "";
    showLoading(false);
  }
}

function addRxLine() {
  const q = $("#rfQuick");
  const v = q.value.trim();
  if (!v) return;
  const ta = $("#rfItems");
  ta.value = (ta.value ? ta.value.replace(/\s+$/, "") + "\n" : "") + v;
  q.value = "";
  q.focus();
}

async function changePin(ev) {
  ev.preventDefault();
  showLoading(true);
  try {
    await api("POST", "/api/change-pin", { old: $("#pinOld").value, new: $("#pinNew").value });
    $("#pinForm").reset();
    toast("تم تغيير رمز الدخول", "ok");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

async function startReal() {
  if (!confirm("سيُحذف كل البيانات التجريبية نهائياً وتبدأ بإدخال مرضاك الحقيقيين. متأكد؟")) return;
  showLoading(true);
  try {
    await api("POST", "/api/start-real", {});
    await getMeta();
    await loadPatients();
    fillPatientSelect();
    await renderSettings();
    toast("تم — النظام الآن على بياناتك", "ok");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    showLoading(false);
  }
}

/* ================================================================
   GLOBAL EVENT DELEGATION
================================================================ */
document.addEventListener("click", async (ev) => {
  const el = ev.target.closest("[data-act]");
  if (!el) return;
  const act = el.dataset.act;

  switch (act) {
    case "tab": setTab(el.dataset.tab); break;

    case "today":
      state.board = todayISO();
      renderDay();
      break;
    case "shift-day":
      state.board = shiftISO(state.board, Number(el.dataset.dir));
      renderDay();
      break;
    case "shift-week":
      state.weekStart = shiftISO(state.weekStart, 7 * Number(el.dataset.dir));
      renderWeek();
      break;
    case "this-week":
      state.weekStart = weekStartISO(todayISO());
      renderWeek();
      break;

    case "new-appt":
      openApptModal({ date: el.dataset.date || state.board });
      break;
    case "advance":
      await setStatus(Number(el.dataset.id), el.dataset.next);
      break;
    case "edit-appt":
      openEditAppt(Number(el.dataset.id));
      break;
    case "wa":
      openWa(Number(el.dataset.id));
      break;
    case "pt-book":
      openApptModal({ patient_id: Number(el.dataset.id), date: state.board });
      break;
    case "visit":
      openVisit(Number(el.dataset.id));
      break;
    case "att-in":
      await attendance(Number(el.dataset.id), "in");
      break;
    case "att-seat":
      await attendance(Number(el.dataset.id), "seat");
      break;
    case "att-out":
      await attendance(Number(el.dataset.id), "out");
      break;
    case "new-rx":
      openRx(Number(el.dataset.id || state.openPatient), state.openVisit);
      break;
    case "visit-rx":
      openRx(CACHE[state.openVisit].patient_id, state.openVisit);
      break;
    case "rx-wa":
      await rxAction("wa", Number(el.dataset.id));
      break;
    case "rx-print":
      await rxAction("print", Number(el.dataset.id));
      break;
    case "rx-del":
      await rxAction("del", Number(el.dataset.id));
      break;
    case "rx-add-line":
      addRxLine();
      break;
    case "new-att":
      openAttForm(Number(el.dataset.id || state.openPatient), el.dataset.appt || null);
      break;
    case "visit-att":
      openAttForm(CACHE[state.openVisit].patient_id, state.openVisit);
      break;
    case "att-open":
      showAttachment(Number(el.dataset.id));
      break;
    case "att-del":
      await deleteAttachment(Number(el.dataset.id));
      break;
    case "doc-save":
      await saveDoctorRow(Number(el.dataset.id));
      break;
    case "doc-del":
      await deleteDoctor(Number(el.dataset.id));
      break;
    case "svc-save":
      await saveServiceRow(Number(el.dataset.id));
      break;
    case "svc-del":
      await deleteService(Number(el.dataset.id));
      break;
    case "usr-pin":
      await saveUserPin(Number(el.dataset.id));
      break;
    case "usr-toggle":
      await toggleUser(Number(el.dataset.id), Number(el.dataset.active));
      break;
    case "usr-del":
      await deleteUser(Number(el.dataset.id), el.dataset.name);
      break;
    case "shift-money": {
      const [y, m] = state.month.split("-").map(Number);
      const next = new Date(y, m - 1 + Number(el.dataset.dir), 1);
      state.month = toISO(next).slice(0, 7) + "-01";
      renderMoney();
      break;
    }
    case "this-month":
      state.month = todayISO().slice(0, 7) + "-01";
      renderMoney();
      break;
    case "start-real":
      await startReal();
      break;
    case "copy-instance": {
      const iid = (SUB && SUB.instance_id) || "";
      try {
        await navigator.clipboard.writeText(iid);
        toast("تم نسخ المعرّف", "ok");
      } catch (_) {
        toast(`المعرّف: ${iid}`, "err");
      }
      break;
    }
    case "preview-lock": {
      const on = el.dataset.on !== "0";
      await api("POST", "/api/subscription/preview", { on });
      if (on) {
        location.href = "/subscription";
      } else {
        await getMeta();
        renderSettings();
      }
      break;
    }
    case "logout":
      await api("POST", "/api/logout", {});
      location.href = "/";
      break;

    case "patient":
      openPatient(Number(el.dataset.id));
      break;
    case "new-patient":
      openPatientForm(null);
      break;
    case "patient-edit":
      openPatientForm(Number(el.dataset.id));
      break;

    case "wa-copy": {
      try {
        await navigator.clipboard.writeText($("#waText").value);
        toast("تم نسخ الرسالة", "ok");
      } catch (_) {
        $("#waText").select();
        toast("انسخ الرسالة يدوياً", "err");
      }
      break;
    }

    case "close": {
      const ov = document.getElementById(el.dataset.close);
      if (ov) ov.hidden = true;
      break;
    }
  }
});

// status pill change (delegated)
document.addEventListener("change", (ev) => {
  const el = ev.target;
  if (el.dataset && el.dataset.chg === "status") {
    setStatus(Number(el.dataset.id), el.value);
    ev.stopPropagation();
  }
});

// patient search
$("#patientSearch").addEventListener("input", applyPatientFilter);

// date picker
$("#dayPicker").addEventListener("change", () => {
  if ($("#dayPicker").value) {
    state.board = $("#dayPicker").value;
    renderDay();
  }
});

// new-patient toggle in appointment form
$("#afNewToggle").addEventListener("change", () => {
  $("#afNewFields").hidden = !$("#afNewToggle").checked;
});

// message edited -> update wa link
$("#waText").addEventListener("input", refreshWaLink);

// form submits
$("#apptForm").addEventListener("submit", saveApptForm);
$("#ptAddForm").addEventListener("submit", savePatientForm);
$("#visitForm").addEventListener("submit", saveVisit);
$("#rxForm").addEventListener("submit", saveRx);
$("#pinForm").addEventListener("submit", changePin);
$("#attForm").addEventListener("submit", uploadAttachment);
$("#clinicForm").addEventListener("submit", saveClinicInfo);
$("#docForm").addEventListener("submit", saveDoctor);
$("#svcForm").addEventListener("submit", saveService);
$("#userForm").addEventListener("submit", addUser);
$("#restoreFile").addEventListener("change", (ev) => restoreBackup(ev.target.files[0]));

// quick-add a drug: Enter in the autocomplete box appends the line
$("#rfQuick").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    addRxLine();
  }
});

// live balance in the visit modal
$("#vfCost").addEventListener("input", visitDue);
$("#vfPaid").addEventListener("input", visitDue);

/* ================================================================
   BOOT
================================================================ */
(async function boot() {
  showLoading(true);
  try {
    await getMeta();
    await loadPatients();
    fillPatientSelect();
    // board default (anchored to server demo today) already set in getMeta
    renderHome();
  } catch (e) {
    toast("تعذّر الاتصال بالخادم: " + e.message, "err");
    $("#dayBoard").innerHTML = '<div class="empty">تعذّر تحميل البيانات — تأكد أن الخادم يعمل</div>';
  } finally {
    showLoading(false);
  }
})();
