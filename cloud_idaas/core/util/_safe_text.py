"""Redact credential values from diagnostics while retaining their surrounding text."""

import base64
import binascii
import json
import re
from typing import Optional
from urllib.parse import quote, quote_plus

_REDACTED = "<redacted>"
_FIELD = (
    r"(?:client[_-]?secret|client[_-]?assertion|(?:access|refresh|subject|actor|id|security|session)[_-]?token|"
    r"(?:device|user|authorization)[_-]?code|code[_-]?verifier|private[_-]?key|password|passwd|(?:x-)?api[_-]?key|"
    r"(?:access[_-]?key[_-]?(?:id|secret))|x-aws-ec2-metadata-token|x-aliyun-ecs-metadata-token|"
    r"x-acs-(?:security-token|accesskey-id|signature)|(?:proxy-)?authorization|(?:set-)?cookie|token|secret|signature)"
)
SENSITIVE_FIELD = re.compile(_FIELD, re.I)
_KEY_VALUE = re.compile(
    r"""(?<![\w-])(["']?""" + _FIELD + r"""["']?\s*[:=]\s*)"""
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:(?:Basic|Bearer)\s+)?[^\s"'，。；、,;&}\]]+)""", re.I,
)
_PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|$)", re.S)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_ACCESS_KEY = re.compile(r"\b(?:(?:AKIA|ASIA)[A-Z0-9]{16}|LTAI[A-Za-z0-9]{12,})\b")
_USERINFO = re.compile(r"(https?://)[^/\s?#@]+@", re.I)
_AUTH = re.compile(r"\b(Basic|Bearer)[ \t]+([A-Za-z0-9+/_=.~-]+)", re.I)
_COOKIE = re.compile(
    r"(?<![\w-])(Cookie\s*:\s*)[\w.-]+=[^;\s,]+(?:;[ \t]*[\w.-]+=[^;\s,]+)*", re.I,
)


def _redact_auth(match: re.Match[str]) -> str:
    scheme, material = match[1], match[2]
    if scheme.lower() == "basic":
        try:
            known_form = b":" in base64.b64decode(material, validate=True)
        except (ValueError, binascii.Error):
            known_form = False
    else:
        # An opaque Bearer credential can consist entirely of letters. Preserve protocol terminology in prose.
        known_form = material.lower() not in {
            "access", "auth", "authentication", "authorization", "challenge", "credential", "credentials",
            "header", "is", "required", "scheme", "support", "token", "tokens", "was",
        }
    return scheme + " " + _REDACTED if known_form else match[0]


def _redact_field(match: re.Match[str]) -> str:
    value = match[2]
    quote_char = value[0] if value.startswith(("'", '"')) else ""
    return match[1] + quote_char + _REDACTED + quote_char


def safe_text(value: object, secrets: tuple[str, ...] = ()) -> Optional[str]:
    if type(value) is not str or not value:
        return None
    text = value
    forms: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        encoded = base64.b64encode(secret.encode("utf-8", "surrogatepass")).decode("ascii")
        forms.update((secret, quote(secret, safe="", errors="surrogatepass"),
                      quote_plus(secret, safe="", errors="surrogatepass"), json.dumps(secret)[1:-1],
                      encoded, encoded.rstrip("="), encoded.rstrip("=").replace("+", "-").replace("/", "_")))
    for form in sorted(forms, key=len, reverse=True):
        if len(form) < 4:
            text = re.sub(r"(?<!\w)" + re.escape(form) + r"(?!\w)", _REDACTED, text)
        else:
            text = text.replace(form, _REDACTED)
    text = _PEM.sub(_REDACTED, text)
    text = _AUTH.sub(_redact_auth, text)
    text = _COOKIE.sub(lambda m: m[1] + _REDACTED, text)
    text = _KEY_VALUE.sub(_redact_field, text)
    text = _USERINFO.sub(lambda m: m[1] + _REDACTED + "@", text)
    text = _ACCESS_KEY.sub(_REDACTED, _JWT.sub(_REDACTED, text))
    return "".join(c if c.isprintable() else " " for c in text)
