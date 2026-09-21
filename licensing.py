#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ترخيص «عيادتي» — التحقق من أكواد التفعيل. stdlib only.

A code is an Ed25519 signature over "installation-id:YYYY-MM-DD", encoded in
base32 so it survives being pasted through WhatsApp:

    MYD-20271231-K3M7Q2XA...

The server verifies it offline, so a clinic activates with no internet at all.

WHY ASYMMETRIC — this file ships INSIDE every copy of the system, so it must
be harmless in a customer's hands. Only the PUBLIC key is here: a clinic can
check a code but cannot mint one. The private key lives in
`license-private.key`, which is never distributed.

Honest limits — worth knowing before selling on this:

* A code is bound to ONE installation id, but the whole folder — id, licence
  and data — can be copied to another machine and keeps working there.
* The code is long (~100 characters) because it is a real signature. Four
  groups of four cannot be: nothing that short can be verified without the
  signing key.

Neither is what actually protects the subscription: that is the periodic
check-in (phase 2, see deploy/HOSTING.md). This layer stops the ordinary case
— a code passed to a colleague simply does not open a different installation.
"""
import base64
import hashlib
import re
from datetime import date

# ---------------------------------------------------------------------------
# Ed25519 — the reference implementation from the Ed25519 paper (public
# domain), kept whole so `issue_license.py` can sign with it. Signing needs
# the private key, which is not in this file; the code below can only check.
# ---------------------------------------------------------------------------
_b = 256
_q = 2 ** 255 - 19
_l = 2 ** 252 + 27742317777372353535851937790883648493


def _H(m):
    return hashlib.sha512(m).digest()


def _expmod(b, e, m):
    if e == 0:
        return 1
    t = _expmod(b, e // 2, m) ** 2 % m
    if e & 1:
        t = (t * b) % m
    return t


def _inv(x):
    return _expmod(x, _q - 2, _q)


_d = -121665 * _inv(121666) % _q
_I = _expmod(2, (_q - 1) // 4, _q)


def _xrecover(y):
    xx = (y * y - 1) * _inv(_d * y * y + 1)
    x = _expmod(xx, (_q + 3) // 8, _q)
    if (x * x - xx) % _q != 0:
        x = (x * _I) % _q
    if x % 2 != 0:
        x = _q - x
    return x


_By = 4 * _inv(5)
_Bx = _xrecover(_By)
_B = [_Bx % _q, _By % _q]


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    x3 = (x1 * y2 + x2 * y1) * _inv(1 + _d * x1 * x2 * y1 * y2)
    y3 = (y1 * y2 + x1 * x2) * _inv(1 - _d * x1 * x2 * y1 * y2)
    return [x3 % _q, y3 % _q]


def _scalarmult(P, e):
    if e == 0:
        return [0, 1]
    Q = _scalarmult(P, e // 2)
    Q = _edwards(Q, Q)
    if e & 1:
        Q = _edwards(Q, P)
    return Q


def _encodepoint(P):
    x, y = P
    bits = [(y >> i) & 1 for i in range(_b - 1)] + [x & 1]
    return bytes(sum(bits[i * 8 + j] << j for j in range(8))
                 for i in range(_b // 8))


def _bit(h, i):
    return (h[i // 8] >> (i % 8)) & 1


def _Hint(m):
    h = _H(m)
    return sum(2 ** i * _bit(h, i) for i in range(2 * _b))


def _decodeint(s):
    return sum(2 ** i * _bit(s, i) for i in range(0, _b))


def _isoncurve(P):
    x, y = P
    return (-x * x + y * y - 1 - _d * x * x * y * y) % _q == 0


def _decodepoint(s):
    y = sum(2 ** i * _bit(s, i) for i in range(0, _b - 1))
    x = _xrecover(y)
    if x & 1 != _bit(s, _b - 1):
        x = _q - x
    P = [x, y]
    if not _isoncurve(P):
        raise ValueError("point is not on the curve")
    return P


def check_signature(sig, msg, pk):
    """True when `sig` is a genuine Ed25519 signature of `msg` under `pk`."""
    try:
        if len(sig) != _b // 4 or len(pk) != _b // 8:
            return False
        R = _decodepoint(sig[:_b // 8])
        A = _decodepoint(pk)
        S = _decodeint(sig[_b // 8:_b // 4])
        h = _Hint(_encodepoint(R) + pk + msg)
        return _scalarmult(_B, S) == _edwards(R, _scalarmult(A, h))
    except (ValueError, IndexError):
        return False


# ---------------------------------------------------------------------------
# The licence layer
# ---------------------------------------------------------------------------
# Filled in by `python3 issue_license.py --init`. This is the PUBLIC half —
# safe to ship, and useless to anyone who wants to mint a code.
PUBLIC_KEY = bytes.fromhex(
    "9d94f5ce5e79f66cab6ad8a078972063ab02ba29d0b30176057cdc61859739d5")

PREFIX = "MYD"


def _msg(instance_id, until):
    return f"{str(instance_id).strip().upper()}:{until}".encode("utf-8")


def encode_sig(sig):
    """64 bytes → base32, no padding, dash-free (the field strips dashes)."""
    return base64.b32encode(sig).decode("ascii").rstrip("=")


def parse_code(code):
    """→ (until_iso, sig_bytes) or None when the shape is wrong."""
    raw = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    body = raw[len(PREFIX):] if raw.startswith(PREFIX) else ""
    if len(body) < 9:
        return None
    digits, sig32 = body[:8], body[8:]
    if not digits.isdigit():
        return None
    until = f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    try:
        date.fromisoformat(until)
    except ValueError:
        return None
    pad = "=" * (-len(sig32) % 8)
    try:
        sig = base64.b32decode(sig32 + pad)
    except Exception:
        return None
    if len(sig) != _b // 4:
        return None
    return until, sig


def verify_code(code, instance_id):
    """→ the ISO expiry date when the code is genuine, else None."""
    parsed = parse_code(code)
    if not parsed:
        return None
    until, sig = parsed
    if len(PUBLIC_KEY) != 32 or PUBLIC_KEY == bytes(32):
        return None  # not initialised — refuse everything rather than guess
    return until if check_signature(sig, _msg(instance_id, until),
                                    PUBLIC_KEY) else None
