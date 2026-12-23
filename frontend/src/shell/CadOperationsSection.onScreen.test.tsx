import { expectNoJargon } from '../testing/expectNoJargon';
/**
 * "Errors only when the user makes a mistake": a waiting request gets a card
 * only when it is about what is in front of the user -- the model on screen,
 * or the interrupted update the active Fusion document reports. Everything
 * else is one quiet line under "Other requests", and no card prints the
 * backend's bookkeeping (stages, finding ids, operation ids).
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CadReturnIngestRecord } from '../api/cadlink';
import type { CadOperationSummary } from '../api/cadOperations';
import { cadJobFixture, publishCadJobs } from '../jobs/cadSolve.fixtures';
import { jobsSocket } from '../api/jobsSocket';
import { cadRecoveryNoticesStore } from '../stores/cadRecoveryNotices';
import { useCadConnectionStore } from '../stores/cadConnection';

const coordinator = vi.hoisted(() => ({
  solveOperation: vi.fn(async () => undefined),
  approveOperation: vi.fn(async () => undefined),
  dismissOperation: vi.fn(async (_operationId: string) => undefined),
  solveOperationWithSettings: vi.fn(async () => undefined),
  reconcileOperation: vi.fn(async () => undefined),
  reportError: vi.fn(), reportStatus: vi.fn(), refresh: vi.fn(async () => undefined),
}));
vi.mock('../stores/cadWorkspace', () => ({
  cadWorkspace: { getSnapshot: () => coordinator, subscribe: () => () => undefined },
}));
vi.mock('./CadSolveInputs', () => ({ CadSolveInputs: () => null }));
vi.mock('./CadProjectPanel', () => ({ openCadProject: vi.fn() }));

const { CadOperationsSection, CurrentModelRequests } = await import('./CadOperationsSection');

const ON_SCREEN = `sha256:${'a'.repeat(64)}`;
const ELSEWHERE = `sha256:${'b'.repeat(64)}`;
const RECOVERY_ID = '82a49358-0f6d-4c1e-9d55-2b7a1c7e0f11';
const FINDING = 'finding-scope-degradation-234d57f09d7664d3';
const record = { manifest_sha256: ON_SCREEN } as CadReturnIngestRecord;

const solve = (overrides: Partial<CadOperationSummary> = {}): CadOperationSummary => ({
  operationId: 'op-screen', kind: 'prepare_and_solve', state: 'needs_user_input', stage: 'validating',
  reason: 'setup_required', message: 'Choose the solve settings … open it from File → CAD-linked designs, then press Solve now.',
  jobId: null, attemptGeneration: 1, setupRevisionId: null, preparationId: 'wgi_prep1',
  snapshot: { manifestSha256: ON_SCREEN, documentName: 'BoxHorn v10', projectLineageId: 'wgl_1' },
  legacy: false, createdAt: '2026-09-22T05:52:34Z', updatedAt: '2026-09-22T05:52:34Z',
  ...overrides,
});

const recovery = (overrides: Partial<CadOperationSummary> = {}): CadOperationSummary => ({
  ...solve(),
  operationId: RECOVERY_ID, kind: 'insert_link', state: 'recovery_required', stage: null, reason: null, message: null,
  preparationId: null, snapshot: { manifestSha256: null, documentName: '250728solana' },
  createdAt: '2026-09-20T12:12:00Z',
  ...overrides,
});

const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

function stubReview(approvals: Array<{ preparation_id: string; finding_id: string }> = []) {
  reviewApprovals = approvals;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = decodeURIComponent(String(input));
    if (url.includes('/api/cadlink/operations/')) throw new Error('operation endpoint is gone');
    if (url.endsWith('/approvals')) return json({});
    if (url.endsWith('/solve-again')) return json({ job_id: 'child' });
    return json({ findings: [{ id: FINDING, kind: 'scope-degradation', detail: 'skipped bodies: Body11', blocking: true }] });
  }));
}

let reviewIds: string[] = [FINDING];
let reviewApprovals: Array<{ preparation_id: string; finding_id: string }> = [];
function setRequests({ operations }: { operations: Record<string, CadOperationSummary> }): void {
  cadRecoveryNoticesStore.setState({ notices: Object.fromEntries(Object.values(operations).filter((item) => item.state === 'recovery_required').map((item) => [item.operationId, { id: item.operationId, kind: item.kind as 'insert_link' | 'update_link', document_id: null, document_name: item.snapshot?.documentName ?? null, created_at: item.createdAt ?? '', sequence: 1, active_document: false }])) });
  publishCadJobs(Object.values(operations).filter((item) => item.kind === 'prepare_and_solve').map((item) => {
    const job = cadJobFixture(item);
    if (job.cad_state?.preparation) job.cad_state.preparation.blocking_finding_ids = reviewIds;
    job.cad_state!.approvals = reviewApprovals;
    return job;
  }));
}
describe('operation cards for the model on screen', () => {
  let dismissed: string[] = [];
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    reviewIds = [FINDING]; reviewApprovals = [];
    vi.spyOn(jobsSocket, 'refresh').mockResolvedValue(); vi.spyOn(jobsSocket, 'refreshJobs').mockResolvedValue();
    dismissed = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      dismissed.push(url);
      return new Response(JSON.stringify({ deleted: true, job_id: 'x' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    useCadConnectionStore.invalidate();
    Object.values(coordinator).forEach((value) => { if (typeof value === 'function' && 'mockClear' in value) value.mockClear(); });
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setRequests({ operations: {} });
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  async function show(operations: CadOperationSummary[]) {
    setRequests({ operations: Object.fromEntries(operations.map((item) => [item.operationId, item])) });
    await act(async () => root.render(<CadOperationsSection record={record}/>));
    expectNoJargon(host);
  }

  const cards = () => [...host.querySelectorAll<HTMLElement>('.cad-operation')];
  const earlier = () => host.querySelector<HTMLDetailsElement>('.cad-earlier-requests');

  it('keeps waiting guidance and actions without a second solve status', async () => {
    stubReview();
    setRequests({ operations: { 'op-screen': solve() } });
    await act(async () => root.render(<CurrentModelRequests record={record}/>));
    expect(host.querySelector('.cad-operation [role="status"]')).toBeNull();
    expect(host.querySelector('.cad-operation')?.textContent).not.toContain('Waiting for you');
    expect(host.querySelector('.cad-operation')?.textContent).toContain('check the settings above');
    expect(host.querySelector('.cad-operation button[aria-label^="Dismiss"]')).not.toBeNull();
  });

  it('gives a card only to the solve of the model on screen, and one quiet line to each other request', async () => {
    await show([
      solve(),
      solve({ operationId: 'manual-solve:old', snapshot: { manifestSha256: ELSEWHERE, documentName: 'document', projectLineageId: null }, reason: 'frame_confirmation_required' }),
      recovery(),
    ]);
    // Positive control: the model on screen keeps its card.
    expect(cards().map((card) => card.dataset.operationId)).toEqual(['op-screen']);
    const disclosure = earlier()!;
    expect(disclosure.querySelector('summary')?.textContent).toBe('Other requests (2)');
    expect(disclosure.open).toBe(false);
    const lines = [...disclosure.querySelectorAll<HTMLElement>('li')];
    expect(lines.map((line) => line.dataset.operationId)).toEqual([RECOVERY_ID, 'manual-solve:old']);
    expect(lines[0].textContent).toContain('250728solana');
    expect(lines[1].textContent).toContain('document');
    // No axis chooser, no ladder and no ids for a model that is not on screen.
    expect(disclosure.querySelector('[data-action="confirm-frame"]')).toBeNull();
    expect(disclosure.textContent).not.toContain(RECOVERY_ID);
    expect(disclosure.textContent).not.toContain('Journal phase');

    await act(async () => { lines[1].querySelector<HTMLButtonElement>('button[aria-label^="Dismiss:"]')!.click(); });
    expect(dismissed).toEqual(['/api/jobs/job%3Amanual-solve%3Aold/dismiss']);
    const dismissNotice = vi.spyOn(cadRecoveryNoticesStore.getState(), 'dismiss').mockResolvedValue(undefined); dismissed = [];
    const clear = [...disclosure.querySelectorAll('button')].find((button) => button.textContent === 'Clear all')!;
    await act(async () => { clear.click(); });
    await vi.waitFor(() => expect(dismissNotice).toHaveBeenCalledOnce());
    expect(dismissNotice).toHaveBeenCalledWith(RECOVERY_ID);
    expect(dismissed).toEqual([]);
  });

  it('counts a held request for the selected return as on screen before WG has a mesh of it', async () => {
    const { useCadReturnStore } = await import('../stores/cadReturn');
    const ceiling = solve({ operationId: 'op-fine', reason: 'mesh_too_large', attention: 'question',
      snapshot: { manifestSha256: ELSEWHERE, documentName: 'Fine horn', projectLineageId: null } });
    const job = cadJobFixture(ceiling, { status: 'held', cad_return: { bundle_path: 'wgreturn/fine.wgreturn', return_id: 'wgr_fine' } });
    job.cad_state = { ...job.cad_state!, held: true, mesh_limit: { triangles: 54_739, limit: 22_000 } };
    const other = cadJobFixture(solve({ operationId: 'op-other', reason: 'mesh_too_large', attention: 'question',
      snapshot: { manifestSha256: `sha256:${'c'.repeat(64)}`, documentName: 'Fine horn', projectLineageId: null } }),
    { status: 'held', cad_return: { bundle_path: 'wgreturn/fine-2.wgreturn', return_id: 'wgr_other' } });
    other.cad_state = { ...other.cad_state!, held: true };
    // An older question about the same return, which the status line does not reach.
    const older = cadJobFixture({ ...ceiling, operationId: 'op-fine-old', createdAt: '2026-09-21T05:52:34Z' },
      { status: 'held', cad_return: { bundle_path: 'wgreturn/fine.wgreturn', return_id: 'wgr_fine' } });
    older.cad_state = { ...older.cad_state!, held: true };
    publishCadJobs([job, older, other]);
    useCadReturnStore.setState({ selectedBundle: { bundlePath: 'wgreturn/fine.wgreturn', returnId: 'wgr_fine', requestId: null,
      name: 'fine.wgreturn', documentName: 'Fine horn', readable: true, modifiedAt: '2026-10-25T10:00:00Z' } as never, ingestRecord: null });
    await act(async () => root.render(<CadOperationsSection record={null} lineQuestion={job}/>));
    // The question the status line asks (Choose…) has no card, and is not
    // "Other"; the older one it does not reach keeps its card.
    expect(cards().map((card) => card.dataset.requestId)).toEqual([older.id]);
    const lines = [...earlier()!.querySelectorAll<HTMLElement>('li')];
    expect(lines.map((line) => line.dataset.requestId)).toEqual([other.id]);
    expect([...lines[0].querySelectorAll('button')].map((button) => button.textContent)).toEqual(['Open Fine horn', 'Dismiss']);
    useCadReturnStore.setState({ selectedBundle: null });
  });

  it('shows no Other requests at all when every request is about the model on screen', async () => {
    await show([solve()]);
    expect(cards()).toHaveLength(1);
    expect(earlier()).toBeNull();
  });

  it('Check Fusion again reconciles the named mutation before refreshing status and notices (row 16)', async () => {
    useCadConnectionStore.setState({ fusionStatus: { documentName: 'Speaker', recoveryRequired: { operationId: RECOVERY_ID, phase: 'applied' } } as never });
    vi.stubGlobal('fetch', vi.fn(async () => json({ operation: recovery({ state: 'accepted' }) })));
    await show([recovery()]);
    await act(async () => cadRecoveryNoticesStore.setState({ notices: { [RECOVERY_ID]: { ...cadRecoveryNoticesStore.getState().notices[RECOVERY_ID], active_document: true } } }));
    const button = host.querySelector<HTMLButtonElement>('button[aria-label^="Check Fusion again"]')!;
    expect(button).not.toBeNull();
    await act(async () => { button.click(); });
    expect(fetch).toHaveBeenCalledWith(`/api/cadlink/operations/${RECOVERY_ID}/reconcile`, { method: 'POST' });
    expect(coordinator.refresh).toHaveBeenCalledOnce();
    expect(vi.mocked(fetch).mock.invocationCallOrder[0]).toBeLessThan(coordinator.refresh.mock.invocationCallOrder[0]);
  });

  it('makes a recovery loud only while the active Fusion document reports it, and then names the document', async () => {
    await show([recovery()]);
    expect(cards()).toHaveLength(0);
    expect(earlier()?.textContent).toContain('250728solana');

    cadRecoveryNoticesStore.setState({ notices: { [RECOVERY_ID]: { ...cadRecoveryNoticesStore.getState().notices[RECOVERY_ID], active_document: true } } });
    useCadConnectionStore.setState({ fusionStatus: { documentName: '250728solana', recoveryRequired: { operationId: RECOVERY_ID, phase: 'applied' } } as never });
    await act(async () => root.render(<CadOperationsSection record={null}/>));
    const [card] = cards();
    expect(card.dataset.operationId).toBe(RECOVERY_ID);
    expect(card.textContent).toContain('Update interrupted — recovery required · 250728solana');
    expectNoJargon(card, { forbidden: ['Journal phase', RECOVERY_ID] });
    expect(earlier()).toBeNull();
  });

  it('prints neither the stage nor, for the model on screen, the backend’s settings message', async () => {
    await show([solve()]);
    const [card] = cards();
    expect(card.querySelector('[role="status"]')?.textContent).toBe('Waiting for you · needs its solve settings');
    expect(card.textContent).not.toContain('validating');
    expect(card.textContent).not.toContain('File → CAD-linked designs');
    // Positive control: the card's own guidance remains; its action is the
    // Solve card's one Solve (M1b), never a second solving button here.
    expect(card.textContent).toContain('This model is on screen: check the settings above, then press Solve.');
    expect([...card.querySelectorAll('button')].map((button) => button.textContent)).toEqual(['Dismiss']);
  });

  it('leaves engine reasons to the Results solve progress area', async () => {
    await show([solve({ reason: 'engine_unavailable', message: 'Engines that can: bempp, beat-cpu.' })]);
    expect(cards()[0].textContent).not.toContain('Engines that can: bempp, beat-cpu.');
  });

  it('leaves an engine that cannot solve the return to Results, and keeps the card', async () => {
    await show([solve({ reason: 'engine_cannot_solve_return', message: 'BEAT · CUDA solves CAD returns only in Accurate. Choose Accurate, or Metal / AUTO.' })]);
    const text = cards()[0].textContent ?? '';
    expect(text).toContain('BoxHorn v10');
    expect([...cards()[0].querySelectorAll('button')].map(button => button.textContent)).toEqual(['Dismiss']);
    expect(text).not.toContain('the selected engine cannot solve this model');
    expect(cards()[0].querySelector('.solve-readiness')).toBeNull(); // Engine remedies belong to Results solve progress.
    expect(text).not.toContain('Choose Accurate, or Metal / AUTO.');
  });

  it('at the frame gate says it once: no repeated guidance, no finding ids, no filler, and approval named as a later step', async () => {
    stubReview();
    await show([solve({ reason: 'frame_confirmation_required', message: 'Confirm this model’s solver frame in WG first: choose the axis it radiates along.' })]);
    const [card] = cards();
    const ladder = () => [...card.querySelectorAll('.cad-operation-ladder li')].map((item) => item.textContent);
    await vi.waitFor(() => expect(ladder()).toEqual([
      'Now: its solver frame was changed meanwhile; press Solve to solve along the one in Model details.',
      'Then: approve 1 finding.',
    ]));
    expect(card.textContent).not.toContain(FINDING);
    expect(card.textContent).not.toContain('was authored in CAD. Confirm the axis');
    expect(card.textContent).not.toContain('Confirm this model’s solver frame in WG first');
    expect(card.textContent).not.toContain('submits the solve');
    expect(card.textContent).not.toContain('Confirming the frame prepares it again');
  });

  it('at the frame gate names no approval step once every finding is approved', async () => {
    stubReview([{ preparation_id: 'wgi_prep1', finding_id: FINDING }]);
    await show([solve({ reason: 'frame_confirmation_required' })]);
    const [card] = cards();
    // The review has been read (both requests answered) before the ladder is judged.
    await vi.waitFor(() => expect(vi.mocked(fetch).mock.calls).toHaveLength(1));
    await act(async () => { for (let i = 0; i < 6; i += 1) await Promise.resolve(); });
    expect([...card.querySelectorAll<HTMLElement>('.cad-operation-ladder li')].map((item) => item.dataset.gate)).toEqual(['frame']);
  });

  it('at the findings gate lists each finding in words, beside Approve and solve', async () => {
    stubReview();
    await show([solve({ reason: 'findings_need_review', message: null })]);
    const [card] = cards();
    await vi.waitFor(() => expect(card.querySelector('.cad-operation-findings')?.textContent).toBe('Part of the model was left out when Fusion sent it (skipped bodies: Body11) — WG solves the model without it. Approve to go ahead, or include it in Fusion and send the model again.'));
    expect(card.textContent).not.toContain(FINDING);
    expect([...card.querySelectorAll('button')].some((button) => button.textContent === 'Approve and solve')).toBe(true);
  });
});
