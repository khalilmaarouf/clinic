# -*- coding: utf-8 -*-
"""
تعدّد العيادات — عيادة واحدة لكل نطاق فرعي.

    <slug>.khalilclinic.dpdns.org   →  data/<slug>/clinic.db + data/<slug>/media/
    admin.khalilclinic.dpdns.org    →  لوحة المالك (لا بيانات عيادات فيها)
    khalilclinic.dpdns.org          →  صفحة التعريف

## لماذا قاعدة بيانات لكل عيادة، لا عمود `tenant_id`

العزل هنا **فيزيائي لا منطقي**. مع قاعدة لكل عيادة، لا يستطيع استعلام نسي
شرط العزل أن يُرجع سجلات عيادة أخرى — لأنه لا يرى ملفها أصلاً. مع العمود
المشترك، كل استعلام في المشروع يصبح نقطة تسريب محتملة، وواحد منسيّ يكفي
لكشف سجلات مرضى. وزيادة: نسخة كل عيادة الاحتياطية ملف واحد يُنسخ وحده،
واستعادة عيادة لا تمسّ غيرها، ونقل عيادة إلى سيرفر آخر نسخ مجلد.

## الوضع المحلي يبقى يعمل

نسخة تُشغَّل بلا نطاق (localhost، عنوان IP، نفق سريع) لا تمرّ من هنا إطلاقاً:
تعمل بقاعدة واحدة بجوار الكود كما كانت، فيظل `build_client.py` صالحاً لمن
يبيع نسخة محلية.
"""
import contextvars
import json
import os
import re
import sqlite3

BASE = os.path.dirname(os.path.abspath(__file__))

# كل ما يخصّ العيادات يعيش تحت data/ — مجلد واحد يُنسخ للنسخ الاحتياطي
DATA_DIR = os.environ.get("CLINIC_DATA") or os.path.join(BASE, "data")
REGISTRY = os.path.join(DATA_DIR, "tenants.json")

ROOT_DOMAIN = os.environ.get("CLINIC_ROOT_DOMAIN", "khalilclinic.dpdns.org")
ROOT_DOMAIN = ROOT_DOMAIN.strip().lower().strip(".")

ADMIN_SLUG = "admin"
ADMIN_HOST = f"{ADMIN_SLUG}.{ROOT_DOMAIN}"

# أسماء لا يجوز أن تصير عيادة — إما لأنها مستخدمة أو لأنها تُربك المستخدم
RESERVED = {"admin", "www", "api", "app", "static", "cdn", "mail", "smtp",
            "test", "demo", "staging", "dev", "assets", "docs", "help",
            "support", "billing", "status"}

# حروف لاتينية صغيرة وأرقام وشرطة: تُنسخ يدوياً في متصفح، فتجنّب كل ما يُلبِس
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")

# العيادة المرتبطة بالطلب الحالي. ContextVar لا ThreadLocal: كل طلب يعمل في
# خيطه، والقيمة تُضبط في أول الطلب فلا تتسرّب بين الطلبات المتوازية.
_current = contextvars.ContextVar("clinic_tenant", default=None)


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------
def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)


_cache = {"stamp": None, "data": {}}


def load():
    """The registry as {slug: record}. A missing or broken file reads as {}.

    Read on every request — the Host header decides which database a request
    may touch — so the parsed file is kept until it changes on disk. The stamp
    is mtime in nanoseconds *and* size: the owner console rewrites this file
    while the server is running, and a stale cache would hide a new clinic.
    """
    try:
        st = os.stat(REGISTRY)
    except OSError:
        _cache["stamp"], _cache["data"] = None, {}
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    if _cache["stamp"] == stamp:
        return _cache["data"]
    try:
        with open(REGISTRY, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    parsed = {k: v for k, v in data.items() if isinstance(v, dict)}
    _cache["stamp"], _cache["data"] = stamp, parsed
    return parsed


def registered():
    """True when this install is a hosted server with clinics on it.

    The difference matters: such a server must serve *only* registered
    clinics, never fall back to a default database for an unknown host.
    """
    return bool(load())


def save(reg):
    """Write the registry atomically — a torn file would hide every clinic."""
    ensure_dirs()
    tmp = REGISTRY + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(reg, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, REGISTRY)


def clinic_dir(slug):
    return os.path.join(DATA_DIR, slug)


def db_path_for(slug):
    return os.path.join(clinic_dir(slug), "clinic.db")


def media_dir_for(slug):
    return os.path.join(clinic_dir(slug), "media")


def get(slug):
    """The full record of one clinic, with its paths resolved, or None."""
    if not slug:
        return None
    rec = load().get(slug)
    if not rec:
        return None
    return {**rec, "slug": slug,
            "db": db_path_for(slug), "media": media_dir_for(slug)}


def all_tenants():
    reg = load()
    return [{**reg[s], "slug": s,
             "db": db_path_for(s), "media": media_dir_for(s)}
            for s in sorted(reg)]


def valid_slug(slug):
    """(ok, reason). Says why, because the owner types this by hand."""
    s = (slug or "").strip().lower()
    if not s:
        return False, "المعرّف فارغ"
    if s in RESERVED:
        return False, f"«{s}» محجوز للنظام — اختر غيره"
    if not SLUG_RE.match(s):
        return False, ("المعرّف بحروف لاتينية صغيرة وأرقام وشرطة فقط، "
                       "من حرفين إلى 31، ويبدأ بحرف أو رقم")
    return True, ""


# A clinic created by the owner is live at once. One created by a stranger
# through the public form lands in PENDING: it runs, but on sample data only —
# it cannot hold a real patient's record until the owner approves it. That is
# what keeps the domain closed to the public while the signup page stays open.
STATUS_ACTIVE = "active"
STATUS_PENDING = "pending"
STATUS_REJECTED = "rejected"


def status_of(rec):
    """A record's status. Absent means active, so registries written before
    this field existed keep working unchanged."""
    return (rec or {}).get("status") or STATUS_ACTIVE


def create(slug, name, trial_days, note="", phone="", status=STATUS_ACTIVE,
           contact=None, requested_at=""):
    """Register a new clinic and lay out its folder. The database itself is
    created by the server on first use — this module owns no schema."""
    slug = (slug or "").strip().lower()
    ok, why = valid_slug(slug)
    if not ok:
        return None, why
    reg = load()
    if slug in reg:
        return None, f"المعرّف «{slug}» مستخدم بالفعل"
    rec = {
        "name": (name or slug).strip(),
        "created": _today(),
        "trial_days": int(trial_days),
        "note": (note or "").strip(),
        "phone": (phone or "").strip(),
        "status": status,
    }
    if contact:
        rec["contact"] = contact
    if requested_at:
        rec["requested_at"] = requested_at
    reg[slug] = rec
    os.makedirs(media_dir_for(slug), exist_ok=True)
    save(reg)
    return get(slug), ""


def set_status(slug, status, **fields):
    """Move a clinic between states. Returns the record, or None."""
    reg = load()
    if slug not in reg:
        return None
    reg[slug]["status"] = status
    for k, v in fields.items():
        if v is not None:
            reg[slug][k] = v
    save(reg)
    return get(slug)


def pending():
    """Clinics waiting for the owner's approval, oldest first."""
    return [t for t in all_tenants() if status_of(t) == STATUS_PENDING]


def update(slug, **fields):
    reg = load()
    if slug not in reg:
        return None
    reg[slug].update({k: v for k, v in fields.items() if v is not None})
    save(reg)
    return get(slug)


def clinic_url(slug):
    return f"https://{slug}.{ROOT_DOMAIN}"


def admin_url():
    return f"https://{ADMIN_HOST}"


def _today():
    from datetime import date
    return date.today().isoformat()


# --------------------------------------------------------------------------
# request → clinic
# --------------------------------------------------------------------------
def host_only(value):
    """The hostname out of a Host header, without the port and in lower case."""
    h = (value or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):                      # [::1]:8000
        return h[1:h.find("]")] if "]" in h else h
    return h.split(":")[0].rstrip(".")


def classify(host):
    """(kind, value) for a Host header.

    kind is one of:
      "tenant"  — value is the clinic record
      "unknown" — value is the subdomain asked for; no such clinic
      "admin"   — the owner console
      "landing" — the root domain
      "local"   — anything else: the single-clinic install (no tenancy)
    """
    h = host_only(host)
    if not h:
        return "local", None
    if h == ADMIN_HOST:
        return "admin", None
    if h == ROOT_DOMAIN:
        return "landing", None
    if h.endswith("." + ROOT_DOMAIN):
        slug = h[: -(len(ROOT_DOMAIN) + 1)]
        if "." in slug:                        # a.b.root — not a clinic name
            return "unknown", slug
        t = get(slug)
        # A rejected clinic is not a clinic: its link must 404 exactly like a
        # slug nobody ever took, so the owner's decision cannot be undone by
        # the visitor simply reloading.
        if t and status_of(t) == STATUS_REJECTED:
            return "unknown", slug
        return ("tenant", t) if t else ("unknown", slug)
    t = default_tenant()
    if t:
        return "tenant", t
    return "local", None


def default_tenant():
    """The clinic a tenant-less request belongs to, if one is configured.

    Lets the owner keep testing on localhost against a specific clinic without
    a DNS round trip. Unset means: the plain single-clinic install.
    """
    slug = (os.environ.get("CLINIC_DEFAULT_TENANT") or "").strip().lower()
    return get(slug) if slug else None


# --------------------------------------------------------------------------
# the current request's clinic
# --------------------------------------------------------------------------
def set_current(tenant):
    return _current.set(tenant)


def reset(token):
    _current.reset(token)


def current():
    return _current.get()


class use:
    """Run a block as one specific clinic (used by the owner console).

        with tenants.use(tenants.get("smile")):
            init_db()
    """

    def __init__(self, tenant):
        self.tenant = tenant

    def __enter__(self):
        self.token = set_current(self.tenant)
        return self.tenant

    def __exit__(self, *exc):
        reset(self.token)
        return False


def active():
    """The clinic of this request, honouring CLINIC_DEFAULT_TENANT."""
    return _current.get() or default_tenant()


def current_db():
    """Database path for this request, or the legacy single-clinic one.

    None means "the install owns one database next to the code" — the server
    falls back to its own CLINIC_DB / clinic.db for that.
    """
    t = active()
    return t["db"] if t else None


def current_media():
    t = active()
    return t["media"] if t else None


def key_prefix():
    """Prefix for object keys, so a shared cloud bucket keeps clinics apart."""
    t = active()
    return f"{t['slug']}/" if t else ""


def db_size(slug):
    path = db_path_for(slug)
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def dir_size(slug):
    total = 0
    for root, _dirs, files in os.walk(clinic_dir(slug)):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def count_rows(slug, table):
    """Row count in one clinic's database; 0 when it has none yet."""
    path = db_path_for(slug)
    if not os.path.isfile(path):
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def backup_dir():
    """Where periodic copies of clinic databases go (see bin/backup-clinics.sh)."""
    return os.path.join(DATA_DIR, "_backups")
