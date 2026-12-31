"""Automated multi-format validation and safety regression checks for proposed patches."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# High-precision secret patterns used both by auditor and patch regression checks.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("GitHub Classic Token", re.compile(r"\bgh[pousr]_[0-9A-Za-z]{36,}\b")),
    ("GitHub Fine-Grained Token", re.compile(r"\bgithub_pat_[0-9A-Za-z_]{40,}\b")),
    ("OpenAI / Anthropic Secret Key", re.compile(r"\bsk-(?:ant-)?[0-9A-Za-z\-_]{24,}\b")),
    ("AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b")),
    ("Stripe Live Secret Key", re.compile(r"\bsk_live_[0-9A-Za-z]{20,}\b")),
    ("HuggingFace Access Token", re.compile(r"\bhf_[0-9A-Za-z]{30,}\b")),
    (
        "Private Key Block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
    ),
)


@dataclass
class ValidationResult:
    """Outcome of running automated checks on candidate file content."""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)

    def summary(self) -> str:
        """Compact one-line summary for PR descriptions and reports."""
        if self.valid:
            return f"PASSED ({', '.join(self.checks_run)})"
        return f"FAILED ({'; '.join(self.errors[:3])})"


def scan_for_secrets(content: str) -> list[tuple[int, str, int]]:
    """Scan text for likely hardcoded credentials.

    Returns list of `(line_number, rule_name, secret_length)` — NEVER returns raw secret text!
    """
    findings: list[tuple[int, str, int]] = []
    for line_no, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("#", "//", "/*", "*")) and any(
            marker in stripped.lower() for marker in ("example", "placeholder", "your_", "dummy", "redacted")
        ):
            continue
        for rule_name, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(line):
                token = match.group(0)
                if _is_obvious_placeholder(token):
                    continue
                findings.append((line_no, rule_name, len(token)))
    return findings


def _is_obvious_placeholder(value: str) -> bool:
    lower = value.lower()
    placeholders = (
        "example",
        "placeholder",
        "your_api_key",
        "your_token",
        "xxxxxxxx",
        "00000000",
        "12345678",
        "dummy",
        "fake",
        "test_key",
        "redacted",
    )
    return any(p in lower for p in placeholders)


def validate_python(content: str, filename: str = "file.py") -> ValidationResult:
    """Validate Python syntax with `ast.parse` and bytecode compilation."""
    errors: list[str] = []
    checks = ["python-ast", "python-compile"]
    try:
        tree = ast.parse(content, filename=filename)
        compile(tree, filename=filename, mode="exec")
    except SyntaxError as exc:
        line = exc.lineno or "?"
        col = exc.offset or "?"
        errors.append(f"Python SyntaxError at {filename}:{line}:{col}: {exc.msg}")
    except ValueError as exc:
        errors.append(f"Python compilation error in {filename}: {exc}")
    return ValidationResult(valid=not errors, errors=errors, checks_run=checks)


def validate_json(content: str, filename: str = "file.json") -> ValidationResult:
    """Validate JSON syntax via standard library parser."""
    try:
        json.loads(content)
        return ValidationResult(valid=True, checks_run=["json-parse"])
    except json.JSONDecodeError as exc:
        return ValidationResult(
            valid=False,
            errors=[f"JSON error at {filename}:{exc.lineno}:{exc.colno}: {exc.msg}"],
            checks_run=["json-parse"],
        )


def validate_yaml(content: str, filename: str = "file.yaml") -> ValidationResult:
    """Validate YAML syntax via `yaml.safe_load`."""
    try:
        # Support multi-document YAML files cleanly.
        list(yaml.safe_load_all(content))
        return ValidationResult(valid=True, checks_run=["yaml-parse"])
    except yaml.YAMLError as exc:
        return ValidationResult(
            valid=False,
            errors=[f"YAML error in {filename}: {exc}"],
            checks_run=["yaml-parse"],
        )


def validate_toml(content: str, filename: str = "file.toml") -> ValidationResult:
    """Validate TOML syntax via stdlib `tomllib`."""
    try:
        tomllib.loads(content)
        return ValidationResult(valid=True, checks_run=["toml-parse"])
    except tomllib.TOMLDecodeError as exc:
        return ValidationResult(
            valid=False,
            errors=[f"TOML error in {filename}: {exc}"],
            checks_run=["toml-parse"],
        )


def validate_js_ts(content: str, filename: str = "file.js") -> ValidationResult:
    """Validate JavaScript/TypeScript syntax via `node --check` (for JS) and delimiter balance."""
    checks: list[str] = ["js-delimiter-balance"]
    errors: list[str] = []
    warnings: list[str] = []

    balance_err = _check_delimiter_balance(content)
    if balance_err:
        errors.append(f"JS/TS syntax error in {filename}: {balance_err}")

    ext = Path(filename).suffix.lower()
    node_path = shutil.which("node")
    if not errors and node_path and ext in {".js", ".mjs", ".cjs"}:
        checks.append("node-check")
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=ext, encoding="utf-8", delete=True
            ) as tmp:
                tmp.write(content)
                tmp.flush()
                proc = subprocess.run(
                    [node_path, "--check", tmp.name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if proc.returncode != 0:
                    stderr = (proc.stderr or proc.stdout).strip().splitlines()
                    msg = stderr[-1] if stderr else "node --check failed"
                    errors.append(f"Node syntax check failed for {filename}: {msg}")
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"Skipped node --check ({exc})")

    return ValidationResult(valid=not errors, errors=errors, warnings=warnings, checks_run=checks)


def validate_markdown(content: str, filename: str = "README.md") -> ValidationResult:
    """Validate Markdown completeness and balanced fenced code blocks."""
    checks = ["markdown-structure"]
    errors: list[str] = []
    warnings: list[str] = []

    if len(content.strip()) < 20:
        errors.append(f"{filename} is empty or far too short.")
        return ValidationResult(valid=False, errors=errors, checks_run=checks)

    fence_count = 0
    for line in content.splitlines():
        if re.match(r"^\s*```", line):
            fence_count += 1
    if fence_count % 2 != 0:
        errors.append(f"{filename} has an unclosed Markdown code fence (``` count={fence_count}).")

    if not re.search(r"^#\s+\S+", content, re.MULTILINE):
        warnings.append(f"{filename} is missing a top-level `# Title` heading.")

    return ValidationResult(valid=not errors, errors=errors, warnings=warnings, checks_run=checks)


def _check_delimiter_balance(code: str) -> str | None:
    """Lightweight lexer-aware check for balanced `()`, `[]`, `{}` in JS/TS source."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    i = 0
    n = len(code)
    in_single = in_double = in_template = in_line_comment = in_block_comment = False

    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_template:
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                in_template = False
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_template = True
            i += 1
            continue

        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return f"Unmatched closing delimiter '{ch}' at index {i}."
            stack.pop()
        i += 1

    if stack:
        return f"Unclosed delimiter '{stack[-1]}' at end of file."
    return None


def validate_file(
    path: str,
    new_content: str,
    *,
    original_content: str | None = None,
    allow_shrink: bool = False,
) -> ValidationResult:
    """Run format validation plus safety guards (truncation and secret regression)."""
    ext = Path(path).suffix.lower()
    name = Path(path).name.lower()

    if name == ".gitignore":
        res = ValidationResult(valid=bool(new_content.strip()), checks_run=["non-empty"])
        if not res.valid:
            res.errors.append(".gitignore must not be empty.")
    elif ext == ".py":
        res = validate_python(new_content, path)
    elif ext == ".json":
        res = validate_json(new_content, path)
    elif ext in {".yaml", ".yml"}:
        res = validate_yaml(new_content, path)
    elif ext == ".toml":
        res = validate_toml(new_content, path)
    elif ext in {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}:
        res = validate_js_ts(new_content, path)
    elif ext in {".md", ".markdown"}:
        res = validate_markdown(new_content, path)
    else:
        res = ValidationResult(
            valid=bool(new_content.strip()),
            errors=[] if new_content.strip() else [f"{path} is unexpectedly empty."],
            checks_run=["non-empty"],
        )

    # Guard against LLM accidentally introducing hardcoded secrets.
    res.checks_run.append("secret-regression")
    new_secrets = scan_for_secrets(new_content)
    old_secret_count = len(scan_for_secrets(original_content)) if original_content else 0
    if len(new_secrets) > old_secret_count:
        res.valid = False
        res.errors.append(
            f"Patch rejected: introduced {len(new_secrets) - old_secret_count} potential secret(s)."
        )

    # Guard against LLM accidentally truncating most of an existing source file.
    if (
        original_content is not None
        and not allow_shrink
        and len(original_content) > 400
        and len(new_content) < len(original_content) * 0.45
    ):
        res.checks_run.append("truncation-guard")
        res.valid = False
        res.errors.append(
            f"Patch rejected: file shrank drastically ({len(original_content)} -> {len(new_content)} chars)."
        )

    return res
