#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بناء نسخة العميل — للمالك وحده.

    python3 build_client.py [اسم-الملف.zip]

يجمع ملفات التشغيل فقط، ويستثني عن قصد كل ما يمنح العميل قدرة على إصدار
أكواد التفعيل لنفسه أو ما يحمل بيانات عيادة أخرى:

    license-private.key   مفتاح التوقيع — من يحمله يولّد أكواداً لكل النسخ
    issue_license.py      أداة الإصدار — تعمل بالمفتاح الخاص وحده
    clinic.db             قاعدة بيانات — لكل عيادة قاعدتها ومعرّف نسختها
    build_client.py       هذا الملف — لا معنى له عند العميل
    __pycache__/ media/   مخلّفات تشغيل لا تُشحن

ما يبقى فيها هو ما تحتاجه العيادة لتشغيل النظام: server.py و storage.py
و licensing.py (وفيه المفتاح العام للتحقق فقط) والواجهات والدليل وقاعدة
مجلد media/ الفارغة.

لا يُنشئ نسخة جديدة من الأكواد — يضغط الملفات كما هي على القرص، فأي تعديل
لم تحفظه لن يظهر في الملف.
"""
import os
import sys
import zipfile
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
EXCLUDE_FILES = {"license-private.key", "issue_license.py", "clinic.db",
                 "build_client.py", "adminctl.py",
                 # our own hosting wrapper: hard-coded to this machine's paths
                 # and meaningless (or misleading) on a clinic's computer
                 "tunnel.sh", "tunnel.log"}
# `data/` is the hosted server's own folder: on THIS machine it holds every
# clinic's database and every X-ray. A clinic's copy has no use for any of it,
# and shipping it would hand one clinic another's medical records.
EXCLUDE_DIRS = {"__pycache__", ".git", "media", "data"}
# مجلدات تُشحن فارغة: العيادة تحتاجها موجودة ليرفع فيها صورها
KEEP_EMPTY = ("media",)


def main(argv):
    out = (argv[0] if argv else
           f"عيادتي-نسخة-العميل-{date.today().isoformat()}.zip")
    if not os.path.isabs(out):
        out = os.path.join(os.getcwd(), out)

    missing = [f for f in ("server.py", "storage.py", "licensing.py")
               if not os.path.exists(os.path.join(HERE, f))]
    if missing:
        print(f"خطأ: ملفات ناقصة في {HERE}: {', '.join(missing)}")
        return 2
    if not os.path.exists(os.path.join(HERE, "README-FIRST.txt")):
        print("تحذير: README-FIRST.txt غير موجود — النسخة ستُشحن بلا تعليمات.")

    written, skipped = [], []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(HERE):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            rel_root = os.path.relpath(root, HERE)
            for name in sorted(files):
                if name in EXCLUDE_FILES or name.endswith(".pyc") \
                        or name.endswith(".zip"):
                    if name in EXCLUDE_FILES:
                        skipped.append(name)
                    continue
                full = os.path.join(root, name)
                arc = os.path.join("clinic-mvp", rel_root, name) \
                    if rel_root != "." else os.path.join("clinic-mvp", name)
                z.write(full, arc.replace(os.sep, "/"))
                written.append(arc)
        for d in KEEP_EMPTY:
            if os.path.isdir(os.path.join(HERE, d)):
                z.writestr(f"clinic-mvp/{d}/", "")
                written.append(f"clinic-mvp/{d}/")

    size = os.path.getsize(out)
    print(f"تم: {out}")
    print(f"    {len(written)} عنصراً · {size:,} بايت")
    print(f"    مُستثنى: {', '.join(sorted(set(skipped)))}")

    # a leak check is the whole point of this script — never trust the walk
    with zipfile.ZipFile(out) as z:
        bad = [n for n in z.namelist()
               if os.path.basename(n.rstrip("/")) in EXCLUDE_FILES
               or "/data/" in n or n.rstrip("/").endswith("/data")]
    if bad:
        print(f"\nخطأ: تسرّبت ملفات ممنوعة إلى الملف: {bad}")
        print("لم ترسل هذه النسخة. احذف الملف وأبلغ عن المشكلة.")
        return 2
    print("    تحقّق: لا مفتاح خاص ولا أداة إصدار ولا قاعدة بيانات داخل الملف.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
