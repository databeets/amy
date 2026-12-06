"""Zero-dependency OAuth 2.1 + PKCE client, discovery, and token storage for MCP endpoints."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit

from amy_inlets import __version__
from amy_inlets.config import (
    DEFAULT_OAUTH_KEYCHAIN_SERVICE,
    LEGACY_OAUTH_KEYCHAIN_SERVICE,
    SecretError,
    SlackMcpOAuthConfig,
    resolve_secret,
)
from amy_inlets.inlets.base import DEFAULT_USER_AGENT

logger = logging.getLogger(__name__)

_MAX_HTTP_BYTES = 2 * 1024 * 1024
_KEYCHAIN_SAFE_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_TCHAR_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]$")
_DEFAULT_SYSTEM_DIRS = frozenset({"/", "/tmp", "/private/tmp", "/var/tmp"})


class McpOAuthError(RuntimeError):
    """Base error raised for MCP OAuth discovery, login, refresh, or storage failures."""


class McpOAuthDiscoveryError(McpOAuthError):
    """Raised when RFC 9728 / RFC 8414 / OIDC OAuth metadata discovery fails."""


class McpOAuthStoreError(McpOAuthError):
    """Raised when reading, writing, or deleting OAuth tokens fails."""


class McpOAuthLoginRequiredError(McpOAuthError):
    """Raised when no usable OAuth token exists and interactive login is required."""


def sanitize_secret_text(
    text: str,
    *,
    secrets: Iterable[str | None] = (),
    max_length: int = 500,
) -> str:
    """Replace any non-empty secret substrings with `<redacted>` and truncate safely."""
    cleaned = str(text)
    candidates: set[str] = set()
    for item in secrets:
        if not isinstance(item, str) or not item or not item.strip():
            continue
        candidates.add(item)
        stripped = item.strip()
        if stripped:
            candidates.add(stripped)
        encoded = quote(item, safe="")
        if encoded and encoded != item:
            candidates.add(encoded)

    for secret in sorted(candidates, key=len, reverse=True):
        cleaned = cleaned.replace(secret, "<redacted>")

    if max_length > 0 and len(cleaned) > max_length:
        if max_length <= 3:
            return cleaned[:max_length]
        return cleaned[: max_length - 3] + "..."
    return cleaned


def _is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc) and bool(parts.hostname)


def _format_netloc(scheme: str, parts: Any) -> str:
    hostname = (parts.hostname or "").lower()
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    return f"{host_part}:{port}" if port is not None else host_part


def normalize_mcp_url(url: str) -> str:
    """Canonicalize an HTTP(S) MCP URL (lowercase scheme/host, no default port/fragment)."""
    raw = url.strip()
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise McpOAuthDiscoveryError(f"invalid MCP URL {url!r}: {exc}") from None

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc or not parts.hostname:
        raise McpOAuthDiscoveryError(f"invalid MCP URL {url!r}: must be http:// or https://")
    if parts.username or parts.password:
        raise McpOAuthDiscoveryError("MCP URL must not include embedded credentials")

    _ = port  # validated above; formatted below
    netloc = _format_netloc(scheme, parts)
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def oauth_account_key(profile: str, mcp_url: str) -> str:
    """Build a deterministic ASCII Keychain/store account key for a profile and MCP URL."""
    canonical = normalize_mcp_url(mcp_url)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    cleaned_profile = re.sub(r"[^A-Za-z0-9._-]+", "-", profile.strip()).strip("-")
    safe_profile = cleaned_profile or "default"
    return f"{safe_profile}:{digest}"


def _is_tchar(ch: str) -> bool:
    return bool(_TCHAR_RE.match(ch))


def _parse_www_authenticate_header(header: str) -> dict[str, str]:
    n = len(header)
    i = 0
    current_scheme: str | None = None
    at_boundary = True
    params: dict[str, str] = {}

    while i < n:
        while i < n and (header[i].isspace() or header[i] == ","):
            if header[i] == ",":
                at_boundary = True
            i += 1
        if i >= n:
            break

        if not _is_tchar(header[i]):
            while i < n and header[i] != ",":
                i += 1
            continue

        start = i
        while i < n and _is_tchar(header[i]):
            i += 1
        token = header[start:i]

        while i < n and header[i].isspace():
            i += 1

        if i < n and header[i] == "=":
            val_pos = i + 1
            while val_pos < n and header[val_pos].isspace():
                val_pos += 1
            if val_pos >= n or header[val_pos] in (",", "=") or (
                header[val_pos] != '"' and not _is_tchar(header[val_pos])
            ):
                # Token68 padding (e.g. Base64 "=="); skip remainder of this challenge item.
                while i < n and header[i] != ",":
                    i += 1
                at_boundary = False
                continue

            i = val_pos
            if header[i] == '"':
                i += 1
                buf: list[str] = []
                while i < n:
                    ch = header[i]
                    if ch == "\\" and i + 1 < n:
                        buf.append(header[i + 1])
                        i += 2
                    elif ch == '"':
                        i += 1
                        break
                    else:
                        buf.append(ch)
                        i += 1
                value = "".join(buf)
            else:
                vstart = i
                while i < n and _is_tchar(header[i]):
                    i += 1
                value = header[vstart:i]

            if current_scheme == "bearer":
                params[token.lower()] = value
            at_boundary = False
        elif at_boundary:
            current_scheme = token.lower()
            at_boundary = False
        else:
            # Token68 or bare token after an auth-scheme without '='; skip to next challenge.
            while i < n and header[i] != ",":
                i += 1

    return params


def parse_www_authenticate(header_values: Sequence[str]) -> dict[str, str]:
    """Parse Bearer challenge parameters across one or more `WWW-Authenticate` headers."""
    values = [header_values] if isinstance(header_values, str) else list(header_values)
    result: dict[str, str] = {}
    for header in values:
        if not isinstance(header, str) or not header.strip():
            continue
        result.update(_parse_www_authenticate_header(header))
    return result


def generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 PKCE `(code_verifier, code_challenge)` pair using S256."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


@dataclass(frozen=True)
class OAuthProtectedResourceMetadata:
    """RFC 9728 OAuth 2.0 Protected Resource Metadata."""

    resource: str | None = None
    authorization_servers: tuple[str, ...] = ()
    scopes_supported: tuple[str, ...] = ()


@dataclass(frozen=True)
class OAuthServerMetadata:
    """RFC 8414 / OIDC OAuth Authorization Server Metadata."""

    issuer: str | None
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    revocation_endpoint: str | None = None
    code_challenge_methods_supported: tuple[str, ...] = ()
    token_endpoint_auth_methods_supported: tuple[str, ...] = ()
    grant_types_supported: tuple[str, ...] = ()
    scopes_supported: tuple[str, ...] = ()


@dataclass(frozen=True)
class OAuthDiscoveryResult:
    """Discovered MCP OAuth protected resource and authorization server metadata."""

    mcp_url: str
    resource: str | None
    protected_resource: OAuthProtectedResourceMetadata | None
    server: OAuthServerMetadata
    www_authenticate_scope: str | None = None


def _opt_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _opt_finite_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise McpOAuthStoreError(f"invalid numeric field {field_name!r} in stored OAuth token")
    num = float(value)
    if not math.isfinite(num):
        raise McpOAuthStoreError(f"non-finite numeric field {field_name!r} in stored OAuth token")
    return num


@dataclass(frozen=True)
class OAuthTokenRecord:
    """Stored OAuth token bundle and endpoint metadata for an MCP URL."""

    mcp_url: str
    access_token: str
    token_type: str = "Bearer"
    expires_at: float | None = None
    refresh_token: str | None = None
    scope: str | None = None
    issuer: str | None = None
    token_endpoint: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    token_endpoint_auth_method: str | None = None
    resource: str | None = None
    obtained_at: float | None = None
    updated_at: float | None = None

    def __repr__(self) -> str:
        return (
            "OAuthTokenRecord("
            f"mcp_url={self.mcp_url!r}, "
            f"token_type={self.token_type!r}, "
            f"access_token={'<redacted>' if self.access_token else None!r}, "
            f"refresh_token={'<redacted>' if self.refresh_token else None!r}, "
            f"client_secret={'<redacted>' if self.client_secret else None!r}, "
            f"expires_at={self.expires_at!r}, "
            f"scope={self.scope!r}, "
            f"issuer={self.issuer!r}, "
            f"client_id={self.client_id!r}, "
            f"resource={self.resource!r}"
            ")"
        )

    def is_expired(self, now: float | None = None, skew_seconds: float = 60.0) -> bool:
        """Return True if `expires_at` is set and within `skew_seconds` of `now`."""
        if self.expires_at is None:
            return False
        current = time.time() if now is None else now
        return current >= (self.expires_at - max(0.0, skew_seconds))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the token record into a JSON-compatible dictionary."""
        return {
            "mcp_url": self.mcp_url,
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_at": self.expires_at,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
            "issuer": self.issuer,
            "token_endpoint": self.token_endpoint,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "resource": self.resource,
            "obtained_at": self.obtained_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OAuthTokenRecord:
        """Deserialize and validate an `OAuthTokenRecord` from a mapping."""
        if not isinstance(data, Mapping):
            raise McpOAuthStoreError("stored OAuth token payload must be an object")
        mcp_url = _opt_str(data.get("mcp_url"))
        access_token = _opt_str(data.get("access_token"))
        if not mcp_url or not access_token:
            raise McpOAuthStoreError(
                "stored OAuth token payload is missing mcp_url or access_token"
            )
        return cls(
            mcp_url=mcp_url,
            access_token=access_token,
            token_type=_opt_str(data.get("token_type")) or "Bearer",
            expires_at=_opt_finite_float(data.get("expires_at"), "expires_at"),
            refresh_token=_opt_str(data.get("refresh_token")),
            scope=_opt_str(data.get("scope")),
            issuer=_opt_str(data.get("issuer")),
            token_endpoint=_opt_str(data.get("token_endpoint")),
            client_id=_opt_str(data.get("client_id")),
            client_secret=_opt_str(data.get("client_secret")),
            token_endpoint_auth_method=_opt_str(data.get("token_endpoint_auth_method")),
            resource=_opt_str(data.get("resource")),
            obtained_at=_opt_finite_float(data.get("obtained_at"), "obtained_at"),
            updated_at=_opt_finite_float(data.get("updated_at"), "updated_at"),
        )

    def safe_status_dict(self, now: float | None = None) -> dict[str, Any]:
        """Return non-secret status metadata suitable for logs, CLI output, and JSON."""
        current = time.time() if now is None else now
        expires_in_seconds = (
            max(0.0, round(self.expires_at - current, 3)) if self.expires_at is not None else None
        )
        return {
            "mcp_url": self.mcp_url,
            "token_type": self.token_type,
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
            "has_client_secret": bool(self.client_secret),
            "expired": self.is_expired(now=current),
            "expires_at": self.expires_at,
            "expires_in_seconds": expires_in_seconds,
            "scope": self.scope,
            "issuer": self.issuer,
            "token_endpoint": self.token_endpoint,
            "client_id": self.client_id,
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "resource": self.resource,
            "obtained_at": self.obtained_at,
            "updated_at": self.updated_at,
        }


@runtime_checkable
class OAuthTokenStore(Protocol):
    """Protocol implemented by persistent or in-memory MCP OAuth token stores."""

    backend_name: str

    def load(self, account: str) -> OAuthTokenRecord | None: ...

    def save(self, account: str, record: OAuthTokenRecord) -> None: ...

    def delete(self, account: str) -> bool: ...


def _validate_keychain_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or _KEYCHAIN_SAFE_RE.fullmatch(value) is None:
        raise McpOAuthStoreError(f"invalid Keychain {label}: must match [A-Za-z0-9._:-]+")
    return value


class MacOSKeychainTokenStore:
    """macOS Keychain OAuth token store backed by `/usr/bin/security`."""

    backend_name = "keychain"

    def __init__(
        self,
        service: str = DEFAULT_OAUTH_KEYCHAIN_SERVICE,
        security_bin: str = "/usr/bin/security",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        fallback_services: Sequence[str] = (),
    ) -> None:
        self.service = _validate_keychain_identifier(service, "service")
        cleaned_fallbacks: list[str] = []
        for fb in fallback_services:
            validated = _validate_keychain_identifier(fb, "fallback service")
            if validated != self.service and validated not in cleaned_fallbacks:
                cleaned_fallbacks.append(validated)
        self.fallback_services: tuple[str, ...] = tuple(cleaned_fallbacks)
        self.security_bin = security_bin
        self._runner = runner

    def _run_security(
        self,
        argv: list[str],
        *,
        stdin_text: str | None = None,
        secrets_to_redact: Iterable[str | None] = (),
    ) -> subprocess.CompletedProcess[str]:
        runner = self._runner or subprocess.run
        try:
            return runner(
                argv,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            detail = sanitize_secret_text(str(exc), secrets=secrets_to_redact)
            raise McpOAuthStoreError(
                f"macOS Keychain command failed ({type(exc).__name__}): {detail}"
            ) from None

    def load(self, account: str) -> OAuthTokenRecord | None:
        safe_account = _validate_keychain_identifier(account, "account")
        raw = ""
        found = False
        for svc in (self.service, *self.fallback_services):
            proc = self._run_security(
                [
                    self.security_bin,
                    "find-generic-password",
                    "-s",
                    svc,
                    "-a",
                    safe_account,
                    "-w",
                ]
            )
            if proc.returncode == 44:
                continue
            if proc.returncode != 0:
                err_detail = sanitize_secret_text((proc.stderr or proc.stdout or "").strip())
                suffix = f": {err_detail}" if err_detail else ""
                raise McpOAuthStoreError(
                    f"failed to load OAuth token from macOS Keychain (exit {proc.returncode})"
                    f"{suffix}"
                )
            raw = (proc.stdout or "").strip()
            found = True
            break

        if not found or not raw:
            return None

        try:
            if raw.startswith("b64:"):
                b64_data = raw[4:]
                padded = b64_data + ("=" * (-len(b64_data) % 4))
                decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
                payload = json.loads(decoded_bytes.decode("utf-8"))
            else:
                payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
            raise McpOAuthStoreError(
                f"failed to decode stored macOS Keychain OAuth token ({type(exc).__name__})"
            ) from None

        return OAuthTokenRecord.from_dict(payload)

    def save(self, account: str, record: OAuthTokenRecord) -> None:
        safe_account = _validate_keychain_identifier(account, "account")
        json_bytes = json.dumps(
            record.to_dict(),
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        encoded = "b64:" + base64.urlsafe_b64encode(json_bytes).decode("ascii")
        stdin_line = (
            f"add-generic-password -U -a {safe_account} -s {self.service} -w {encoded}\n"
        )
        redactions = (record.access_token, record.refresh_token, record.client_secret, encoded)
        proc = self._run_security(
            [self.security_bin, "-i"],
            stdin_text=stdin_line,
            secrets_to_redact=redactions,
        )
        if proc.returncode != 0:
            err_detail = sanitize_secret_text(
                (proc.stderr or proc.stdout or "").strip(),
                secrets=redactions,
            )
            suffix = f": {err_detail}" if err_detail else ""
            raise McpOAuthStoreError(
                f"failed to save OAuth token to macOS Keychain (exit {proc.returncode}){suffix}"
            )

    def delete(self, account: str) -> bool:
        safe_account = _validate_keychain_identifier(account, "account")
        deleted_any = False
        for svc in (self.service, *self.fallback_services):
            proc = self._run_security(
                [
                    self.security_bin,
                    "delete-generic-password",
                    "-s",
                    svc,
                    "-a",
                    safe_account,
                ]
            )
            if proc.returncode == 44:
                continue
            if proc.returncode == 0:
                deleted_any = True
                continue
            err_detail = sanitize_secret_text((proc.stderr or proc.stdout or "").strip())
            suffix = f": {err_detail}" if err_detail else ""
            raise McpOAuthStoreError(
                f"failed to delete OAuth token from macOS Keychain (exit {proc.returncode})"
                f"{suffix}"
            )
        return deleted_any


def _validate_account_name(account: str) -> str:
    if not isinstance(account, str) or not account.strip():
        raise McpOAuthStoreError("OAuth token store account must be a non-empty string")
    return account


class FileTokenStore:
    """Private `0o600` JSON file OAuth token store with atomic replacement."""

    backend_name = "file"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read_all_locked(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise McpOAuthStoreError(
                f"failed to read OAuth token file {self.path}: {exc.strerror or type(exc).__name__}"
            ) from None
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise McpOAuthStoreError(
                f"OAuth token file {self.path} contains invalid JSON ({type(exc).__name__})"
            ) from None
        if not isinstance(parsed, Mapping):
            raise McpOAuthStoreError(f"OAuth token file {self.path} must contain a JSON object")

        out: dict[str, dict[str, Any]] = {}
        for key, val in parsed.items():
            if isinstance(key, str) and isinstance(val, Mapping):
                out[key] = dict(val)
        return out

    def _ensure_private_parent_locked(self) -> None:
        parent = self.path.parent
        existed = parent.exists()
        try:
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            resolved_str = str(parent.resolve())
            home_str = str(Path.home().resolve())
            if (
                not existed or resolved_str not in _DEFAULT_SYSTEM_DIRS
            ) and resolved_str != home_str:
                os.chmod(parent, 0o700)
        except OSError as exc:
            raise McpOAuthStoreError(
                f"failed to prepare OAuth token directory {parent}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None

    def _write_all_locked(self, data: Mapping[str, Mapping[str, Any]]) -> None:
        self._ensure_private_parent_locked()
        serialized = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                os.chmod(tmp_path, 0o600)
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            tmp_path = None
        except OSError as exc:
            raise McpOAuthStoreError(
                f"failed to write OAuth token file {self.path}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def load(self, account: str) -> OAuthTokenRecord | None:
        key = _validate_account_name(account)
        with self._lock:
            data = self._read_all_locked()
        raw_record = data.get(key)
        if raw_record is None:
            return None
        return OAuthTokenRecord.from_dict(raw_record)

    def save(self, account: str, record: OAuthTokenRecord) -> None:
        key = _validate_account_name(account)
        with self._lock:
            data = self._read_all_locked()
            data[key] = record.to_dict()
            self._write_all_locked(data)

    def delete(self, account: str) -> bool:
        key = _validate_account_name(account)
        with self._lock:
            if not self.path.exists():
                return False
            data = self._read_all_locked()
            if key not in data:
                return False
            del data[key]
            self._write_all_locked(data)
            return True


class InMemoryTokenStore:
    """Thread-safe in-memory OAuth token store for unit tests."""

    backend_name = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, OAuthTokenRecord] = {}

    def load(self, account: str) -> OAuthTokenRecord | None:
        key = _validate_account_name(account)
        with self._lock:
            return self._records.get(key)

    def save(self, account: str, record: OAuthTokenRecord) -> None:
        key = _validate_account_name(account)
        with self._lock:
            self._records[key] = record

    def delete(self, account: str) -> bool:
        key = _validate_account_name(account)
        with self._lock:
            return self._records.pop(key, None) is not None


def build_oauth_token_store(
    oauth_config: SlackMcpOAuthConfig,
    *,
    state_dir: Path,
    platform: str | None = None,
) -> OAuthTokenStore:
    """Select and construct the configured `OAuthTokenStore` implementation."""
    active_platform = (sys.platform if platform is None else platform).lower()
    token_file = oauth_config.token_file or (state_dir / "mcp-oauth-tokens.json")
    mode = oauth_config.token_store
    fallback_services = (
        (LEGACY_OAUTH_KEYCHAIN_SERVICE,)
        if oauth_config.keychain_service == DEFAULT_OAUTH_KEYCHAIN_SERVICE
        else ()
    )
    if mode == "file":
        return FileTokenStore(token_file)
    if mode == "keychain":
        if active_platform != "darwin":
            raise McpOAuthStoreError("keychain OAuth token store is only supported on macOS")
        return MacOSKeychainTokenStore(
            service=oauth_config.keychain_service,
            fallback_services=fallback_services,
        )
    if mode == "auto":
        if active_platform == "darwin":
            return MacOSKeychainTokenStore(
                service=oauth_config.keychain_service,
                fallback_services=fallback_services,
            )
        return FileTokenStore(token_file)
    raise McpOAuthStoreError(f"unsupported OAuth token_store: {mode!r}")


def _extract_www_authenticate_headers(headers: Any) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        vals = get_all("WWW-Authenticate") or []
        return [str(v) for v in vals if isinstance(v, str)]
    val = headers.get("WWW-Authenticate") if hasattr(headers, "get") else None
    return [str(val)] if isinstance(val, str) else []


def _probe_mcp_www_authenticate(
    mcp_url: str,
    *,
    timeout: float,
    headers: Mapping[str, str] | None,
) -> tuple[list[str], list[str]]:
    attempted: list[str] = [mcp_url]
    base_headers: dict[str, str] = {}
    if headers:
        for k, v in headers.items():
            if k.lower() != "authorization":
                base_headers[k] = v

    post_headers = dict(base_headers)
    post_headers.update(
        {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": DEFAULT_USER_AGENT,
        }
    )
    init_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "amy-inlets", "version": __version__},
            },
        }
    ).encode("utf-8")

    status: int | None = None
    www_headers: list[str] = []
    post_req = urllib.request.Request(mcp_url, data=init_body, headers=post_headers, method="POST")
    try:
        with urllib.request.urlopen(post_req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            www_headers = _extract_www_authenticate_headers(resp.headers)
    except urllib.error.HTTPError as exc:
        status = exc.code
        www_headers = _extract_www_authenticate_headers(exc.headers)
        with contextlib.suppress(Exception):
            exc.close()
    except (urllib.error.URLError, OSError, TimeoutError):
        return www_headers, attempted

    if not www_headers and status != 401:
        get_headers = dict(base_headers)
        get_headers.update(
            {
                "Accept": "text/event-stream",
                "User-Agent": DEFAULT_USER_AGENT,
            }
        )
        get_req = urllib.request.Request(mcp_url, headers=get_headers, method="GET")
        try:
            with urllib.request.urlopen(get_req, timeout=timeout) as resp:
                www_headers = _extract_www_authenticate_headers(resp.headers)
        except urllib.error.HTTPError as exc:
            www_headers = _extract_www_authenticate_headers(exc.headers)
            with contextlib.suppress(Exception):
                exc.close()
        except (urllib.error.URLError, OSError, TimeoutError):
            pass

    return www_headers, attempted


def _fetch_json_document(url: str, *, timeout: float) -> Mapping[str, Any] | None:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if not 200 <= status < 300:
                return None
            raw = resp.read(_MAX_HTTP_BYTES)
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            exc.close()
        return None
    except (urllib.error.URLError, OSError, TimeoutError):
        return None

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _dedupe_urls(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in urls:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _origin_and_path(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    netloc = _format_netloc(scheme, parts)
    origin = f"{scheme}://{netloc}"
    path = parts.path.rstrip("/")
    return origin, path


def _str_tuple_from_json(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _parse_protected_resource_metadata(
    data: Mapping[str, Any],
) -> OAuthProtectedResourceMetadata | None:
    resource = _opt_str(data.get("resource"))
    auth_servers = tuple(
        s for s in _str_tuple_from_json(data.get("authorization_servers")) if _is_http_url(s)
    )
    scopes_supported = _str_tuple_from_json(data.get("scopes_supported"))
    if not auth_servers and not resource:
        return None
    return OAuthProtectedResourceMetadata(
        resource=resource,
        authorization_servers=auth_servers,
        scopes_supported=scopes_supported,
    )


def _parse_server_metadata(data: Mapping[str, Any]) -> OAuthServerMetadata | None:
    auth_ep = _opt_str(data.get("authorization_endpoint"))
    token_ep = _opt_str(data.get("token_endpoint"))
    if not auth_ep or not token_ep:
        return None
    if not _is_http_url(auth_ep) or not _is_http_url(token_ep):
        return None

    raw_cc = data.get("code_challenge_methods_supported")
    if raw_cc is not None:
        if not isinstance(raw_cc, list):
            raise McpOAuthDiscoveryError(
                "authorization server metadata has invalid code_challenge_methods_supported"
            )
        cc_methods = _str_tuple_from_json(raw_cc)
        if "S256" not in cc_methods:
            raise McpOAuthDiscoveryError(
                "authorization server does not advertise PKCE S256 support"
            )
    else:
        cc_methods = ()

    reg_ep = _opt_str(data.get("registration_endpoint"))
    if reg_ep is not None and not _is_http_url(reg_ep):
        reg_ep = None
    rev_ep = _opt_str(data.get("revocation_endpoint"))
    if rev_ep is not None and not _is_http_url(rev_ep):
        rev_ep = None

    return OAuthServerMetadata(
        issuer=_opt_str(data.get("issuer")),
        authorization_endpoint=auth_ep,
        token_endpoint=token_ep,
        registration_endpoint=reg_ep,
        revocation_endpoint=rev_ep,
        code_challenge_methods_supported=cc_methods,
        token_endpoint_auth_methods_supported=_str_tuple_from_json(
            data.get("token_endpoint_auth_methods_supported")
        ),
        grant_types_supported=_str_tuple_from_json(data.get("grant_types_supported")),
        scopes_supported=_str_tuple_from_json(data.get("scopes_supported")),
    )


def discover_mcp_oauth(
    mcp_url: str,
    *,
    timeout: float = 15.0,
    headers: Mapping[str, str] | None = None,
    explicit_resource: str | None = None,
) -> OAuthDiscoveryResult:
    """Discover RFC 9728 Protected Resource and RFC 8414/OIDC Authorization Server metadata."""
    normalized_mcp_url = normalize_mcp_url(mcp_url)
    mcp_origin, mcp_path = _origin_and_path(normalized_mcp_url)

    www_headers, attempted_urls = _probe_mcp_www_authenticate(
        normalized_mcp_url,
        timeout=timeout,
        headers=headers,
    )
    www_params = parse_www_authenticate(www_headers)
    www_scope = _opt_str(www_params.get("scope"))

    prm_candidates: list[str] = []
    header_prm = _opt_str(www_params.get("resource_metadata"))
    if header_prm and _is_http_url(header_prm):
        prm_candidates.append(header_prm)
    if mcp_path:
        prm_candidates.append(f"{mcp_origin}/.well-known/oauth-protected-resource{mcp_path}")
    prm_candidates.append(f"{mcp_origin}/.well-known/oauth-protected-resource")

    protected_resource: OAuthProtectedResourceMetadata | None = None
    for candidate in _dedupe_urls(prm_candidates):
        attempted_urls.append(candidate)
        doc = _fetch_json_document(candidate, timeout=timeout)
        if doc is None:
            continue
        parsed_prm = _parse_protected_resource_metadata(doc)
        if parsed_prm is not None:
            protected_resource = parsed_prm
            break

    as_url = (
        protected_resource.authorization_servers[0]
        if protected_resource is not None and protected_resource.authorization_servers
        else mcp_origin
    )
    as_origin, as_path = _origin_and_path(as_url)

    as_candidates: list[str] = []
    if as_path:
        as_candidates.append(f"{as_origin}/.well-known/oauth-authorization-server{as_path}")
        as_candidates.append(f"{as_origin}/.well-known/openid-configuration{as_path}")
        as_candidates.append(f"{as_origin}{as_path}/.well-known/openid-configuration")
    as_candidates.append(f"{as_origin}/.well-known/oauth-authorization-server")
    as_candidates.append(f"{as_origin}/.well-known/openid-configuration")

    server_metadata: OAuthServerMetadata | None = None
    for candidate in _dedupe_urls(as_candidates):
        attempted_urls.append(candidate)
        doc = _fetch_json_document(candidate, timeout=timeout)
        if doc is None:
            continue
        parsed_as = _parse_server_metadata(doc)
        if parsed_as is not None:
            server_metadata = parsed_as
            break

    if server_metadata is None:
        tried = ", ".join(_dedupe_urls(attempted_urls))
        raise McpOAuthDiscoveryError(
            f"failed to discover OAuth authorization server metadata for {normalized_mcp_url} "
            f"(attempted: {tried})"
        )

    cleaned_explicit = _opt_str(explicit_resource)
    if cleaned_explicit is not None:
        resolved_resource: str | None = cleaned_explicit
    elif protected_resource is not None and protected_resource.resource:
        resolved_resource = protected_resource.resource
    elif protected_resource is not None:
        resolved_resource = normalized_mcp_url
    else:
        resolved_resource = None

    return OAuthDiscoveryResult(
        mcp_url=normalized_mcp_url,
        resource=resolved_resource,
        protected_resource=protected_resource,
        server=server_metadata,
        www_authenticate_scope=www_scope,
    )


def _choose_dcr_auth_method(supported: tuple[str, ...]) -> str:
    if not supported or "none" in supported:
        return "none"
    if "client_secret_post" in supported:
        return "client_secret_post"
    if "client_secret_basic" in supported:
        return "client_secret_basic"
    raise McpOAuthError(
        "authorization server does not support a compatible client auth method "
        f"({list(supported)}); configure [slack_amy_channel.oauth].client_id"
    )


def register_oauth_client(
    registration_endpoint: str,
    *,
    redirect_uri: str,
    server_metadata: OAuthServerMetadata,
    client_name: str = "amy-inlets",
    timeout: float = 15.0,
) -> tuple[str, str | None, str]:
    """Perform RFC 7591 OAuth Dynamic Client Registration."""
    if not _is_http_url(registration_endpoint):
        raise McpOAuthError(
            f"invalid OAuth registration_endpoint {registration_endpoint!r}; "
            "configure [slack_amy_channel.oauth].client_id"
        )

    auth_method = _choose_dcr_auth_method(server_metadata.token_endpoint_auth_methods_supported)
    grant_types = ["authorization_code", "refresh_token"]
    if server_metadata.grant_types_supported:
        filtered = [g for g in grant_types if g in server_metadata.grant_types_supported]
        grant_types = filtered or ["authorization_code"]

    body = json.dumps(
        {
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "grant_types": grant_types,
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        },
        ensure_ascii=True,
    ).encode("utf-8")

    req = urllib.request.Request(
        registration_endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(_MAX_HTTP_BYTES)
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(OSError):
            detail = exc.read(1024).decode("utf-8", errors="replace").strip()
        with contextlib.suppress(Exception):
            exc.close()
        safe_detail = sanitize_secret_text(detail)
        suffix = f": {safe_detail}" if safe_detail else ""
        raise McpOAuthError(
            f"OAuth dynamic client registration at {registration_endpoint} was rejected "
            f"(HTTP {exc.code}{suffix}); configure [slack_amy_channel.oauth].client_id"
        ) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise McpOAuthError(
            f"OAuth dynamic client registration at {registration_endpoint} failed "
            f"({type(exc).__name__}); configure [slack_amy_channel.oauth].client_id"
        ) from None

    if not 200 <= status < 300:
        raise McpOAuthError(
            f"OAuth dynamic client registration at {registration_endpoint} failed "
            f"with HTTP {status}; configure [slack_amy_channel.oauth].client_id"
        )

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise McpOAuthError(
            f"OAuth dynamic client registration returned invalid JSON ({type(exc).__name__}); "
            "configure [slack_amy_channel.oauth].client_id"
        ) from None

    if not isinstance(parsed, Mapping):
        raise McpOAuthError(
            "OAuth dynamic client registration returned a non-object payload; "
            "configure [slack_amy_channel.oauth].client_id"
        )

    client_secret = _opt_str(parsed.get("client_secret"))
    client_id = _opt_str(parsed.get("client_id"))
    if not client_id:
        err = sanitize_secret_text(
            str(parsed.get("error") or "missing client_id"),
            secrets=(client_secret,),
        )
        raise McpOAuthError(
            f"OAuth dynamic client registration rejected ({err}); "
            "configure [slack_amy_channel.oauth].client_id"
        )

    resp_auth_method = _opt_str(parsed.get("token_endpoint_auth_method"))
    if resp_auth_method is not None:
        effective_auth_method = resp_auth_method
    elif client_secret is not None and auth_method == "none":
        supported = server_metadata.token_endpoint_auth_methods_supported
        if not supported or "client_secret_basic" in supported:
            effective_auth_method = "client_secret_basic"
        else:
            effective_auth_method = "client_secret_post"
    else:
        effective_auth_method = auth_method

    return client_id, client_secret, effective_auth_method


class _LoopbackCallbackServer:
    """Ephemeral HTTP loopback callback listener for `127.0.0.1`, `localhost`, and `::1`."""

    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        *,
        expected_state: str | None = None,
    ) -> None:
        self.host = host
        self.requested_port = port
        self.path = path
        self.expected_state = expected_state
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._params: dict[str, str] | None = None
        self._server = self._create_server()
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _create_server(self) -> ThreadingHTTPServer:
        parent = self
        bind_host = "::1" if self.host == "::1" else "127.0.0.1"
        addr_family = socket.AF_INET6 if self.host == "::1" else socket.AF_INET

        class _IPvAwareThreadingHTTPServer(ThreadingHTTPServer):
            address_family = addr_family
            allow_reuse_address = True
            daemon_threads = True

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def _send_html(self, status: int, title: str, message: str) -> None:
                body = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    f"<title>{html.escape(title, quote=True)}</title></head>"
                    "<body>"
                    f"<h1>{html.escape(title, quote=True)}</h1>"
                    f"<p>{html.escape(message, quote=True)}</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                if parsed.path != parent.path:
                    self._send_html(404, "Not Found", "Callback path not found.")
                    return

                query_params = {
                    k: vals[0] if vals else ""
                    for k, vals in parse_qs(parsed.query, keep_blank_values=True).items()
                }
                with parent._lock:
                    if parent._params is None:
                        parent._params = query_params
                        parent._event.set()

                if query_params.get("error"):
                    err = sanitize_secret_text(query_params.get("error", ""))
                    desc = sanitize_secret_text(query_params.get("error_description", ""))
                    detail = f"{err}: {desc}" if desc else err
                    self._send_html(
                        400,
                        "Authorization Failed",
                        f"OAuth authorization failed ({detail}). You may close this window.",
                    )
                    return

                if parent.expected_state is not None:
                    cb_state = query_params.get("state", "")
                    if not cb_state or not hmac.compare_digest(cb_state, parent.expected_state):
                        self._send_html(
                            400,
                            "Authorization Failed",
                            "OAuth state verification failed. You may close this window.",
                        )
                        return

                if not query_params.get("code"):
                    self._send_html(
                        400,
                        "Authorization Incomplete",
                        "Missing authorization code in callback. You may close this window.",
                    )
                    return

                self._send_html(
                    200,
                    "Authorization Complete",
                    "Authorization succeeded. You may close this window and return to amy-inlets.",
                )

        return _IPvAwareThreadingHTTPServer((bind_host, self.requested_port), _CallbackHandler)

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    @property
    def redirect_uri(self) -> str:
        host_literal = "[::1]" if self.host == "::1" else self.host
        return f"http://{host_literal}:{self.port}{self.path}"

    def start(self) -> _LoopbackCallbackServer:
        self._thread.start()
        return self

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._server.shutdown()
        with contextlib.suppress(Exception):
            self._server.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> _LoopbackCallbackServer:
        return self.start()

    def __exit__(self, *_args: object) -> None:
        self.close()

    def wait_for_callback(self, timeout: float) -> dict[str, str]:
        if not self._event.wait(timeout=timeout) or self._params is None:
            raise McpOAuthError(f"timed out after {timeout:.1f}s waiting for OAuth callback")
        return dict(self._params)


def _append_query_params(base_url: str, params: Mapping[str, str]) -> str:
    parts = urlsplit(base_url)
    merged = parse_qsl(parts.query, keep_blank_values=True)
    merged.extend(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(merged), ""))


def _parse_expires_in(raw_value: Any) -> float | None:
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
    elif isinstance(raw_value, str) and raw_value.strip():
        try:
            val = float(raw_value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _extract_oauth_error_detail(
    raw_body: str,
    secrets_to_redact: Iterable[str | None],
) -> tuple[str | None, str]:
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return None, sanitize_secret_text(raw_body.strip(), secrets=secrets_to_redact)
    if not isinstance(parsed, Mapping):
        return None, sanitize_secret_text(raw_body.strip(), secrets=secrets_to_redact)
    err_code = _opt_str(parsed.get("error"))
    err_desc = _opt_str(parsed.get("error_description"))
    if err_code and err_desc:
        msg = f"{err_code}: {err_desc}"
    elif err_code:
        msg = err_code
    elif err_desc:
        msg = err_desc
    else:
        msg = raw_body.strip()
    return err_code, sanitize_secret_text(msg, secrets=secrets_to_redact)


class McpOAuthManager:
    """Manages OAuth 2.1 + PKCE login, token refresh, and token persistence for an MCP endpoint."""

    def __init__(
        self,
        mcp_url: str,
        oauth_config: SlackMcpOAuthConfig,
        token_store: OAuthTokenStore,
        *,
        profile: str = "slack-amy-channel",
        timeout: float = 15.0,
        headers: Mapping[str, str] | None = None,
        base_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.mcp_url = normalize_mcp_url(mcp_url)
        self.oauth_config = oauth_config
        self.token_store = token_store
        self.profile = profile
        self.account = oauth_account_key(profile, self.mcp_url)
        self.timeout = timeout
        self.headers: dict[str, str] = dict(headers or {})
        self.base_dir = base_dir
        self._clock = clock
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return (
            "McpOAuthManager("
            f"mcp_url={self.mcp_url!r}, "
            f"account={self.account!r}, "
            f"store={self.token_store.backend_name!r}"
            ")"
        )

    def _resolve_configured_client_secret(self) -> str | None:
        if not (
            self.oauth_config.client_secret_ref
            or self.oauth_config.client_secret_env
            or self.oauth_config.client_secret_cmd
        ):
            return None
        try:
            return resolve_secret(
                ref=self.oauth_config.client_secret_ref,
                env_name=self.oauth_config.client_secret_env,
                cmd=self.oauth_config.client_secret_cmd,
                base_dir=self.base_dir,
                required=True,
                label="slack_amy_channel.oauth.client_secret",
            )
        except SecretError as exc:
            raise McpOAuthError(str(exc)) from None

    def _select_configured_auth_method(
        self,
        client_secret: str | None,
        server_metadata: OAuthServerMetadata,
    ) -> str:
        if client_secret is None:
            return "none"
        supported = server_metadata.token_endpoint_auth_methods_supported
        if not supported or "client_secret_post" in supported:
            return "client_secret_post"
        if "client_secret_basic" in supported:
            return "client_secret_basic"
        return "client_secret_post"

    def _request_token_grant(
        self,
        *,
        token_endpoint: str,
        form_params: Mapping[str, str],
        client_id: str | None,
        client_secret: str | None,
        auth_method: str,
        is_refresh: bool,
        extra_secrets: Iterable[str | None] = (),
    ) -> Mapping[str, Any]:
        body_params = dict(form_params)
        req_headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if (
            auth_method == "client_secret_basic"
            and client_id is not None
            and client_secret is not None
        ):
            creds_str = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}"
            raw_creds = creds_str.encode("ascii")
            req_headers["Authorization"] = "Basic " + base64.b64encode(raw_creds).decode("ascii")
        elif auth_method == "client_secret_post":
            if client_id:
                body_params["client_id"] = client_id
            if client_secret is not None:
                body_params["client_secret"] = client_secret
        else:
            if client_id:
                body_params["client_id"] = client_id

        secrets_to_redact: list[str | None] = [
            client_secret,
            body_params.get("code"),
            body_params.get("code_verifier"),
            body_params.get("refresh_token"),
            *extra_secrets,
        ]
        encoded_body = urlencode(body_params).encode("ascii")
        req = urllib.request.Request(
            token_endpoint,
            data=encoded_body,
            headers=req_headers,
            method="POST",
        )

        action_label = "OAuth token refresh" if is_refresh else "OAuth token exchange"
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read(_MAX_HTTP_BYTES)
        except urllib.error.HTTPError as exc:
            raw_err = ""
            with contextlib.suppress(OSError):
                raw_err = exc.read(1024).decode("utf-8", errors="replace")
            with contextlib.suppress(Exception):
                exc.close()
            err_code, safe_detail = _extract_oauth_error_detail(raw_err, secrets_to_redact)
            suffix = f": {safe_detail}" if safe_detail else ""
            msg = f"{action_label} at {token_endpoint} failed with HTTP {exc.code}{suffix}"
            if is_refresh and (exc.code in (400, 401)) and err_code in (
                "invalid_grant",
                "invalid_token",
                "unauthorized_client",
                None,
            ):
                raise McpOAuthLoginRequiredError(msg) from None
            raise McpOAuthError(msg) from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            safe_err = sanitize_secret_text(str(exc), secrets=secrets_to_redact)
            raise McpOAuthError(
                f"{action_label} at {token_endpoint} failed ({type(exc).__name__}): {safe_err}"
            ) from None

        if not 200 <= status < 300:
            raise McpOAuthError(f"{action_label} at {token_endpoint} failed with HTTP {status}")

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise McpOAuthError(
                f"{action_label} returned invalid JSON ({type(exc).__name__})"
            ) from None

        if not isinstance(parsed, Mapping):
            raise McpOAuthError(f"{action_label} returned a non-object JSON payload")

        secrets_to_redact.extend(
            [
                _opt_str(parsed.get("access_token")),
                _opt_str(parsed.get("refresh_token")),
                _opt_str(parsed.get("id_token")),
            ]
        )

        if "error" in parsed and not _opt_str(parsed.get("access_token")):
            err_code = _opt_str(parsed.get("error"))
            err_desc = _opt_str(parsed.get("error_description"))
            raw_msg = (
                f"{err_code}: {err_desc}"
                if err_code and err_desc
                else (err_code or err_desc or "error")
            )
            safe_msg = sanitize_secret_text(raw_msg, secrets=secrets_to_redact)
            if is_refresh and err_code in ("invalid_grant", "invalid_token", "unauthorized_client"):
                raise McpOAuthLoginRequiredError(f"{action_label} rejected ({safe_msg})")
            raise McpOAuthError(f"{action_label} rejected ({safe_msg})")

        if not _opt_str(parsed.get("access_token")):
            raise McpOAuthError(f"{action_label} response is missing access_token")

        return parsed

    def login(
        self,
        *,
        open_browser: bool = True,
        browser_opener: Callable[[str], Any] | None = None,
        timeout_override: float | None = None,
        url_callback: Callable[[str], Any] | None = None,
    ) -> OAuthTokenRecord:
        """Execute interactive OAuth 2.1 + PKCE browser login and persist the resulting tokens."""
        wait_timeout = (
            self.oauth_config.login_timeout_seconds
            if timeout_override is None
            else timeout_override
        )
        if not math.isfinite(wait_timeout) or wait_timeout <= 0:
            raise McpOAuthError("OAuth login timeout must be > 0")

        discovery = discover_mcp_oauth(
            self.mcp_url,
            timeout=self.timeout,
            headers=self.headers,
            explicit_resource=self.oauth_config.resource,
        )

        state = secrets.token_urlsafe(32)
        with _LoopbackCallbackServer(
            self.oauth_config.callback_host,
            self.oauth_config.callback_port,
            self.oauth_config.callback_path,
            expected_state=state,
        ) as callback_server:
            redirect_uri = callback_server.redirect_uri
            if self.oauth_config.client_id:
                client_id = self.oauth_config.client_id
                client_secret = self._resolve_configured_client_secret()
                auth_method = self._select_configured_auth_method(client_secret, discovery.server)
            else:
                if not discovery.server.registration_endpoint:
                    raise McpOAuthError(
                        "MCP OAuth server does not advertise registration_endpoint; "
                        "configure [slack_amy_channel.oauth].client_id"
                    )
                client_id, client_secret, auth_method = register_oauth_client(
                    discovery.server.registration_endpoint,
                    redirect_uri=redirect_uri,
                    server_metadata=discovery.server,
                    timeout=self.timeout,
                )

            code_verifier, code_challenge = generate_pkce_pair()

            if self.oauth_config.scopes:
                scope_str = " ".join(s.strip() for s in self.oauth_config.scopes if s.strip())
            elif discovery.www_authenticate_scope:
                scope_str = discovery.www_authenticate_scope
            elif discovery.protected_resource and discovery.protected_resource.scopes_supported:
                scope_str = " ".join(discovery.protected_resource.scopes_supported)
            else:
                scope_str = ""

            auth_params: dict[str, str] = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
            if scope_str:
                auth_params["scope"] = scope_str
            if discovery.resource is not None:
                auth_params["resource"] = discovery.resource

            auth_url = _append_query_params(discovery.server.authorization_endpoint, auth_params)

            if url_callback is not None:
                url_callback(auth_url)
            if open_browser:
                opener = browser_opener or webbrowser.open
                try:
                    opener(auth_url)
                except Exception as exc:
                    logger.warning(
                        "Failed to open browser for MCP OAuth login (%s)",
                        type(exc).__name__,
                    )

            cb_params = callback_server.wait_for_callback(wait_timeout)

        cb_state = cb_params.get("state", "")
        if not cb_state or not hmac.compare_digest(cb_state, state):
            raise McpOAuthError("OAuth callback state mismatch or missing")

        if cb_params.get("error"):
            err = sanitize_secret_text(
                cb_params.get("error", ""),
                secrets=(code_verifier, client_secret),
            )
            desc = sanitize_secret_text(
                cb_params.get("error_description", ""),
                secrets=(code_verifier, client_secret),
            )
            suffix = f" ({desc})" if desc else ""
            raise McpOAuthError(f"OAuth authorization denied or failed: {err}{suffix}")

        auth_code = cb_params.get("code", "").strip()
        if not auth_code:
            raise McpOAuthError("OAuth callback is missing authorization code")

        token_params: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        if discovery.resource is not None:
            token_params["resource"] = discovery.resource

        token_payload = self._request_token_grant(
            token_endpoint=discovery.server.token_endpoint,
            form_params=token_params,
            client_id=client_id,
            client_secret=client_secret,
            auth_method=auth_method,
            is_refresh=False,
            extra_secrets=(auth_code, code_verifier),
        )

        now = self._clock()
        expires_in = _parse_expires_in(token_payload.get("expires_in"))
        expires_at = (now + expires_in) if expires_in is not None else None
        access_token = _opt_str(token_payload.get("access_token"))
        assert access_token is not None

        record = OAuthTokenRecord(
            mcp_url=self.mcp_url,
            access_token=access_token,
            token_type=_opt_str(token_payload.get("token_type")) or "Bearer",
            expires_at=expires_at,
            refresh_token=_opt_str(token_payload.get("refresh_token")),
            scope=_opt_str(token_payload.get("scope")) or (scope_str or None),
            issuer=discovery.server.issuer,
            token_endpoint=discovery.server.token_endpoint,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=auth_method,
            resource=discovery.resource,
            obtained_at=now,
            updated_at=now,
        )
        with self._lock:
            self.token_store.save(self.account, record)
        return record

    def _refresh_record_locked(self, record: OAuthTokenRecord) -> OAuthTokenRecord:
        if not record.refresh_token:
            raise McpOAuthLoginRequiredError(
                "stored OAuth token has no refresh_token; interactive login required"
            )

        token_endpoint = record.token_endpoint
        resource = record.resource
        issuer = record.issuer
        if not token_endpoint:
            discovery = discover_mcp_oauth(
                self.mcp_url,
                timeout=self.timeout,
                headers=self.headers,
                explicit_resource=self.oauth_config.resource or record.resource,
            )
            token_endpoint = discovery.server.token_endpoint
            if resource is None:
                resource = discovery.resource
            if issuer is None:
                issuer = discovery.server.issuer

        client_id = record.client_id or self.oauth_config.client_id
        client_secret = record.client_secret
        if client_secret is None:
            client_secret = self._resolve_configured_client_secret()
        auth_method = record.token_endpoint_auth_method
        if not auth_method:
            auth_method = "client_secret_post" if client_secret is not None else "none"

        refresh_params: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": record.refresh_token,
        }
        if resource is not None:
            refresh_params["resource"] = resource

        token_payload = self._request_token_grant(
            token_endpoint=token_endpoint,
            form_params=refresh_params,
            client_id=client_id,
            client_secret=client_secret,
            auth_method=auth_method,
            is_refresh=True,
            extra_secrets=(record.access_token, record.refresh_token),
        )

        now = self._clock()
        expires_in = _parse_expires_in(token_payload.get("expires_in"))
        new_expires_at = (now + expires_in) if expires_in is not None else None
        new_access_token = _opt_str(token_payload.get("access_token"))
        assert new_access_token is not None

        updated = replace(
            record,
            access_token=new_access_token,
            token_type=_opt_str(token_payload.get("token_type")) or record.token_type,
            expires_at=new_expires_at,
            refresh_token=_opt_str(token_payload.get("refresh_token")) or record.refresh_token,
            scope=_opt_str(token_payload.get("scope")) or record.scope,
            issuer=issuer,
            token_endpoint=token_endpoint,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=auth_method,
            resource=resource,
            obtained_at=record.obtained_at if record.obtained_at is not None else now,
            updated_at=now,
        )
        self.token_store.save(self.account, updated)
        return updated

    def get_access_token(self, *, require_login: bool = False) -> str | None:
        """Return a valid access token, refreshing proactively if expired and possible."""
        with self._lock:
            record = self.token_store.load(self.account)
            if record is None:
                if require_login:
                    raise McpOAuthLoginRequiredError(
                        f"no stored OAuth token for {self.mcp_url}; login required"
                    )
                return None

            now = self._clock()
            if not record.is_expired(now=now, skew_seconds=60.0):
                return record.access_token

            if not record.refresh_token:
                raise McpOAuthLoginRequiredError(
                    f"OAuth access token for {self.mcp_url} is expired and has no refresh_token; "
                    "login required"
                )

            refreshed = self._refresh_record_locked(record)
            return refreshed.access_token

    def refresh_after_unauthorized(self, failed_token: str | None) -> str:
        """Reload or refresh the access token after an HTTP 401 from the MCP server."""
        with self._lock:
            record = self.token_store.load(self.account)
            if record is None:
                raise McpOAuthLoginRequiredError(
                    f"no stored OAuth token for {self.mcp_url}; login required"
                )

            now = self._clock()
            if (
                failed_token is not None
                and not hmac.compare_digest(record.access_token, failed_token)
                and not record.is_expired(now=now, skew_seconds=60.0)
            ):
                return record.access_token

            refreshed = self._refresh_record_locked(record)
            return refreshed.access_token

    def status(self) -> dict[str, Any]:
        """Return non-secret OAuth status metadata for the configured MCP endpoint."""
        with self._lock:
            record = self.token_store.load(self.account)
        base: dict[str, Any] = {
            "mcp_url": self.mcp_url,
            "account": self.account,
            "profile": self.profile,
            "token_store": self.token_store.backend_name,
            "authenticated": record is not None,
        }
        if record is None:
            base.update(
                {
                    "has_access_token": False,
                    "has_refresh_token": False,
                    "has_client_secret": False,
                    "expired": None,
                }
            )
            return base
        base.update(record.safe_status_dict(now=self._clock()))
        return base

    def logout(self) -> bool:
        """Delete any stored OAuth token record for this MCP endpoint."""
        with self._lock:
            return self.token_store.delete(self.account)


__all__ = [
    "FileTokenStore",
    "InMemoryTokenStore",
    "MacOSKeychainTokenStore",
    "McpOAuthDiscoveryError",
    "McpOAuthError",
    "McpOAuthLoginRequiredError",
    "McpOAuthManager",
    "McpOAuthStoreError",
    "OAuthDiscoveryResult",
    "OAuthProtectedResourceMetadata",
    "OAuthServerMetadata",
    "OAuthTokenRecord",
    "OAuthTokenStore",
    "build_oauth_token_store",
    "discover_mcp_oauth",
    "generate_pkce_pair",
    "normalize_mcp_url",
    "oauth_account_key",
    "parse_www_authenticate",
    "register_oauth_client",
    "sanitize_secret_text",
]
