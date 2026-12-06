# Academic demo frontend

Synthetic data only. Not for clinical use. This isolated candidate is not Phase 5–8 acceptance. Backend authorization remains authoritative. No external messaging is implemented.

## PowerShell startup (repository root, Python 3.12 and Node 22)

Choose a local throwaway password interactively; never commit credentials. The default paths are isolated synthetic local runtime files. Do not run reset against an existing populated environment; workflow history blocks reset.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes --no-deps -r requirements\requirements-dev.lock
.\.venv\Scripts\python.exe -m pip install --no-build-isolation --no-deps -e .
$env:PYTHONPATH = 'backend'
$env:APP_ENV = 'local'
$env:DEMO_MODE = 'true'
$env:DEMO_WORKFLOW_ENABLED = 'true'
$env:LLM_FALLBACK_ENABLED = 'true'
$secure = Read-Host 'Choose local synthetic demo password' -AsSecureString
$env:DEMO_SEED_PASSWORD = [System.Net.NetworkCredential]::new('', $secure).Password
.\.venv\Scripts\python.exe -m alembic -c backend\migrations\alembic.ini upgrade head
.\.venv\Scripts\python.exe -m app.services.seed
.\.venv\Scripts\python.exe scripts\python\setup_demo_workflow.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

In a second PowerShell window:

```powershell
cd frontend
npm ci --no-audit --no-fund
npm run dev
```

Open the Vite URL. The server and preview proxy `/api` to the loopback backend; `VITE_BACKEND_ORIGIN` may override the server-side target. Vite binds all interfaces for Arena previews: use only on a trusted demo network. Browser requests use relative URLs. Login as `demo_doctor` or `demo_patient_a`, `demo_patient_b`, `demo_patient_c` with the chosen password. Sessions are memory-only. Setup creates verified A/B and unverified C documents. Choose a patient, inspect Documents, then open Agent workflow to select a ready document and run. Review evidence and submit a doctor decision before any summary/task is finalized. Patient tasks and approved summaries are under Follow-up tasks.

## Scope and limitations

Runs execute the exact mounted `/api/v1/demo/workflow/*` API. Provider and policy labels come from backend status and run responses. Default fallback is deterministic, not model inference. DR review rules are unapproved and not executed in the included backend revision. No clinical interpretation or advice is produced. See `docs/demo/ARENA_10_API_HANDOFF.md` for exact contracts, source constraints and lifecycle limitations. Single-process execution only; checkpoints are in process memory and recovery is bounded by backend design. Patient upload is self-only; scoped listing replaces manual document IDs. The repository's existing API and server enforce authorization, verification, idempotency and scope.

## Verification

`npm run typecheck`, `npm run lint`, `npm test`, `npm run build`. `npm run test:e2e` runs a fixture-based browser check; setting `DEMO_E2E_PASSWORD` additionally enables the real-backend test and **writes a run, approval and task** to the synthetic backend. Playwright Chromium must be installed. `PLAYWRIGHT_CHROMIUM_EXECUTABLE` optionally selects an existing Chromium binary. Test only against an isolated synthetic database. CI does not run this live test by default.
