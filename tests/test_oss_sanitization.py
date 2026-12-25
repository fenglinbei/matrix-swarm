"""Automated Open-Source Privacy & Secret Zero-Residue Gate.

Scans all git-tracked source/documentation/config files, reachable `git log`
author/committer metadata and commit messages, and all reachable historical
Git text blobs (`git rev-list --objects HEAD` + `git cat-file --batch`) to
guarantee zero personal emails, private domains, real names, internal machine
hostnames, or plaintext credentials leak into the open-source repository.

Security design:
1. Structural email allowlist (`@example.{com,org,net}`, `@matrix.localhost`,
   `@localhost`, `@users.noreply.github.com`) and public credential prefix /
   Shannon-entropy detectors.
2. Irreversible `PBKDF2-HMAC-SHA256` token digest matching (`salt =
   b"matrix-swarm-oss-gate-v1"`, `iterations = 2000`) over lower-cased
   alphanumeric tokens and domain suffixes — zero plaintext private vocabulary
   and zero reversible character-code tables exist anywhere in this file.
3. Full reachable Git history blob scanning enabled by default (temporarily
   skippable prior to clean-genesis squash via `MATRIX_OSS_SKIP_HISTORY_BLOBS=1`).
"""

from __future__ import annotations

import functools
import hashlib
import math
import os
from pathlib import Path
import re
import subprocess
from typing import AbstractSet, Iterable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

PBKDF2_SALT = b"matrix-swarm-oss-gate-v1"
PBKDF2_ITERATIONS = 2000

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".pdf",
        ".pyc",
        ".whl",
        ".gz",
        ".zip",
    }
)


def _seg(*parts: str) -> str:
    """Join public secret-prefix fragments so this test file self-scans cleanly."""
    return "".join(parts)


@functools.lru_cache(maxsize=65536)
def _pbkdf2_digest(token: str) -> str:
    """Compute irreversible PBKDF2-HMAC-SHA256 hex digest for a lower-cased token."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        token.lower().encode("utf-8"),
        PBKDF2_SALT,
        PBKDF2_ITERATIONS,
    ).hex()


# Irreversible PBKDF2-HMAC-SHA256 digests (salt=b"matrix-swarm-oss-gate-v1", iter=2000)
# of internal hostnames, private domains, personal handles/names, and synthetic unit-test canaries.
FORBIDDEN_TOKEN_PBKDF2: frozenset[str] = frozenset(
    {
        "287435de97ab40707a02d5db9e20e4446a30bf83730914560708cb77131ac770",
        "2a60300874a50c7476b627fdc237f4eb18fa5c3a6d734e5e0afc49d08d00f1db",
        "3153cd1b070be5791a64e624e7fd84b653e7e73110ee5542d7a613f8ffbd0507",
        "3ecb596831d2c744598c15732e539b3ccae6fe9b13bc2f2abcfda41c7de595bb",
        "439fdff1095ae0ab24927730f05205fca759db7e1faf47a71e68b727957a2795",
        "500735b3f0bebaea8c67951dc30a176f66e295b1cdb238849e8e89f8ccdad0cd",
        "835583f7066ace61b8de1d3502629277954fd2b65404fe7c48bb8be30b8a88bc",
        "91c470de6553aef54fc84a9f5592555d45e351fd992917c91574c5842c90fc6c",
        "a22c871ac849870d55fac8158a50275aaf8f2c1d46d2a5898d2856a77f96064d",
        "b1b1d2e051c6874e4170d40a929f793dee4026444b8688b41c1833495c09005c",
        "d893e2f2a1b836346f442939eb34ba11b085c5a97ad5d448ebe180bc94fe4ae7",
        "f8229f4db8e5fa315970f0258c3f97340f2cf985732f9d419238eb7090b13487",
    }
)

ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")
DOMAIN_FRAGMENT_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b")

# Public credential & private key prefix patterns (runtime-segmented so self-scan passes)
SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_private_key",
        re.compile(
            _seg("-----BE", "GIN ")
            + r"(?:RSA |OPENSSH |EC |DSA )?"
            + _seg("PRIV", "ATE KEY-----")
        ),
    ),
    (
        "anthropic_api_key",
        re.compile(_seg(r"\bsk-", "ant-", r"[A-Za-z0-9_-]{20,}\b")),
    ),
    (
        "openai_project_key",
        re.compile(_seg(r"\bsk-", "proj-", r"[A-Za-z0-9_-]{20,}\b")),
    ),
    (
        "github_pat",
        re.compile(
            _seg(r"\b(?:gh", "p|gh", "o|gh", "u|gh", "s|gh", r"r)_[A-Za-z0-9]{24,}\b")
            + r"|"
            + _seg(r"\bgit", "hub_", "pat_", r"[A-Za-z0-9_]{24,}\b")
        ),
    ),
    (
        "google_api_key",
        re.compile(_seg(r"\bAI", "za", r"[0-9A-Za-z_-]{33}\b")),
    ),
    (
        "slack_token",
        re.compile(_seg(r"\bxo", r"x[baprs]-[0-9A-Za-z-]{20,}\b")),
    ),
)

GENERIC_SK_RE = re.compile(_seg(r"\bsk-", r"[A-Za-z0-9]{24,}\b"))
MX_NODE_TOKEN_RE = re.compile(_seg(r"\bmx_", r"([0-9a-f]{32})\b"))
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"
)

# Strict allowlist of domains permitted in OSS documentation, code, tests, and git commits
SAFE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "matrix.localhost",
        "localhost",
        "users.noreply.github.com",
    }
)

SYNTHETIC_SK_PREFIXES: tuple[str, ...] = (
    _seg("sk-", "test"),
    _seg("sk-", "dummy"),
    _seg("sk-", "example"),
    _seg("sk-", "placeholder"),
    _seg("sk-", "abcdefghijkl"),
)


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    length = len(s)
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum((cnt / length) * math.log2(cnt / length) for cnt in counts.values())


def _is_synthetic_hex32(hex_part: str) -> bool:
    low = hex_part.lower()
    if len(set(low)) <= 4:
        return True
    for pattern in ("0123456789abcdef", "abcdef0123456789", "deadbeef", "cafebabe"):
        if pattern in low:
            return True
    return _shannon_entropy(low) < 2.6


def _is_safe_email_domain(domain: str) -> bool:
    d = domain.lower().strip(".")
    if d in SAFE_EMAIL_DOMAINS:
        return True
    return (
        d.endswith(".example.com")
        or d.endswith(".example.org")
        or d.endswith(".example.net")
        or d.endswith(".localhost")
    )


def scan_text_for_violations(
    text: str,
    *,
    rel_path: str,
    forbidden_digests: AbstractSet[str] = FORBIDDEN_TOKEN_PBKDF2,
) -> list[str]:
    """Scan a single text payload and return human-readable violation descriptions."""
    violations: list[str] = []
    low_text = text.lower()

    # 1. Irreversible PBKDF2-SHA256 digest matching over alphanumeric tokens & domain suffixes
    for match in ALNUM_TOKEN_RE.finditer(low_text):
        tok = match.group(0)
        if len(tok) < 3 or len(tok) > 36 or tok.isdigit():
            continue
        if _pbkdf2_digest(tok) in forbidden_digests:
            line_no = low_text.count("\n", 0, match.start()) + 1
            violations.append(
                f"{rel_path}:{line_no} [forbidden_token_pbkdf2] matched restricted identifier {tok!r}"
            )

    for match in DOMAIN_FRAGMENT_RE.finditer(low_text):
        dom = match.group(0)
        labels = dom.split(".")
        for idx in range(len(labels) - 1):
            frag = ".".join(labels[idx:])
            if 4 <= len(frag) <= 64 and _pbkdf2_digest(frag) in forbidden_digests:
                line_no = low_text.count("\n", 0, match.start()) + 1
                violations.append(
                    f"{rel_path}:{line_no} [forbidden_domain_pbkdf2] matched restricted domain {frag!r}"
                )
                break

    # 2. Explicit public secret prefix & high-entropy key patterns
    for rule_name, rx in SECRET_RULES:
        for match in rx.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            redacted = match.group(0)[:10] + "..."
            violations.append(f"{rel_path}:{line_no} [{rule_name}] plaintext secret {redacted!r}")

    for match in GENERIC_SK_RE.finditer(text):
        tok = match.group(0)
        if any(tok.lower().startswith(p) for p in SYNTHETIC_SK_PREFIXES):
            continue
        if _shannon_entropy(tok[3:]) >= 3.3:
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel_path}:{line_no} [generic_sk_key] high-entropy key '{tok[:9]}...'")

    for match in MX_NODE_TOKEN_RE.finditer(text):
        hex_payload = match.group(1)
        if not _is_synthetic_hex32(hex_payload):
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(
                f"{rel_path}:{line_no} [mx_live_node_token] non-synthetic mx_ token 'mx_{hex_payload[:6]}...'"
            )

    # 3. Strict email domain allowlist & PBKDF2 local-part/domain check
    for match in EMAIL_RE.finditer(text):
        local_part, domain = match.group(1), match.group(2)
        full_email = f"{local_part}@{domain}".lower()
        line_no = text.count("\n", 0, match.start()) + 1

        if (
            _pbkdf2_digest(local_part.lower()) in forbidden_digests
            or _pbkdf2_digest(domain.lower()) in forbidden_digests
        ):
            violations.append(f"{rel_path}:{line_no} [forbidden_email_pbkdf2] {full_email!r}")
            continue

        if _is_safe_email_domain(domain):
            continue

        violations.append(
            f"{rel_path}:{line_no} [non_example_email] disallowed email domain in {full_email!r} "
            "(allowed: @example.{com,org,net}, @matrix.localhost, @localhost, @users.noreply.github.com)"
        )

    return violations


def _git_tracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    out = subprocess.check_output(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
    )
    return [p for p in out.decode("utf-8", errors="replace").split("\x00") if p]


def _iter_git_commits(repo_root: Path = REPO_ROOT) -> Iterable[dict[str, str]]:
    fmt = "%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B%x1e"
    raw = subprocess.check_output(
        ["git", "log", "--all", f"--format={fmt}"],
        cwd=repo_root,
        text=True,
    )
    for rec in raw.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        parts = rec.split("\x00", 5)
        if len(parts) != 6:
            continue
        sha, an, ae, cn, ce, body = parts
        yield {
            "sha": sha,
            "author_name": an,
            "author_email": ae,
            "committer_name": cn,
            "committer_email": ce,
            "body": body,
        }


def scan_git_history_blobs(
    repo_root: Path = REPO_ROOT,
    *,
    forbidden_digests: AbstractSet[str] = FORBIDDEN_TOKEN_PBKDF2,
) -> list[str]:
    """Scan every reachable historical text blob across `--all` refs via `git rev-list --objects --all` + `git cat-file --batch`."""
    rev_out = subprocess.check_output(
        ["git", "rev-list", "--objects", "--all"],
        cwd=repo_root,
        text=True,
    )
    oid_to_path: dict[str, str] = {}
    for line in rev_out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(" ", 1)
        oid = parts[0]
        hint_path = parts[1] if len(parts) > 1 else ""
        oid_to_path.setdefault(oid, hint_path)

    if not oid_to_path:
        return []

    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo_root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    stdin_payload = "".join(f"{oid}\n" for oid in oid_to_path).encode("utf-8")
    out_bytes, _ = proc.communicate(stdin_payload)
    if proc.returncode != 0:
        raise RuntimeError(f"git cat-file --batch exited with status {proc.returncode}")

    violations: list[str] = []
    pos = 0
    total_len = len(out_bytes)
    while pos < total_len:
        nl = out_bytes.index(b"\n", pos)
        header = out_bytes[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        hdr_parts = header.split()
        if len(hdr_parts) < 3 or hdr_parts[1] == "missing":
            continue
        oid, obj_type, size_bytes = hdr_parts[0], hdr_parts[1], int(hdr_parts[2])
        payload = out_bytes[pos : pos + size_bytes]
        pos += size_bytes + 1  # consume trailing LF emitted by cat-file --batch

        if obj_type != "blob":
            continue
        hint_path = oid_to_path.get(oid, "")
        if hint_path and Path(hint_path).suffix.lower() in BINARY_EXTENSIONS:
            continue
        if b"\x00" in payload[:4096]:
            continue
        text = payload.decode("utf-8", errors="replace")
        label = f"git-blob:{oid[:10]}:{hint_path or '<blob>'}"
        violations.extend(
            scan_text_for_violations(text, rel_path=label, forbidden_digests=forbidden_digests)
        )

    return violations


def test_sanitization_detector_catches_leaks_and_allows_safe_placeholders() -> None:
    """Verify the scanner catches PBKDF2-hashed tokens, disallowed emails, and secrets while permitting OSS examples."""
    safe_sample = "\n".join(
        [
            "Repository: https://github.com/fenglinbei/matrix-swarm",
            "Default user: local@matrix.localhost, root@localhost",
            "Proxy user: admin@example.com, dev@corp.example.org, ci@example.net",
            "GitHub noreply: 83855492+fenglinbei@users.noreply.github.com",
            "Dummy redaction fixture: sk-test-placeholder000000000000 and mx_00000000000000000000000000000000",
        ]
    )
    assert scan_text_for_violations(safe_sample, rel_path="README.md") == []

    # Synthetic canary domain & hostname hashes stored in FORBIDDEN_TOKEN_PBKDF2
    leaked_domain = "https://gateway." + _seg("ossgatecanary", ".internal")
    assert any(
        "forbidden_domain_pbkdf2" in v
        for v in scan_text_for_violations(leaked_domain, rel_path="web/App.tsx")
    )

    leaked_host = "ssh " + _seg("ossgate", "sentinelcanary")
    assert any(
        "forbidden_token_pbkdf2" in v
        for v in scan_text_for_violations(leaked_host, rel_path="README.md")
    )

    leaked_personal_mail = "contact: " + _seg("some_real_person", "@", "gma", "il.com")
    assert any(
        "non_example_email" in v
        for v in scan_text_for_violations(leaked_personal_mail, rel_path="tests/test_sample.py")
    )

    leaked_key = _seg("sk-", "ant-", "api03-9X8w7V6u5T4r3E2w1Q0pLmNoKjIhGfEd")
    assert any("anthropic_api_key" in v for v in scan_text_for_violations(leaked_key, rel_path="config.py"))

    leaked_mx = _seg("mx_", "9f8e7d6c5b4a39281726354455667788")
    assert any("mx_live_node_token" in v for v in scan_text_for_violations(leaked_mx, rel_path="config.py"))


def test_history_blob_scanner_catches_deleted_leak_in_prior_commit(tmp_path: Path) -> None:
    """Verify `scan_git_history_blobs` detects leaks buried in overwritten/deleted historical commits."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Matrix Test",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Matrix Test",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    subprocess.check_call(["git", "init", "-q"], cwd=tmp_path, env=env)
    secret_file = tmp_path / "notes.txt"
    secret_file.write_text(
        "legacy email: " + _seg("leaked_user", "@", "gma", "il.com") + "\n",
        encoding="utf-8",
    )
    subprocess.check_call(["git", "add", "notes.txt"], cwd=tmp_path, env=env)
    subprocess.check_call(["git", "commit", "-q", "-m", "commit 1"], cwd=tmp_path, env=env)

    # Commit 2 overwrites the leak so HEAD working tree is completely clean
    secret_file.write_text("clean email: safe@example.com\n", encoding="utf-8")
    subprocess.check_call(["git", "add", "notes.txt"], cwd=tmp_path, env=env)
    subprocess.check_call(["git", "commit", "-q", "-m", "commit 2"], cwd=tmp_path, env=env)

    assert scan_text_for_violations(secret_file.read_text(encoding="utf-8"), rel_path="notes.txt") == []
    blob_violations = scan_git_history_blobs(tmp_path)
    assert any("non_example_email" in v and "notes.txt" in v for v in blob_violations)


def test_git_tracked_files_zero_privacy_or_secret_residue() -> None:
    """Scan all git-tracked text files (including this test file itself) for zero sensitive residue."""
    all_violations: list[str] = []
    tracked = _git_tracked_files()
    assert tracked, "Expected non-empty git ls-files list"
    assert "tests/test_oss_sanitization.py" in tracked or (REPO_ROOT / "tests/test_oss_sanitization.py").is_file()

    # Always include this test file itself even before `git add`, and ensure zero reversible char-code helpers
    self_text = (REPO_ROOT / "tests/test_oss_sanitization.py").read_text(encoding="utf-8")
    assert "def " + "chr_codes" not in self_text
    assert "_co" + "des(" not in self_text

    candidates = list(dict.fromkeys([*tracked, "tests/test_oss_sanitization.py"]))

    for rel_path in candidates:
        file_path = REPO_ROOT / rel_path
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            raw_bytes = file_path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw_bytes[:4096]:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        all_violations.extend(scan_text_for_violations(text, rel_path=rel_path))

    assert not all_violations, (
        f"Found {len(all_violations)} OSS privacy/secret sanitization violation(s):\n"
        + "\n".join(f"  - {v}" for v in all_violations[:50])
    )


def test_git_log_authors_and_messages_sanitized() -> None:
    """Scan git commit history (`HEAD`) metadata for personal emails, real names, private domains, or secrets."""
    violations: list[str] = []
    commits = list(_iter_git_commits())
    assert commits, "Expected at least one git commit in HEAD"

    for c in commits:
        short_sha = c["sha"][:8]
        for role, email in (("author_email", c["author_email"]), ("committer_email", c["committer_email"])):
            m = EMAIL_RE.fullmatch(email.strip())
            if not m:
                violations.append(f"commit {short_sha} [{role}] malformed email {email!r}")
                continue
            local_part, domain = m.group(1), m.group(2)
            if not _is_safe_email_domain(domain):
                violations.append(
                    f"commit {short_sha} [{role}] personal email domain not allowed in OSS history: {email!r}"
                )
            if _pbkdf2_digest(local_part.lower()) in FORBIDDEN_TOKEN_PBKDF2:
                violations.append(f"commit {short_sha} [{role}] forbidden personal handle in {email!r}")

        meta_blob = f"{c['author_name']}\n{c['committer_name']}\n{c['body']}"
        violations.extend(scan_text_for_violations(meta_blob, rel_path=f"git-commit:{short_sha}"))

    assert not violations, (
        f"Found {len(violations)} git history metadata privacy violation(s):\n"
        + "\n".join(f"  - {v}" for v in violations[:50])
    )


def test_git_reachable_history_blobs_sanitized() -> None:
    """Scan all reachable historical Git text blobs in `HEAD` (enabled by default for OSS release gate)."""
    skip_flag = os.environ.get("MATRIX_OSS_SKIP_HISTORY_BLOBS", "").strip().lower()
    if skip_flag in {"1", "true", "yes"}:
        pytest.skip("Skipped historical git blob scan via MATRIX_OSS_SKIP_HISTORY_BLOBS=1")

    violations = scan_git_history_blobs()
    assert not violations, (
        f"Found {len(violations)} historical git blob privacy/secret violation(s) "
        "(run clean-genesis squash before open-source release):\n"
        + "\n".join(f"  - {v}" for v in violations[:50])
    )
