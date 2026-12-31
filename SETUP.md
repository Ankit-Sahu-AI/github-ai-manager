# Setup Guide — `github-ai-manager`

Get your autonomous weekly GitHub repository manager running for **free** on GitHub Actions in under 5 minutes.

---

## Step 1: Create Your API Keys (2 Minutes)

### 1A. Free Google Gemini API Key
1. Open [Google AI Studio API Keys](https://aistudio.google.com/apikey).
2. Click **Create API key** and copy the key (`AIza...`).

### 1B. GitHub Personal Access Token (`GH_MANAGER_TOKEN`)
1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens** (or Classic tokens).
2. Recommended **Fine-grained token** settings:
   - **Token name:** `github-ai-manager`
   - **Expiration:** 90 days (or custom; rotate before expiry)
   - **Repository access:** **All repositories** (so newly created repos are automatically managed too)
   - **Repository permissions:**
     - **Contents:** Read and write *(read files & push maintenance branches)*
     - **Pull requests:** Read and write *(open weekly PRs)*
     - **Issues:** Read and write *(publish centralized weekly report & read your replies)*
     - **Metadata:** Read-only *(required default)*
     - **Administration:** Read and write *(optional — needed only to auto-update repo descriptions and topics)*
3. Click **Generate token** and copy it immediately.

> **Tip:** If you prefer Classic tokens, check the `repo` scope. Never commit either token to git!

---

## Step 2: Add GitHub Actions Secrets

1. Open your **`github-ai-manager`** repository on GitHub.
2. Navigate to **Settings → Secrets and variables → Actions → New repository secret**.
3. Add these **two** secrets:

| Secret Name | Value |
| :--- | :--- |
| `GEMINI_API_KEY` | Your Google Gemini API key from Step 1A |
| `GH_MANAGER_TOKEN` | Your GitHub Personal Access Token from Step 1B |

### Optional Repository Variables (No Secrets Needed)
Under **Settings → Secrets and variables → Actions → Variables**, you can optionally customize:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AUTO_APPLY_METADATA` | `true` | Auto-update missing repo descriptions & topics on live runs |
| `AUTO_CREATE_PRS` | `true` | Auto-open Pull Requests for validated patches on live runs |
| `MAX_RETRIES` | `4` | Max self-healing validation retries per file patch |
| `EXCLUDE_REPOS` | *(empty)* | Comma-separated repo names to always skip |

---

## Step 3: Run Your First Dry-Run Test

1. Open the **Actions** tab in `github-ai-manager`.
2. Select **Weekly GitHub AI Maintenance** on the left sidebar.
3. Click **Run workflow**:
   - Leave **`dry_run`** checked (`true`) for your first test.
   - Optionally enter a single repo name in **`target_repo`** to test quickly, or leave blank to audit all repos.
   - Optionally check **`post_report_in_dry_run`** to see what the weekly report Issue looks like without modifying any other repo.
4. Click **Run workflow** and open the completed run's **Summary** tab to inspect the full report!

---

## Step 4: Hands-Free Weekly Operation

Once the dry-run looks good, you don't need to touch anything else:
- GitHub Actions runs automatically every **Sunday at 09:00 AM IST (03:30 UTC)**.
- All PRs are opened on clean `ai-maintenance/weekly-YYYY-MM-DD` branches (never directly on `main`/`master`).
- One summary Issue appears in `github-ai-manager` labeled `weekly-report`.
- Reply directly to any weekly report Issue using shortcuts like `skip repo old-sandbox` or `keep model gemini-3.5-flash-lite` to guide next week's run.

---

## Troubleshooting

- **Metadata updates return 403:** Your Fine-grained PAT needs **Administration: Read and write** (or set repository variable `AUTO_APPLY_METADATA=false`).
- **Issue creation returns 403:** Ensure `GH_MANAGER_TOKEN` has **Issues: Read and write** and the repo workflow permissions allow `issues: write`.
- **Gemini quota / 429 warning:** The agent automatically spaces calls and rotates across active free-tier fallback models discovered from `models.list()`. If the entire daily free quota is exhausted, deterministic checks (model patching, secrets, syntax, clutter) still complete cleanly and the report records the warning.
