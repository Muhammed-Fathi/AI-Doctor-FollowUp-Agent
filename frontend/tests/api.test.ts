import { afterEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../src/services/api';

afterEach(() => vi.unstubAllGlobals());
describe('live API client request contract (fetch fixtures)', () => {
  it('sends credentials to the implemented login endpoint', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({access_token:'synthetic', user:{role:'doctor'}}), {status:200})); vi.stubGlobal('fetch',fetchMock);
    await api.login('demo_doctor','synthetic-password');
    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(path).toBe('/api/v1/auth/login'); expect(JSON.parse(init.body as string)).toEqual({username:'demo_doctor',password:'synthetic-password'}); expect(new Headers(init.headers).get('Content-Type')).toBe('application/json');
  });
  it('sends bearer authentication and preserves server authorization errors', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({code:'E_SCOPE_VIOLATION',detail:'Outside assigned scope'}), {status:403})); vi.stubGlobal('fetch',fetchMock);
    await expect(api.timeline('token','patient/1')).rejects.toThrow('Outside assigned scope (HTTP 403)');
    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit]; expect(path).toBe('/api/v1/doctor/patients/patient%2F1/timeline'); expect(new Headers(init.headers).get('Authorization')).toBe('Bearer token');
  });
  it('reports network failure rather than substituting fixture data', async () => {
    vi.stubGlobal('fetch',vi.fn().mockRejectedValue(new TypeError('network'))); await expect(api.checkins('token')).rejects.toBeInstanceOf(ApiError); await expect(api.checkins('token')).rejects.toThrow('Could not reach the backend');
  });
  it('posts multipart uploads without overriding the browser boundary', async () => {
    const f = vi.fn().mockResolvedValue(new Response(JSON.stringify({document_id:'doc',status:'pending_extraction'}),{status:202})); vi.stubGlobal('fetch',f);
    await api.upload('token',new File(['synthetic'],'report.pdf',{type:'application/pdf'})); const [,init] = f.mock.calls[0] as [string,RequestInit]; expect(init.body).toBeInstanceOf(FormData); expect(new Headers(init.headers).has('Content-Type')).toBe(false);
  });
});
