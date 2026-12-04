"""Environment and credential diagnostics (`amy-docs doctor`)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DoctorCheck:
    """Single diagnostic check reported by `amy-docs doctor`."""

    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Aggregate diagnostic report for `amy-docs` runtime and adapters."""

    checks: tuple[DoctorCheck, ...]

    @property
    def ok(self) -> bool:
        return not any(c.status == "fail" for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
        }


def _probe_binary_version(binary: str, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=5.0,
        )
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        return first[0] if first else binary
    except (OSError, subprocess.SubprocessError):
        return None


def run_doctor(
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Any = None,
    workspace_dir: Path | str | None = None,
) -> DoctorReport:
    """Inspect Python runtime, CLI dependencies, and adapter environment variables."""
    environ = env if env is not None else os.environ
    which = which_fn or shutil.which
    checks: list[DoctorCheck] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    ver_pair = (sys.version_info.major, sys.version_info.minor)
    if ver_pair >= (3, 12):
        checks.append(DoctorCheck("python", "ok", f"Python {py_ver} (>= 3.12)"))
    else:
        checks.append(
            DoctorCheck(
                "python",
                "fail",
                f"Python {py_ver} is below required 3.12",
                "Install Python 3.12+ (e.g., brew install python@3.14)",
            )
        )

    git_path = which("git")
    if git_path:
        ver = _probe_binary_version(git_path, ["--version"]) or git_path
        checks.append(DoctorCheck("git", "ok", ver))
    else:
        checks.append(
            DoctorCheck("git", "warn", "git not found on PATH", "Install git (brew install git)")
        )

    gh_path = which("gh")
    gh_token = bool(environ.get("GITHUB_TOKEN") or environ.get("GH_TOKEN"))
    gh_api = environ.get("GITHUB_API_URL", "https://api.github.com")
    if gh_token and gh_path:
        checks.append(
            DoctorCheck("github", "ok", f"GITHUB_TOKEN set and gh CLI present ({gh_api})")
        )
    elif gh_token:
        checks.append(DoctorCheck("github", "ok", f"GITHUB_TOKEN set ({gh_api})"))
    elif gh_path:
        checks.append(
            DoctorCheck("github", "ok", f"gh CLI available at {gh_path} (no GITHUB_TOKEN env)")
        )
    else:
        checks.append(
            DoctorCheck(
                "github",
                "warn",
                "Neither GITHUB_TOKEN/GH_TOKEN nor gh CLI configured",
                "Set GITHUB_TOKEN or install GitHub CLI: brew install gh && gh auth login",
            )
        )

    kaban_path = which("kaban")
    if kaban_path:
        checks.append(DoctorCheck("kaban", "ok", f"kaban CLI at {kaban_path}"))
    else:
        checks.append(
            DoctorCheck(
                "kaban",
                "warn",
                "kaban CLI not found on PATH (optional for --kaban-url close)",
                "brew install databeets/tap/kaban",
            )
        )

    conf_base = environ.get("CONFLUENCE_BASE_URL", "").strip()
    conf_token = bool(environ.get("CONFLUENCE_TOKEN", "").strip())
    conf_email = bool(environ.get("CONFLUENCE_EMAIL", "").strip())
    if conf_base and conf_token:
        auth_mode = "Basic (email+token)" if conf_email else "Bearer PAT"
        checks.append(DoctorCheck("confluence", "ok", f"{conf_base} configured ({auth_mode})"))
    else:
        missing = []
        if not conf_base:
            missing.append("CONFLUENCE_BASE_URL")
        if not conf_token:
            missing.append("CONFLUENCE_TOKEN")
        checks.append(
            DoctorCheck(
                "confluence",
                "warn",
                f"Not configured (missing: {', '.join(missing)})",
                (
                    "export CONFLUENCE_BASE_URL='https://your-org.atlassian.net/wiki' "
                    "CONFLUENCE_TOKEN='...'"
                ),
            )
        )

    scraper_dir = environ.get("GDOCS_SCRAPER_DIR", "").strip()
    if scraper_dir:
        if Path(scraper_dir).is_dir():
            checks.append(DoctorCheck("gdocs", "ok", f"Tier A scraper dir present: {scraper_dir}"))
        else:
            checks.append(
                DoctorCheck(
                    "gdocs",
                    "warn",
                    f"GDOCS_SCRAPER_DIR points to missing directory: {scraper_dir}",
                    (
                        "Point GDOCS_SCRAPER_DIR to an existing directory "
                        "or use Tier B (amy-docs pack-gdoc)"
                    ),
                )
            )
    else:
        checks.append(
            DoctorCheck(
                "gdocs",
                "warn",
                "GDOCS_SCRAPER_DIR unset (Tier B MCP -> amy-docs pack-gdoc remains available)",
                "export GDOCS_SCRAPER_DIR=/path/to/scraped-docs (optional for Tier A)",
            )
        )

    if workspace_dir is not None:
        ws = Path(workspace_dir)
        if ws.is_dir():
            checks.append(DoctorCheck("workspace", "ok", f"Workspace directory exists: {ws}"))
        else:
            checks.append(
                DoctorCheck(
                    "workspace",
                    "warn",
                    f"Workspace directory not created yet: {ws}",
                    f"amy-docs index --workspace {ws}",
                )
            )

    return DoctorReport(checks=tuple(checks))


def format_doctor_report(report: DoctorReport) -> str:
    """Format diagnostic checks for terminal display."""
    lines = ["amy-docs doctor", ""]
    for chk in report.checks:
        tag = chk.status.upper()
        lines.append(f"[{tag:4s}] {chk.name}: {chk.detail}")
        if chk.remediation:
            lines.append(f"       fix: {chk.remediation}")
    return "\n".join(lines) + "\n"
