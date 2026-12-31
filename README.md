# 🤖 Autonomous Weekly GitHub Repository Manager (`github-ai-manager`)

A standalone, zero-cost Python AI agent that runs every week on **GitHub Actions** to audit, heal, organize, and report on every non-archived, non-forked repository under your GitHub account — without cluttering your other repositories.

Built with **Python 3.11+**, the modern **Google GenAI Interactions API** (`google-genai >= 3.8.0`), dynamic live model discovery, atomic Git Data API Pull Requests, and a centralized recruiter-ready Issue reporting log.

---

## 🏗️ System Architecture

```mermaid
flowchart TD
    A["⏰ Weekly Cron (Sun 09:00 IST / 03:30 UTC)<br/>or Manual workflow_dispatch"] --> B["Load Config & Secret-Masked Logger"]
    B --> C["Dynamic Model Registry<br/>(Live Gemini models.list())"]
    C --> D["Read Previous Weekly Report Issue<br/>& Parse Owner Reply Comments"]
    D --> E["Discover All Active Owned Repos<br/>(Skip Archived & Forked)"]
    E --> F["Multi-Dimensional Auditor"]
    F --> F1["Hygiene: README, .gitignore,<br/>Description, Topics, Clutter"]
    F --> F2["Dynamic AI Model Audit:<br/>Deprecated / Retired Models & SDKs"]
    F --> F3["Code Health: AST/JSON/YAML/TOML,<br/>Broken Links, Secret Leak Scan"]
    F1 & F2 & F3 --> G{"Safe & Clear-Cut Fix?"}
    G -- "Ambiguous / Risky / Secret" --> H["Escalate to 🔴 High Priority<br/>& Ask Concise Question"]
    G -- "Auto-Fixable" --> I["Patcher + Self-Healing Loop<br/>(Validate → Feed Error → Retry ≤ N)"]
    I -- "Passed Validation" --> J["Atomic Maintenance Branch<br/>ai-maintenance/weekly-YYYY-MM-DD"]
    J --> K["Open Pull Request<br/>(Never Force-Pushes to main)"]
    I -- "Failed After Retries" --> H
    H & K --> L["Publish Centralized Report Issue<br/>(label: weekly-report)"]
```

---

## ✨ Key Capabilities

1. **Repository Hygiene & Respectful Documentation**
   - Audits every repository for missing/stub/broken `README.md`, missing `.gitignore`, missing description, missing GitHub topics, and accidental clutter files (`.DS_Store`, `Thumbs.db`, `__pycache__`, `*.pyc`, `*.log`, committed `.env`).
   - Preserves well-written existing `README.md` files (e.g., from Auto-GitHub-Publisher or manual authoring) untouched.

2. **Dynamic Free-Tier AI Model Patching (Zero Rot Over Time)**
   - Calls the live Gemini API (`models.list`) at runtime to discover currently active, non-deprecated free-tier models.
   - Automatically resolves its **own** active free-tier model fallback chain so the agent itself keeps running even when old models retire.
   - Scans `.py`, `.js`, `.ts`, `.jsx`, `.tsx`, `.json`, `.yaml`, `.yml`, `.toml`, and `.sh` files for hardcoded deprecated or retired Gemini/LLM model strings and fallback arrays, rewriting them surgically while deduplicating fallback chains and preserving comments and quote style.

3. **General Code, Docs & Security Scanning**
   - **Secret Exposure Detection**: Scans for hardcoded Google API keys, GitHub tokens, OpenAI/Anthropic/Stripe/Slack/HuggingFace keys, AWS keys, private keys, and committed `.env` files. **Never prints raw secret values** — only redacted rule name, file path, line number, and length.
   - **Syntax Validation**: Python AST + bytecode compile, JSON, YAML, TOML (`tomllib`), JS/TS (`node --check` + delimiter balance), and Markdown fence checks.
   - **Legacy SDK Detection**: Flags deprecated `google-generativeai`, `@google/generative-ai`, and `models.generate_content()` usage and asks before attempting breaking migrations.
   - **Broken Relative Links**: Checks Markdown links inside `README.md` against the actual repository tree.

4. **Self-Healing Agentic Verification Loop**
   - Every proposed file patch runs through `src/validator.py` (format checks + secret regression guard + truncation guard).
   - If validation fails, the exact error message is fed back into the Gemini reasoning loop to self-correct and retry (configurable `MAX_RETRIES`, default `4`).
   - If validation still fails after all retries, the unsafe edit is cleanly aborted and escalated to the report.

5. **Safe, Zero-Clutter Git Workflow**
   - **Never** force-pushes or commits untested code directly to `main`/`master`.
   - Applies all validated code/doc edits atomically onto `ai-maintenance/weekly-YYYY-MM-DD` and opens a Pull Request with validation details.
   - Controlled via `DRY_RUN` and `AUTO_APPLY_METADATA` flags (plus `AUTO_CREATE_PRS` and `EXCLUDE_REPOS`).

6. **Human-in-the-Loop Feedback ("Ask Only When Confused")**
   - Reads your reply comments on the previous `weekly-report` Issue during the next run (strictly restricted to your own GitHub login to prevent prompt injection).
   - Supports quick inline directives:
     - `skip repo <repo-name>` — skip a repository on future runs
     - `keep model <model-id>` — preserve a specific model string without replacement

7. **Centralized, Recruiter-Ready Weekly Reporting**
   - Posts **one** structured GitHub Issue per week inside `github-ai-manager` titled `Weekly GitHub Maintenance Report — YYYY-MM-DD` (`weekly-report` label):
     - 🔴 **High Priority / Needs Your Input**
     - 🟡 **Code & API Patches (PRs Opened)**
     - 🟢 **Repo Hygiene Updated**
     - ✅ **Healthy Repositories**
   - Builds an auditable, long-term engineering log right in GitHub Issues.

---

## 📁 Project Structure

```text
github-ai-manager/
├── .github/
│   └── workflows/
│       └── weekly_maintenance.yml   # Weekly cron + manual dry_run dispatch
├── src/
│   ├── __init__.py
│   ├── config.py                    # Env config loader & secret-masking log filter
│   ├── model_registry.py            # Live Gemini model discovery & fallback updater
│   ├── llm_client.py                # Resilient google-genai Interactions API client
│   ├── github_client.py             # GitHub REST client, backoff & atomic PR commits
│   ├── auditor.py                   # Hygiene, model, SDK, syntax, link & secret auditor
│   ├── patcher.py                   # Deterministic + AI self-healing patch engine
│   ├── validator.py                 # Multi-format validator & safety regression guards
│   ├── reporter.py                  # Priority Markdown reporter & feedback parser
│   └── main.py                      # Orchestrator & CLI entry point
├── tests/
│   ├── test_validator.py
│   ├── test_model_registry.py
│   ├── test_auditor.py
│   ├── test_patcher.py
│   ├── test_reporter.py
│   └── test_main.py
├── .env.example
├── .gitignore
├── pyproject.toml
├── requirements.txt
├── README.md
└── SETUP.md
```

---

## 🚀 Quick Start (Local)

```bash
git clone https://github.com/<your-username>/github-ai-manager.git
cd github-ai-manager
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your GEMINI_API_KEY and GH_MANAGER_TOKEN

# Run safe local dry-run preview (no GitHub writes)
python -m src.main --dry-run

# Inspect a single repository only
python -m src.main --dry-run --repo my-project
```

For step-by-step GitHub Actions deployment, see **[SETUP.md](SETUP.md)**.

---

## 🧪 Running Tests

```bash
pip install pytest ruff
pytest
ruff check src tests
```

---

## 🛡️ Security Guarantees

- **Zero hardcoded credentials** — reads exclusively from `.env` (local) or GitHub Actions Secrets (cloud).
- **Secret-masking log filter** — strips API keys and GitHub tokens from all log output.
- **Zero raw secret exposure in reports** — security alerts record only rule name, file path, line number, and length.
- **Owner-only comment parsing** — ignores issue comments from third-party accounts to prevent prompt injection.
- **Regression guards** — rejects patches that introduce secrets or unexpectedly truncate >55% of a file.
