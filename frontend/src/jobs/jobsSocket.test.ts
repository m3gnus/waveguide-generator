import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { isActiveJobStatus, JobModelProtectionError, JobsSocketManager, type JobItem, type JobsWebSocketLike } from '../api/jobsSocket';
import { compareSelection, provisionalResults, resultsCache, type JobResults } from '../api/results';

class MockSocket implements JobsWebSocketLike {
  readyState = 1;
  onopen: JobsWebSocketLike['onopen'] = null;
  onmessage: JobsWebSocketLike['onmessage'] = null;
  onerror: JobsWebSocketLike['onerror'] = null;
  onclose: JobsWebSocketLike['onclose'] = null;
  sent: string[] = [];
  send(data: string) { this.sent.push(data); }
  close() { this.readyState = 3; this.onclose?.({}); }
  message(value: unknown) { this.onmessage?.({ data: JSON.stringify(value) }); }
  raw(data: string) { this.onmessage?.({ data }); }
}

function job(overrides: Partial<JobItem> = {}): JobItem {
  return {
    id: 'job-1', run_number: 1, parent_job_id: null,
    status: 'queued', progress: 0, stage: 'queued', stage_message: 'Queued',
    created_at: '2026-08-03T10:00:00Z', queued_at: '2026-08-03T10:00:00Z', started_at: null, completed_at: null,
    config_summary: { formula_type: 'OSSE', engine: 'dryrun' }, solve_options: {} as JobItem['solve_options'], has_results: false, has_mesh_artifact: false,
    label: null, error_message: null, cancellation_requested: false, mesh_stats: null, script_snapshot: null,
    design_revision: 0, polar_grid: {}, rating: null, exported_files: [], auto_export_completed_at: null,
    auto_export_formats: {}, raw_results_file: null, mesh_artifact_file: null, log_tail: [],
    ...overrides,
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

async function flush(): Promise<void> { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); }

describe('jobs websocket state machine', () => {
  beforeEach(() => { vi.useFakeTimers(); compareSelection.clear(); provisionalResults.clear(); });
  afterEach(() => { provisionalResults.clear(); vi.useRealTimers(); });

  it.each(['snapshot', 'event', 'partialResult'] as const)('keeps the exact depth boundary at %s ingress', (kind) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    const nested = (leaf: unknown) => ({
      value: Array.from({ length: kind === 'event' ? 39 : 38 }).reduce<unknown>((value) => [value], leaf),
    });
    const message = (leaf: unknown, cursor: number) => kind === 'snapshot'
      ? { v: 1, kind, epoch: 4, cursor, jobs: [job({ script_snapshot: nested(leaf) })] }
      : kind === 'event'
        ? { v: 1, kind, epoch: 4, cursor, jobId: 'job-1', type: 'metadata', payload: { changed: { script_snapshot: nested(leaf) } } }
        : { v: 1, kind, epoch: 4, jobId: 'job-1', revision: cursor, result: { frequencies: [100], metadata: nested(leaf) } };
    try {
      if (kind === 'event') socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 0, jobs: [job()] });
      socket.message(message('leaf', 1));
      expect(manager.getSnapshot().error).toBeNull();
      if (kind === 'partialResult') expect(provisionalResults.get('job-1')?.revision).toBe(1);
      else expect(manager.getSnapshot().cursor).toBe(1);
      socket.message(message({}, 2));
      expect(manager.getSnapshot().error).toBe(kind === 'event'
        ? 'Invalid jobs event message; resyncing' : `Invalid jobs ${kind} message`);
      if (kind === 'partialResult') expect(provisionalResults.get('job-1')?.revision).toBe(1);
    } finally { manager.stop(); }
  });

  it.each(['snapshot', 'event', 'partialResult'] as const)('keeps unsafe JSON refusals at %s ingress', (kind) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    let cursor = 0;
    // An event at a cursor already passed is ignored unread, so each one is new.
    const message = (value: unknown) => kind === 'snapshot'
      ? { v: 1, kind, epoch: 4, cursor: 1, jobs: [job({ script_snapshot: { value } })] }
      : kind === 'event'
        ? { v: 1, kind, epoch: 4, cursor: ++cursor, jobId: 'job-1', type: 'metadata', payload: { changed: { script_snapshot: { value } } } }
        : { v: 1, kind, epoch: 4, jobId: 'job-1', revision: 1, result: { frequencies: [100], metadata: { value } } };
    try {
      if (kind === 'event') socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 0, jobs: [job()] });
      const before = manager.getSnapshot().jobs;
      const untouched = () => {
        expect(manager.getSnapshot().jobs).toBe(before);
        if (kind === 'event') expect(manager.getSnapshot().cursor).toBe(cursor);
      };
      const unsafe = ['__proto__', 'constructor', 'prototype'].map((key) => Object.fromEntries([[key, 1]]));
      for (const value of unsafe) {
        socket.message(message([value]));
        expect(manager.getSnapshot().error).toBe(kind === 'event'
          ? 'Invalid jobs event message; resyncing' : `Invalid jobs ${kind} message`);
        untouched();
      }
      // JSON.parse accepts an overflowing exponent as Infinity; JSON.stringify would turn Infinity into null.
      socket.raw(JSON.stringify(message('overflow')).replace('"overflow"', '1e999'));
      expect(manager.getSnapshot().error).toBe(kind === 'event'
        ? 'Invalid jobs event message; resyncing' : `Invalid jobs ${kind} message`);
      untouched();
      expect(provisionalResults.get('job-1')).toBeUndefined();
      if (kind === 'event') {
        socket.message(message('safe'));
        expect(manager.getSnapshot().jobs[0].script_snapshot).toEqual({ value: 'safe' });
      }
    } finally { manager.stop(); }
  });

  it('invalidates cached payloads when retention removes availability', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'complete', has_results: true })] });
    resultsCache.set('job-1', { frequencies: [100] } as JobResults);
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 2, jobs: [job({ status: 'complete', has_results: false })] });
    expect(resultsCache.has('job-1')).toBe(false);
    manager.stop();
  });

  it('keeps a protection-blocked run until deletion explicitly bypasses protection', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn()
      .mockResolvedValueOnce(json({ detail: { code: 'model_protection_failed', message: 'Conflicting file: archive.pinned.f3d' } }, 409))
      .mockResolvedValueOnce(json({ deleted: true }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'complete' })] });
    await expect(manager.deleteJob('job-1')).rejects.toBeInstanceOf(JobModelProtectionError);
    expect(fetcher).toHaveBeenNthCalledWith(1, '/api/jobs/job-1', { method: 'DELETE' });
    expect(manager.getSnapshot().jobs).toHaveLength(1);
    await manager.deleteJob('job-1', { skipModelProtection: true });
    expect(fetcher).toHaveBeenNthCalledWith(2, '/api/jobs/job-1?skip_model_protection=true', { method: 'DELETE' });
    expect(manager.getSnapshot().jobs).toHaveLength(0);
    manager.stop();
  });

  it.each(['interior-fem', 'coupled-fem-bem'] as const)('accepts a completed %s job snapshot', (solvePath) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1,
      jobs: [{ ...job({ status: 'complete' }), solve_path: solvePath }] });
    expect(manager.getSnapshot().jobs).toHaveLength(1);
    expect(manager.getSnapshot().jobs[0].solve_path).toBe(solvePath);
    manager.stop();
  });

  it('reconnects when the server never sends hello', () => {
    const sockets: MockSocket[] = [];
    const manager = new JobsSocketManager(() => { const socket = new MockSocket(); sockets.push(socket); return socket; });
    manager.start();
    vi.advanceTimersByTime(30_000);
    expect(sockets[0].readyState).toBe(3);
    vi.advanceTimersByTime(1_000);
    expect(sockets).toHaveLength(2);
    manager.stop();
    const count = sockets.length;
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(count);
  });

  it('accepts legacy snapshots without advertising a FEM field', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1,
      jobs: [job({ status: 'complete' })] });
    const legacy = manager.getSnapshot().jobs[0];
    expect(legacy.id).toBe('job-1');
    expect(legacy.has_fem_field_artifact).toBeUndefined();
    manager.stop();
  });

  it('accepts FEM artifact availability and removes it on a retention metadata event', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1,
      jobs: [job({ status: 'complete', has_fem_field_artifact: true })] });
    expect(manager.getSnapshot().jobs[0].has_fem_field_artifact).toBe(true);
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'metadata',
      payload: { changed: { has_fem_field_artifact: false } } });
    expect(manager.getSnapshot().jobs[0].has_fem_field_artifact).toBe(false);
    manager.stop();
  });

  it('routes live frequency deltas outside the jobs list and recovers a revision gap', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toBe('/api/partial-results/job-1');
      return json({ revision: 3, result: { frequencies: [200, 400, 800] } });
    });
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job({ status: 'running' })] });
    let jobNotifications = 0;
    manager.subscribe(() => { jobNotifications += 1; });

    socket.message({ v: 1, kind: 'partialResult', epoch: 4, jobId: 'job-1', revision: 1, result: { frequencies: [200] } });
    expect(provisionalResults.get('job-1')).toMatchObject({ revision: 1, result: { frequencies: [200] } });
    expect(jobNotifications).toBe(0);
    expect(manager.getSnapshot().cursor).toBe(10);

    socket.message({ v: 1, kind: 'partialResult', epoch: 4, jobId: 'job-1', revision: 3, result: { frequencies: [800] } });
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(1);
    // Response.json() settles after a Node-version-dependent number of
    // microtasks, so poll for the recovered snapshot instead of counting them.
    await vi.waitFor(() => expect(provisionalResults.get('job-1')).toMatchObject({ revision: 3, result: { frequencies: [200, 400, 800] } }));
    expect(jobNotifications).toBe(0);
    manager.stop();
  });

  it.each([
    { setup_defaults: 'yes' }, { state: null }, { stage: 3 },
    { held: 'yes' }, { next_step: 2 }, { options: [{ id: 'retry', label: 2 }] },
    { received_at: 'invalid' }, { updated_at: false },
    { snapshot: { manifest_sha256: 3 } },
    { preparation: { preparation_id: 'prep', blocking_finding_ids: [3], report_sha256: null } },
    { approvals: [{ preparation_id: 'prep', finding_id: 3 }] },
  ])('validates cad_state from a job snapshot (%j)', (invalid) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    const state: NonNullable<JobItem['cad_state']> = {
      operation_id: 'op', state: 'received', stage: 'received', reason: null,
      message: null, job_id: null, snapshot: null, preparation: null, approvals: [],
      setup_defaults: false, frame_axis_automatic: null,
      received_at: '2026-08-03T10:00:00Z', updated_at: '2026-08-03T10:00:00Z',
    };
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [job({ cad_state: state })] });
    expect(manager.getSnapshot().jobs[0].cad_state).toEqual(state);
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 2, jobs: [{ ...job(), cad_state: { ...state, ...invalid } }] });
    expect(manager.getSnapshot().cursor).toBe(1);
    manager.stop();
  });

  it('refreshes a preparing CAD job into a held request from its stage event', async () => {
    const socket = new MockSocket();
    const state: NonNullable<JobItem['cad_state']> = {
      operation_id: 'op', state: 'needs_user_input', stage: 'preparing-mesh', reason: 'mesh_too_large',
      message: 'Choose how to continue.', job_id: null, snapshot: null, preparation: null, approvals: [],
      setup_defaults: false, frame_axis_automatic: null, held: true, next_step: 'Check mesh resolution.',
      options: [{ id: 'solve_anyway', label: 'Solve anyway' }],
      received_at: '2026-08-03T10:00:00Z', updated_at: '2026-08-03T10:00:00Z',
    };
    const held = job({ status: 'held', stage: 'held', run_number: null, cad_state: state,
      cad_intent: { type: 'cad_intent', operation_id: 'op' } });
    const fetcher = vi.fn(async () => json(held));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1,
      jobs: [{ ...held, status: 'preparing', cad_state: { ...state, held: false, state: 'processing' } }] });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 2, jobId: held.id, type: 'stage',
      payload: { stage: 'held', message: 'Waiting for you' } });
    await flush();
    await flush();
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'held', run_number: null, cad_state: state });
    expect(isActiveJobStatus('held')).toBe(false);
    manager.stop();
  });

  it('accepts a preparing job, keeps it through a snapshot, and treats it as active', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 3,
      jobs: [job({ status: 'preparing', stage: 'preparing', cad_intent: { type: 'cad_intent', operation_id: 'op_1' } })],
    });
    expect(manager.getSnapshot().jobs.map((item) => item.status)).toEqual(['preparing']);
    expect(isActiveJobStatus('preparing')).toBe(true);
    expect(isActiveJobStatus('queued')).toBe(true);
    expect(isActiveJobStatus('complete')).toBe(false);
    // A status the client does not know is still refused, so a snapshot cannot smuggle one in.
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 4, jobs: [job({ status: 'waiting' as JobItem['status'] })] });
    expect(manager.getSnapshot().jobs.map((item) => item.status)).toEqual(['preparing']);
    manager.stop();
  });

  it('accepts a solve that has no run number yet, and refuses a number that cannot be one', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    // Being prepared, or refused: it was never a run, so it has no number (the server
    // assigns one when the solve is queued).
    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 3,
      jobs: [
        job({ id: 'prep', status: 'preparing', stage: 'validating', run_number: null }),
        job({ id: 'refused', status: 'error', run_number: null }),
        job({ id: 'run', status: 'queued', run_number: 7 }),
      ],
    });
    expect(manager.getSnapshot().jobs.map((item) => [item.id, item.run_number])).toEqual(
      expect.arrayContaining([['prep', null], ['refused', null], ['run', 7]]),
    );
    // Anything else that is not a positive integer is still refused.
    for (const bad of [0, -1, 1.5, '3', undefined]) {
      socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 4, jobs: [job({ id: 'bad', run_number: bad as unknown as number })] });
      expect(manager.getSnapshot().jobs.map((item) => item.id)).not.toContain('bad');
    }
    manager.stop();
  });

  it('routes an add-in session/declaration change as an explicit CAD event', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    const changed = vi.fn();
    manager.subscribeCadOperations({ operation: vi.fn(), resync: vi.fn(), addinStatusChanged: changed });
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'cadAddinStatusChanged', epoch: 4 });
    expect(changed).toHaveBeenCalledTimes(1);
    manager.stop();
  });

  it('accepts snapshot then contiguous events and tracks live job fields', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json({ items: [job()] }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job()] });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'started', payload: { started_at: '2026-08-03T10:00:01Z' } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 12, jobId: 'job-1', type: 'stage', payload: { stage: 'solve', message: 'Solving' } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 13, jobId: 'job-1', type: 'progress', payload: { progress: .42 } });
    expect(manager.getSnapshot().cursor).toBe(13);
    expect(manager.getSnapshot().jobs[0].progress).toBe(.42);
    await flush();
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'running', stage: 'solve', stage_message: 'Solving' });
    expect(fetcher).not.toHaveBeenCalled();
    manager.stop();
  });

  it('takes the frequency count from each stage event, and none from a stage without one', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json({ items: [job()] }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10,
      jobs: [job({ status: 'running', stage: 'solve', frequency_progress: { done: 1, total: 8 } })] });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'stage',
      payload: { stage: 'solve', message: 'Solving frequency 2/8 of drive channel 1/2 (hf)', progress: .4,
        frequency_progress: { done: 2, total: 8, channel: { index: 1, count: 2 } } } });
    expect(manager.getSnapshot().jobs[0].frequency_progress).toEqual({ done: 2, total: 8, channel: { index: 1, count: 2 } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 12, jobId: 'job-1', type: 'stage',
      payload: { stage: 'postprocess', message: 'Packaging results', progress: .9 } });
    expect(manager.getSnapshot().jobs[0].frequency_progress).toBeNull();
    // A count the server could never send is refused with its event, not shown.
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 13, jobId: 'job-1', type: 'stage',
      payload: { stage: 'solve', message: 'Solving', frequency_progress: { done: 9, total: 8 } } });
    expect(manager.getSnapshot().jobs[0].frequency_progress).toBeNull();
    expect(manager.getSnapshot().jobs[0].stage).toBe('postprocess');
    manager.stop();
  });

  it('returns the faithful retry child before the coordinator refreshes the run list', async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes('/retry')
        ? json({ job_id: 'child' })
        : json({ items: [job({ id: 'child', parent_job_id: 'job-1' })], total: 1 }),
    );
    const manager = new JobsSocketManager(() => new MockSocket(), fetcher, 'ws://test/ws/jobs');

    await expect(manager.retryJob('job-1')).resolves.toBe('child');

    expect(fetcher).toHaveBeenNthCalledWith(1, '/api/jobs/job-1/retry', { method: 'POST' });
    expect(fetcher).toHaveBeenCalledOnce();
  });

  it('does not apply messages from an unsupported protocol version', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 2, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connecting', error: 'Unsupported jobs protocol message' });

    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job()] });
    socket.message({ v: 2, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'progress', payload: { progress: .9 } });
    expect(manager.getSnapshot().jobs[0].progress).toBe(0);
    expect(manager.getSnapshot().cursor).toBe(10);
    manager.stop();
  });

  it('validates hello fields before changing connection state and accepts a valid recovery', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();

    socket.raw('{not-json');
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connecting', epoch: null, error: 'Malformed jobs message' });
    socket.message(null);
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connecting', epoch: null, error: 'Malformed jobs message' });
    socket.message({ v: 1, kind: 'hello', epoch: '4', heartbeatSec: 15 });
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connecting', epoch: null, error: 'Invalid jobs hello message' });
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: '15' });
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connecting', epoch: null, error: 'Invalid jobs hello message' });

    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    expect(manager.getSnapshot()).toMatchObject({ connection: 'connected', epoch: 4, error: null });
    manager.stop();
  });

  it('rejects malformed snapshot arrays and rows without poisoning a later valid snapshot', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });

    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: {} });
    expect(manager.getSnapshot()).toMatchObject({ cursor: null, jobs: [], error: 'Invalid jobs snapshot message' });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: '1', jobs: [job()] });
    expect(manager.getSnapshot().cursor).toBeNull();
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [job({ run_number: 0 })] });
    expect(manager.getSnapshot().jobs).toEqual([]);
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [{ ...job(), log_tail: 'not-an-array' }] });
    expect(manager.getSnapshot().jobs).toEqual([]);
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [job(), job()] });
    expect(manager.getSnapshot().jobs).toEqual([]);

    const prototypeRow = JSON.parse(JSON.stringify(job())) as Record<string, unknown>;
    Object.defineProperty(prototypeRow, '__proto__', { enumerable: true, value: { polluted: true } });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [prototypeRow] });
    expect(manager.getSnapshot().jobs).toEqual([]);
    expect(({} as { polluted?: boolean }).polluted).toBeUndefined();

    socket.message({
      v: 1,
      kind: 'snapshot',
      epoch: 4,
      cursor: 2,
      jobs: [{ ...job(), future_server_field: { safe: true } }],
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 2, error: null });
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ id: 'job-1', future_server_field: { safe: true } });
    manager.stop();
  });

  it('retains a safe saved CAD setup and rejects a non-imported setup shape', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    const cadSetup = {
      type: 'imported' as const,
      ingest_id: 'wgi_saved',
      drive_channels: [{
        id: 'drive-hf', source_ids: ['source-hf'], motion: 'normal' as const,
        driver: { sd_cm2: 82, bl_t_m: 11.4, re_ohm: 5.8 },
      }],
      combine: null,
      mesh: { rigid_size_mm: 8, transition_mm: 16, source_size_mm: { 'source-hf': 2.5 } },
    };

    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 1,
      jobs: [job({ cad_setup: cadSetup })],
    });
    expect(manager.getSnapshot().jobs[0].cad_setup).toEqual(cadSetup);

    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 2,
      jobs: [job({ cad_setup: { type: 'parametric' } as never })],
    });
    expect(manager.getSnapshot()).toMatchObject({
      cursor: 1,
      error: 'Invalid jobs snapshot message',
    });
    manager.stop();
  });

  it.each([
    'return', [], {}, { bundle_path: 42, return_id: null },
    { bundle_path: 'ingest/model' }, { bundle_path: 'ingest/model', return_id: 42 },
  ])('rejects malformed CAD return identity in snapshots and event refreshes: %j', async (cadReturn) => {
    const socket = new MockSocket();
    const malformed = { ...job(), cad_return: cadReturn };
    const fetcher = vi.fn(async () => json(malformed));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [malformed] });
    expect(manager.getSnapshot()).toMatchObject({ jobs: [], error: 'Invalid jobs snapshot message' });

    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 2, jobs: [job()] });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 3, jobId: 'job-1', type: 'queued', payload: {} });
    await vi.waitFor(() => expect(manager.getSnapshot().error).toBe('Invalid job status response'));
    expect(manager.getSnapshot().jobs).toEqual([job()]);
    manager.stop();
  });

  it('accepts snapshots and status refreshes with no CAD return identity', async () => {
    const socket = new MockSocket();
    const withoutReturn = job();
    delete withoutReturn.cad_return;
    const manager = new JobsSocketManager(() => socket, vi.fn(async () => json({ ...withoutReturn, label: 'Refreshed' })), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [withoutReturn] });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 1, error: null });
    expect(manager.getSnapshot().jobs[0]).not.toHaveProperty('cad_return');
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 2, jobId: 'job-1', type: 'queued', payload: {} });
    await vi.waitFor(() => expect(manager.getSnapshot().jobs[0].label).toBe('Refreshed'));
    expect(manager.getSnapshot()).toMatchObject({ cursor: 2, error: null });
    expect(manager.getSnapshot().jobs[0]).not.toHaveProperty('cad_return');
    manager.stop();
  });

  it.each([null, { bundle_path: 'ingest/model', return_id: null },
    { bundle_path: 'ingest/model', return_id: 'wgr_new' }])('accepts CAD return identity: %j', (cadReturn) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [job({ cad_return: cadReturn })] });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 1, error: null });
    expect(manager.getSnapshot().jobs[0].cad_return).toEqual(cadReturn);
    manager.stop();
  });

  it('carries the domain decision a CAD run recorded, and refuses a malformed one', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    const cadSource = {
      ingest_id: 'wgi_saved', design_id: null, lineage_id: null, archive_stem: null,
      manifest_sha256: null, document_name: null, return_state_hash: null,
    };
    const decision = { contract: 'cad-domain-decision-v1', solver_domain: { planes: ['x0'], fraction: 'half' } };

    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 1, jobs: [job({ cad_source: { ...cadSource, domain_decision: decision } })] });
    expect(manager.getSnapshot().jobs[0].cad_source?.domain_decision).toEqual(decision);
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 2, jobs: [job({ cad_source: { ...cadSource, domain_decision: null } })] });
    expect(manager.getSnapshot().cursor).toBe(2);

    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 3,
      jobs: [job({ cad_source: { ...cadSource, domain_decision: 'half' as never } })],
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 2, error: 'Invalid jobs snapshot message' });
    manager.stop();
  });

  it('rejects malformed event cursors before applying a valid recovery event', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job({ status: 'running' })] });

    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: '11', jobId: 'job-1', type: 'progress', payload: { progress: .4 } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: -1, jobId: 'job-1', type: 'progress', payload: { progress: .4 } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: Number.MAX_SAFE_INTEGER + 1, jobId: 'job-1', type: 'progress', payload: { progress: .4 } });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 10, error: 'Invalid jobs event message' });
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ progress: 0, log_tail: [] });

    socket.message({
      v: 1,
      kind: 'event',
      epoch: 4,
      cursor: 11,
      jobId: 'job-1',
      type: 'progress',
      payload: { progress: .4, future_payload_field: ['ignored'] },
      future_envelope_field: { ignored: true },
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 11, error: null });
    expect(manager.getSnapshot().jobs[0].progress).toBe(.4);
    manager.stop();
  });

  it('resyncs malformed event payloads and then accepts valid events', async () => {
    const socket = new MockSocket();
    const authoritative = job({ status: 'running', progress: .25 });
    const fetcher = vi.fn(async () => json({ items: [authoritative], total: 1 }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job({ status: 'running' })] });

    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'progress', payload: [] });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 11, error: 'Invalid jobs event message; resyncing' });
    await vi.waitFor(() => expect(manager.getSnapshot()).toMatchObject({ cursor: 11, error: null }));
    expect(manager.getSnapshot().jobs[0].progress).toBe(.25);

    // These stale malformed replays are rejected without touching the row.
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'progress', payload: { progress: 'fast' } });
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'log', payload: { lines: ['ok', 42] } });
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ progress: .25, log_tail: [] });

    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 12, jobId: 'job-1', type: 'progress', payload: { progress: .5 } });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 12, error: null });
    expect(manager.getSnapshot().jobs[0].progress).toBe(.5);
    manager.stop();
  });

  it('whitelists metadata changes and ignores identity, lifecycle, and prototype-like keys', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json({ items: [job({ label: 'kept', rating: 5 })], total: 1 }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });
    const changed = JSON.parse(`{
      "label":"kept",
      "rating":5,
      "archive_key":"design:wgu_moved",
      "archive_folder":"Moved",
      "archive_run":"1_run",
      "archived_path":"/WG/runs/Moved/1_run",
      "exported_files":["/WG/runs/Moved/1_run/exports/one.csv"],
      "id":"attacker",
      "run_number":999,
      "status":"complete",
      "progress":1,
      "created_at":"2099-01-01T00:00:00Z",
      "log_tail":["forged"],
      "__proto__":{"polluted":true},
      "prototype":{"polluted":true},
      "constructor":{"prototype":{"polluted":true}}
    }`) as Record<string, unknown>;

    socket.message({
      v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'metadata', payload: { changed },
    });

    expect(manager.getSnapshot().jobs[0]).toMatchObject({
      id: 'job-1', run_number: 1, status: 'queued', progress: 0,
      created_at: '2026-08-03T10:00:00Z', log_tail: [], label: 'kept', rating: 5,
      archive_key: 'design:wgu_moved', archive_folder: 'Moved', archive_run: '1_run',
      archived_path: '/WG/runs/Moved/1_run', exported_files: ['/WG/runs/Moved/1_run/exports/one.csv'],
    });
    expect(({} as { polluted?: boolean }).polluted).toBeUndefined();

    socket.message({
      v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'job-1', type: 'metadata', payload: { changed: { label: [] } },
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 3, error: 'Invalid jobs event message; resyncing' });
    expect(manager.getSnapshot().jobs[0].label).toBe('kept');
    await vi.waitFor(() => expect(manager.getSnapshot()).toMatchObject({ cursor: 3, error: null }));
    manager.stop();
  });

  it('resyncs through HTTP for an unknown future event type', async () => {
    const socket = new MockSocket();
    const authoritative = job({ status: 'complete', progress: 1, has_results: true });
    const fetcher = vi.fn(async () => json({ items: [authoritative], total: 1 }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });

    socket.message({
      v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'archived', payload: { future: ['shape'] },
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 2 });
    expect(manager.getSnapshot().error).toContain('Unsupported jobs event type');
    await vi.waitFor(() => expect(manager.getSnapshot()).toMatchObject({
      cursor: 2, error: null, jobs: [expect.objectContaining({ status: 'complete', progress: 1 })],
    }));
    expect(fetcher).toHaveBeenCalledWith('/api/jobs?limit=200&offset=0', { signal: expect.any(AbortSignal) });
    manager.stop();
  });

  it('rejects malformed partial results before accepting a valid replacement', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'running' })] });

    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 0, result: { frequencies: [200] } });
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, snapshot: 'yes', result: { frequencies: [200] } });
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, result: { frequencies: '200' } });
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, result: { frequencies: [200], channels: [] } });
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, result: { frequencies: [200], spl_on_axis: [] } });
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, result: { frequencies: [200], directivity: { horizontal: 'wide' } } });
    socket.message({
      v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1,
      result: {
        result_kind: 'multi_channel', result_contract_version: 999,
        frequencies: [200], channels: { hf: { frequencies: [200] } }, channel_order: ['hf'],
      },
    });
    const prototypeResult = JSON.parse('{"frequencies":[200],"__proto__":{"polluted":true}}');
    socket.message({ v: 1, kind: 'partialResult', epoch: 1, jobId: 'job-1', revision: 1, result: prototypeResult });
    expect(provisionalResults.get('job-1')).toBeUndefined();
    expect(manager.getSnapshot()).toMatchObject({ cursor: 1, error: 'Invalid jobs partialResult message' });

    socket.message({
      v: 1,
      kind: 'partialResult',
      epoch: 1,
      jobId: 'job-1',
      revision: 1,
      result: {
        result_kind: 'multi_channel',
        result_contract_version: 2,
        frequencies: [200],
        spl_on_axis: { frequencies: [200], spl: [90], phase_degrees: [0] },
        directivity: { horizontal: [[[0, [1, 0]]]], vertical: [[[0, 0]]] },
        di: { frequencies: [200], di: { horizontal: [6], vertical: [5] } },
        channels: { combined: { frequencies: [200], impedance: { frequencies: [200], real: [1], imaginary: [0] } } },
        channel_order: ['combined'],
      },
    });
    expect(provisionalResults.get('job-1')).toMatchObject({
      revision: 1,
      result: { frequencies: [200], channel_order: ['combined'] },
    });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 1, error: null });
    manager.stop();
  });

  it('does not notify subscribers when an event changes nothing', () => {
    // Four components subscribe to this store, and one of them rebuilds every
    // open ECharts option. A repeated progress value used to re-render all of
    // them, several times a second, for the whole duration of a solve.
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job({ status: 'running', progress: .5 })] });

    let notifications = 0;
    manager.subscribe(() => { notifications += 1; });
    const before = manager.getSnapshot();

    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'job-1', type: 'progress', payload: { progress: .5 } });
    expect(notifications).toBe(0);
    // The cursor still advances -- it just does not wake anybody on its own.
    expect(manager.getSnapshot().cursor).toBe(11);
    expect(manager.getSnapshot().jobs[0]).toBe(before.jobs[0]);

    // A real change still propagates, with fresh identities.
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 12, jobId: 'job-1', type: 'progress', payload: { progress: .75 } });
    expect(notifications).toBe(1);
    expect(manager.getSnapshot().jobs[0].progress).toBe(.75);
    expect(manager.getSnapshot().jobs[0]).not.toBe(before.jobs[0]);
    manager.stop();
  });

  it('keeps list order stable across patches, since created_at cannot change', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({
      v: 1, kind: 'snapshot', epoch: 4, cursor: 10,
      jobs: [
        job({ id: 'newer', created_at: '2026-08-03T12:00:00Z' }),
        job({ id: 'older', created_at: '2026-08-03T10:00:00Z' }),
      ],
    });
    expect(manager.getSnapshot().jobs.map((item) => item.id)).toEqual(['newer', 'older']);
    socket.message({ v: 1, kind: 'event', epoch: 4, cursor: 11, jobId: 'older', type: 'progress', payload: { progress: .9 } });
    expect(manager.getSnapshot().jobs.map((item) => item.id)).toEqual(['newer', 'older']);
    manager.stop();
  });

  it('splits multiline log chunks into bounded individual tail lines', () => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 10, jobs: [job({ log_tail: ['existing'] })] });
    const lines = Array.from({ length: 32 }, (_, index) => `line-${index + 1}`);
    socket.message({
      v: 1,
      kind: 'event',
      epoch: 4,
      cursor: 11,
      jobId: 'job-1',
      type: 'log',
      // New servers preserve every logical line in `lines`; `chunk` remains a
      // single-line compatibility field for older clients.
      payload: { chunk: lines.at(-1), lines },
    });

    expect(manager.getSnapshot().jobs[0].log_tail).toHaveLength(30);
    expect(manager.getSnapshot().jobs[0].log_tail[0]).toBe('line-3');
    expect(manager.getSnapshot().jobs[0].log_tail.at(-1)).toBe('line-32');
    socket.message({
      v: 1,
      kind: 'event',
      epoch: 4,
      cursor: 12,
      jobId: 'job-1',
      type: 'log',
      payload: { chunk: 'legacy-a\r\nlegacy-b' },
    });
    expect(manager.getSnapshot().jobs[0].log_tail.slice(-2)).toEqual(['legacy-a', 'legacy-b']);
    manager.stop();
  });

  it('sends resume with its last cursor after reconnect hello', () => {
    const sockets: MockSocket[] = [];
    const manager = new JobsSocketManager(() => { const socket = new MockSocket(); sockets.push(socket); return socket; }, vi.fn(), 'ws://test/ws/jobs');
    manager.start();
    sockets[0].message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    sockets[0].message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 27, jobs: [] });
    sockets[0].close();
    vi.advanceTimersByTime(250);
    sockets[1].message({ v: 1, kind: 'hello', epoch: 5, heartbeatSec: 15 });
    expect(JSON.parse(sockets[1].sent[0])).toEqual({ v: 1, kind: 'resume', epoch: 5, cursor: 27 });
    manager.stop();
  });

  it('ignores an error from a socket that has been replaced', () => {
    const sockets: MockSocket[] = [];
    const manager = new JobsSocketManager(() => { const socket = new MockSocket(); sockets.push(socket); return socket; }, vi.fn(), 'ws://test/ws/jobs');
    const connect = (epoch: number) => {
      manager.start();
      const socket = sockets.at(-1)!;
      socket.message({ v: 1, kind: 'hello', epoch, heartbeatSec: 15 });
      socket.message({ v: 1, kind: 'snapshot', epoch, cursor: 1, jobs: [] });
    };
    try {
      connect(4);
      manager.stop();
      connect(5);
      sockets[0].onerror?.({});
      expect(manager.getSnapshot()).toMatchObject({ connection: 'connected', error: null });
      sockets[1].onerror?.({});
      expect(manager.getSnapshot().error).toBe('Jobs connection error');
    } finally { manager.stop(); }
  });

  it('hands CAD operation updates to their listener and asks it to resync after a reconnect', () => {
    const sockets: MockSocket[] = [];
    const manager = new JobsSocketManager(() => { const socket = new MockSocket(); sockets.push(socket); return socket; }, vi.fn(), 'ws://test/ws/jobs');
    const operations: unknown[] = [];
    let resyncs = 0;
    const unsubscribe = manager.subscribeCadOperations({
      operation: (operation) => { operations.push(operation); },
      resync: () => { resyncs += 1; },
    });
    manager.start();
    sockets[0].message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    sockets[0].message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 27, jobs: [] });
    // The first connection too: an update between the owner's own load and
    // this hello would otherwise be lost.
    expect(resyncs).toBe(1);
    const operation = {
      operationId: 'op-1', kind: 'prepare_and_solve', state: 'processing', stage: 'validating',
      attemptGeneration: 1, updatedAt: '2026-09-14T10:00:00Z',
    };
    sockets[0].message({ v: 1, kind: 'cadOperation', operation });
    expect(operations).toEqual([operation]);
    // Not a jobs event: the cursor is untouched.
    expect(manager.getSnapshot()).toMatchObject({ cursor: 27, error: null });
    sockets[0].message({ v: 1, kind: 'cadOperation', operation: { state: 'processing' } });
    expect(operations).toHaveLength(1);
    expect(manager.getSnapshot().error).toBe('Invalid jobs cadOperation message');
    // An update missed while disconnected has no cursor to replay, so a
    // reconnect asks the listener to read the authoritative list again.
    sockets[0].close();
    vi.advanceTimersByTime(250);
    sockets[1].message({ v: 1, kind: 'hello', epoch: 5, heartbeatSec: 15 });
    expect(resyncs).toBe(2);
    unsubscribe();
    sockets[1].message({ v: 1, kind: 'cadOperation', operation });
    expect(operations).toHaveLength(1);
    manager.stop();
  });

  it('hands viewport readiness to its listener without changing the jobs cursor', () => {
    const sockets: MockSocket[] = [];
    const manager = new JobsSocketManager(() => {
      const socket = new MockSocket();
      sockets.push(socket);
      return socket;
    }, vi.fn(), 'ws://test/ws/jobs');
    const ready: string[] = [];
    const unsubscribe = manager.subscribeCadViewportReady((ingestId) => ready.push(ingestId));
    manager.start();
    sockets[0].message({ v: 1, kind: 'hello', epoch: 4, heartbeatSec: 15 });
    sockets[0].message({ v: 1, kind: 'snapshot', epoch: 4, cursor: 27, jobs: [] });
    sockets[0].message({ v: 1, kind: 'cadViewportReady', epoch: 4, ingestId: 'wgi_1' });

    expect(ready).toEqual(['wgi_1']);
    expect(manager.getSnapshot()).toMatchObject({ cursor: 27, jobs: [], error: null });
    unsubscribe();
    manager.stop();
  });

  it('recovers a cursor gap by requesting replay without relying on an unsolicited snapshot', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json(job({ status: 'running' })));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 9, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 9, cursor: 3, jobs: [job()] });
    compareSelection.setPrimary('job-1');
    compareSelection.toggleOverlay('orphan');
    socket.message({ v: 1, kind: 'event', epoch: 9, cursor: 8, jobId: 'job-1', type: 'completed', payload: {} });
    expect(socket.sent.map((message) => JSON.parse(message))).toContainEqual({ v: 1, kind: 'resume', epoch: 9, cursor: 3 });
    expect(fetcher).not.toHaveBeenCalledWith('/api/jobs?limit=200&offset=0', { signal: expect.any(AbortSignal) });
    expect(manager.getSnapshot()).toMatchObject({ cursor: 3 });
    expect(manager.getSnapshot().error).toContain('gap');
    for (let cursor = 4; cursor <= 8; cursor += 1) {
      socket.message({ v: 1, kind: 'event', epoch: 9, cursor, jobId: 'job-1', type: 'progress', payload: { progress: cursor / 10 } });
    }
    expect(manager.getSnapshot()).toMatchObject({ cursor: 8, error: null });
    expect(manager.getSnapshot().jobs[0].progress).toBe(.8);
    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'job-1', overlays: [] });
    manager.stop();
  });

  it('paginates a REST refresh instead of dropping jobs beyond the first 200', async () => {
    const firstPage = Array.from({ length: 200 }, (_unused, index) => job({
      id: `job-${index}`,
      created_at: `2026-08-03T10:${String(Math.floor(index / 60)).padStart(2, '0')}:${String(index % 60).padStart(2, '0')}Z`,
    }));
    const lastPage = [job({ id: 'job-200', created_at: '2026-08-03T14:00:00Z' })];
    const fetcher = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('offset=0')
      ? json({ items: firstPage, total: 201, limit: 200, offset: 0 })
      : json({ items: lastPage, total: 201, limit: 200, offset: 200 }));
    const manager = new JobsSocketManager(() => new MockSocket(), fetcher, 'ws://test/ws/jobs');

    await manager.refresh();

    expect(fetcher.mock.calls.map(([input]) => String(input))).toEqual([
      '/api/jobs?limit=200&offset=0',
      '/api/jobs?limit=200&offset=200',
    ]);
    expect(manager.getSnapshot().jobs).toHaveLength(201);
    expect(manager.getSnapshot().jobs.some(({ id }) => id === 'job-200')).toBe(true);
  });

  it('uses descending permanent run number when creation timestamps tie', async () => {
    const sameTime = '2026-08-03T10:00:00Z';
    const fetcher = vi.fn(async () => json({
      items: [
        job({ id: 'older', run_number: 1, created_at: sameTime }),
        job({ id: 'newer', run_number: 2, created_at: sameTime }),
      ],
      total: 2,
    }));
    const manager = new JobsSocketManager(() => new MockSocket(), fetcher, 'ws://test/ws/jobs');

    await manager.refresh();

    expect(manager.getSnapshot().jobs.map(({ id }) => id)).toEqual(['newer', 'older']);
  });

  it('merges concurrent WS mutations per job without letting stale REST resurrect deletions', async () => {
    let resolveList!: (response: Response) => void;
    const fetcher = vi.fn(() => new Promise<Response>((resolve) => { resolveList = resolve; }));
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({
      v: 1, kind: 'snapshot', epoch: 1, cursor: 1,
      jobs: [job({ id: 'live' }), job({ id: 'pruned' }), job({ id: 'untouched' })],
    });

    const refresh = manager.refresh();
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'live', type: 'progress', payload: { progress: .8 } });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'pruned', type: 'deleted', payload: { reason: 'retention' } });
    resolveList(json({
      items: [
        job({ id: 'live', progress: .1 }),
        job({ id: 'pruned' }),
        job({ id: 'untouched', status: 'complete', progress: 1, has_results: true }),
      ],
      total: 3,
    }));
    await refresh;

    expect(manager.getSnapshot().jobs.find(({ id }) => id === 'live')?.progress).toBe(.8);
    expect(manager.getSnapshot().jobs.some(({ id }) => id === 'pruned')).toBe(false);
    expect(manager.getSnapshot().jobs.find(({ id }) => id === 'untouched')).toMatchObject({ status: 'complete', progress: 1 });
    manager.stop();
  });

  it('keeps a new run whose events arrive during a full refresh', async () => {
    // A CAD Solve: the run's first events reach the page before it has the row,
    // and the operation's acceptance asks for a full refresh while they stream.
    // The server lists the run; being changed during the walk without being in
    // the list yet is not a deletion.
    const statuses: Array<(response: Response) => void> = [];
    let resolveList!: (response: Response) => void;
    const fetcher = vi.fn((input: RequestInfo | URL) => new Promise<Response>((resolve) => {
      if (String(input).startsWith('/api/status/')) statuses.push(resolve);
      else resolveList = resolve;
    }));
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ id: 'old', status: 'complete' })] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'new', type: 'stage', payload: { stage: 'ready' } });
    const refresh = manager.refresh();
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'new', type: 'queued', payload: {} });
    resolveList(json({
      items: [job({ id: 'new', run_number: 2, status: 'queued' }), job({ id: 'old', status: 'complete' })],
      total: 2,
    }));
    await refresh;
    expect(manager.getSnapshot().jobs.map(({ id }) => id)).toEqual(['new', 'old']);

    // The status refresh begun by the first event was superseded by the second;
    // its follow-up still lands the newest server row.
    statuses[0](json(job({ id: 'new', run_number: 2, status: 'queued' })));
    await vi.waitFor(() => expect(statuses).toHaveLength(2));
    statuses[1](json(job({ id: 'new', run_number: 2, status: 'running', progress: .5 })));
    await vi.waitFor(() => expect(manager.getSnapshot().jobs.find(({ id }) => id === 'new'))
      .toMatchObject({ status: 'running', progress: .5 }));
    manager.stop();
  });

  it('lists a new run whose events outpace every status read, then reads it once more', async () => {
    // A fast solve: each status read for the run the page has not listed yet
    // returns after another of its events. The attempts used to run out with no
    // row at all, and nothing read the run again once its events stopped.
    const socket = new MockSocket();
    let cursor = 2;
    const fetcher = vi.fn(async () => {
      // Like a real response, the event arrives after the read has begun.
      await Promise.resolve();
      if (cursor < 5) {
        cursor += 1;
        socket.message({ v: 1, kind: 'event', epoch: 1, cursor, jobId: 'new', type: 'stage', payload: { stage: `s${cursor}` } });
        return json(job({ id: 'new', status: 'running', progress: .5 }));
      }
      return json(job({ id: 'new', status: 'complete', progress: 1, has_results: true }));
    });
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'new', type: 'stage', payload: { stage: 'received' } });

    await vi.waitFor(() => expect(manager.getSnapshot().jobs.find(({ id }) => id === 'new'))
      .toMatchObject({ status: 'complete', progress: 1 }));
    expect(fetcher).toHaveBeenCalledTimes(4);
    manager.stop();
  });

  it('preserves a row skipped when a concurrent deletion shifts offset pages', async () => {
    const socket = new MockSocket();
    const initial = Array.from({ length: 201 }, (_unused, index) => job({
      id: `job-${index}`,
      created_at: new Date(Date.UTC(2026, 7, 3, 10, 0, 201 - index)).toISOString(),
    }));
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith('offset=0')) {
        return json({ items: initial.slice(0, 200), total: 201, limit: 200, offset: 0 });
      }
      // Deleting the first row moves job-200 from offset 200 to offset 199, so
      // a live database legitimately returns an empty second page.
      socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-0', type: 'deleted', payload: { reason: 'retention' } });
      return json({ items: [], total: 200, limit: 200, offset: 200 });
    });
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: initial });

    await manager.refresh();

    expect(manager.getSnapshot().jobs).toHaveLength(200);
    expect(manager.getSnapshot().jobs.some(({ id }) => id === 'job-0')).toBe(false);
    expect(manager.getSnapshot().jobs.some(({ id }) => id === 'job-200')).toBe(true);
    manager.stop();
  });

  it('preserves local deletes, clear-failed removals, and optimistic ratings across a stale refresh', async () => {
    let resolveList!: (response: Response) => void;
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path.startsWith('/api/jobs?')) return new Promise<Response>((resolve) => { resolveList = resolve; });
      if (path === '/api/jobs/clear-failed') return json({ deleted_ids: ['clear-me'] });
      return json({ status: 'ok' });
    });
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    const initial = [job({ id: 'delete-me' }), job({ id: 'clear-me', status: 'error' }), job({ id: 'rated', rating: 2 })];
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: initial });

    const refresh = manager.refresh();
    await manager.deleteJob('delete-me');
    await manager.clearFailed();
    await manager.patchRating('rated', 5);
    resolveList(json({ items: initial, total: initial.length }));
    await refresh;

    expect(manager.getSnapshot().jobs.map(({ id }) => id)).toEqual(['rated']);
    expect(manager.getSnapshot().jobs[0].rating).toBe(5);
    manager.stop();
  });

  it('preserves a status refresh that completes after the full refresh begins', async () => {
    let resolveStatus!: (response: Response) => void;
    let resolveList!: (response: Response) => void;
    const fetcher = vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      return new Promise<Response>((resolve) => {
        if (path.startsWith('/api/status/')) resolveStatus = resolve;
        else resolveList = resolve;
      });
    });
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });
    // queued starts refreshJob but does not itself change the visible row.
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'queued', payload: {} });
    const refresh = manager.refresh();
    resolveStatus(json(job({ status: 'running', progress: .4 })));
    await flush();
    resolveList(json({ items: [job()], total: 1 }));
    await refresh;

    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'running', progress: .4 });
    manager.stop();
  });

  it('ignores stale status responses and invalidates an in-flight refresh on deletion', async () => {
    vi.useRealTimers();
    let resolveFirst!: (response: Response) => void;
    let resolveSecond!: (response: Response) => void;
    const first = new Promise<Response>((resolve) => { resolveFirst = resolve; });
    const second = new Promise<Response>((resolve) => { resolveSecond = resolve; });
    const fetcher = vi.fn()
      .mockReturnValueOnce(first)
      .mockReturnValueOnce(second);
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'queued', payload: {} });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'job-1', type: 'completed', payload: {} });
    expect(fetcher).toHaveBeenCalledTimes(1);
    resolveFirst(json(job({ status: 'running', progress: .2 })));
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(2);
    resolveSecond(json(job({ status: 'complete', progress: 1, has_results: true })));
    await flush();
    expect(manager.getSnapshot().jobs[0].status).toBe('complete');

    let resolveDeleted!: (response: Response) => void;
    fetcher.mockReturnValueOnce(new Promise<Response>((resolve) => { resolveDeleted = resolve; }));
    compareSelection.setPrimary('job-1');
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 4, jobId: 'job-1', type: 'failed', payload: { message: 'late failure' } });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 5, jobId: 'job-1', type: 'deleted', payload: {} });
    resolveDeleted(json(job({ status: 'running' })));
    await flush();
    expect(manager.getSnapshot().jobs).toEqual([]);
    expect(compareSelection.getSnapshot().primary).toBeNull();
    manager.stop();
  });

  it('re-fetches a completed job when metadata invalidates its in-flight status response', async () => {
    let resolveFirst!: (response: Response) => void;
    let resolveSecond!: (response: Response) => void;
    const fetcher = vi.fn()
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveFirst = resolve; }))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveSecond = resolve; }));
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'running' })] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'completed', payload: {} });
    socket.message({
      v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'job-1', type: 'metadata',
      payload: { changed: { has_mesh_artifact: false, mesh_discarded_at: '2026-08-03T10:01:01Z' } },
    });
    resolveFirst(json(job({
      status: 'complete', progress: 1, has_results: true,
      completed_at: null, mesh_stats: null, has_mesh_artifact: true,
    })));
    await flush();

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(manager.getSnapshot().jobs[0].completed_at).toBeNull();

    resolveSecond(json(job({
      status: 'complete', progress: 1, has_results: true,
      completed_at: '2026-08-03T10:01:00Z', mesh_stats: { cells: 42 },
      has_mesh_artifact: false, mesh_discarded_at: '2026-08-03T10:01:01Z',
    })));
    await flush();
    await flush();

    expect(manager.getSnapshot().jobs[0]).toMatchObject({
      status: 'complete',
      completed_at: '2026-08-03T10:01:00Z',
      mesh_stats: { cells: 42 },
      has_mesh_artifact: false,
    });
    manager.stop();
  });

  it('caps follow-up status fetches during a continuous mutation stream', async () => {
    const socket = new MockSocket();
    let cursor = 2;
    const fetcher = vi.fn(async () => {
      cursor += 1;
      socket.message({
        v: 1, kind: 'event', epoch: 1, cursor, jobId: 'job-1', type: 'metadata',
        payload: { changed: { label: `mutation-${cursor}` } },
      });
      return json(job({ status: 'complete', progress: 1, completed_at: null }));
    });
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'running' })] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'completed', payload: {} });
    await flush();
    await flush();

    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'complete', completed_at: null, label: 'mutation-5' });
    manager.stop();
  });

  it('preserves newer live fields when a queued-job status refresh returns late', async () => {
    let resolveStatus!: (response: Response) => void;
    const fetcher = vi.fn(() => new Promise<Response>((resolve) => { resolveStatus = resolve; }));
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'queued', payload: {} });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'job-1', type: 'started', payload: { started_at: '2026-08-03T10:00:01Z' } });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 4, jobId: 'job-1', type: 'stage', payload: { stage: 'solve', message: 'Solving' } });
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 5, jobId: 'job-1', type: 'progress', payload: { progress: .42 } });
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'running', progress: .42, stage: 'solve' });

    resolveStatus(json(job()));
    await flush();

    expect(manager.getSnapshot().jobs[0]).toMatchObject({
      status: 'running',
      progress: .42,
      stage: 'solve',
      stage_message: 'Solving',
      started_at: '2026-08-03T10:00:01Z',
    });
    manager.stop();
  });

  it('preserves an optimistic rating and its metadata event across a late status response', async () => {
    let resolveStatus!: (response: Response) => void;
    const fetcher = vi.fn((input: RequestInfo | URL) => String(input).startsWith('/api/status/')
      ? new Promise<Response>((resolve) => { resolveStatus = resolve; })
      : Promise.resolve(json({ status: 'ok' })));
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job()] });

    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'job-1', type: 'completed', payload: {} });
    await manager.patchRating('job-1', 4);
    socket.message({
      v: 1, kind: 'event', epoch: 1, cursor: 3, jobId: 'job-1', type: 'metadata', payload: { changed: { rating: 4 } },
    });
    expect(manager.getSnapshot().jobs[0].rating).toBe(4);

    resolveStatus(json(job({ status: 'complete', progress: 1, has_results: true, rating: null })));
    await flush();

    expect(manager.getSnapshot().jobs[0].rating).toBe(4);
    manager.stop();
  });
});

describe('rating metadata', () => {
  it('updates optimistically and rolls back a failed PATCH', async () => {
    const socket = new MockSocket();
    let reject!: (reason: Error) => void;
    const pending = new Promise<Response>((_resolve, fail) => { reject = fail; });
    const fetcher = vi.fn(() => pending);
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ rating: 2 })] });
    const update = manager.patchRating('job-1', 5);
    expect(manager.getSnapshot().jobs[0].rating).toBe(5);
    reject(new Error('offline'));
    await expect(update).rejects.toThrow('offline');
    expect(manager.getSnapshot().jobs[0].rating).toBe(2);
    expect(fetcher).toHaveBeenCalledWith('/api/jobs/job-1/metadata', expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ rating: 5 }) }));
    manager.stop();
  });

  it('does not let an older failed mutation roll back a newer rating', async () => {
    const socket = new MockSocket();
    let rejectFirst!: (reason: Error) => void;
    let resolveSecond!: (response: Response) => void;
    const first = new Promise<Response>((_resolve, reject) => { rejectFirst = reject; });
    const second = new Promise<Response>((resolve) => { resolveSecond = resolve; });
    const fetcher = vi.fn().mockReturnValueOnce(first).mockReturnValueOnce(second);
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ rating: 2 })] });
    const older = manager.patchRating('job-1', 5);
    const newer = manager.patchRating('job-1', 4);
    expect(manager.getSnapshot().jobs[0].rating).toBe(4);
    rejectFirst(new Error('older failed'));
    await expect(older).rejects.toThrow('older failed');
    await flush();
    expect(manager.getSnapshot().jobs[0].rating).toBe(4);
    resolveSecond(json({}));
    await newer;
    expect(manager.getSnapshot().jobs[0].rating).toBe(4);
    manager.stop();
  });
});

describe('individual job deletion', () => {
  it('deletes one terminal job and prunes it from result selection', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json({ deleted: true, job_id: 'job-1' }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ status: 'complete', has_results: true })] });
    compareSelection.setPrimary('job-1');
    await manager.deleteJob('job-1');
    expect(fetcher).toHaveBeenCalledWith('/api/jobs/job-1', { method: 'DELETE' });
    expect(manager.getSnapshot().jobs).toEqual([]);
    expect(compareSelection.getSnapshot().primary).toBeNull();
    manager.stop();
  });
});

it('ignores a malformed intake refusal instead of inventing a notice (row 15)', () => {
  const socket = new MockSocket();
  const manager = new JobsSocketManager(() => socket, vi.fn(), 'ws://test/ws/jobs');
  const refusal = vi.fn();
  manager.subscribeCadOperations({ operation: () => undefined, resync: () => undefined, refusal });
  manager.start();
  try {
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'cadInboxRefusal', refusal: { reason: 'incomplete' } });
    expect(refusal).not.toHaveBeenCalled();
    expect(manager.getSnapshot().error).toBe('Invalid jobs cadInboxRefusal message');
  } finally { manager.stop(); }
});

it('delivers an explicit Fusion history pointer once and unsubscribes it', () => {
  const socket = new MockSocket();
  const manager = new JobsSocketManager(() => socket);
  const show = vi.fn(); const stop = manager.subscribeCadShowRequest(show);
  manager.start();
  socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'request', jobId: 'run' });
  expect(show).toHaveBeenCalledExactlyOnceWith({ operationId: 'request', jobId: 'run', at: expect.any(String) });
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: '', jobId: 'run' });
  expect(show).toHaveBeenCalledTimes(1);
  const next = vi.fn(); const stopNext = manager.subscribeCadShowRequest(next);
  stop();
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'another' });
  expect(next).toHaveBeenCalledExactlyOnceWith({ operationId: 'another', at: expect.any(String) });
  expect(show).toHaveBeenCalledTimes(1);
  stopNext(); manager.stop();
});


it('holds a cold-launch history pointer until its display owner mounts once', async () => {
  const socket = new MockSocket(); const manager = new JobsSocketManager(() => socket);
  manager.start();
  socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  const request = { operationId: 'cold-request', at: new Date().toISOString() };
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, ...request });
  const first = vi.fn(); const second = vi.fn();
  const stopFirst = manager.subscribeCadShowRequest(first);
  await Promise.resolve();
  expect(first).toHaveBeenCalledExactlyOnceWith(request);
  stopFirst();
  const stopSecond = manager.subscribeCadShowRequest(second);
  await Promise.resolve();
  expect(second).not.toHaveBeenCalled();
  stopSecond(); manager.stop();
});

it('discards an expired cold-launch history pointer', async () => {
  const socket = new MockSocket(); const manager = new JobsSocketManager(() => socket);
  manager.start();
  socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'old', at: new Date(Date.now() - 180_000).toISOString() });
  const show = vi.fn(); const stop = manager.subscribeCadShowRequest(show);
  await Promise.resolve();
  expect(show).not.toHaveBeenCalled();
  stop();
  // Fresh on arrival, but nobody was there to show it for two minutes.
  const received = Date.now();
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'waited', at: new Date(received).toISOString() });
  const clock = vi.spyOn(Date, 'now').mockReturnValue(received + 121_000);
  try {
    const late = vi.fn(); const stopLate = manager.subscribeCadShowRequest(late);
    await Promise.resolve();
    expect(late).not.toHaveBeenCalled();
    stopLate();
  } finally { clock.mockRestore(); manager.stop(); }
});


it('keeps a pending pointer when the first display listener unmounts before replay', async () => {
  const socket = new MockSocket(); const manager = new JobsSocketManager(() => socket);
  manager.start(); socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'cold', at: new Date().toISOString() });
  const first = vi.fn(); manager.subscribeCadShowRequest(first)();
  await Promise.resolve();
  const next = vi.fn(); const stop = manager.subscribeCadShowRequest(next);
  await Promise.resolve();
  expect(first).not.toHaveBeenCalled();
  expect(next).toHaveBeenCalledOnce();
  stop(); manager.stop();
});


it('drops a queued pointer when a newer one arrives before its replay runs', async () => {
  const socket = new MockSocket(); const manager = new JobsSocketManager(() => socket);
  manager.start(); socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  const at = new Date().toISOString();
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'older', at });
  const first = vi.fn(); const stopFirst = manager.subscribeCadShowRequest(first);
  socket.message({ v: 1, kind: 'cadShowRequest', epoch: 1, operationId: 'newer', at });
  await Promise.resolve();
  expect(first).toHaveBeenCalledExactlyOnceWith({ operationId: 'newer', at });
  stopFirst();
  const next = vi.fn(); const stopNext = manager.subscribeCadShowRequest(next);
  await Promise.resolve();
  expect(next).not.toHaveBeenCalled();
  stopNext(); manager.stop();
});

it('deduplicates a show pointer across reconnect while a second window can show it', () => {
  const sockets: MockSocket[] = [];
  const manager = new JobsSocketManager(() => { const socket = new MockSocket(); sockets.push(socket); return socket; });
  const show = vi.fn(); const stop = manager.subscribeCadShowRequest(show);
  const message = { v: 1, kind: 'cadShowRequest', operationId: 'request', at: new Date().toISOString() };
  manager.start(); sockets[0].message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  sockets[0].message({ ...message, epoch: 1 });
  manager.stop(); manager.start();
  sockets[1].message({ v: 1, kind: 'hello', epoch: 2, heartbeatSec: 15 });
  sockets[1].message({ ...message, epoch: 2 });
  expect(show).toHaveBeenCalledOnce();
  const secondSocket = new MockSocket(); const second = new JobsSocketManager(() => secondSocket);
  const showSecond = vi.fn(); const stopSecond = second.subscribeCadShowRequest(showSecond);
  second.start(); secondSocket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
  secondSocket.message({ ...message, epoch: 1 });
  expect(showSecond).toHaveBeenCalledOnce();
  sockets[1].message({ ...message, epoch: 2, at: new Date(Date.now() + 1).toISOString() });
  expect(show).toHaveBeenCalledTimes(2);
  stop(); stopSecond(); manager.stop(); second.stop();
});

describe('refreshing the jobs one action changed', () => {
  // The server's jobs after a solve start, a finished run and a dismissal.
  const server = new Map<string, JobItem>([
    ['done', job({ id: 'done', run_number: 1, status: 'complete', progress: 1, has_results: true })],
    ['started', job({ id: 'started', run_number: 3, status: 'queued' })],
    ['kept', job({ id: 'kept', run_number: 2, status: 'complete', has_results: true })],
  ]);
  const before = [
    job({ id: 'done', run_number: 1, status: 'running', progress: .5 }),
    job({ id: 'kept', run_number: 2, status: 'complete', has_results: true }),
    job({ id: 'dismissed', run_number: null, status: 'held' }),
  ];
  const serverFetch = () => vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.startsWith('/api/status/')) {
      const row = server.get(decodeURIComponent(url.slice('/api/status/'.length)));
      // The status reader adds `updated_at` and `message` to the list's fields.
      return row ? json({ ...row, updated_at: '2026-08-03T10:05:00Z', message: row.error_message }) : json({ detail: 'gone' }, 404);
    }
    return json({ items: [...server.values()], total: server.size });
  });
  const started = (fetcher: ReturnType<typeof serverFetch>) => {
    const socket = new MockSocket();
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: before });
    return manager;
  };
  const listed = (jobs: readonly JobItem[]) => jobs.map((row) => {
    const { updated_at: _updated, message: _message, ...fields } = row as JobItem & { updated_at?: string; message?: string | null };
    return fields;
  });

  it('ends with the same list as re-paging every job, from status reads only', async () => {
    const paged = serverFetch();
    const full = started(paged);
    await full.refresh();
    const single = serverFetch();
    const targeted = started(single);
    await targeted.refreshJobs(['started', 'done', 'dismissed', 'started']);
    expect(listed(targeted.getSnapshot().jobs)).toEqual(listed(full.getSnapshot().jobs));
    expect(targeted.getSnapshot().jobs.map(({ id }) => id)).toEqual(['started', 'kept', 'done']);
    expect(targeted.getSnapshot().error).toBeNull();
    expect(single.mock.calls.map(([url]) => String(url)).sort())
      .toEqual(['/api/status/dismissed', '/api/status/done', '/api/status/started']);
    full.stop(); targeted.stop();
  });

  it('leaves a pending gap recovery’s error in place, as a full refetch does', async () => {
    const socket = new MockSocket();
    const fetcher = vi.fn(async () => json(job({ id: 'started', run_number: 2, status: 'queued' })));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 9, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 9, cursor: 3, jobs: [job()] });
    socket.message({ v: 1, kind: 'event', epoch: 9, cursor: 8, jobId: 'job-1', type: 'completed', payload: {} });
    const gap = manager.getSnapshot().error;
    expect(gap).toContain('gap');
    await manager.refreshJobs(['started']);
    expect(manager.getSnapshot().jobs.map(({ id }) => id)).toContain('started');
    expect(manager.getSnapshot().error).toBe(gap);
    manager.stop();
  });

  it('reads again after a read that was already in flight', async () => {
    const socket = new MockSocket();
    const reads: Array<(response: Response) => void> = [];
    const fetcher = vi.fn(() => new Promise<Response>((resolve) => { reads.push(resolve); }));
    const manager = new JobsSocketManager(() => socket, fetcher, 'ws://test/ws/jobs');
    manager.start();
    socket.message({ v: 1, kind: 'hello', epoch: 1, heartbeatSec: 15 });
    socket.message({ v: 1, kind: 'snapshot', epoch: 1, cursor: 1, jobs: [job({ id: 'done', status: 'running' })] });
    // A queued event starts a status read before the action.
    socket.message({ v: 1, kind: 'event', epoch: 1, cursor: 2, jobId: 'done', type: 'queued', payload: {} });
    await vi.waitFor(() => expect(reads).toHaveLength(1));
    const refreshed = manager.refreshJobs(['done']);
    reads[0](json(job({ id: 'done', status: 'running' })));
    await vi.waitFor(() => expect(reads).toHaveLength(2));
    reads[1](json(job({ id: 'done', status: 'complete', progress: 1, has_results: true })));
    await refreshed;
    expect(manager.getSnapshot().jobs[0]).toMatchObject({ status: 'complete', has_results: true });
    manager.stop();
  });
});
