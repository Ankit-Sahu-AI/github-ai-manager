"""Unit tests for src/validator.py."""

from __future__ import annotations

from src.validator import (
    scan_for_secrets,
    validate_file,
    validate_js_ts,
    validate_json,
    validate_markdown,
    validate_python,
    validate_toml,
    validate_yaml,
)


def test_validate_python_valid_and_invalid() -> None:
    ok = validate_python("def greet(name: str) -> str:\n    return f'hi {name}'\n", "app.py")
    assert ok.valid
    assert "python-ast" in ok.checks_run

    bad = validate_python("def broken(:\n    pass\n", "app.py")
    assert not bad.valid
    assert "SyntaxError" in bad.errors[0]


def test_validate_json_yaml_toml() -> None:
    assert validate_json('{"model": "gemini-helium"}').valid
    assert not validate_json('{"model": }').valid

    assert validate_yaml("name: test\nitems:\n  - a\n  - b\n").valid
    assert not validate_yaml("name: [unclosed\n").valid

    assert validate_toml('[project]\nname = "demo"\n').valid
    assert not validate_toml("[project\nname = demo\n").valid


def test_validate_js_ts() -> None:
    assert validate_js_ts("export const model = 'gemini-helium';\n", "index.js").valid
    bad = validate_js_ts("function foo( { return 1; }", "index.js")
    assert not bad.valid


def test_validate_markdown_checks_fences() -> None:
    good = "# My Project\n\nSome overview text here.\n\n```python\nprint('hi')\n```\n"
    assert validate_markdown(good).valid

    bad = "# My Project\n\nSome overview text here.\n\n```python\nprint('hi')\n"
    bad_res = validate_markdown(bad)
    assert not bad_res.valid
    assert "code fence" in bad_res.errors[0]


def test_scan_for_secrets_never_returns_raw_value() -> None:
    # Build synthetic tokens dynamically to avoid triggering static secret scanners.
    fake_google = "AIza" + "AbCdEfGhIjKlMnOpQrStUvWxYz987654321"
    fake_github = "ghp_" + "Z" * 36
    sample = f"API_KEY = '{fake_google}'\nTOKEN = '{fake_github}'\n"

    hits = scan_for_secrets(sample)
    assert len(hits) == 2
    assert hits[0] == (1, "Google API Key", len(fake_google))
    assert hits[1] == (2, "GitHub Classic Token", len(fake_github))
    assert fake_google not in repr(hits)
    assert fake_github not in repr(hits)


def test_validate_file_secret_regression_guard() -> None:
    fake_google = "AIza" + "Q" * 35
    original = "MODEL = 'gemini-helium'\n"
    patched = f"MODEL = 'gemini-helium'\nKEY = '{fake_google}'\n"

    res = validate_file("app.py", patched, original_content=original)
    assert not res.valid
    assert any("secret" in err.lower() for err in res.errors)


def test_validate_file_truncation_guard() -> None:
    original = "\n".join(f"x_{i} = {i}" for i in range(80))
    shrunk = "x_0 = 0\n"

    res = validate_file("big.py", shrunk, original_content=original)
    assert not res.valid
    assert any("shrank" in err.lower() for err in res.errors)
