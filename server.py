#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
عيادتي — نظام إدارة العيادة (trial + real-use capable), stdlib only.
Run: python3 server.py   (env HOST / PORT, default 0.0.0.0:8000)

Modules: patients (+ medical history), appointments (+ attendance, clinical
record, payments), prescriptions, dashboard stats, settings (PIN / real data /
backup). Data lives in clinic.db next to this file (survives platform updates).
"""
import csv
import hashlib
import html
import io
import json
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

import licensing
import storage
import tenants

BASE = os.path.dirname(os.path.abspath(__file__))
# CLINIC_DB lets a clinic keep the database outside the code folder — useful
# when the program files are replaced on an update and the data must not be.
# In the hosted setup this is only the fallback: a request that carries a
# clinic gets that clinic's own database under data/<slug>/ instead.
DB_PATH = os.environ.get("CLINIC_DB") or os.path.join(BASE, "clinic.db")
STATIC_DIR = os.path.join(BASE, "static")
ADMIN_FILE = os.path.join(tenants.DATA_DIR, "admin.json")

CLINIC_NAME = "عيادتي"
DEFAULT_PIN = os.environ.get("CLINIC_PIN", "1234")
# Sample-data accounts only. They exist so the roles can be tried before the
# clinic's own staff is entered, and the sign-in page prints them as a hint —
# which is why they stay known constants rather than stored values.
DEMO_PIN_DOCTOR = "1111"
DEMO_PIN_RECEPTION = "2222"
SCHEMA_VERSION = "9"
TRIAL_DAYS = 14  # free trial granted on a fresh install — see sub_state()
LOGIN_MAX_FAILS = 8          # wrong PINs from one address before a wait
LOGIN_LOCKOUT = timedelta(minutes=5)
LOGIN_FAILS = {}             # client address -> (fail count, first fail at)
MAX_UPLOAD = 20 * 1024 * 1024  # 20 MB per X-ray / attachment

# ---- public self-serve signup (moderated) --------------------------------
# The signup page is public; the clinic it creates is not. A stranger may open
# a clinic, but it stays on sample data until the owner approves it — so the
# domain never hosts a stranger's content without a human saying yes. See
# tenants.STATUS_PENDING.
SIGNUP_MAX_PER_IP = 3                 # pending clinics one address may open
SIGNUP_WINDOW = timedelta(hours=24)
SIGNUP_MAX_PENDING = 60               # ceiling on the queue as a whole
SIGNUP_RATE = {}                      # client address -> [datetime, ...]
# The one-time handoff that carries a fresh signup into his own clinic without
# asking him to retype the PIN he chose ten seconds ago. Host-scoped cookie,
# single use, short life — never a token that keeps working.
WELCOME_TOKENS = {}
WELCOME_TTL = timedelta(minutes=15)
# A PIN of four digits is only 10 000 guesses, so the signup form refuses the
# ones everybody tries. This is the whole reason signup asks for a PIN at all:
# no clinic on this server is ever left sitting on 1234.
WEAK_PINS = {
    "0000", "1111", "2222", "3333", "4444", "5555", "6666", "7777", "8888",
    "9999", "1234", "4321", "12345", "54321", "123456", "654321", "111111",
    "000000", "112233", "121212", "123123", "102030", "100000", "101010",
    "1234567", "12345678", "87654321", "222222", "555555", "999999",
}

ALLOWED_IMAGE_TYPES = {
    "image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp",
    "image/tiff", "application/pdf",
}

ALLOWED_STATUSES = {
    "scheduled", "arrived", "waiting", "with_doctor",
    "completed", "cancelled", "no_show",
}

# single source of truth for status labels (API, CSV exports)
STATUSES_AR = [
    {"key": "scheduled", "ar": "مجدول"},
    {"key": "arrived", "ar": "حضر"},
    {"key": "waiting", "ar": "في الانتظار"},
    {"key": "with_doctor", "ar": "عند الطبيب"},
    {"key": "completed", "ar": "مكتمل"},
    {"key": "cancelled", "ar": "ملغي"},
    {"key": "no_show", "ar": "لم يحضر"},
]

# session tokens live in memory: a server restart just asks for the PIN again
SESSIONS = {}
SESSION_TTL = timedelta(days=30)
OPEN_API = {"/api/health", "/api/login", "/api/session", "/api/welcome"}

# --------------------------------------------------------------------------
# Roles (schema v6). A user signs in with their own PIN; the PIN identifies
# which user it is, so there is no username to type on a clinic keyboard.
# --------------------------------------------------------------------------
ROLE_ADMIN = "admin"
ROLE_DOCTOR = "doctor"
ROLE_RECEPTION = "reception"

ROLE_LABELS = {
    ROLE_ADMIN: "مدير",
    ROLE_DOCTOR: "طبيب",
    ROLE_RECEPTION: "استقبال",
}

# the sample-data PINs, by role — used to create those accounts and to print
# them on the sign-in page while the install is still on sample data
DEMO_PINS = {ROLE_DOCTOR: DEMO_PIN_DOCTOR, ROLE_RECEPTION: DEMO_PIN_RECEPTION}

# capability -> roles allowed to use it. This table is the source of truth;
# the UI asks the server for its own capabilities (see /api/meta → "can")
# instead of keeping a second copy of the rules.
PERMS = {
    # clinical record: allergies / chronic / meds / diagnosis / treatment,
    # prescriptions, X-rays and other attachments
    "clinical": {ROLE_ADMIN, ROLE_DOCTOR},
    # reading money (visit cost, finance view)
    "money": {ROLE_ADMIN, ROLE_DOCTOR, ROLE_RECEPTION},
    # writing money — the doctor reads it, reception collects it
    "money_write": {ROLE_ADMIN, ROLE_RECEPTION},
    # appointments, check-in / check-out, patient registry
    "schedule": {ROLE_ADMIN, ROLE_DOCTOR, ROLE_RECEPTION},
    # clinic settings, doctors, services, users, backup, exports
    "settings": {ROLE_ADMIN},
}

# patient fields that belong to the clinical record, not the front desk
CLINICAL_PATIENT_FIELDS = ("allergies", "chronic", "med_notes", "notes")
# appointment fields written by the doctor during the visit
CLINICAL_APPT_FIELDS = ("diagnosis", "treatment", "tooth")


# --------------------------------------------------------------------------
# DB helpers
# --------------------------------------------------------------------------
def get_db():
    """A connection to *this request's* clinic database.

    Every route in this file goes through here, so scoping the whole server to
    the right clinic costs one line: the path is resolved from the request's
    Host header (see tenants.classify). No query anywhere needs a tenant column
    because no query can reach another clinic's file.
    """
    conn = sqlite3.connect(tenants.current_db() or DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def table_cols(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def ensure_col(conn, table, col, ddl):
    if col not in table_cols(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def meta_get(conn, key):
    row = conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def meta_set(conn, key, value):
    conn.execute(
        "INSERT OR REPLACE INTO app_meta(key, value) VALUES(?,?)", (key, value)
    )


# --------------------------------------------------------------------------
# PINs at rest (schema v9). A PIN is the clinic's sign-in, so it is checked on
# every login — but it must not be *readable* in the database. Each PIN is
# stored as `pbkdf2_sha256$<iterations>$<salt>$<hash>`, in the same column as
# before, so old installs and old backups are migrated rather than broken.
#
# Two consequences worth knowing:
#
# * Login cannot look the account up by PIN any more (a hash has no value to
#   compare). It scans the accounts and verifies each — a clinic has a handful,
#   so it stays in the tens of milliseconds.
# * A 4-digit PIN has only 10,000 possibilities. Against someone who steals
#   the database file, the iteration count buys minutes, not safety; what
#   actually protects the clinic is that the file never leaves the machine and
#   that guessing online is throttled (see LOGIN_* below). This layer's real
#   job is to stop casual reading of the PINs by anyone who opens the file.
# --------------------------------------------------------------------------
PIN_PREFIX = "pbkdf2_sha256"
PIN_ITERATIONS = 100_000


def hash_pin(pin):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(pin).encode("utf-8"), salt,
                             PIN_ITERATIONS)
    return f"{PIN_PREFIX}${PIN_ITERATIONS}${salt.hex()}${dk.hex()}"


def pin_hashed(stored):
    return str(stored or "").startswith(PIN_PREFIX + "$")


def pin_matches(pin, stored):
    """Check `pin` against a stored hash. Anything not in the hashed format
    is refused — legacy plaintext is migrated on startup, never accepted."""
    try:
        algo, iters, salt_hex, hash_hex = str(stored or "").split("$")
        if algo != PIN_PREFIX:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(pin).encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(iters))
    except (ValueError, TypeError):
        return False
    return secrets.compare_digest(dk.hex(), hash_hex)


def find_user_by_pin(conn, pin):
    """The account whose PIN this is, or None. A linear scan is the price of
    not storing the PIN itself; it is the only way to look a hashed secret up."""
    if not pin:
        return None
    for row in conn.execute(
            "SELECT * FROM users WHERE active=1 ORDER BY id").fetchall():
        if pin_matches(pin, row["pin"]):
            return row
    return None


def migrate_pins(conn):
    """Hash every PIN still stored in the clear. Idempotent — rows already in
    the hashed format are skipped. Runs at startup and after a restore, so a
    database (or a backup) from an older version can never come back readable."""
    done = 0
    for row in conn.execute("SELECT id, pin FROM users").fetchall():
        if not pin_hashed(row["pin"]):
            conn.execute("UPDATE users SET pin=? WHERE id=?",
                         (hash_pin(row["pin"]), row["id"]))
            done += 1
    master = meta_get(conn, "pin")
    if master is not None and not pin_hashed(master):
        meta_set(conn, "pin", hash_pin(master))
        done += 1
    return done


# --------------------------------------------------------------------------
# Subscription (schema v7). One installation = one clinic, so the licence
# state lives in app_meta next to the PIN: it is installation state, not
# clinic data, and a restored backup must never rewrite it.
# --------------------------------------------------------------------------
SUB_KEYS = ("instance_id", "sub_status", "sub_until", "sub_activated_at",
            "sub_trial_reset", "demo_preview_expired")


def instance_id(conn):
    """Stable random id of THIS installation. Every activation code is signed
    against it, so a code issued for one clinic never opens another."""
    iid = meta_get(conn, "instance_id")
    if not iid:
        iid = secrets.token_hex(6).upper()
        meta_set(conn, "instance_id", iid)
    return iid


def sub_state(conn):
    """The one place that decides whether this installation is locked."""
    iid = instance_id(conn)
    status = meta_get(conn, "sub_status") or "trial"
    until = meta_get(conn, "sub_until") or ""
    if not until:
        until = (date.today() + timedelta(days=TRIAL_DAYS)).isoformat()
        meta_set(conn, "sub_until", until)
    try:
        days_left = (date.fromisoformat(until) - date.today()).days
    except ValueError:
        days_left = 0
    # A sample install may show the locked screen on purpose, so the owner can
    # demo it to a clinic without waiting out the trial. Ignored the moment the
    # install holds real data.
    preview = (meta_get(conn, "demo_preview_expired") == "1"
               and meta_get(conn, "initialized") != "1")
    if status == "suspended":
        locked, reason = True, "suspended"
    elif preview or days_left < 0:
        locked, reason = True, "expired"
    else:
        locked, reason = False, ""
    return {
        "instance_id": iid,
        "status": status,
        "until": until,
        "days_left": days_left,
        "locked": locked,
        "reason": reason,
        "trial_days": TRIAL_DAYS,
        "is_trial": status == "trial",
        "activated_at": meta_get(conn, "sub_activated_at") or "",
        "preview": preview,
    }


# --------------------------------------------------------------------------
# Owner console. The hosted setup has no activation codes at all: the server
# already knows every clinic, so a subscription is a row it can write, not a
# signed string the clinic must present. The password lives as a PBKDF2 hash
# under data/ — never in the code, never in the repository.
# --------------------------------------------------------------------------
ADMIN_COOKIE = "clinic_owner"
ADMIN_SESSIONS = {}
ADMIN_SESSION_TTL = timedelta(hours=12)


def admin_hash():
    try:
        with open(ADMIN_FILE, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("password") or ""
    except (OSError, ValueError):
        return ""


def admin_set_password(password):
    os.makedirs(tenants.DATA_DIR, exist_ok=True)
    tmp = ADMIN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"password": hash_pin(password),
                   "changed": datetime.now().isoformat()}, fh, indent=2)
    os.replace(tmp, ADMIN_FILE)
    try:
        os.chmod(ADMIN_FILE, 0o600)
    except OSError:
        pass


def set_subscription(tenant, status=None, until=None, days=None):
    """Write one clinic's subscription. Shared by the console and adminctl."""
    with tenants.use(tenant):
        if not os.path.isfile(tenant["db"]):
            init_db()
        with get_db() as conn:
            if until is None and days is not None:
                until = (date.today() + timedelta(days=int(days))).isoformat()
            if until:
                meta_set(conn, "sub_until", until)
            if status:
                meta_set(conn, "sub_status", status)
            if status == "active":
                meta_set(conn, "sub_activated_at", date.today().isoformat())
    return until


def tenant_state(tenant):
    """One clinic's subscription state, read from its own database."""
    with tenants.use(tenant):
        if not os.path.isfile(tenant["db"]):
            return None
        with get_db() as conn:
            return sub_state(conn)


def pin_problem(pin):
    """Why this PIN may not be used to open a clinic, or '' when it is fine.

    Signup is the one moment we can refuse a bad PIN, so we do — every clinic
    on this server is born with a PIN its own doctor chose.
    """
    p = (pin or "").strip()
    if not p.isdigit():
        return "الرمز أرقام فقط"
    if not 4 <= len(p) <= 8:
        return "الرمز من 4 إلى 8 أرقام"
    if len(set(p)) == 1:
        return "لا تكرّر الرقم نفسه في كل الخانات"
    if p in WEAK_PINS:
        return "هذا الرمز من أكثر الرموز شيوعاً — اختر غيره"
    return ""


def signup_rate_ok(addr):
    """Whether this address may still open a clinic. Check only — the hit is
    recorded by signup_rate_hit once the clinic is actually created, so a
    rejected form does not burn the visitor's allowance."""
    now = datetime.now()
    hits = [t for t in SIGNUP_RATE.get(addr, []) if now - t < SIGNUP_WINDOW]
    if hits:
        SIGNUP_RATE[addr] = hits
    else:
        SIGNUP_RATE.pop(addr, None)
    return len(hits) < SIGNUP_MAX_PER_IP


def signup_rate_hit(addr):
    SIGNUP_RATE.setdefault(addr, []).append(datetime.now())


_local_db_done = False


def ensure_local_db():
    """Set up the single-clinic database beside the code — on demand, once.

    A copy a clinic runs on its own computer (no domain) keeps one database
    next to the program files, and it must exist before the first request that
    asks for it. A *hosted* server is the opposite case: no request ever
    carries a host that names no clinic, so it never calls this, and no stray
    database is left in the program folder waiting for a default PIN.

    Called from parse_request for a local host, so it also runs on the very
    first request of a fresh copy — before the boot path ever saw a request.
    """
    global _local_db_done
    if _local_db_done:
        return
    _local_db_done = True
    init_db()


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS doctors(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, specialty TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS services(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, duration_min INTEGER NOT NULL DEFAULT 30,
                price REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS patients(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, phone TEXT DEFAULT '', dob TEXT DEFAULT '',
                gender TEXT DEFAULT '', notes TEXT DEFAULT '',
                allergies TEXT DEFAULT '', chronic TEXT DEFAULT '',
                med_notes TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS appointments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL REFERENCES patients(id),
                doctor_id INTEGER REFERENCES doctors(id),
                date TEXT NOT NULL, time TEXT NOT NULL,
                duration_min INTEGER NOT NULL DEFAULT 30,
                service TEXT DEFAULT '', notes TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'scheduled',
                checkin_at TEXT DEFAULT '', checkout_at TEXT DEFAULT '',
                diagnosis TEXT DEFAULT '', treatment TEXT DEFAULT '',
                tooth TEXT DEFAULT '',
                cost REAL NOT NULL DEFAULT 0, paid REAL NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS attachments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL REFERENCES patients(id),
                appointment_id INTEGER,
                kind TEXT NOT NULL DEFAULT 'xray',
                title TEXT DEFAULT '',
                note TEXT DEFAULT '',
                date TEXT NOT NULL,
                filename TEXT DEFAULT '',
                mime TEXT DEFAULT '',
                size INTEGER NOT NULL DEFAULT 0,
                storage_key TEXT NOT NULL,
                uploaded_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                pin TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'reception',
                doctor_id INTEGER REFERENCES doctors(id),
                phone TEXT DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS prescriptions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL REFERENCES patients(id),
                appointment_id INTEGER,
                doctor_id INTEGER REFERENCES doctors(id),
                date TEXT NOT NULL,
                items TEXT DEFAULT '', notes TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now','localtime')));
            """
        )

        # ---- migrations from earlier versions ----
        ensure_col(conn, "patients", "dob", "TEXT DEFAULT ''")
        ensure_col(conn, "patients", "gender", "TEXT DEFAULT ''")
        ensure_col(conn, "patients", "allergies", "TEXT DEFAULT ''")
        ensure_col(conn, "patients", "chronic", "TEXT DEFAULT ''")
        ensure_col(conn, "patients", "med_notes", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "doctor_id", "INTEGER")
        ensure_col(conn, "appointments", "duration_min", "INTEGER NOT NULL DEFAULT 30")
        ensure_col(conn, "appointments", "checkin_at", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "checkout_at", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "diagnosis", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "treatment", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "tooth", "TEXT DEFAULT ''")
        ensure_col(conn, "appointments", "cost", "REAL NOT NULL DEFAULT 0")
        ensure_col(conn, "appointments", "paid", "REAL NOT NULL DEFAULT 0")
        ensure_col(conn, "services", "price", "REAL NOT NULL DEFAULT 0")
        # who registered the patient — a doctor who types in a new patient must
        # still find them before the first appointment exists (schema v8)
        ensure_col(conn, "patients", "created_by", "INTEGER")
        conn.execute("UPDATE appointments SET status='completed' WHERE status='done'")

        meta_set(conn, "schema_version", SCHEMA_VERSION)
        if not meta_get(conn, "pin"):
            meta_set(conn, "pin", hash_pin(DEFAULT_PIN))
        # schema v9 — an install upgraded from an earlier version still holds
        # its PINs in the clear; hash them before anything can read them.
        migrate_pins(conn)
        # clinic identity printed on prescriptions and sent in reminders
        for key, default in (("clinic_name", CLINIC_NAME), ("clinic_phone", ""),
                             ("clinic_address", ""), ("clinic_footer", "")):
            if meta_get(conn, key) is None:
                meta_set(conn, key, default)

        # Demo data is seeded ONLY on a never-used install. Once the owner
        # switches to real data (settings → "بدء بياناتي"), this never returns.
        initialized = meta_get(conn, "initialized") == "1"
        has_patients = conn.execute("SELECT COUNT(*) c FROM patients").fetchone()["c"] > 0
        if not initialized and not has_patients:
            _seed(conn)
            meta_set(conn, "demo_anchor", date.today().isoformat())
        elif not initialized and has_patients:
            # Still sample data: keep the demo calendar current by SHIFTING the
            # dates forward, never deleting — anything the owner typed survives.
            anchor = meta_get(conn, "demo_anchor")
            delta = 0
            if anchor:
                try:
                    delta = (date.today() - date.fromisoformat(anchor)).days
                except ValueError:
                    delta = 0
            if delta:
                for tbl in ("appointments", "prescriptions"):
                    conn.execute(
                        f"UPDATE {tbl} SET date = date(date, ?)", (f"{delta} days",)
                    )
                meta_set(conn, "demo_anchor", date.today().isoformat())

        # Accounts: created once. The owner's PIN (app_meta.pin) becomes the
        # administrator account, so an upgraded install keeps working with the
        # PIN the owner already knows — nothing to re-learn.
        if conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"] == 0:
            _bootstrap_users(conn, demo=not initialized)

        # Subscription: the trial clock starts the moment the app is installed.
        # `instance_id` is minted once and never changes — every activation
        # code is signed against it.
        if not meta_get(conn, "sub_until"):
            meta_set(conn, "sub_status", "trial")
            meta_set(conn, "sub_until",
                     (date.today() + timedelta(days=TRIAL_DAYS)).isoformat())
        instance_id(conn)


def _bootstrap_users(conn, demo):
    """First accounts on this install. `demo` also adds sample staff so the
    owner can try the role separation before his own team exists."""
    # the admin's PIN is the master PIN already stored in app_meta — the same
    # hash is copied verbatim rather than re-hashed, so both doors stay in step
    conn.execute("INSERT INTO users(name, pin, role) VALUES(?,?,?)",
                 ("المدير", meta_get(conn, "pin") or hash_pin(DEFAULT_PIN),
                  ROLE_ADMIN))
    if not demo:
        return
    doc = conn.execute("SELECT id, name FROM doctors ORDER BY id LIMIT 1").fetchone()
    if doc:
        conn.execute(
            "INSERT INTO users(name, pin, role, doctor_id) VALUES(?,?,?,?)",
            (doc["name"], hash_pin(DEMO_PIN_DOCTOR), ROLE_DOCTOR, doc["id"]))
    conn.execute("INSERT INTO users(name, pin, role) VALUES(?,?,?)",
                 ("الاستقبال", hash_pin(DEMO_PIN_RECEPTION), ROLE_RECEPTION))


def _seed(conn):
    doctors = [
        ("د. أحمد العمري", "أسنان عامة"),
        ("د. سارة منصور", "تقويم الأسنان"),
        ("د. عمر ناصر", "جراحة الفم"),
    ]
    d_ids = []
    for name, sp in doctors:
        cur = conn.execute(
            "INSERT INTO doctors(name, specialty) VALUES(?,?)", (name, sp)
        )
        d_ids.append(cur.lastrowid)

    services = [
        ("كشف", 30, 25), ("كشف + أشعة", 45, 45), ("تنظيف أسنان", 45, 60),
        ("حشو ضرس", 60, 90), ("علاج عصب", 90, 250), ("خلع ضرس", 60, 120),
        ("تقويم - متابعة", 30, 75), ("تبييض الأسنان", 60, 300),
        ("تركيب / جسر", 90, 450), ("استشارة زراعة", 60, 50),
    ]
    for name, dur, price in services:
        conn.execute(
            "INSERT INTO services(name, duration_min, price) VALUES(?,?,?)",
            (name, dur, price),
        )

    patients = [
        ("سارة العلي", "+966500000001", "1994-03-12", "أنثى", "أول مرة", "بنسلين", "", ""),
        ("خالد حسن", "+966500000002", "1988-07-25", "ذكر", "حساسية في الضرس", "", "سكري نوع 2", "ميتفورمين 500"),
        ("مريم يوسف", "+966500000003", "2001-11-02", "أنثى", "", "", "", ""),
        ("عمر فارس", "+966500000004", "1979-01-17", "ذكر", "خوف من الحقن", "لاتكس", "ضغط مرتفع", "أملوديبين 5"),
        ("نور الشمري", "+966500000005", "1996-05-30", "أنثى", "تقويم", "", "", ""),
        ("ليان القحطاني", "+966500000006", "2005-09-14", "أنثى", "", "", "", ""),
        ("فهد الدوسري", "+966500000007", "1992-12-08", "ذكر", "", "", "", ""),
        ("ريم الزهراني", "+966500000008", "1984-04-21", "أنثى", "حامل", "", "", ""),
    ]
    p_ids = []
    for name, phone, dob, gender, notes, allergies, chronic, meds in patients:
        cur = conn.execute(
            "INSERT INTO patients(name, phone, dob, gender, notes, allergies, chronic, med_notes)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (name, phone, dob, gender, notes, allergies, chronic, meds),
        )
        p_ids.append(cur.lastrowid)

    today = date.today()
    d = lambda off: (today + timedelta(days=off)).isoformat()

    def appt(pi, di, off, time, dur, service, status, notes="", cost=0, paid=0,
             diagnosis="", treatment="", tooth="", checkin="", checkout=""):
        conn.execute(
            "INSERT INTO appointments(patient_id, doctor_id, date, time, duration_min,"
            " service, status, notes, cost, paid, diagnosis, treatment, tooth,"
            " checkin_at, checkout_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pi, di, d(off), time, dur, service, status, notes, cost, paid,
             diagnosis, treatment, tooth, checkin, checkout),
        )

    # ---------- today: every status + clinical + financial variety ----------
    appt(p_ids[0], d_ids[0], 0, "09:00", 45, "تنظيف أسنان", "completed",
         cost=60, paid=60, diagnosis="تكلسات", treatment="تنظيف وتلميع", tooth="",
         checkin="08:55", checkout="09:45")
    appt(p_ids[1], d_ids[0], 0, "09:45", 60, "حشو ضرس", "with_doctor",
         notes="حساسية ضرس خلفي", cost=90, paid=40,
         diagnosis="تسوس عميق", treatment="حشو ضرس 36", tooth="36",
         checkin="09:50")
    appt(p_ids[2], d_ids[1], 0, "10:00", 30, "تقويم - متابعة", "waiting",
         cost=75, paid=0, checkin="09:58")
    appt(p_ids[3], d_ids[2], 0, "10:30", 60, "خلع ضرس", "waiting",
         cost=120, paid=0, checkin="10:25")
    appt(p_ids[4], d_ids[1], 0, "11:00", 30, "كشف", "arrived", cost=25,
         checkin="11:02")
    appt(p_ids[5], d_ids[0], 0, "11:30", 90, "علاج عصب", "scheduled", cost=250)
    appt(p_ids[6], d_ids[2], 0, "12:00", 45, "كشف + أشعة", "scheduled", cost=45)
    appt(p_ids[7], d_ids[0], 0, "13:00", 30, "كشف", "no_show", cost=25)
    appt(p_ids[6], d_ids[1], 0, "14:00", 60, "تبييض الأسنان", "cancelled", cost=300)
    appt(p_ids[1], d_ids[2], 0, "14:30", 60, "استشارة زراعة", "scheduled", cost=50)

    # ---------- tomorrow ----------
    appt(p_ids[7], d_ids[1], 1, "09:00", 30, "تقويم - متابعة", "scheduled", cost=75)
    appt(p_ids[0], d_ids[0], 1, "10:00", 45, "كشف + أشعة", "scheduled", cost=45)
    appt(p_ids[3], d_ids[0], 1, "11:30", 60, "حشو ضرس", "scheduled", cost=90)
    appt(p_ids[5], d_ids[2], 1, "13:00", 60, "خلع ضرس", "scheduled", cost=120)

    # ---------- two days ahead ----------
    appt(p_ids[2], d_ids[1], 2, "09:30", 30, "تقويم - متابعة", "scheduled", cost=75)
    appt(p_ids[4], d_ids[0], 2, "10:30", 60, "تبييض الأسنان", "scheduled", cost=300)
    appt(p_ids[0], d_ids[2], 2, "12:00", 90, "علاج عصب", "scheduled", cost=250)

    # ---------- past visits (history + treatments + settled payments) ------
    appt(p_ids[0], d_ids[0], -2, "09:00", 45, "تنظيف أسنان", "completed",
         cost=60, paid=60, diagnosis="تكلسات", treatment="تنظيف وتلميع",
         checkin="09:00", checkout="09:45")
    appt(p_ids[1], d_ids[0], -3, "10:00", 60, "حشو ضرس", "completed",
         cost=90, paid=90, diagnosis="تسوس", treatment="حشو ضرس 26", tooth="26",
         checkin="10:05", checkout="11:00")
    appt(p_ids[3], d_ids[2], -4, "11:00", 60, "خلع ضرس", "completed",
         cost=120, paid=100, diagnosis="ضرس غير قابل للعلاج", treatment="خلع جراحي",
         tooth="48", checkin="11:00", checkout="12:00")
    appt(p_ids[2], d_ids[1], -6, "09:30", 30, "تقويم - متابعة", "completed",
         cost=75, paid=75, treatment="شد التقويم", checkin="09:30", checkout="10:00")
    appt(p_ids[4], d_ids[0], -8, "12:00", 30, "كشف", "completed",
         cost=25, paid=25, diagnosis="التهاب لثة بسيط", treatment="غسول طبي",
         checkin="12:00", checkout="12:30")

    # ---------- a couple of prescriptions ----------
    conn.execute(
        "INSERT INTO prescriptions(patient_id, doctor_id, date, items, notes)"
        " VALUES(?,?,?,?,?)",
        (p_ids[1], d_ids[0], d(-3),
         "أموكسيسيلين 500 ملغ — كبسولة كل 8 ساعات لمدة 5 أيام\n"
         "إيبوبروفين 400 ملغ — حبة عند الألم",
         "مع الطعام، وإيقاف عند أي حساسية"),
    )
    conn.execute(
        "INSERT INTO prescriptions(patient_id, doctor_id, date, items, notes)"
        " VALUES(?,?,?,?,?)",
        (p_ids[3], d_ids[2], d(-4),
         "ميترونيدازول 250 ملغ — حبة كل 8 ساعات لمدة 5 أيام\n"
         "غسول كلورهيكسيدين — مرتين يومياً",
         "تجنّب القيادة بعد المسكّن"),
    )


# --------------------------------------------------------------------------
# Scheduling helpers
# --------------------------------------------------------------------------
def to_minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def overlaps(a_start, a_dur, b_start, b_dur):
    return a_start < b_start + b_dur and b_start < a_start + a_dur


def find_conflict(conn, doctor_id, day, start_min, dur_min, exclude_id=None):
    if not doctor_id:
        return None
    rows = conn.execute(
        "SELECT * FROM appointments WHERE doctor_id=? AND date=? AND status!='cancelled'",
        (doctor_id, day),
    ).fetchall()
    for r in rows:
        if exclude_id is not None and r["id"] == exclude_id:
            continue
        if overlaps(start_min, dur_min, to_minutes(r["time"]), r["duration_min"]):
            return r
    return None


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    # ASCII only: this string goes into the HTTP Server header (latin-1)
    server_version = "clinic/1.0"

    # defaults, overwritten per request by parse_request()
    tenant = None
    host_kind = "local"

    # -- which clinic is this request? -----------------------------------
    def parse_request(self):
        """Bind the request to its clinic before any route looks at it.

        The Host header is the only thing that decides — not a query
        parameter, not a cookie, not a form field. A clinic therefore cannot
        ask for another clinic's data even by tampering: the name it would have
        to forge is the name it is already talking to.
        """
        ok = super().parse_request()
        self.host_kind, value = tenants.classify(self.headers.get("Host"))
        if self.host_kind == "local":
            if tenants.registered():
                # This server hosts clinics, so there is no "default" one: a
                # host that names no registered clinic gets the notice page.
                # Without this, reaching the server by address would open a
                # clinic nobody chose — and, worse, one whose database was
                # never set up.
                self.host_kind, value = "unknown", ""
            else:
                # No clinic is registered, so this is not a hosted server but
                # a single-clinic copy on someone's own computer. Its one
                # database is made here, on the first request that needs it.
                ensure_local_db()
        self.tenant = value if self.host_kind == "tenant" else None
        self._tenant_token = tenants.set_current(self.tenant)
        return ok

    def finish(self):
        token = getattr(self, "_tenant_token", None)
        if token is not None:
            tenants.reset(token)
            self._tenant_token = None
        super().finish()

    # -- plumbing --------------------------------------------------------
    def _send_json(self, payload, code=200, cookie=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _error(self, msg, code=400):
        self._send_json({"error": msg}, code)

    def _not_found(self):
        self._send_json({"error": "not found"}, 404)

    def _send_bytes(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass

    # -- auth ------------------------------------------------------------
    def _cookie(self, name):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            c = SimpleCookie()
            c.load(raw)
            m = c.get(name)
            return m.value if m else None
        except Exception:
            return None

    def _token(self):
        return self._cookie("clinic_auth")

    def _session(self):
        """The signed-in user for this request, or None."""
        tok = self._token()
        if not tok:
            return None
        s = SESSIONS.get(tok)
        if not s:
            return None
        if datetime.now() - s["at"] > SESSION_TTL:
            SESSIONS.pop(tok, None)
            return None
        # A cookie is scoped to its host by the browser, so a token minted for
        # one clinic can never reach another in normal use. Checked anyway:
        # it costs nothing and closes the door on a hand-set cookie.
        if s.get("tenant") != (self.tenant["slug"] if self.tenant else None):
            return None
        return s

    def _authed(self):
        return self._session() is not None

    def _can(self, cap):
        s = self._session() or {}
        return s.get("role") in PERMS.get(cap, set())

    def _deny(self, cap):
        """Send 403 and return True when the session lacks `cap`."""
        if self._can(cap):
            return False
        self._error("لا تملك صلاحية لهذا الإجراء", 403)
        return True

    def _public_user(self, s=None):
        s = s or self._session() or {}
        role = s.get("role") or ROLE_ADMIN
        return {
            "name": s.get("name") or ROLE_LABELS[ROLE_ADMIN],
            "role": role,
            "role_ar": ROLE_LABELS.get(role, role),
            "doctor_id": s.get("doctor_id"),
        }

    # -- doctor scoping (schema v8) --------------------------------------
    # A doctor works in the clinic but not across it: they see their own
    # schedule and the files of the patients they have treated. The manager
    # and the front desk keep the whole-clinic view, exactly as before. The
    # rule is written once here and every read path below goes through it.
    def _scope(self):
        """(scoped, doctor_id) for the signed-in session.

        (False, None) — manager or front desk: the whole clinic.
        (True, id)    — doctor: only their own appointments and patients.
        (True, None)  — doctor account not yet linked to a doctor row: sees
                        nothing. That is the safe way round; the manager
                        links the account to a doctor in الإعدادات → المستخدمون.
        """
        s = self._session() or {}
        if s.get("role") != ROLE_DOCTOR:
            return False, None
        return True, s.get("doctor_id")

    def _uid(self):
        return (self._session() or {}).get("uid")

    def _scoped_patient_ids(self, conn):
        """None when this session sees the whole clinic, else the set of
        patient ids it may open. A doctor reaches a patient either through an
        appointment with them, or because they registered the patient here
        themselves (before any appointment exists)."""
        scoped, doc = self._scope()
        if not scoped:
            return None
        rows = conn.execute(
            "SELECT doctor_of.patient_id AS pid FROM appointments doctor_of"
            " WHERE doctor_of.doctor_id=?"
            " UNION SELECT p.id FROM patients p WHERE p.created_by=?",
            (doc, self._uid())).fetchall()
        return {r["pid"] for r in rows}

    def _may_open_patient(self, conn, pid):
        """False only for a doctor reaching outside their own patients."""
        ids = self._scoped_patient_ids(conn)
        return ids is None or pid in ids

    def _doctor_write_guard(self, doc):
        """A doctor account with no linked doctor row cannot book or move
        appointments — nothing would own them."""
        if doc is None and self._scope()[0]:
            self._error("حسابك غير مرتبط بطبيب. راجع المدير لربطه من "
                        "الإعدادات ← المستخدمون")
            return True
        return False

    def _patient_out(self, row):
        """Patient row as this role may see it — the clinical part is hidden
        from the front desk at the API level, not just in the UI."""
        d = dict(row)
        if not self._can("clinical"):
            for f in CLINICAL_PATIENT_FIELDS:
                d.pop(f, None)
        return d

    def _appt_out(self, row):
        d = dict(row)
        if not self._can("clinical"):
            for f in CLINICAL_APPT_FIELDS + ("patient_allergies",):
                d.pop(f, None)
        return d

    def _check_pin(self, pin):
        """True when `pin` is the installation's master PIN."""
        with get_db() as conn:
            stored = meta_get(conn, "pin")
            if not stored:
                stored = hash_pin(DEFAULT_PIN)
                meta_set(conn, "pin", stored)
        return bool(pin) and pin_matches(pin, stored)

    def _pin_clash(self, conn, pin, user_id):
        """A PIN is how a user is identified at login, so two accounts must
        never share one — otherwise the same code opens two different doors."""
        for row in conn.execute("SELECT id, name, pin FROM users").fetchall():
            if row["id"] != user_id and pin_matches(pin, row["pin"]):
                return row
        return None

    # -- login throttle --------------------------------------------------
    # Hashing a 4-digit PIN does not make guessing it online slow, so the
    # guess itself is limited: a handful of misses from one address and that
    # address waits. Counted per client address and kept in memory — a
    # restart clears it, which is fine because a restart is not something a
    # caller can ask for.
    def _peer_addr(self):
        """The address this request really came from.

        Behind the tunnel every request arrives from the same loopback
        address. Cloudflare sets CF-Connecting-IP at its edge and overwrites
        anything the client sent, and we only believe it when the peer really
        is the local tunnel — so this restores per-person counting without
        opening a way to dodge a limit by forging a header.
        """
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            real = (self.headers.get("CF-Connecting-IP") or "").strip()
            if real:
                peer = real
        return peer

    def _client_key(self):
        """Whose failed sign-ins these were — (clinic, address).

        The clinic is part of the key because the address alone would let one
        clinic's wrong PINs lock out every other clinic.
        """
        return (self.tenant["slug"] if self.tenant else "", self._peer_addr())

    def _login_throttled(self):
        key = self._client_key()
        fails, first = LOGIN_FAILS.get(key, (0, 0))
        if fails < LOGIN_MAX_FAILS:
            return False
        waited = datetime.now().timestamp() - first
        if waited >= LOGIN_LOCKOUT.total_seconds():
            LOGIN_FAILS.pop(key, None)
            return False
        left = int((LOGIN_LOCKOUT.total_seconds() - waited) / 60) + 1
        self._error(f"محاولات دخول خاطئة كثيرة — انتظر {left} دقيقة ثم أعد المحاولة",
                    429)
        return True

    def _login_failed(self):
        key = self._client_key()
        fails, first = LOGIN_FAILS.get(key, (0, 0))
        now = datetime.now().timestamp()
        if not fails or now - first >= LOGIN_LOCKOUT.total_seconds():
            LOGIN_FAILS[key] = (1, now)
        else:
            LOGIN_FAILS[key] = (fails + 1, first)
        # in-memory counters of people who mistyped a PIN: never worth holding
        # more than a few thousand of, and none of them outlive a restart
        if len(LOGIN_FAILS) > 5000:
            LOGIN_FAILS.clear()

    def _login_ok(self):
        LOGIN_FAILS.pop(self._client_key(), None)

    # -- subscription ----------------------------------------------------
    def _lock_state(self):
        with get_db() as conn:
            return sub_state(conn)

    def _locked(self):
        """Send 402 and return True when the subscription blocks this route."""
        st = self._lock_state()
        if not st["locked"]:
            return False
        msg = ("انتهى اشتراك النظام — أدخل كود التفعيل للمتابعة"
               if st["reason"] == "expired"
               else "اشتراك النظام موقوف — تواصل مع الدعم")
        self._send_json(
            {"error": msg, "locked": True, "reason": st["reason"]}, 402)
        return True

    def _api_subscription(self):
        """Open on purpose: the locked screen has to be able to say why it is
        locked and which installation id to quote. No clinic data here."""
        with get_db() as conn:
            st = sub_state(conn)
            st["clinic_name"] = meta_get(conn, "clinic_name") or CLINIC_NAME
        s = self._session()
        st["authed"] = s is not None
        st["can_activate"] = self._can("settings")
        st["role_ar"] = ROLE_LABELS.get((s or {}).get("role"), "")
        return self._send_json(st)

    def _api_activate(self):
        """Redeem an activation code. Reachable while locked — that is the
        whole point — but only for an administrator."""
        if not self._authed():
            return self._error("سجّل الدخول بحساب المدير ثم أدخل الكود", 401)
        if self._deny("settings"):
            return
        code = str((self._read_json() or {}).get("code") or "").strip()
        if not code:
            return self._error("أدخل كود التفعيل")
        with get_db() as conn:
            until = licensing.verify_code(code, instance_id(conn))
            if not until:
                return self._error("الكود غير صحيح أو لا يخصّ هذا النظام")
            if date.fromisoformat(until) < date.today():
                return self._error("هذا الكود منتهي الصلاحية")
            meta_set(conn, "sub_status", "active")
            meta_set(conn, "sub_until", until)
            meta_set(conn, "sub_activated_at", date.today().isoformat())
            meta_set(conn, "demo_preview_expired", "0")
            st = sub_state(conn)
        return self._send_json({"ok": True, "subscription": st})

    def _api_preview_lock(self):
        """Sample installs only: show the locked screen without waiting for
        the trial to run out, so it can be demoed to a clinic."""
        if self._deny("settings"):
            return
        on = bool((self._read_json() or {}).get("on"))
        with get_db() as conn:
            if meta_get(conn, "initialized") == "1":
                return self._error("هذا الخيار متاح في النسخة التجريبية فقط")
            meta_set(conn, "demo_preview_expired", "1" if on else "0")
            st = sub_state(conn)
        return self._send_json({"ok": True, "subscription": st})

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        qs = parse_qs(url.query)

        if self.host_kind == "admin":
            return self._admin_get(path, qs)
        if self.host_kind == "landing":
            # The public face of the platform: the signup page, and the two
            # legal pages the signup form links to. Nothing here reads a
            # clinic's data — the landing host has no clinic.
            if path in ("/terms", "/terms.html"):
                return self._serve_file("terms.html", "text/html; charset=utf-8")
            if path in ("/privacy", "/privacy.html"):
                return self._serve_file("privacy.html", "text/html; charset=utf-8")
            if path == "/api/signup/check":
                return self._signup_check(qs)
            return self._serve_file("landing.html",
                                    "text/html; charset=utf-8")
        if self.host_kind == "unknown":
            return self._unknown_clinic()

        if path.startswith("/api/"):
            if path in OPEN_API:
                if path == "/api/health":
                    return self._send_json({"ok": True, "time": datetime.now().isoformat()})
                s = self._session()
                payload = {
                    "authed": s is not None,
                    "user": self._public_user(s) if s else None,
                }
                if not s:
                    with get_db() as conn:
                        demo = meta_get(conn, "initialized") != "1"
                        rows = conn.execute(
                            "SELECT name, role, pin FROM users WHERE active=1 ORDER BY id"
                        ).fetchall() if demo else []
                    if demo and rows:
                        # Sample data only: the PINs are printed on the sign-in
                        # page so the owner (and the clinic he demos to) can try
                        # every role. The moment he switches to real data this
                        # hint is gone — see /api/start-real.
                        #
                        # These are the seeded constants, confirmed against the
                        # stored hash — not a value read back out of the
                        # database, which no longer holds one.
                        payload["hint"] = []
                        for r in rows:
                            if r["role"] == ROLE_ADMIN:
                                guess = DEFAULT_PIN
                            else:
                                guess = DEMO_PINS.get(r["role"], "")
                            if guess and pin_matches(guess, r["pin"]):
                                payload["hint"].append(
                                    {"name": r["name"],
                                     "role_ar": ROLE_LABELS.get(r["role"], r["role"]),
                                     "pin": guess})
                return self._send_json(payload)
            if path == "/api/subscription":
                return self._api_subscription()
            if self._locked():
                return
            if not self._authed():
                return self._error("الجلسة منتهية — سجّل الدخول من جديد", 401)
            handler = {
                "/api/meta": lambda: self._api_meta(),
                "/api/doctors": lambda: self._api_doctors(),
                "/api/services": lambda: self._api_services(),
                "/api/patients": lambda: self._api_patients(qs),
                "/api/appointments": lambda: self._api_appointments(qs),
                "/api/stats": lambda: self._api_stats(qs),
                "/api/backup": lambda: self._api_backup(),
                "/api/users": lambda: self._api_users(),
            }.get(path)
            if handler:
                return handler()
            m = re.match(r"^/api/patients/(\d+)$", path)
            if m:
                return self._api_patient_detail(int(m.group(1)))
            m = re.match(r"^/api/patients/(\d+)/prescriptions$", path)
            if m:
                return self._api_prescriptions(int(m.group(1)))
            m = re.match(r"^/api/attachments/(\d+)/file$", path)
            if m:
                return self._api_attachment_file(int(m.group(1)))
            m = re.match(r"^/api/export/(appointments|patients)\.csv$", path)
            if m:
                return self._api_export_csv(m.group(1), qs)
            return self._not_found()

        # the locked screen, which doubles as the subscription page
        if path == "/subscription":
            return self._serve_file(
                "subscription.html", "text/html; charset=utf-8")

        # the clinic guide: a product/handover sheet, deliberately public so it
        # can be handed to a clinic before anything is installed. It carries no
        # clinic data — it is a static page.
        if path in ("/guide", "/guide.html"):
            return self._serve_file("guide.html", "text/html; charset=utf-8")

        # static
        if path in ("/", "/index.html", "/login.html"):
            if not self._authed():
                return self._serve_file("login.html", "text/html; charset=utf-8")
            if path == "/login.html":
                return self._redirect("/")
            if self._lock_state()["locked"]:
                return self._redirect("/subscription")
            return self._serve_file("index.html", "text/html; charset=utf-8")
        return self._serve_static(path)

    def do_POST(self):
        url = urlparse(self.path)
        path = url.path

        if self.host_kind == "admin":
            return self._admin_post(path)
        if self.host_kind == "landing":
            # One door is open on the landing host, and only this one: a
            # visitor may ask for a clinic. Everything else stays 404.
            if path == "/api/signup":
                return self._api_signup()
            return self._not_found()
        if self.host_kind == "unknown":
            return self._not_found()

        if path == "/api/login":
            data = self._read_json()
            pin = str(data.get("pin") or "")
            if self._login_throttled():
                return
            with get_db() as conn:
                row = find_user_by_pin(conn, pin)
                if row:
                    user = {"uid": row["id"], "name": row["name"],
                            "role": row["role"], "doctor_id": row["doctor_id"]}
                else:
                    # the owner's master PIN still works on an untouched install
                    stored = meta_get(conn, "pin")
                    if not pin or not stored or not pin_matches(pin, stored):
                        self._login_failed()
                        return self._error("الرمز غير صحيح", 401)
                    user = {"uid": None, "name": ROLE_LABELS[ROLE_ADMIN],
                            "role": ROLE_ADMIN, "doctor_id": None}
            self._login_ok()
            tok = secrets.token_urlsafe(24)
            # stamped with the clinic it was minted for — see _session()
            SESSIONS[tok] = {
                "at": datetime.now(),
                "tenant": self.tenant["slug"] if self.tenant else None,
                **user}
            cookie = (
                f"clinic_auth={tok}; Path=/; Max-Age={int(SESSION_TTL.total_seconds())};"
                " HttpOnly; SameSite=Lax"
            )
            return self._send_json({"ok": True, "user": self._public_user(user)},
                                   cookie=cookie)
        if path == "/api/logout":
            tok = self._token()
            SESSIONS.pop(tok, None)
            return self._send_json({"ok": True},
                                   cookie="clinic_auth=; Path=/; Max-Age=0")
        # The step between the signup form and the clinic: a fresh doctor is
        # handed a one-time token so he lands inside his own clinic already
        # signed in, instead of retyping the PIN he chose ten seconds ago.
        # Handled before the auth gate because by definition he has no session.
        if path == "/api/welcome":
            return self._api_welcome()
        # redeeming a code must work *while* the system is locked — that is the
        # way out of the lock, so it is handled before the gate
        if path == "/api/subscription/activate":
            return self._api_activate()
        if path == "/api/subscription/preview":
            return self._api_preview_lock()

        if self._locked():
            return
        if not self._authed():
            return self._error("الجلسة منتهية — سجّل الدخول من جديد", 401)

        if path == "/api/patients":
            return self._api_add_patient()
        if path == "/api/appointments":
            return self._api_add_appointment()
        if path == "/api/change-pin":
            return self._api_change_pin()
        if path == "/api/start-real":
            return self._api_start_real()
        if path == "/api/clinic-info":
            return self._api_clinic_info()
        if path == "/api/doctors":
            return self._api_save_doctor()
        if path == "/api/services":
            return self._api_save_service()
        if path == "/api/restore":
            return self._api_restore()
        if path == "/api/users":
            return self._api_save_user()
        m = re.match(r"^/api/patients/(\d+)/prescriptions$", path)
        if m:
            return self._api_add_prescription(int(m.group(1)))
        m = re.match(r"^/api/patients/(\d+)/attachments$", path)
        if m:
            return self._api_upload_attachment(int(m.group(1)))
        return self._not_found()

    def do_PATCH(self):
        url = urlparse(self.path)
        if self.host_kind != "tenant" and self.host_kind != "local":
            return self._not_found()
        if not self._authed():
            return self._error("الجلسة منتهية — سجّل الدخول من جديد", 401)
        if self._locked():
            return
        m = re.match(r"^/api/patients/(\d+)$", url.path)
        if m:
            return self._api_update_patient(int(m.group(1)))
        m = re.match(r"^/api/appointments/(\d+)$", url.path)
        if m:
            return self._api_update_appointment(int(m.group(1)))
        m = re.match(r"^/api/doctors/(\d+)$", url.path)
        if m:
            return self._api_save_doctor(int(m.group(1)))
        m = re.match(r"^/api/services/(\d+)$", url.path)
        if m:
            return self._api_save_service(int(m.group(1)))
        m = re.match(r"^/api/users/(\d+)$", url.path)
        if m:
            return self._api_save_user(int(m.group(1)))
        return self._not_found()

    def do_DELETE(self):
        url = urlparse(self.path)
        if self.host_kind != "tenant" and self.host_kind != "local":
            return self._not_found()
        if not self._authed():
            return self._error("الجلسة منتهية — سجّل الدخول من جديد", 401)
        if self._locked():
            return
        m = re.match(r"^/api/prescriptions/(\d+)$", url.path)
        if m:
            return self._api_delete_prescription(int(m.group(1)))
        m = re.match(r"^/api/attachments/(\d+)$", url.path)
        if m:
            return self._api_delete_attachment(int(m.group(1)))
        m = re.match(r"^/api/doctors/(\d+)$", url.path)
        if m:
            return self._api_delete_doctor(int(m.group(1)))
        m = re.match(r"^/api/services/(\d+)$", url.path)
        if m:
            return self._api_delete_service(int(m.group(1)))
        m = re.match(r"^/api/users/(\d+)$", url.path)
        if m:
            return self._api_delete_user(int(m.group(1)))
        return self._not_found()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # -- owner console ---------------------------------------------------
    # A clinic is a row this server can write, not a signed string a clinic
    # must present, so there are no activation codes on this path at all. The
    # password is a PBKDF2 hash under data/ — never in the code.
    def _admin_session(self):
        tok = self._cookie(ADMIN_COOKIE)
        if not tok:
            return None
        s = ADMIN_SESSIONS.get(tok)
        if not s:
            return None
        if datetime.now() - s["at"] > ADMIN_SESSION_TTL:
            ADMIN_SESSIONS.pop(tok, None)
            return None
        return s

    def _admin_gate(self):
        """Send 401 and return True when the console is not unlocked."""
        if self._admin_session():
            return False
        self._error("سجّل الدخول إلى لوحة المالك", 401)
        return True

    def _clinic_view(self, t):
        return {
            "slug": t["slug"],
            "name": t.get("name") or t["slug"],
            "url": tenants.clinic_url(t["slug"]),
            "created": t.get("created") or "",
            "phone": t.get("phone") or "",
            "note": t.get("note") or "",
            "status": tenants.status_of(t),
            "contact": t.get("contact") or {},
            "requested_at": t.get("requested_at") or "",
            "size": tenants.dir_size(t["slug"]),
            "patients": tenants.count_rows(t["slug"], "patients"),
            "appointments": tenants.count_rows(t["slug"], "appointments"),
            "users": tenants.count_rows(t["slug"], "users"),
            "sub": tenant_state(t),
        }

    def _admin_get(self, path, qs):
        if path in ("/", "/index.html", "/admin.html"):
            return self._serve_file("admin.html", "text/html; charset=utf-8")
        if path == "/api/admin/session":
            return self._send_json({"authed": self._admin_session() is not None,
                                    "configured": bool(admin_hash())})
        if path == "/api/admin/clinics":
            if self._admin_gate():
                return
            return self._send_json(
                {"clinics": [self._clinic_view(t) for t in tenants.all_tenants()]})
        return self._not_found()

    def _admin_post(self, path):
        if path == "/api/admin/login":
            if not admin_hash():
                return self._error(
                    "لم تُضبط كلمة مرور اللوحة بعد. على السيرفر شغّل:\n"
                    "python3 adminctl.py passwd", 409)
            data = self._read_json()
            if not pin_matches(str(data.get("password") or ""), admin_hash()):
                return self._error("كلمة المرور غير صحيحة", 401)
            tok = secrets.token_urlsafe(24)
            ADMIN_SESSIONS[tok] = {"at": datetime.now()}
            cookie = (f"{ADMIN_COOKIE}={tok}; Path=/; "
                      f"Max-Age={int(ADMIN_SESSION_TTL.total_seconds())}; "
                      "HttpOnly; SameSite=Lax")
            return self._send_json({"ok": True}, cookie=cookie)
        if path == "/api/admin/logout":
            ADMIN_SESSIONS.pop(self._cookie(ADMIN_COOKIE), None)
            return self._send_json({"ok": True},
                                   cookie=f"{ADMIN_COOKIE}=; Path=/; Max-Age=0")
        if self._admin_gate():
            return

        if path == "/api/admin/clinics":
            data = self._read_json()
            days = int(data.get("days") or TRIAL_DAYS)
            t, why = tenants.create(
                str(data.get("slug") or "").strip().lower(),
                str(data.get("name") or "").strip(), days,
                note=str(data.get("note") or ""),
                phone=str(data.get("phone") or ""))
            if not t:
                return self._error(why or "تعذّر إنشاء العيادة")
            # The clinic's first request would create this anyway; doing it now
            # means the owner sees a working clinic the moment the page reloads.
            set_subscription(t, status="trial", days=days)
            return self._send_json({"ok": True, "clinic": self._clinic_view(t)})

        m = re.match(
            r"^/api/admin/clinics/([a-z0-9-]+)/(approve|reject)$", path)
        if m:
            slug, action = m.group(1), m.group(2)
            t = tenants.get(slug)
            if not t:
                return self._error("لا توجد عيادة بهذا المعرّف", 404)
            if action == "approve":
                t = tenants.set_status(
                    slug, tenants.STATUS_ACTIVE,
                    approved_at=date.today().isoformat())
                # His 14 days start now, not on the day a stranger filled in
                # the form — a clinic that waited a week for approval has not
                # spent a week of its trial.
                set_subscription(t, status="trial", days=t.get("trial_days")
                                 or TRIAL_DAYS)
                return self._send_json({"ok": True,
                                        "clinic": self._clinic_view(t)})
            # Rejecting keeps the record and the data on disk; the clinic just
            # stops resolving. The owner can hand the slug out again later, and
            # nothing is destroyed by a mis-click.
            t = tenants.set_status(
                slug, tenants.STATUS_REJECTED,
                rejected_at=date.today().isoformat())
            return self._send_json({"ok": True, "clinic": self._clinic_view(t)})

        m = re.match(
            r"^/api/admin/clinics/([a-z0-9-]+)/(extend|suspend|resume)$", path)
        if m:
            slug, action = m.group(1), m.group(2)
            t = tenants.get(slug)
            if not t:
                return self._error("لا توجد عيادة بهذا المعرّف", 404)
            data = self._read_json()
            if action == "suspend":
                set_subscription(t, status="suspended")
            elif action == "resume":
                set_subscription(t, status="active",
                                 days=int(data.get("days") or 30))
            else:
                days = data.get("days")
                until = str(data.get("until") or "").strip() or None
                if until:
                    try:
                        date.fromisoformat(until)
                    except ValueError:
                        return self._error("تاريخ غير صالح")
                elif not days:
                    return self._error("حدّد عدد الأيام أو تاريخاً")
                set_subscription(t, status="active", until=until,
                                 days=int(days) if days else None)
            return self._send_json({"ok": True, "clinic": self._clinic_view(t)})

        if path == "/api/admin/password":
            data = self._read_json()
            if not pin_matches(str(data.get("current") or ""), admin_hash()):
                return self._error("كلمة المرور الحالية غير صحيحة", 401)
            new = str(data.get("new") or "")
            if len(new) < 10:
                return self._error("كلمة المرور الجديدة قصيرة — 10 خانات على الأقل")
            admin_set_password(new)
            return self._send_json({"ok": True})

        return self._not_found()

    # -- public self-serve signup -----------------------------------------
    # The signup page is public; the clinic it creates is not. A stranger may
    # open a clinic, and it works straight away on sample data — but it stays
    # on sample data until the owner approves it in the console. That is the
    # whole bargain: he gets a link he can post anywhere, and nobody gets to
    # put real content on his domain without a human saying yes.
    def _signup_check(self, qs):
        """Is this slug free? Called as the visitor types, so the form can
        answer before he commits. Discloses nothing new — whether a name is
        taken is already visible by visiting it."""
        slug = (qs.get("slug") or [""])[0].strip().lower()
        if not slug:
            return self._send_json({"ok": False, "reason": ""})
        ok, why = tenants.valid_slug(slug)
        if not ok:
            return self._send_json({"ok": False, "reason": why})
        if tenants.get(slug):
            return self._send_json(
                {"ok": False, "reason": f"«{slug}» محجوز — جرّب اسماً آخر"})
        return self._send_json({"ok": True,
                                "url": tenants.clinic_url(slug)})

    def _api_signup(self):
        data = self._read_json()
        addr = self._peer_addr()

        clinic_name = str(data.get("clinic_name") or "").strip()[:120]
        owner_name = str(data.get("owner_name") or "").strip()[:120]
        phone = str(data.get("phone") or "").strip()[:40]
        slug = str(data.get("slug") or "").strip().lower()
        pin = str(data.get("pin") or "").strip()

        if not data.get("agree"):
            return self._error("لا بدّ من الموافقة على شروط الاستخدام وسياسة الخصوصية")
        if not clinic_name:
            return self._error("اكتب اسم العيادة")
        if not owner_name:
            return self._error("اكتب اسمك")
        if len(re.sub(r"\D", "", phone)) < 6:
            return self._error("اكتب رقم جوال صحيح — سنتواصل معك عليه")
        ok, why = tenants.valid_slug(slug)
        if not ok:
            return self._error(why)
        bad = pin_problem(pin)
        if bad:
            return self._error(bad)
        if tenants.get(slug):
            return self._error(f"«{slug}» محجوز — جرّب اسماً آخر")

        # The queue is capped as a whole, not only per address: a hundred
        # pending clinics is the owner's problem to sort out, and the disk's.
        if len(tenants.pending()) >= SIGNUP_MAX_PENDING:
            return self._error("الطلبات مزدحمة حالياً — جرّب بعد قليل", 503)
        if not signup_rate_ok(addr):
            return self._error("فتحت عدة عيادات اليوم — جرّب غداً", 429)

        t, why = tenants.create(
            slug, clinic_name, TRIAL_DAYS,
            note="تسجيل ذاتي", phone=phone,
            status=tenants.STATUS_PENDING,
            contact={"name": owner_name, "phone": phone, "ip": addr},
            requested_at=datetime.now().isoformat(timespec="seconds"))
        if not t:
            return self._error(why or "تعذّر إنشاء العيادة")
        signup_rate_hit(addr)

        # Give it a database now, with sample data, so the clinic is worth
        # looking at the second he arrives.
        set_subscription(t, status="trial", days=TRIAL_DAYS)
        user_id = None
        with tenants.use(t):
            with get_db() as conn:
                # His own account, with the PIN he chose — and only his. The
                # seeded sample staff go: they exist to demo the three roles,
                # and their PINs are exactly the published constants that
                # asking for a PIN at signup is meant to avoid.
                conn.execute("DELETE FROM users")
                ph = hash_pin(pin)
                conn.execute("INSERT INTO users(name, pin, role) VALUES(?,?,?)",
                             (owner_name, ph, ROLE_ADMIN))
                meta_set(conn, "pin", ph)          # the master-PIN door too
                meta_set(conn, "clinic_name", clinic_name)
                meta_set(conn, "clinic_phone", phone)
                meta_set(conn, "signup_phone", phone)
                user_id = conn.execute("SELECT id FROM users").fetchone()["id"]

        tok = secrets.token_urlsafe(24)
        WELCOME_TOKENS[tok] = {"slug": slug, "uid": user_id,
                               "at": datetime.now()}
        return self._send_json({
            "ok": True,
            "url": f"{tenants.clinic_url(slug)}/?welcome={tok}",
            "slug": slug,
        })

    def _api_welcome(self):
        """Redeem the one-time handoff from the signup form."""
        data = self._read_json()
        tok = str(data.get("token") or "").strip()
        rec = WELCOME_TOKENS.get(tok)
        if not rec:
            return self._error("رابط الدخول غير صالح أو استُخدم من قبل", 401)
        # Checked before the token is consumed: a token pasted onto the wrong
        # clinic must not burn itself and lock the doctor out of his own.
        if not self.tenant or self.tenant["slug"] != rec["slug"]:
            return self._error("رابط الدخول لا يخصّ هذه العيادة", 401)
        WELCOME_TOKENS.pop(tok, None)
        if datetime.now() - rec["at"] > WELCOME_TTL:
            return self._error("انتهت صلاحية رابط الدخول — سجّل برمزك", 401)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?",
                               (rec["uid"],)).fetchone()
        if not row or not row["active"]:
            return self._error("الحساب غير موجود", 404)
        stok = secrets.token_urlsafe(24)
        SESSIONS[stok] = {
            "at": datetime.now(), "tenant": self.tenant["slug"],
            "uid": row["id"], "name": row["name"], "role": row["role"],
            "doctor_id": row["doctor_id"]}
        cookie = (
            f"clinic_auth={stok}; Path=/; Max-Age={int(SESSION_TTL.total_seconds())};"
            " HttpOnly; SameSite=Lax")
        return self._send_json({"ok": True}, cookie=cookie)

    # -- plain notice pages ----------------------------------------------
    def _notice(self, title, body, code=404):
        page = (
            '<!doctype html><html lang="ar" dir="rtl"><head>'
            '<meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title)}</title><style>"
            "body{font-family:system-ui,'Segoe UI',Tahoma,sans-serif;"
            "background:#0f172a;color:#e2e8f0;display:flex;align-items:center;"
            "justify-content:center;min-height:100vh;margin:0;padding:24px;"
            "text-align:center}div{max-width:540px}h1{font-size:22px;margin:0 0 14px}"
            "p{line-height:1.9;color:#94a3b8;margin:0}</style></head><body><div>"
            f"<h1>{html.escape(title)}</h1><p>{html.escape(body)}</p>"
            "</div></body></html>")
        self._send_bytes(page.encode("utf-8"), "text/html; charset=utf-8", code)

    def _unknown_clinic(self):
        slug = self.headers.get("Host") or ""
        slug = tenants.host_only(slug).split(".")[0] if slug else ""
        if not tenants.SLUG_RE.match(slug):
            slug = ""
        self._notice(
            "هذه العيادة غير مسجّلة",
            (f"لا توجد عيادة بالمعرّف «{slug}». " if slug else "")
            + "تأكد من الرابط الذي وصلك من إدارة النظام.")

    # -- static files ----------------------------------------------------
    def _serve_file(self, name, ctype):
        real = os.path.realpath(os.path.join(STATIC_DIR, name))
        if not real.startswith(os.path.realpath(STATIC_DIR)) or not os.path.isfile(real):
            return self._not_found()
        with open(real, "rb") as fh:
            self._send_bytes(fh.read(), ctype)

    def _serve_static(self, path):
        rel = path.lstrip("/")
        file_path = os.path.join(STATIC_DIR, rel)
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(file_path)[1].lower(), "application/octet-stream")
        real = os.path.realpath(file_path)
        if not real.startswith(os.path.realpath(STATIC_DIR)) or not os.path.isfile(real):
            return self._not_found()
        with open(real, "rb") as fh:
            self._send_bytes(fh.read(), ctype)

    # -- meta ------------------------------------------------------------
    def _api_meta(self):
        scoped, doc = self._scope()
        with get_db() as conn:
            doctors = [dict(r) for r in conn.execute(
                "SELECT * FROM doctors ORDER BY id").fetchall()]
            services = [dict(r) for r in conn.execute(
                "SELECT * FROM services ORDER BY id").fetchall()]
            is_demo = meta_get(conn, "initialized") != "1"
            anchor = meta_get(conn, "demo_anchor") or date.today().isoformat()
            clinic = self._clinic_info(conn)
            sub = sub_state(conn)
        return self._send_json({
            "clinic_name": clinic["name"],
            "clinic": clinic,
            "subscription": sub,
            "user": self._public_user(),
            # the UI asks what this role may do instead of keeping its own rules
            "can": {cap: self._can(cap) for cap in PERMS},
            # ... and how wide its world is: a doctor is confined to their own
            # column, so the UI locks the doctor pickers from this answer
            "scope": {"own_only": scoped, "doctor_id": doc},
            "server_today": date.today().isoformat(),
            # the day the sample data is built around (demo mode only)
            "demo_today": anchor,
            "is_demo": is_demo,
            # a clinic that arrived through the public form and is still
            # waiting for the owner — the UI shows the review banner on this
            "pending": tenants.status_of(self.tenant or {}) == tenants.STATUS_PENDING,
            "storage": storage.backend_name(),
            "statuses": STATUSES_AR,
            "doctors": doctors,
            "services": services,
        })

    def _api_doctors(self):
        with get_db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM doctors ORDER BY id").fetchall()]
        return self._send_json({"doctors": rows})

    def _api_services(self):
        with get_db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM services ORDER BY id").fetchall()]
        return self._send_json({"services": rows})

    def _api_save_doctor(self, doctor_id=None):
        if self._deny("settings"):
            return
        data = self._read_json()
        name = (data.get("name") or "").strip()
        if not name:
            return self._error("اسم الطبيب مطلوب")
        with get_db() as conn:
            if doctor_id:
                if not conn.execute("SELECT 1 FROM doctors WHERE id=?",
                                    (doctor_id,)).fetchone():
                    return self._error("الطبيب غير موجود", 404)
                conn.execute("UPDATE doctors SET name=?, specialty=? WHERE id=?",
                             (name, (data.get("specialty") or "").strip(), doctor_id))
            else:
                cur = conn.execute(
                    "INSERT INTO doctors(name, specialty) VALUES(?,?)",
                    (name, (data.get("specialty") or "").strip()))
                doctor_id = cur.lastrowid
            row = conn.execute("SELECT * FROM doctors WHERE id=?",
                               (doctor_id,)).fetchone()
        return self._send_json({"doctor": dict(row)})

    def _api_delete_doctor(self, doctor_id):
        if self._deny("settings"):
            return
        with get_db() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM doctors").fetchone()["c"]
            if n <= 1:
                return self._error("لا يمكن حذف آخر طبيب")
            busy = conn.execute(
                "SELECT COUNT(*) c FROM appointments WHERE doctor_id=?", (doctor_id,)
            ).fetchone()["c"]
            conn.execute("UPDATE appointments SET doctor_id=NULL WHERE doctor_id=?",
                         (doctor_id,))
            conn.execute("DELETE FROM doctors WHERE id=?", (doctor_id,))
        return self._send_json({"ok": True, "unassigned": busy})

    def _api_save_service(self, service_id=None):
        if self._deny("settings"):
            return
        data = self._read_json()
        name = (data.get("name") or "").strip()
        if not name:
            return self._error("اسم الخدمة مطلوب")
        try:
            dur = int(data.get("duration_min") or 30)
            price = float(data.get("price") or 0)
        except (TypeError, ValueError):
            return self._error("قيمة غير صحيحة")
        if dur <= 0 or dur > 600:
            return self._error("المدة غير منطقية")
        with get_db() as conn:
            if service_id:
                if not conn.execute("SELECT 1 FROM services WHERE id=?",
                                    (service_id,)).fetchone():
                    return self._error("الخدمة غير موجودة", 404)
                conn.execute(
                    "UPDATE services SET name=?, duration_min=?, price=? WHERE id=?",
                    (name, dur, price, service_id))
            else:
                cur = conn.execute(
                    "INSERT INTO services(name, duration_min, price) VALUES(?,?,?)",
                    (name, dur, price))
                service_id = cur.lastrowid
            row = conn.execute("SELECT * FROM services WHERE id=?",
                               (service_id,)).fetchone()
        return self._send_json({"service": dict(row)})

    def _api_delete_service(self, service_id):
        if self._deny("settings"):
            return
        with get_db() as conn:
            conn.execute("DELETE FROM services WHERE id=?", (service_id,))
        return self._send_json({"ok": True})

    # -- patients --------------------------------------------------------
    def _patient_row(self, conn, pid):
        return conn.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()

    def _api_patients(self, qs):
        q = (qs.get("q") or [""])[0].strip().lower()
        with get_db() as conn:
            ids = self._scoped_patient_ids(conn)
            if ids is not None and not ids:
                return self._send_json({"patients": []})
            cond, params = [], []
            if ids is not None:
                cond.append("id IN (%s)" % ",".join("?" for _ in ids))
                params += list(ids)
            if q:
                cond.append("(lower(name) LIKE ? OR phone LIKE ?)")
                params += [f"%{q}%", f"%{q}%"]
            sql = "SELECT * FROM patients"
            if cond:
                sql += " WHERE " + " AND ".join(cond)
            rows = conn.execute(sql + " ORDER BY name", params).fetchall()
        return self._send_json({"patients": [self._patient_out(r) for r in rows]})

    def _clinical_fields_denied(self, data):
        if self._can("clinical"):
            return False
        return any(f in data for f in CLINICAL_PATIENT_FIELDS)

    def _api_add_patient(self):
        if self._deny("schedule"):
            return
        data = self._read_json()
        name = (data.get("name") or "").strip()
        if not name:
            return self._error("الاسم مطلوب")
        if self._clinical_fields_denied(data):
            return self._error("لا تملك صلاحية إدخال بيانات طبية", 403)
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO patients(name, phone, dob, gender, notes, allergies,"
                " chronic, med_notes, created_by) VALUES(?,?,?,?,?,?,?,?,?)",
                (name,
                 re.sub(r"[^\d+]", "", data.get("phone") or ""),
                 (data.get("dob") or "").strip(),
                 (data.get("gender") or "").strip(),
                 (data.get("notes") or "").strip(),
                 (data.get("allergies") or "").strip(),
                 (data.get("chronic") or "").strip(),
                 (data.get("med_notes") or "").strip(),
                 self._uid()),
            )
            row = self._patient_row(conn, cur.lastrowid)
        return self._send_json({"patient": self._patient_out(row)}, 201)

    def _api_update_patient(self, pid):
        if self._deny("schedule"):
            return
        data = self._read_json()
        fields = ("name", "phone", "dob", "gender", "notes",
                  "allergies", "chronic", "med_notes")
        if self._clinical_fields_denied(data):
            return self._error("لا تملك صلاحية تعديل البيانات الطبية", 403)
        with get_db() as conn:
            if not self._patient_row(conn, pid):
                return self._error("المريض غير موجود", 404)
            if not self._may_open_patient(conn, pid):
                return self._error("لا تملك صلاحية تعديل ملف هذا المريض", 403)
            updates = {}
            for f in fields:
                if f in data:
                    v = data[f]
                    updates[f] = v.strip() if isinstance(v, str) else v
            if not updates.get("name"):
                return self._error("الاسم مطلوب")
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE patients SET {sets} WHERE id=?",
                         (*updates.values(), pid))
            row = self._patient_row(conn, pid)
        return self._send_json({"patient": self._patient_out(row)})

    def _api_patient_detail(self, pid):
        with get_db() as conn:
            pat = self._patient_row(conn, pid)
            if not pat:
                return self._error("المريض غير موجود", 404)
            if not self._may_open_patient(conn, pid):
                return self._error("لا تملك صلاحية فتح ملف هذا المريض", 403)
            past = conn.execute(
                """
                SELECT a.*, d.name AS doctor_name
                FROM appointments a LEFT JOIN doctors d ON d.id = a.doctor_id
                WHERE a.patient_id=? AND a.status IN ('completed','no_show')
                ORDER BY a.date DESC, a.time DESC LIMIT 40
                """, (pid,)).fetchall()
            upcoming = conn.execute(
                """
                SELECT a.*, d.name AS doctor_name
                FROM appointments a LEFT JOIN doctors d ON d.id = a.doctor_id
                WHERE a.patient_id=? AND a.status IN ('scheduled','arrived','waiting','with_doctor')
                ORDER BY a.date, a.time LIMIT 40
                """, (pid,)).fetchall()
            presc = conn.execute(
                """
                SELECT p.*, d.name AS doctor_name FROM prescriptions p
                LEFT JOIN doctors d ON d.id = p.doctor_id
                WHERE p.patient_id=? ORDER BY p.date DESC, p.id DESC LIMIT 40
                """, (pid,)).fetchall()
            money = conn.execute(
                "SELECT COALESCE(SUM(cost),0) c, COALESCE(SUM(paid),0) p"
                " FROM appointments WHERE patient_id=?", (pid,)).fetchone()
            files = conn.execute(
                "SELECT * FROM attachments WHERE patient_id=?"
                " ORDER BY date DESC, id DESC", (pid,)).fetchall()
            clinic = self._clinic_info(conn)
        clinical = self._can("clinical")
        return self._send_json({
            "patient": self._patient_out(pat),
            "past": [self._appt_out(r) for r in past],
            "upcoming": [self._appt_out(r) for r in upcoming],
            # the front desk has no business in the medical record: these come
            # back empty rather than filtered, so the UI has nothing to leak
            "prescriptions": [dict(r) for r in presc] if clinical else [],
            "attachments": [dict(r) for r in files] if clinical else [],
            "clinic": clinic,
            "totals": {"charged": money["c"], "paid": money["p"],
                       "due": round(money["c"] - money["p"], 2)},
        })

    # -- prescriptions ---------------------------------------------------
    def _api_prescriptions(self, pid):
        if self._deny("clinical"):
            return
        with get_db() as conn:
            if not self._may_open_patient(conn, pid):
                return self._error("لا تملك صلاحية فتح ملف هذا المريض", 403)
            rows = conn.execute(
                "SELECT p.*, d.name AS doctor_name FROM prescriptions p"
                " LEFT JOIN doctors d ON d.id = p.doctor_id"
                " WHERE p.patient_id=? ORDER BY p.date DESC, p.id DESC", (pid,)
            ).fetchall()
        return self._send_json({"prescriptions": [dict(r) for r in rows]})

    def _api_add_prescription(self, pid):
        if self._deny("clinical"):
            return
        data = self._read_json()
        items = (data.get("items") or "").strip()
        if not items:
            return self._error("أدخل الأدوية")
        with get_db() as conn:
            if not self._patient_row(conn, pid):
                return self._error("المريض غير موجود", 404)
            if not self._may_open_patient(conn, pid):
                return self._error("لا تملك صلاحية فتح ملف هذا المريض", 403)
            # a scoped doctor signs their own prescriptions, never a colleague's
            scoped, doc = self._scope()
            cur = conn.execute(
                "INSERT INTO prescriptions(patient_id, appointment_id, doctor_id,"
                " date, items, notes) VALUES(?,?,?,?,?,?)",
                (pid, data.get("appointment_id"),
                 doc if scoped else (data.get("doctor_id") or None),
                 (data.get("date") or date.today().isoformat()),
                 items, (data.get("notes") or "").strip()),
            )
            row = conn.execute(
                "SELECT p.*, d.name AS doctor_name FROM prescriptions p"
                " LEFT JOIN doctors d ON d.id = p.doctor_id WHERE p.id=?",
                (cur.lastrowid,)).fetchone()
        return self._send_json({"prescription": dict(row)}, 201)

    def _api_delete_prescription(self, rid):
        if self._deny("clinical"):
            return
        with get_db() as conn:
            row = conn.execute("SELECT patient_id FROM prescriptions WHERE id=?",
                               (rid,)).fetchone()
            if row and not self._may_open_patient(conn, row["patient_id"]):
                return self._error("لا تملك صلاحية تعديل ملف هذا المريض", 403)
            conn.execute("DELETE FROM prescriptions WHERE id=?", (rid,))
        return self._send_json({"ok": True})

    # -- appointments ----------------------------------------------------
    _APPT_SELECT = """
        SELECT a.*, p.name AS patient_name, p.phone AS patient_phone,
               p.allergies AS patient_allergies,
               d.name AS doctor_name, d.specialty AS doctor_specialty
        FROM appointments a
        JOIN patients p ON p.id = a.patient_id
        LEFT JOIN doctors d ON d.id = a.doctor_id
    """

    def _api_appointments(self, qs):
        day = (qs.get("date") or [None])[0]
        frm = (qs.get("from") or [None])[0]
        to = (qs.get("to") or [None])[0]
        cond, params = [], []
        scoped, doc = self._scope()
        if scoped:
            # a doctor's board is their own list — `doctor_id = NULL` matches
            # nothing, so an unlinked doctor account sees an empty board
            cond.append("a.doctor_id = ?")
            params.append(doc)
        if day:
            cond.append("a.date = ?")
            params.append(day)
            order = " ORDER BY a.time"
        elif frm and to:
            cond.append("a.date >= ? AND a.date <= ?")
            params += [frm, to]
            order = " ORDER BY a.date, a.time"
        else:
            cond.append("a.date >= date('now','localtime')")
            order = " ORDER BY a.date, a.time LIMIT 200"
        where = " WHERE " + " AND ".join(cond)
        with get_db() as conn:
            rows = conn.execute(self._APPT_SELECT + where + order, params).fetchall()
        return self._send_json({"appointments": [self._appt_out(r) for r in rows]})

    def _api_add_appointment(self):
        if self._deny("schedule"):
            return
        data = self._read_json()
        err = self._validate_appt(data)
        if err:
            return self._error(err)
        day, start = data["date"], to_minutes(data["time"])
        dur = int(data.get("duration_min") or 30)
        scoped, doc = self._scope()
        if scoped and self._doctor_write_guard(doc):
            return
        if scoped:
            doctor_id = doc  # a doctor books into their own column, always
        else:
            doctor_id = data.get("doctor_id")
            doctor_id = int(doctor_id) if doctor_id else None
        service = (data.get("service") or "").strip()
        status = data.get("status") or "scheduled"
        cost = float(data.get("cost") or 0)

        patient_id = data.get("patient_id")
        if not patient_id:
            p = data.get("patient") or {}
            pname = (p.get("name") or "").strip()
            if not pname:
                return self._error("اختر مريضاً أو أدخل اسم مريض جديد")
            with get_db() as conn:
                cur = conn.execute(
                    "INSERT INTO patients(name, phone, created_by) VALUES(?,?,?)",
                    (pname, re.sub(r"[^\d+]", "", p.get("phone") or ""),
                     self._uid()))
                patient_id = cur.lastrowid

        with get_db() as conn:
            conflict = find_conflict(conn, doctor_id, day, start, dur)
            if conflict:
                other = conn.execute("SELECT name FROM patients WHERE id=?",
                                     (conflict["patient_id"],)).fetchone()
                pname = other["name"] if other else "مريض آخر"
                return self._error(
                    f"تعارض في الموعد: {pname} محجوز عند نفس الطبيب"
                    f" في تمام {conflict['time']}.")
            cur = conn.execute(
                "INSERT INTO appointments(patient_id, doctor_id, date, time,"
                " duration_min, service, status, notes, cost) VALUES(?,?,?,?,?,?,?,?,?)",
                (patient_id, doctor_id, day, data["time"], dur, service, status,
                 (data.get("notes") or "").strip(), cost))
            row = conn.execute(self._APPT_SELECT + " WHERE a.id=?",
                               (cur.lastrowid,)).fetchone()
        return self._send_json({"appointment": self._appt_out(row)}, 201)

    def _validate_appt(self, data):
        day = (data.get("date") or "").strip()
        t = (data.get("time") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            return "التاريخ غير صحيح"
        if not re.match(r"^\d{2}:\d{2}$", t):
            return "الوقت غير صحيح"
        if (data.get("status") or "scheduled") not in ALLOWED_STATUSES:
            return "حالة غير معروفة"
        return None

    _APPT_FIELDS = ("service", "notes", "diagnosis", "treatment", "tooth",
                    "checkin_at", "checkout_at")

    def _api_update_appointment(self, appt_id):
        if self._deny("schedule"):
            return
        data = self._read_json()
        # the visit screen writes two different records: what the doctor finds
        # (clinical) and what the desk collects (money). Each role writes its own.
        if not self._can("clinical") and any(f in data for f in CLINICAL_APPT_FIELDS):
            return self._error("لا تملك صلاحية تعديل السجل الطبي", 403)
        if not self._can("money_write") and any(f in data for f in ("cost", "paid")):
            return self._error("لا تملك صلاحية تعديل المبالغ", 403)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM appointments WHERE id=?",
                               (appt_id,)).fetchone()
            if not row:
                return self._error("الموعد غير موجود", 404)
            scoped, doc = self._scope()
            if scoped and row["doctor_id"] != doc:
                return self._error("لا تملك صلاحية تعديل موعد طبيب آخر", 403)

            updates = {}
            if "status" in data:
                if data["status"] not in ALLOWED_STATUSES:
                    return self._error("حالة غير معروفة")
                updates["status"] = data["status"]
            for f in self._APPT_FIELDS:
                if f in data:
                    updates[f] = (data[f] or "").strip() if isinstance(data[f], str) else data[f]
            for f in ("cost", "paid"):
                if f in data:
                    try:
                        updates[f] = float(data[f] or 0)
                    except (TypeError, ValueError):
                        return self._error("قيمة رقمية غير صحيحة")

            resched = any(k in data for k in ("date", "time", "doctor_id", "duration_min"))
            if resched:
                new_day = str(data.get("date") or row["date"])
                new_time = str(data.get("time") or row["time"])
                new_dur = int(data.get("duration_min") or row["duration_min"])
                if scoped:
                    new_doc = doc  # a doctor never moves a visit to a colleague
                else:
                    new_doc = data.get("doctor_id")
                    new_doc = int(new_doc) if new_doc else row["doctor_id"]
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", new_day):
                    return self._error("التاريخ غير صحيح")
                if not re.match(r"^\d{2}:\d{2}$", new_time):
                    return self._error("الوقت غير صحيح")
                conflict = find_conflict(conn, new_doc, new_day,
                                         to_minutes(new_time), new_dur,
                                         exclude_id=appt_id)
                if conflict:
                    other = conn.execute("SELECT name FROM patients WHERE id=?",
                                         (conflict["patient_id"],)).fetchone()
                    pname = other["name"] if other else "مريض آخر"
                    return self._error(
                        f"تعارض في الموعد: {pname} محجوز عند نفس الطبيب"
                        f" في تمام {conflict['time']}.")
                updates.update({"date": new_day, "time": new_time,
                                "duration_min": new_dur, "doctor_id": new_doc})

            if updates:
                sets = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE appointments SET {sets} WHERE id=?",
                             (*updates.values(), appt_id))
            row = conn.execute(self._APPT_SELECT + " WHERE a.id=?",
                               (appt_id,)).fetchone()
        return self._send_json({"appointment": self._appt_out(row)})

    # -- attachments (X-rays and other files) ----------------------------
    def _attachment_row(self, conn, aid):
        return conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()

    def _api_upload_attachment(self, pid):
        if self._deny("clinical"):
            return
        qs = parse_qs(urlparse(self.path).query)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return self._error("الملف فارغ")
        if length > MAX_UPLOAD:
            return self._error("حجم الملف كبير — الحد 20 ميغابايت")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and ctype not in ALLOWED_IMAGE_TYPES:
            return self._error("نوع الملف غير مدعوم — صور أو PDF فقط")
        data = self.rfile.read(length)
        with get_db() as conn:
            if not self._patient_row(conn, pid):
                return self._error("المريض غير موجود", 404)
            if not self._may_open_patient(conn, pid):
                return self._error("لا تملك صلاحية تعديل ملف هذا المريض", 403)
            key = storage.make_key(pid, (qs.get("name") or [""])[0])
            try:
                storage.save(key, data, ctype or "application/octet-stream")
            except Exception as exc:
                return self._error(f"تعذّر تخزين الملف: {exc}", 500)
            cur = conn.execute(
                "INSERT INTO attachments(patient_id, appointment_id, kind, title,"
                " note, date, filename, mime, size, storage_key)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (pid,
                 int((qs.get("appointment_id") or [0])[0]) or None,
                 (qs.get("kind") or ["xray"])[0],
                 (qs.get("title") or [""])[0][:200],
                 (qs.get("note") or [""])[0][:500],
                 (qs.get("date") or [date.today().isoformat()])[0],
                 (qs.get("name") or [""])[0][:200],
                 ctype or "application/octet-stream",
                 len(data), key),
            )
            row = self._attachment_row(conn, cur.lastrowid)
        return self._send_json({"attachment": dict(row)}, 201)

    def _api_attachment_file(self, aid):
        if self._deny("clinical"):
            return
        with get_db() as conn:
            row = self._attachment_row(conn, aid)
            if row and not self._may_open_patient(conn, row["patient_id"]):
                return self._error("لا تملك صلاحية فتح ملف هذا المريض", 403)
        if not row:
            return self._not_found()
        data = storage.load(row["storage_key"])
        if data is None:
            return self._error("الملف غير موجود في المخزن", 404)
        name = row["filename"] or f"file-{aid}"
        body_type = (row["mime"] or "application/octet-stream").encode("ascii", "ignore").decode()
        self.send_response(200)
        self.send_header("Content-Type", body_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        # inline so images open in the browser; the name is RFC5987-encoded (UTF-8)
        self.send_header(
            "Content-Disposition",
            "inline; filename*=UTF-8''" + quote(name))
        self.end_headers()
        self.wfile.write(data)

    def _api_delete_attachment(self, aid):
        if self._deny("clinical"):
            return
        with get_db() as conn:
            row = self._attachment_row(conn, aid)
            if not row:
                return self._error("المرفق غير موجود", 404)
            if not self._may_open_patient(conn, row["patient_id"]):
                return self._error("لا تملك صلاحية تعديل ملف هذا المريض", 403)
            storage.delete(row["storage_key"])
            conn.execute("DELETE FROM attachments WHERE id=?", (aid,))
        return self._send_json({"ok": True})

    # -- exports ---------------------------------------------------------
    def _api_export_csv(self, what, qs):
        # the exports carry the clinical record, so they stay with the owner
        if self._deny("settings"):
            return
        frm = (qs.get("from") or [""])[0]
        to = (qs.get("to") or [""])[0]
        buf = io.StringIO()
        w = csv.writer(buf)
        with get_db() as conn:
            if what == "appointments":
                sql = (self._APPT_SELECT +
                       " WHERE a.date >= ? AND a.date <= ? ORDER BY a.date, a.time")
                rows = conn.execute(sql, (frm or "0000-01-01", to or "9999-12-31")).fetchall()
                w.writerow(["التاريخ", "الوقت", "المريض", "الجوال", "الطبيب",
                            "الخدمة", "الحالة", "التشخيص", "العلاج", "السن",
                            "الكلفة", "المدفوع", "الباقي", "ملاحظات"])
                for r in rows:
                    w.writerow([
                        r["date"], r["time"], r["patient_name"], r["patient_phone"],
                        r["doctor_name"] or "", r["service"] or "",
                        dict((s["key"], s["ar"]) for s in STATUSES_AR).get(r["status"], r["status"]),
                        r["diagnosis"] or "", r["treatment"] or "", r["tooth"] or "",
                        r["cost"], r["paid"], round((r["cost"] or 0) - (r["paid"] or 0), 2),
                        r["notes"] or "",
                    ])
            else:
                rows = conn.execute(
                    "SELECT p.*, (SELECT COUNT(*) FROM appointments a WHERE a.patient_id=p.id)"
                    " visits, (SELECT COALESCE(SUM(cost),0) FROM appointments a WHERE a.patient_id=p.id) charged,"
                    " (SELECT COALESCE(SUM(paid),0) FROM appointments a WHERE a.patient_id=p.id) paid"
                    " FROM patients p ORDER BY p.name").fetchall()
                w.writerow(["الاسم", "الجوال", "تاريخ الميلاد", "الجنس", "حساسية",
                            "أمراض مزمنة", "أدوية", "ملاحظات", "عدد الزيارات",
                            "إجمالي المطلوب", "إجمالي المدفوع", "الباقي", "تاريخ التسجيل"])
                for r in rows:
                    w.writerow([r["name"], r["phone"], r["dob"], r["gender"],
                                r["allergies"], r["chronic"], r["med_notes"],
                                r["notes"], r["visits"], r["charged"], r["paid"],
                                round((r["charged"] or 0) - (r["paid"] or 0), 2),
                                r["created_at"]])
        # BOM so Excel opens Arabic as UTF-8 instead of mojibake
        blob = ("﻿" + buf.getvalue()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{what}-{date.today().isoformat()}.csv"')
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    # -- clinic identity / restore --------------------------------------
    def _clinic_info(self, conn):
        return {
            "name": meta_get(conn, "clinic_name") or CLINIC_NAME,
            "phone": meta_get(conn, "clinic_phone") or "",
            "address": meta_get(conn, "clinic_address") or "",
            "footer": meta_get(conn, "clinic_footer") or "",
        }

    def _api_clinic_info(self):
        if self._deny("settings"):
            return
        data = self._read_json()
        with get_db() as conn:
            for key, field in (("clinic_name", "name"), ("clinic_phone", "phone"),
                               ("clinic_address", "address"), ("clinic_footer", "footer")):
                if field in data:
                    meta_set(conn, key, str(data[field] or "").strip()[:300])
            info = self._clinic_info(conn)
        return self._send_json({"clinic": info})

    def _api_restore(self):
        """Restore a backup JSON produced by /api/backup (full replace)."""
        if self._deny("settings"):
            return
        data = self._read_json()
        tables = (data or {}).get("tables")
        if not isinstance(tables, dict) or "patients" not in tables:
            return self._error("ملف النسخة الاحتياطية غير صالح")
        if not data.get("confirm"):
            return self._error("التأكيد مطلوب")
        # `users` is deliberately NOT in this list: the backup carries it for
        # the record, but who may sign in — like the PIN — is installation
        # state, and an old backup must never hand the doors to old staff.
        order = ("patients", "doctors", "services", "appointments",
                 "prescriptions", "attachments", "app_meta")
        with get_db() as conn:
            for t in ("appointments", "prescriptions", "attachments"):
                conn.execute(f"DELETE FROM {t}")
            for t in ("patients", "doctors", "services"):
                conn.execute(f"DELETE FROM {t}")
            # app_meta holds singletons (pin, clinic identity): replace in place.
            # The PIN and the subscription keys are installation state and stay
            # put: an old backup must not be able to reopen, or re-date, either.
            keep = ("pin",) + SUB_KEYS
            conn.execute(
                "DELETE FROM app_meta WHERE key NOT IN (%s)"
                % ",".join("?" for _ in keep), keep)
            for t in order:
                rows = tables.get(t) or []
                for row in rows:
                    if t == "app_meta" and row.get("key") in keep:
                        continue  # never let an old backup reset install state
                    cols = [k for k in row.keys()]
                    marks = ",".join("?" for _ in cols)
                    verb = "INSERT OR REPLACE" if t == "app_meta" else "INSERT"
                    conn.execute(
                        f"{verb} INTO {t}({','.join(cols)}) VALUES({marks})",
                        tuple(row[c] for c in cols))
            # a backup taken before schema v9 carries PINs in the clear — hash
            # them before they are readable again
            migrate_pins(conn)
            meta_set(conn, "initialized", "1")
        return self._send_json({"ok": True, "tables": {k: len(v or []) for k, v in tables.items()}})

    # -- user accounts ---------------------------------------------------
    def _user_row_out(self, row):
        d = dict(row)
        d.pop("pin", None)  # a PIN is a credential: it never leaves the server
        d["role_ar"] = ROLE_LABELS.get(d.get("role"), d.get("role"))
        return d

    def _user_select(self, conn, user_id):
        return conn.execute(
            "SELECT u.*, d.name AS doctor_name, d.specialty AS doctor_specialty"
            " FROM users u LEFT JOIN doctors d ON d.id=u.doctor_id WHERE u.id=?",
            (user_id,)).fetchone()

    def _api_users(self):
        if self._deny("settings"):
            return
        with get_db() as conn:
            rows = conn.execute(
                "SELECT u.*, d.name AS doctor_name, d.specialty AS doctor_specialty"
                " FROM users u LEFT JOIN doctors d ON d.id=u.doctor_id"
                " ORDER BY u.id").fetchall()
        return self._send_json({
            "users": [self._user_row_out(r) for r in rows],
            "roles": [{"key": k, "ar": v} for k, v in ROLE_LABELS.items()],
        })

    def _api_save_user(self, user_id=None):
        if self._deny("settings"):
            return
        data = self._read_json()
        with get_db() as conn:
            row = None
            if user_id:
                row = self._user_select(conn, user_id)
                if not row:
                    return self._error("المستخدم غير موجود", 404)
            name = (data.get("name") or (row["name"] if row else "")).strip()
            if not name:
                return self._error("الاسم مطلوب")
            role = (data.get("role") or (row["role"] if row else ROLE_RECEPTION)).strip()
            if role not in ROLE_LABELS:
                return self._error("صلاحية غير معروفة")
            pin = str(data.get("pin") or "").strip()
            if pin and len(pin) < 4:
                return self._error("الرمز قصير — 4 خانات على الأقل")
            if not row and not pin:
                return self._error("الرمز مطلوب")
            if pin:
                clash = self._pin_clash(conn, pin, user_id)
                if clash:
                    return self._error(
                        f"هذا الرمز مستخدم لحساب {clash['name']} — اختر غيره")
            # a doctor account is linked to a doctor row; that link is what
            # decides whose appointments the doctor sees as "mine"
            doctor_id = data.get("doctor_id")
            if doctor_id in (None, ""):
                doctor_id = row["doctor_id"] if row else None
            else:
                doctor_id = int(doctor_id)
            if role != ROLE_DOCTOR:
                doctor_id = None
            if data.get("phone") is None:
                phone = row["phone"] if row else ""
            else:
                phone = str(data.get("phone") or "").strip()
            if data.get("active") is None:
                active = row["active"] if row else 1
            else:
                active = 1 if data["active"] else 0
            # hashed once and used for both the account and the master PIN, so
            # the two doors stay the same door
            pin_hash = hash_pin(pin) if pin else None
            if row:
                conn.execute(
                    "UPDATE users SET name=?, role=?, doctor_id=?, phone=?, active=?"
                    " WHERE id=?",
                    (name, role, doctor_id, phone, active, user_id))
                if pin_hash:
                    conn.execute("UPDATE users SET pin=? WHERE id=?",
                                 (pin_hash, user_id))
            else:
                cur = conn.execute(
                    "INSERT INTO users(name, pin, role, doctor_id, phone, active)"
                    " VALUES(?,?,?,?,?,?)",
                    (name, pin_hash, role, doctor_id, phone, active))
                user_id = cur.lastrowid
            # the administrator's PIN is also the master PIN used at login
            if role == ROLE_ADMIN and pin_hash:
                meta_set(conn, "pin", pin_hash)
            saved = self._user_select(conn, user_id)
        return self._send_json({"user": self._user_row_out(saved)})

    def _api_delete_user(self, user_id):
        if self._deny("settings"):
            return
        me = self._session() or {}
        with get_db() as conn:
            row = self._user_select(conn, user_id)
            if not row:
                return self._error("المستخدم غير موجود", 404)
            if me.get("uid") == user_id:
                return self._error("لا يمكنك حذف حسابك الحالي")
            if row["role"] == ROLE_ADMIN and row["active"]:
                n = conn.execute(
                    "SELECT COUNT(*) c FROM users WHERE role=? AND active=1",
                    (ROLE_ADMIN,)).fetchone()["c"]
                if n <= 1:
                    return self._error("لا يمكن حذف آخر مدير")
            conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        return self._send_json({"ok": True})

    # -- stats / settings ------------------------------------------------
    def _api_stats(self, qs):
        if self._deny("money"):
            return
        day = (qs.get("date") or [date.today().isoformat()])[0]
        # the figures a doctor sees are the figures of the board they see:
        # their own day, their own patients. The manager and the desk keep
        # the whole-clinic totals.
        scoped, doc = self._scope()
        own = " AND doctor_id = ?" if scoped else ""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) n, COALESCE(SUM(cost),0) c,"
                " COALESCE(SUM(paid),0) p FROM appointments WHERE date=?" + own +
                " GROUP BY status", (day, doc) if scoped else (day,)).fetchall()
            patients = self._scoped_patient_ids(conn)
            if patients is None:
                patients = conn.execute(
                    "SELECT COUNT(*) n FROM patients").fetchone()["n"]
            else:
                patients = len(patients)
            due = conn.execute(
                "SELECT COALESCE(SUM(cost-paid),0) d FROM appointments"
                " WHERE cost > paid AND status!='cancelled'" + own,
                (doc,) if scoped else ()).fetchone()["d"]
        by_status = {r["status"]: r["n"] for r in rows}
        charged = sum(r["c"] for r in rows)
        paid = sum(r["p"] for r in rows)
        return self._send_json({
            "date": day,
            "total": sum(by_status.values()),
            "by_status": by_status,
            "patients": patients,
            "revenue": {"charged": round(charged, 2), "paid": round(paid, 2),
                        "outstanding_today": round(charged - paid, 2),
                        "unpaid_all_time": round(due, 2)},
        })

    def _api_change_pin(self):
        """Change the PIN of the account that is signed in. The administrator's
        PIN doubles as the master PIN, so app_meta is kept in step with it."""
        s = self._session() or {}
        data = self._read_json()
        new = str(data.get("new") or "").strip()
        if len(new) < 4:
            return self._error("الرمز الجديد قصير — 4 خانات على الأقل")
        with get_db() as conn:
            row = None
            if s.get("uid"):
                row = conn.execute("SELECT * FROM users WHERE id=?",
                                   (s["uid"],)).fetchone()
                if not row:
                    return self._error("المستخدم غير موجود", 404)
                current = row["pin"]
            else:
                current = meta_get(conn, "pin")
            if not pin_matches(str(data.get("old") or ""), current):
                return self._error("الرمز الحالي غير صحيح", 401)
            clash = self._pin_clash(conn, new, s.get("uid"))
            if clash:
                return self._error(f"هذا الرمز مستخدم لحساب {clash['name']} — اختر غيره")
            new_hash = hash_pin(new)
            if row:
                conn.execute("UPDATE users SET pin=? WHERE id=?",
                             (new_hash, row["id"]))
            if (s.get("role") or ROLE_ADMIN) == ROLE_ADMIN:
                meta_set(conn, "pin", new_hash)
        return self._send_json({"ok": True})

    # starter catalogue for a real clinic — names only, prices the owner sets
    STARTER_SERVICES = [
        ("كشف", 30), ("كشف + أشعة", 45), ("تنظيف أسنان", 45), ("حشو ضرس", 60),
        ("علاج عصب", 90), ("خلع ضرس", 60), ("تقويم - متابعة", 30),
        ("تبييض الأسنان", 60), ("تركيب / جسر", 90), ("استشارة زراعة", 60),
    ]

    def _api_start_real(self):
        """Wipe the sample data and switch the install to real use."""
        if self._deny("settings"):
            return
        # The gate that makes the public signup safe to open. A clinic that
        # arrived through the public form shows sample data to whoever opens
        # it; it does not get to hold a real patient's record — which is what
        # this switch starts — until the owner has approved it.
        if tenants.status_of(self.tenant or {}) == tenants.STATUS_PENDING:
            return self._error(
                "عيادتك قيد المراجعة. يمكنك التجربة الآن ببيانات تجريبية، "
                "وبعد الموافقة تفتح «بدء بياناتي الحقيقية».", 403)
        with get_db() as conn:
            # remove the demo X-ray files from the storage backend as well
            for row in conn.execute("SELECT storage_key FROM attachments"):
                storage.delete(row["storage_key"])
            # doctors and services are demo content too: clear them, otherwise
            # every reseed would keep piling duplicates on top of the old ones
            for t in ("attachments", "appointments", "prescriptions",
                      "patients", "doctors", "services"):
                conn.execute(f"DELETE FROM {t}")
            # the sample staff goes with the sample data; the owner's own
            # administrator account (and its PIN) stays
            conn.execute("DELETE FROM users WHERE role != ?", (ROLE_ADMIN,))
            conn.execute(
                "INSERT INTO doctors(name, specialty) VALUES(?,?)",
                ("الطبيب", ""))
            for name, dur in self.STARTER_SERVICES:
                conn.execute(
                    "INSERT INTO services(name, duration_min, price) VALUES(?,?,0)",
                    (name, dur))
            meta_set(conn, "initialized", "1")
            # The trial clock starts at install, which may have been a while
            # ago — switching to real data grants ONE fresh trial (a clinic
            # that signs up a month after the demo deserves its 14 days). The
            # guard makes sure it cannot be replayed for free time.
            if (meta_get(conn, "sub_status") != "active"
                    and meta_get(conn, "sub_trial_reset") != "1"):
                meta_set(conn, "sub_status", "trial")
                meta_set(conn, "sub_until",
                         (date.today() + timedelta(days=TRIAL_DAYS)).isoformat())
                meta_set(conn, "sub_trial_reset", "1")
        return self._send_json({"ok": True})

    def _api_backup(self):
        if self._deny("settings"):
            return
        with get_db() as conn:
            tables = {}
            for t in ("patients", "doctors", "services", "appointments",
                      "prescriptions", "users", "app_meta"):
                tables[t] = [dict(r) for r in conn.execute(f"SELECT * FROM {t}")]
        blob = json.dumps(
            {"clinic": CLINIC_NAME, "exported_at": datetime.now().isoformat(),
             "tables": tables},
            ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="clinic-backup-{date.today().isoformat()}.json"')
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)


# --------------------------------------------------------------------------
def main():
    tenants.ensure_dirs()
    # Create or migrate every registered clinic at boot rather than on its
    # first visit: a schema problem then shows up here, in the log, while the
    # owner is watching — not in front of a patient at nine in the morning.
    registered = tenants.all_tenants()
    for t in registered:
        # A rejected signup has no database worth keeping warm — don't hand it
        # one at boot just because its record is still in the registry.
        if tenants.status_of(t) == tenants.STATUS_REJECTED:
            continue
        with tenants.use(t):
            init_db()
    # Deliberately no database is made here for the "no clinic registered"
    # case: on a hosted server that file would be a stray clinic nobody asked
    # for, sitting in the program folder with the factory PIN on it. A local
    # single-clinic copy has no registry either, so the two are told apart by
    # the request, not at boot — see ensure_local_db().
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    srv = ThreadingHTTPServer((host, port), Handler)
    n = len(tenants.all_tenants())
    print(f"عيادتي running at http://{host}:{port} — "
          f"root {tenants.ROOT_DOMAIN}, {n} clinic(s)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
