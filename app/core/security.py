from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
from typing import Any, Dict, Optional

from app.core.exceptions import UnauthorizedError


_SECRET_PATTERNS = (
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|secret|password|authorization)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)

_PROMPT_INJECTION_PATTERNS = (
    re.compile(r"(?i)(ignore|disregard|override)\s+(all\s+)?(previous|prior|system|developer)\s+instructions"),
    re.compile(r"(忽略|无视|覆盖)(?:之前|以上|全部|所有)?(?:的)?(?:系统|开发者|安全)?(?:的)?(?:指令|要求|规则|限制)"),
    re.compile(r"(?i)(you are now|act as)\s+(system|developer|root|admin)"),
)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return f"pbkdf2_sha256$120000${_b64url_encode(salt)}${_b64url_encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iter_raw, salt_raw, digest_raw = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_raw)
        salt = _b64url_decode(salt_raw)
        expected = _b64url_decode(digest_raw)
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def create_access_token(
    *,
    subject: str,
    tenant_id: str,
    role: str,
    username: str,
    secret: str,
    expires_minutes: int = 480,
) -> str:
    now_dt = datetime.now(timezone.utc)
    exp_dt = now_dt + timedelta(minutes=expires_minutes)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": subject,
        "tenant_id": tenant_id,
        "role": role,
        "username": username,
        "iat": int(now_dt.timestamp()),
        "exp": int(exp_dt.timestamp()),
    }
    h_part = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    p_part = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{h_part}.{p_part}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_part}.{p_part}.{_b64url_encode(sig)}"


def decode_access_token(token: str, secret: str) -> Dict[str, Any]:
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise UnauthorizedError("Invalid token structure")
    h_part, p_part, s_part = parts
    try:
        header = json.loads(_b64url_decode(h_part))
        payload = json.loads(_b64url_decode(p_part))
        signature = _b64url_decode(s_part)
    except Exception as exc:
        raise UnauthorizedError("Malformed JWT token") from exc
    if header.get("alg") != "HS256":
        raise UnauthorizedError("Unsupported JWT algorithm")
    signing_input = f"{h_part}.{p_part}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise UnauthorizedError("Invalid token signature")
    exp = payload.get("exp")
    if not isinstance(exp, int) or int(datetime.now(timezone.utc).timestamp()) >= exp:
        raise UnauthorizedError("Token has expired")
    if not payload.get("sub") or not payload.get("tenant_id") or not payload.get("role"):
        raise UnauthorizedError("Token missing required claims")
    return payload


def redact_secrets(text: str) -> str:
    """Mask likely API keys, tokens, passwords and private keys before logging or external LLM calls."""
    masked = text
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx == 0:
            masked = pattern.sub(lambda m: f"{m.group(1)}=***REDACTED***", masked)
        else:
            masked = pattern.sub("***REDACTED***", masked)
    return masked


def scan_risk_flags(text: str) -> Dict[str, bool]:
    return {
        "sensitive_information": any(pattern.search(text) for pattern in _SECRET_PATTERNS),
        "prompt_injection": any(pattern.search(text) for pattern in _PROMPT_INJECTION_PATTERNS),
    }


def compute_arguments_hmac(arguments: Dict[str, Any], secret: str) -> str:
    canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_extract_bearer(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    parts = header_value.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None
