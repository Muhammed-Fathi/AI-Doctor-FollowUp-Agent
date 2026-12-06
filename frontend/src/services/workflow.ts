import { request, type Observation } from './api';

const root = '/api/v1/demo/workflow';
const enc = encodeURIComponent;
const post = (body: unknown, key?: string): RequestInit => ({method:'POST', headers: key ? {'Idempotency-Key': key} : {}, body:JSON.stringify(body)});
export interface DocumentMeta { id:string; patient_id:string; filename:string; extraction_status:string; uploaded_at:string; failure_code:string|null; recovery_eligible:boolean; recovered_from_document_id:string|null }
export interface Issue { issue_id:string; issue_type:string; message:string }
export interface Readiness { patient_id:string; as_of_utc:string; documents:{meta:DocumentMeta;active_fact_count:number;verified_fact_count:number;selectable:boolean;blocking_reasons:string[];verification_issues:Issue[]}[]; recent_observations:Observation[]; default_observation_ids:string[] }
export interface WorkflowStatus { enabled:boolean; lifecycle:string; policy_status:string; rules_executed:boolean; as_of_utc:string; limitations:string[]; drafting:{active_mode:string;configured_model:string|null;fallback_enabled:boolean} }
export interface EvidenceRef { kind:string; document_id?:string|null; observation_id?:string|null; page_index?:number|null; char_start?:number|null; char_end?:number|null; raw_text?:string|null; extractor?:string|null }
export interface Task {task_id:string; patient_id:string; title:string; status:'open'|'completed'; due_date:string|null; note:string|null; workflow_run_id:string; completed_at:string|null}
export interface RunSummary {run_id:string;patient_id:string;status:string;provider:string|null;decision:string|null;task_count:number;updated_at:string}
export interface Run {run_id:string;patient_id:string;status:string;current_node:string|null;halt_reason:string|null;policy_status:string;rules_executed:boolean;as_of_utc:string;allowed_actions:string[]; gate:{decision:string;blocking_fact_count:number;unavailable_reason:string|null;issues:unknown[]}|null; evidence:{verified_facts:{fact_id:string;document_id:string;field_name:string;normalized_value:string|null;unit:string|null;verification_status:string;evidence:EvidenceRef[]}[]; observations:{observation_id:string;measure_type:string;value:string;unit:string;trust_level:string;measured_at:string}[]; comparisons:{current_observation_id:string;baseline_observation_id:string|null;measure_type:string;unit:string;comparable:boolean;delta:string|null;incomparable_reason:string|null;trust_basis:string;current_value:string|null;baseline_value:string|null;evidence:EvidenceRef[]}[];exclusions:unknown[];no_current_reason:string|null}|null; draft:{provider:string;model:string|null;execution_status:string;banner:string|null;claims:{text:string;evidence:EvidenceRef[]}[];uncertainties:string[];not_asserted:string[];disclaimer:string}|null;approval:unknown;final_summary:string|null;tasks:Task[];events:{node:string;outcome:string;started_at:string;ended_at:string;detail:unknown;tools_called:string[]}[];errors:unknown[];review_flags:unknown[] }
export interface FollowUp {workflow_run_id:string;final_summary:string;summary_source:string;provider:string;model:string|null;execution_status:string;decided_at:string;tasks:Task[]}
export interface Decision { decision:'approve'|'edit'|'reject'; edited_summary?:string; reason?:string; create_follow_up_task?:boolean; task_title?:string; task_due_date?:string; task_note?:string }
export const workflow = {
 status:(t:string) => request<WorkflowStatus>(`${root}/status`,t),
 documents:(t:string,p?:string) => request<{items:DocumentMeta[]}>(`${root}/documents${p ? `?patient_id=${enc(p)}` : ''}`,t),
 readiness:(t:string,p:string) => request<Readiness>(`${root}/patients/${enc(p)}/readiness`,t),
 runs:(t:string,p:string) => request<{items:RunSummary[]}>(`${root}/runs?patient_id=${enc(p)}`,t),
 run:(t:string,r:string) => request<Run>(`${root}/runs/${enc(r)}`,t),
 create:(t:string,patient_id:string,document_ids:string[],observation_ids:string[],key:string) => request<Run>(`${root}/runs`,t,post({patient_id,document_ids,observation_ids,omission_document_ids:[],provider:'auto'},key)),
 revalidate:(t:string,r:string) => request<Run>(`${root}/runs/${enc(r)}/revalidate`,t,post({})),
 decision:(t:string,r:string,d:Decision) => request<Run>(`${root}/runs/${enc(r)}/decision`,t,post(d)),
 tasks:(t:string,p?:string) => request<{items:Task[]}>(`${root}/tasks${p ? `?patient_id=${enc(p)}` : ''}`,t),
 complete:(t:string,id:string) => request<{task:Task}>(`${root}/tasks/${enc(id)}/complete`,t,post({})),
 followups:(t:string,p?:string) => request<{items:FollowUp[]}>(`${root}/follow-ups${p ? `?patient_id=${enc(p)}` : ''}`,t),
};
