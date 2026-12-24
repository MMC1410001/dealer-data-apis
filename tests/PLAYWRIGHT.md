# Playwright API tests (Acme Dealer)

## Source file vs what Playwright runs

- **Edit:** `acme_test_api.txt` (your working copy / easier to diff in reviews).
- **Runs:** `acme_test_api.spec.js` (Playwright only matches `*.spec.js`).

After you change the `.txt`, sync before running:

```bash
npm run sync:playwright
```

Or manually copy `acme_test_api.txt` → `acme_test_api.spec.js`.

## Run

From repo root:

```bash
npm install
npx playwright install chromium   # once
npm run test:api                  # CLI
npm run test:api:ui               # UI mode
```

**Local API (uvicorn):** use HTTP, not HTTPS:

```bash
# default in spec is already http://127.0.0.1:8000
npm run test:api
```

**Staging/prod:**

```bash
set DEALER_API_BASE_URL=https://api.example.com
npm run test:api
```

(PowerShell: `$env:DEALER_API_BASE_URL="https://..."`)

## Optional backup

`_dep_acme_test_api.txt` is an older snapshot; not used by Playwright unless you copy it over.
