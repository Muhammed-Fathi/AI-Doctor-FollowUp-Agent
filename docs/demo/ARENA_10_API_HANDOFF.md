# Arena 10 Frontend Handoff — Academic Demo Backend API

| Field | Value |
|---|---|
| Audience | Arena 10 (React doctor & patient dashboards) |
| Backend lane | Arena 9 — branch `arena/206befbf-ai-doctor-followup-agent` |
| Base | `438108537891cd7f94cae8366d79751b59f0908d` (`main`) |
| Authority | `OWNER-AUTHORIZE-EMERGENCY-ACADEMIC-DEMO-DELIVERY` (PR #49 comment 7453560982) |
| Status | **Implemented and smoke-tested on this branch (Draft PR #58)** — existing P1–P3 routes unchanged; all 10 `/api/v1/demo/workflow/*` paths execute real F0/F1/F2 + LangGraph when enabled |
| Notice | **EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE** |

> Do not invent endpoints or fields. Every route below either already exists on `main` (§2) or is the exact isolated demonstration contract Arena 9 is implementing (§3). If a response field is `null` or an array is empty, render the unavailable/empty state honestly — never synthesize placeholder clinical content.

---

## 1. Transport, proxy, authentication and errors

### 1.1 Browser → backend proxy (required one-line Vite change in Arena 10)
Browser code must call **relative URLs only** (`/api/v1/...`, `/health`, `/version`) — never `http://localhost:8000` or `127.0.0.1:8000` from React code.
`frontend/vite.config.ts` currently proxies only `/health`, `/version`, `/openapi.json`. Add `"/api"` to **both** `server.proxy` and `preview.proxy`:

```ts
proxy: {
  "/health": { target: BACKEND_ORIGIN, changeOrigin: true },
  "/version": { target: BACKEND_ORIGIN, changeOrigin: true },
  "/openapi.json": { target: BACKEND_ORIGIN, changeOrigin: true },
  "/api": { target: BACKEND_ORIGIN, changeOrigin: true },
},
```
(`BACKEND_ORIGIN` defaults to `http://127.0.0.1:8000`.)

### 1.2 Demo enablement (backend)
The `/api/v1/demo/workflow/*` router is mounted **only** when `DEMO_MODE=true` **and** `DEMO_WORKFLOW_ENABLED=true` (and `APP_ENV` is `local` or `test`). With default settings (`DEMO_WORKFLOW_ENABLED=false`) those routes do not exist (`404`), and the default OpenAPI surface remains the unchanged 17-path P1–P3 allowlist. Call `GET /api/v1/demo/workflow/status` first; if it returns `404`, show "Demonstration workflow API is disabled on this backend (`DEMO_WORKFLOW_ENABLED=true` required)."

### 1.3 Authentication
- Login: `POST /api/v1/auth/login` → returns `access_token` (opaque bearer token). Store in memory (React state/context; avoid persisting tokens beyond session if possible).
- Every other route: header `Authorization: Bearer <access_token>`.
- `doctor_id` / `patient_id` authorization always comes from the stored session and `patient.assigned_doctor_id`, never from request bodies.
- Synthetic accounts seeded by `python -m app.services.seed` (all share the local `DEMO_SEED_PASSWORD` chosen by the owner; never hard-code a password in the repo):
  - `demo_doctor` — assigned to Demo Patients A, B, C.
  - `demo_doctor_unassigned` — doctor with zero assigned patients (negative scope test).
  - `demo_admin` — `demo_admin` role (can call `POST /api/v1/demo/reset`).
  - `demo_patient_a` → patient `11111111-1111-4111-8111-111111111111` (`DEMO-A-001`)
  - `demo_patient_b` → patient `22222222-2222-4222-8222-222222222222` (`DEMO-B-001`)
  - `demo_patient_c` → patient `33333333-3333-4333-8333-333333333333` (`DEMO-C-001`)

### 1.4 Error envelope (`application/problem+json`)
Every error (including 400 body validation) has this shape:
```json
{
  "type": "https://demo.local/errors/E_VALIDATION",
  "title": "Request validation failed",
  "status": 400,
  "code": "E_VALIDATION",
  "detail": "Neutral message, never document text.",
  "instance": "/api/v1/...",
  "request_id": "uuid",
  "details": [{"field": "document_ids", "reason": "..."}]
}
```
Codes used by this handoff:
- `401 E_UNAUTHENTICATED` — missing/expired/revoked/unknown token (identical body for all). Clear local session and show login.
- `401 E_INVALID_CREDENTIALS` — bad login.
- `403 E_FORBIDDEN` — wrong role (e.g. patient or `demo_admin` calling a doctor-only route).
- `403 E_SCOPE_VIOLATION` — authenticated caller outside patient scope (unassigned doctor, or patient requesting/completing another patient's `patient_id` or `task_id`).
- `403 E_DEMO_MODE_REQUIRED` — demo reset called with `DEMO_MODE=false`.
- `404 E_NOT_FOUND` — absent resource, or resource outside caller's scope (existence is not disclosed).
- `409 E_DUPLICATE_DOCUMENT` — identical SHA-256 already uploaded for this patient (response details carry existing `document_id` where provided; re-fetch readiness).
- `409 E_FACT_ALREADY_DECIDED` — fact already has a doctor decision.
- `409 E_VI_004_UNRESOLVED` — document printed patient ref mismatches filing; fact verification cannot clear it.
- `409 E_DEMO_RESET_BLOCKED` — workflow history exists in `app.db` (accepted B5 guard; to start clean, stop servers and re-initialize local `data/runtime/`).
- `409 E_IDEMPOTENCY_CONFLICT` — same idempotency key reused with a different payload.
- `409 E_UNVERIFIED_FACT` — `POST /runs` preflight refusal **before** F0 (zero runs persisted); `details` carries per-document `reason` and any persisted `verification_issues`. Note: `POST /runs/{id}/revalidate` on an existing `needs_verification` run that is still blocked returns **`200`** with `status: "needs_verification"` and updated `gate`, not `409`.
- `409 E_RUN_NOT_PAUSED` — decision/revalidation attempted when run is not in the required paused status.
- `409 E_APPROVAL_CONFLICT` — a different decision was already recorded for this run.
- `503 E_DATABASE_BUSY` — verified SQLite lock contention (`Retry-After: 1`); safe to retry once.
- `503 E_DEPENDENCY_MISSING` — Tesseract OCR not configured on host.
- `503 E_MODEL_UNAVAILABLE` — Ollama explicitly requested/required but unreachable/timed out and fallback disabled.

---

## 2. Existing accepted routes on `main` (reuse unchanged)

### 2.1 System & auth
| Method & path | Auth | Request | Response |
|---|---|---|---|
| `GET /health` | public | — | `{status: "ok"\|"degraded", version, db, ollama, tesseract}` (`ollama`/`tesseract`: `"ok"\|"unavailable"\|"not_configured"`) |
| `GET /version` | public | — | `{app_version, api_version: "v1", workflow_version, policy_version, git_sha}` |
| `POST /api/v1/auth/login` | public | `{username: string, password: string}` | `200 {access_token, token_type: "Bearer", expires_at: ISO, user: UserRead}` |
| `GET /api/v1/auth/me` | bearer | — | `200 UserRead` |
| `POST /api/v1/auth/logout` | bearer | — | `204` (empty body); discard token client-side |

`UserRead = {id, username, display_name, role: "doctor"|"patient"|"demo_admin", patient_id: string|null, timezone}`.

### 2.2 Doctor patient reads
| Method & path | Auth | Query | Response |
|---|---|---|---|
| `GET /api/v1/doctor/patients` | doctor | `limit` (1..50, default 20), `cursor` | `200 {items: PatientRead[], next_cursor: string\|null}` |
| `GET /api/v1/doctor/patients/{patient_id}` | assigned doctor | — | `200 PatientRead` |
| `GET /api/v1/doctor/patients/{patient_id}/timeline` | assigned doctor | — | `200 {patient_id, observations: ObservationRead[], documents: [], review_items: [], tasks: []}` — **note:** `documents` is always `[]` in the accepted P2 service; use §3.2 readiness/documents instead |
| `GET /api/v1/doctor/patients/{patient_id}/observations` | assigned doctor | `measure_type?`, `from?`, `to?`, `limit?`, `cursor?` | `200 {items: ObservationRead[], next_cursor}` |

`PatientRead = {id, display_name, external_ref: "DEMO-...", data_source: "synthetic_fixture", date_of_birth: string|null, observation_count: int, document_count: int, open_review_item_count: int}`.
`ObservationRead = {id, patient_id, measure_type: "systolic_bp"|"diastolic_bp"|"heart_rate"|"glucose", value: number, unit: "mmHg"|"bpm"|"mg/dL", measured_at: ISO, source: "patient_checkin"|"verified_document"|"seed_fixture", validation: "ok"|"ok_with_warning"|"rejected", trust_level: "self_reported_validated"|"doctor_verified", verification: {verified_by, verified_at}|null, note: string|null}`.
**UI rule:** when `trust_level === "self_reported_validated"`, label the value `(self-reported)` — never "verified".

### 2.3 Patient check-ins
| Method & path | Auth | Request / Query | Response |
|---|---|---|---|
| `GET /api/v1/patient/check-ins` | patient (self only) | `limit`, `cursor` | `200 {items: ObservationRead[], next_cursor}` |
| `POST /api/v1/patient/check-ins` | patient (self only) | Header `Idempotency-Key` (recommended, **client-generated UUID string**) + body below | `201 ObservationRead` (replay `200`) |

`CheckInCreate = {measured_at: ISO-with-timezone, measure_type, value: number > 0, unit: string, note?: string <= 500, client_request_id?: string <= 100}`. Clock-skew guard rejects `measured_at` > ~5 min ahead of server time.

### 2.4 Documents (P3)
| Method & path | Auth | Request | Response |
|---|---|---|---|
| `POST /api/v1/documents/upload` | **patient (self) only** — doctor gets `403` | `multipart/form-data`: `file` (PDF/PNG/JPEG ≤10 MiB, required), `declared_type` (optional `"application/pdf"\|"image/png"\|"image/jpeg"`), `recovery_of` (optional terminal rejected doc UUID). **No `patient_id` field** — scope is always the session's own `patient_id` | `202 {document_id, status: "pending_extraction", sha256, page_count, duplicate_ignored}` |
| `GET /api/v1/documents/{document_id}` | patient-self or assigned doctor | — | `200 DocumentMeta` |
| `GET /api/v1/documents/{document_id}/file` | patient-self or assigned doctor | — | raw bytes (`application/pdf` / image); doctor must fetch before OCR verification |
| `GET /api/v1/documents/{document_id}/extraction` | assigned doctor only | — | `200 ExtractionResponse` (`409 E_EXTRACTION_PENDING` only while `pending_extraction`) |
| `GET /api/v1/documents/{document_id}/text` | assigned doctor only | — | `200 {document_id, document_status, source_truth_notice, disclaimer, pages: [{page_index, extractor, tool_version, text, text_length, non_whitespace_chars, text_sha256, created_at}]}` |
| `POST /api/v1/documents/{document_id}/verify` | assigned doctor only | `VerifyRequest` (below) | `200 {fact: ExtractedFact, verification: VerificationRecord, document_status}` |

`DocumentMeta = {id, patient_id, filename, mime_type, sha256, size_bytes, page_count, extraction_status: "pending_extraction"|"extracted"|"needs_review"|"verified"|"failed", uploaded_at, failure_code: string|null, recovery_eligible: bool, recovered_from_document_id: string|null}`.
`ExtractedFact = {fact_id, document_id, field_name: "report_date"|"test_name"|"value"|"unit"|"reference_text", raw_text, normalized_value: string|null, unit: string|null, page_index, char_start, char_end, quality_flags: string[], confidence: number|null, verification_status: "pending"|"verified"|"rejected", requires_source_confirmation: bool, evidence: EvidenceRef}`.
`ExtractionResponse = {document_id, document_status, facts: ExtractedFact[], attempts: [{path, succeeded, error_code, duration_ms, tool_version, created_at}], verification_issues: VerificationIssue[], disclaimer, failure_code: string|null, recovered_from_document_id: string|null}`.
`VerificationIssue = {issue_id, issue_type: "VI-001".."VI-006", reason_code, blocking: true, message, document_id: string|null, fact_ids: string[], evidence: EvidenceRef[], created_at}` — **pre-verification blockers; never render as DR review items.**
`VerifyRequest = {fact_id, decision: "verified"|"corrected"|"rejected", corrected_value?: string (required iff corrected), corrected_unit?: string, reason?: string <= 300, source_image_compared?: bool, confirmed_value?: string, confirmed_unit?: string}`.
- For text-layer (`pypdf`) clean facts, `{fact_id, decision: "verified"}` is sufficient.
- For corrections: `{fact_id, decision: "corrected", corrected_value, corrected_unit?, reason}`.
- For any OCR (`tesseract`) fact: `GET /file` first in the same session, then `source_image_compared: true`, `confirmed_value`, `confirmed_unit` (when unit applies), and non-blank `reason` on corrections or confusable-digit confirmations.

---

## 3. New isolated demonstration routes (Arena 9 — `/api/v1/demo/workflow`)

Mounted only when `DEMO_MODE=true` and `DEMO_WORKFLOW_ENABLED=true`. All require `Authorization: Bearer <token>`.
Every response includes `"disclaimer": "EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE"` and `"demo_only": true`.

### 3.1 `GET /api/v1/demo/workflow/status`
**Auth:** any authenticated demo user.
**Response `200`:**
```json
{
  "enabled": true,
  "lifecycle": "single_process_sequential",
  "workflow_version": "1.0.0",
  "state_schema_version": "1.0.0",
  "policy_version": "demo-policy-1.1.0",
  "policy_status": "unapproved",
  "rules_executed": false,
  "mapping_version": "map-1.0.0",
  "as_of_utc": "2026-11-14T12:00:00Z",
  "document_free_supported": false,
  "min_verified_documents_per_run": 1,
  "max_selected_observations": 6,
  "checkpoint_persistence": "in_process_memory_only",
  "durable_demo_store": "isolated_sqlite_decisions_tasks_and_snapshots",
  "restart_recovery_supported": false,
  "drafting": {
    "ollama_configured": false,
    "ollama_base_url": "http://127.0.0.1:11434",
    "configured_model": null,
    "supported_local_model": "qwen2.5:3b-instruct",
    "fallback_enabled": true,
    "active_mode": "deterministic_fallback"
  },
  "cases": [
    {"case_id": "A_stable", "external_ref": "DEMO-A-001", "patient_id": "11111111-1111-4111-8111-111111111111", "seeded": true},
    {"case_id": "B_changed", "external_ref": "DEMO-B-001", "patient_id": "22222222-2222-4222-8222-222222222222", "seeded": true},
    {"case_id": "C_ambiguous_ocr", "external_ref": "DEMO-C-001", "patient_id": "33333333-3333-4333-8333-333333333333", "seeded": true}
  ],
  "limitations": [
    "At least one doctor-verified document is required per run (accepted F0 refuses empty or unverified selections).",
    "DR-* review-rule thresholds are unapproved and are not executed; review evidence consists of F2 verified facts, observations, comparisons and exclusions.",
    "Single-process sequential lifecycle; no multi-worker concurrency. LangGraph checkpoints live in process memory only; awaiting_decision runs re-seed clinician_approval from the isolated SQLite snapshot rather than restoring durable LangGraph checkpoints.",
    "POST /api/v1/demo/reset returns 409 E_DEMO_RESET_BLOCKED once F0 workflow history exists (accepted B5 guard)."
  ],
  "demo_only": true,
  "disclaimer": "EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE"
}
```

### 3.2 `GET /api/v1/demo/workflow/documents?patient_id=<uuid>`
**Auth:** patient (own documents; `patient_id` optional, must equal self) or assigned doctor (`patient_id` required).
**Response `200`:** `{patient_id, items: DocumentMeta[], demo_only, disclaimer}`.
Use this to populate the patient's uploaded reports (the P2 `timeline.documents` array is always empty).

### 3.3 `GET /api/v1/demo/workflow/patients/{patient_id}/readiness`
**Auth:** assigned doctor only.
**Response `200`:**
```json
{
  "patient_id": "uuid",
  "as_of_utc": "2026-11-14T12:00:00Z",
  "documents": [
    {
      "meta": { "...DocumentMeta..." : "..." },
      "active_fact_count": 4,
      "verified_fact_count": 4,
      "selectable": true,
      "blocking_reasons": [],
      "verification_issues": []
    }
  ],
  "recent_observations": [ { "...ObservationRead..." : "..." } ],
  "default_observation_ids": ["uuid-of-latest-admissible-per-measure-type"],
  "document_free_supported": false,
  "demo_only": true,
  "disclaimer": "EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE"
}
```
- `recent_observations` contains admissible observations (`validation != "rejected"`) for the patient within 365 days before `as_of_utc`, newest first.
- `default_observation_ids` is the server-suggested current set (latest admissible per measure type, at most 6). The doctor may adjust it (0..6 items); 7+ selected observations fail closed at F2.
- A document is `selectable: true` only when F0's real preflight passes (`verified`, matching printed patient ref, no open P3 issues, all active facts verified with proven doctor decisions). For Case C before doctor verification, `selectable: false`; `blocking_reasons` (`active_fact_unverified`, `document_not_verified`) and any persisted P3 `verification_issues` explain why (`verification_issues` lists persisted P3 issue rows, so it is `[]` while facts are simply still pending a doctor decision).

### 3.4 `POST /api/v1/demo/workflow/runs`
**Auth:** assigned doctor only.
**Headers:** optional `Idempotency-Key: <1..64 [A-Za-z0-9_.-]>` (if omitted, uses `X-Request-ID` or a server-generated request id).
**Request:**
```json
{
  "patient_id": "uuid",
  "document_ids": ["verified-document-uuid"],
  "observation_ids": ["current-observation-uuid"],
  "omission_document_ids": [],
  "provider": "auto"
}
```
- `document_ids`: **1..5** unique UUIDs, all `selectable: true` for this patient. `[]` is rejected (document-free execution unsupported by F0).
- `observation_ids`: **0..6** unique UUIDs of this patient's admissible observations (server rejects >6 at F2).
- `omission_document_ids`: optional (0..28) terminal rejected recovery ancestors of selected documents, each recorded with `reason_code="selected_separate_recovery_source"`.
- `provider`: `"auto"` (default: Ollama if configured and healthy, else honest deterministic fallback) | `"deterministic_fallback"` (never calls Ollama) | `"ollama"` (requires Ollama; fails honestly if unavailable and fallback is not allowed).

**Success:** `201 Created` (first execution) or `200 OK` (idempotent replay of an already-created run) returning `DemoRunView` (§3.8).
- Typical verified run executes synchronously through intake → document readiness/triage → F1 gate → F2 evidence/monitoring comparisons → review evidence → grounded draft → draft validation → `clinician_approval`, returning `status: "awaiting_decision"`.
- If F1 returns `halt`, returns `201` with `status: "needs_verification"`, `halt_reason: "unverified_facts"`, and real `gate.issues`.
- If the selected document is not verified (Case C), returns **`409 E_UNVERIFIED_FACT`** with `details: [{field: "document_ids", reason: "active_fact_unverified", "document_id": "...", "verification_issues": [...]}]` and **no run is persisted**.
- If F1 is `unavailable` or overflows (>40 blocking facts), the run fails closed as `failed_retryable` (`halt_reason: "retry_exhausted"`, `errors[]` populated; owner decision D-01 forbids fabricating a `proceed`/`halt` trace decision for an `unavailable` evaluation). If F2/S0 cannot represent producer output or a draft fails mandatory validation, the run fails closed as `failed_terminal`. Neither path has a draft, approval, or task.

### 3.5 `GET /api/v1/demo/workflow/runs?patient_id=<uuid>&status=<status>`
**Auth:** assigned doctor (`patient_id` optional filter — lists runs for assigned patients). Patient callers receive `403 E_FORBIDDEN` (patients read their approved follow-ups via §3.7, never pre-approval drafts).
**Response `200`:** `{items: DemoRunSummary[], demo_only, disclaimer}` where `DemoRunSummary = {run_id, patient_id, doctor_id, status, halt_reason, as_of_utc, provider: string|null, decision: "approve"|"edit"|"reject"|null, task_count: int, updated_at}`.

### 3.6 `GET /api/v1/demo/workflow/runs/{run_id}` and run actions
**Auth:** assigned doctor only (patient → `403 E_FORBIDDEN`).
- `GET /api/v1/demo/workflow/runs/{run_id}` → `200 DemoRunView`.
- `POST /api/v1/demo/workflow/runs/{run_id}/revalidate` → body `{}`. Only valid when `status == "needs_verification"` (otherwise `409 E_RUN_NOT_PAUSED`). Re-runs real F1 → F2 → draft if gate now proceeds; returns `200 DemoRunView`.
- `POST /api/v1/demo/workflow/runs/{run_id}/decision` → submit the genuine authenticated doctor decision:
```json
{
  "decision": "approve",
  "edited_summary": null,
  "reason": "Reviewed against synthetic source evidence.",
  "create_follow_up_task": true,
  "task_title": "In-app synthetic follow-up review",
  "task_due_date": "2026-11-21",
  "task_note": "Review the approved follow-up summary in the app (synthetic demo only)."
}
```
  - `decision`: `"approve"` | `"edit"` | `"reject"` (required).
  - `edited_summary`: required (1..4000 chars) iff `decision == "edit"`; must be `null`/omitted for `approve`/`reject`.
  - `reason`: optional, ≤500 chars.
  - `create_follow_up_task`: optional bool, default `true` for `approve`/`edit`. Must be `false`/omitted for `reject`.
  - `task_title`: optional ≤160 chars (default neutral synthetic follow-up title). `task_due_date`: optional `YYYY-MM-DD` valid calendar date. `task_note`: optional ≤500 chars.
  - **Preconditions:** run status must be `"awaiting_decision"`. Otherwise `409 E_RUN_NOT_PAUSED` (unless an identical decision is replayed on a completed run → `200` with stored result, zero duplicate tasks).
  - A conflicting second decision → `409 E_APPROVAL_CONFLICT`.
  - **Outcome:** `200 DemoRunView` with `status: "completed"`, `approval` populated. On `approve`/`edit` with task creation: `final_summary` non-null and `tasks` has exactly 1 row (derived UUIDv5 `task_id`, idempotent across double-clicks/retries). On `reject`: `final_summary: null`, `tasks: []`, zero notifications.

### 3.7 Follow-up task & patient follow-up surfaces
| Method & path | Auth | Query / Body | Response `200` |
|---|---|---|---|
| `GET /api/v1/demo/workflow/tasks` | assigned doctor (assigned patients) or patient (self only) | `patient_id?` (doctor filter; patient must match self), `status?` (`"open"\|"completed"`) | `{items: FollowUpTaskView[], demo_only, disclaimer}` |
| `POST /api/v1/demo/workflow/tasks/{task_id}/complete` | patient-self or assigned doctor | `{}` | `{task: FollowUpTaskView, demo_only, disclaimer}` (idempotent: already completed returns stored task) |
| `GET /api/v1/demo/workflow/follow-ups` | patient (self) or assigned doctor (`patient_id?`) | `patient_id?` | `{items: ApprovedFollowUpView[], demo_only, disclaimer}` |

`FollowUpTaskView = {task_id, action_key, workflow_run_id, decision_id, patient_id, doctor_id, title, due_date: string|null, note: string|null, notification_text: string|null, status: "open"|"completed", created_at: ISO, completed_at: ISO|null}`.
`ApprovedFollowUpView = {workflow_run_id, patient_id, decision_id, decision: "approve"|"edit", final_summary: string, summary_source: "approved_grounded_draft"|"doctor_edited", provider: "ollama"|"deterministic_fallback", model: string|null, execution_status: string, doctor_id, decided_at: ISO, tasks: FollowUpTaskView[], disclaimer}` — **only approved/edited runs appear here; drafts before approval and rejected runs never appear.**

### 3.8 `DemoRunView` (exact wire shape)
```json
{
  "run_id": "uuid",
  "thread_id": "uuid",
  "patient_id": "uuid",
  "doctor_id": "uuid",
  "status": "awaiting_decision",
  "current_node": "clinician_approval",
  "halt_reason": null,
  "workflow_version": "1.0.0",
  "state_schema_version": "1.0.0",
  "policy_version": "demo-policy-1.1.0",
  "policy_status": "unapproved",
  "rules_executed": false,
  "mapping_version": "map-1.0.0",
  "as_of_utc": "2026-11-14T12:00:00Z",
  "replayed": false,
  "selection": {
    "document_ids": ["uuid"],
    "observation_ids": ["uuid"],
    "omission_document_ids": [],
    "selection_fingerprint": "64-hex"
  },
  "gate": {
    "gate_evaluation_id": "uuid",
    "gate_version": "1.0.0",
    "decision": "proceed",
    "input_fingerprint_sha256": "64-hex",
    "blocking_fact_count": 0,
    "unavailable_reason": null,
    "issues": [],
    "historical_excluded_vi002_ids": []
  },
  "evidence": {
    "bridge_input_fingerprint_sha256": "64-hex",
    "history_policy": "f2-history-365d-v1",
    "verified_facts": [
      {
        "fact_id": "uuid", "document_id": "uuid",
        "field_name": "value", "normalized_value": "104", "unit": "mg/dL",
        "corrected_from_fact_id": null, "verification_status": "verified",
        "trust_basis": "doctor_verified", "patient_id": "uuid",
        "verified_by": "uuid", "verified_at": "ISO",
        "evidence": [{"kind": "document_span", "document_id": "uuid", "page_index": 0, "char_start": 10, "char_end": 13, "raw_text": "104", "extractor": "pypdf"}]
      }
    ],
    "observations": [
      {
        "observation_id": "uuid", "patient_id": "uuid",
        "role": "selected_current", "measure_type": "systolic_bp",
        "value": "158", "unit": "mmHg", "measured_at": "2026-11-03T08:00:00Z",
        "source": "patient_checkin", "validation": "ok",
        "trust_level": "self_reported_validated",
        "verified_by": null, "verified_at": null,
        "source_fact_id": null, "source_document_id": null
      }
    ],
    "comparisons": [
      {
        "current_observation_id": "uuid", "baseline_observation_id": "uuid",
        "measure_type": "systolic_bp", "unit": "mmHg", "comparable": true,
        "delta": "12", "incomparable_reason": null,
        "trust_basis": "self_reported", "history_policy": "f2-history-365d-v1",
        "current_value": "158", "baseline_value": "146",
        "evidence": [{"kind": "observation", "observation_id": "uuid"}]
      }
    ],
    "exclusions": [{"observation_id": "uuid", "reason_code": "validation_rejected"}],
    "no_current_reason": null
  },
  "review_flags": [],
  "draft": {
    "draft_id": "uuid",
    "provider": "deterministic_fallback",
    "model": null,
    "execution_status": "fallback_no_model",
    "prompt_version": "draft-v1",
    "latency_ms": 0,
    "claims": [{"text": "...", "evidence": [{"kind": "observation", "observation_id": "uuid"}]}],
    "uncertainties": ["..."],
    "not_asserted": ["No clinical interpretation, care instruction, or risk assessment is asserted."],
    "disclaimer": "EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE",
    "created_at": "ISO",
    "banner": "Template summary — local model not used",
    "dropped_claim_count": 0
  },
  "approval": null,
  "final_summary": null,
  "tasks": [],
  "events": [
    {
      "node": "fact_verify_gate", "attempt": 1,
      "started_at": "ISO", "ended_at": "ISO", "outcome": "ok",
      "tools_called": [],
      "detail": {"kind": "gate", "decision": "proceed", "blocking_fact_count": 0, "issue_types": []}
    }
  ],
  "errors": [],
  "allowed_actions": ["decision"],
  "demo_only": true,
  "disclaimer": "EDUCATIONAL / SYNTHETIC DATA / NOT FOR CLINICAL USE"
}
```
Notes for UI rendering:
- `gate`, `evidence`, `draft` are `null` until their stage actually produces them (e.g. `gate: null` before F1; `draft: null` when halted at F1).
- `allowed_actions`: `["decision"]` when `awaiting_decision`; `["revalidate"]` when `needs_verification`; `[]` when `completed` or `failed_*`.
- Numeric values inside `evidence.observations[].value`, `comparisons[].{current_value,baseline_value,delta}` are **exact decimal strings** (matching S0's `ExactDecimal` JSON serialization), e.g. `"158"`, `"12"`, `"13.4"`. `ObservationRead.value` in §2 routes is a JSON number.
- Drafts never assert clinical conclusions; the fixed non-assertion entry is `"No clinical interpretation, care instruction, or risk assessment is asserted."`. Render whatever the server returns.
- Show `draft.banner` prominently whenever non-null (fallback or degraded model), plus `provider`, `model` (or "none — deterministic template"), `execution_status`, and `disclaimer`.
- Render `review_flags` only if non-empty; in this demo it is always `[]` with `policy_status: "unapproved"` — show "Demo DR review rules not activated (policy unapproved); comparisons and exclusions shown directly from verified evidence."

---

## 4. Three synthetic demo walkthroughs

| Case | Patient | Document fixture (generated by `scripts/python/generate_p3_fixtures.py` → PDF) | Flow |
|---|---|---|---|
| **A — Verified stable** | `DEMO-A-001` (`11111111-…-111111111111`) | `report_a_clean.txt` (Hemoglobin 13.4 g/dL — verified but outside `map-1.0.0`, so document-only) or `report_a_glucose.txt` | Upload PDF as **patient** (`demo_patient_a`) → doctor verifies all 4–5 facts via `POST /verify` → `GET readiness` (`selectable: true`) → `POST /runs` with doc + `default_observation_ids` → `awaiting_decision` with exact deltas (systolic `120 → 121` `"+1"`, diastolic `79 → 80` `"+1"`, heart rate `74 → 73` `"-1"`, all `self_reported`) → `POST /decision` (`approve`) → `completed` + 1 in-app task; patient sees task & approved summary |
| **B — Changed measurements** | `DEMO-B-001` (`22222222-…-222222222222`) | `report_b_glucose.txt` (Fasting glucose 104 mg/dL, 2026-11-02) | Verify document facts → creates 1 `doctor_verified` glucose observation → `POST /runs` selecting the verified doc + latest systolic/diastolic/HR/glucose observations → `evidence.comparisons` shows systolic `146 → 158` (`delta: "12"`, `trust_basis: "self_reported"`) and glucose `98 → 104` (`trust_basis: "mixed"`) → draft cites those exact observation IDs with `(self-reported)` wording → doctor approves or edits |
| **C — Unclear / unverified document** | `DEMO-C-001` (`33333333-…-333333333333`) | `report_c_ambiguous.txt` (`Report date: 03/11/2026`, `Value: 1O5`, no unit on value) | Upload PDF → P3 `GET /extraction` shows pending facts with confusable/ambiguous `quality_flags`; `GET readiness` shows `selectable: false` + `blocking_reasons: ["active_fact_unverified", "document_not_verified"]` → `POST /runs` → **`409 E_UNVERIFIED_FACT`**, zero runs/drafts/tasks → optional correction demo: doctor corrects date `2026-11-03` and value `105` / unit `mg/dL` via `POST /verify`, verifies `test_name` → re-run `POST /runs` with a **new** `Idempotency-Key` → proceeds normally |

---

## 5. Exact backend startup, seed and local model steps (verified on this branch)

Requires Python 3.12 (`requires-python = ">=3.12,<3.13"`). Run from the repository root:

```bash
# 1) Install locked backend dependencies into an environment, e.g.:
python -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements/requirements-dev.lock   # Windows: .venv\Scripts\pip
.venv/bin/pip install --no-build-isolation --no-deps -e .

# 2) Enable the isolated demo workflow in .env (password is NEVER committed):
#    APP_ENV=local
#    DEMO_MODE=true
#    DEMO_WORKFLOW_ENABLED=true
#    DEMO_WORKFLOW_DATABASE_URL=sqlite:///data/runtime/demo_workflow.db
#    OLLAMA_BASE_URL=http://127.0.0.1:11434
#    LLM_FALLBACK_ENABLED=true
export DEMO_SEED_PASSWORD='<choose-a-local-demo-password>'

# 3) Migrate + seed accounts + upload/extract/verify synthetic Cases A, B, C:
PYTHONPATH=backend .venv/bin/python -m alembic -c backend/migrations/alembic.ini upgrade head
PYTHONPATH=backend DEMO_MODE=true .venv/bin/python -m app.services.seed
PYTHONPATH=backend .venv/bin/python scripts/python/setup_demo_workflow.py

# 4) Optional local model (skip to use the honest deterministic template fallback):
ollama pull qwen2.5:3b-instruct
#    then set OLLAMA_MODEL=qwen2.5:3b-instruct in .env

# 5) Single-process backend on loopback (Arena 10 Vite proxies /api -> 127.0.0.1:8000):
PYTHONPATH=backend .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- `setup_demo_workflow.py` is idempotent: re-running reuses identical uploads (`duplicate_reused: true`), creates zero duplicate facts or check-ins, and leaves Case C unverified.
- Run uvicorn as **one process** (`--workers 1`, default). LangGraph checkpoints live in process memory; `awaiting_decision` runs re-seed `clinician_approval` from `data/runtime/demo_workflow.db` if the process restarts, but multi-worker concurrency is not supported.
- `POST /api/v1/demo/reset` refuses with `409 E_DEMO_RESET_BLOCKED` once any run exists (accepted B5 guard). To start completely fresh, stop the server, remove `data/runtime/app.db`, `data/runtime/demo_workflow.db` and `data/runtime/uploads/`, and repeat step 3.
- `GET /health` reports `ollama: "not_configured"` when `OLLAMA_MODEL` is unset, `"ok"` when `/api/tags` lists the exact tag, and `"unavailable"` otherwise — liveness stays `"ok"` as long as `app.db` is reachable.
