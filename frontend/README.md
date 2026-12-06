# Academic demo frontend

Synthetic data only. Not for clinical use. This frontend is an isolated demonstration candidate, not Phase 5–8 acceptance. Backend authorization is authoritative; hiding navigation is not access control. No external messaging is implemented.

## Start

Use Node 20.19+ or 22.12+. From `frontend`, run `npm ci` and `npm run dev`. The Vite server listens on port 5173 and proxies `/api`, `/health`, `/version` and `/openapi.json` to `http://127.0.0.1:8000` by default. Set `VITE_BACKEND_ORIGIN` on the Vite process to change the server-side proxy target. Both dev and preview bind all interfaces for Arena previews: use only in a trusted demo environment. The browser uses relative URLs.

Start the existing backend separately, with its supported Python 3.12 environment, migrations and synthetic seed configured according to the repository's `scripts/powershell/setup.ps1`, `start.ps1` and `.env.example`. Use locally provisioned demo credentials; do not commit credentials or real records. Without a running backend, the app shows request errors; it does not substitute mock data. Sessions live in memory and disappear on reload.

## Scope and handoff

The doctor can select assigned patients, view timeline and observation history, and review document extraction, source text/file and fact decisions by document ID. The patient can submit check-ins and upload synthetic reports. Upload is patient-self only in the baseline API; the doctor needs a document ID from the patient. The server enforces assignment and role access. OCR verification may require opening the original source and providing confirmations and a reason; the server decides whether a decision is valid.

`src/services/workflow.ts` is the deliberately disconnected integration boundary. Arena 9 must provide exact endpoints, authentication, request/response schemas, execution state, actual provider/fallback, evidence availability, citation and doctor approval/rejection/task semantics. Wire these only after handoff and test against the integrated backend. Workflow and tasks are visibly unavailable, not fake successes. The baseline OpenAPI includes planned paths that are not mounted; it must not be treated as evidence those routes exist.

## Verification

Run `npm run typecheck`, `npm run lint`, `npm test`, `npm run build`. `npm run test:e2e` requires a locally installed Playwright Chromium and a production build; the browser smoke uses synthetic intercepted responses and does not demonstrate live backend integration. Existing system health component tests are retained independently of the application entry point.

Central integration must record the owner's emergency authorization in the relevant PR thread and `docs/roadmap/PHASE_PROGRESS.md`; this lane intentionally does not edit shared documents.
