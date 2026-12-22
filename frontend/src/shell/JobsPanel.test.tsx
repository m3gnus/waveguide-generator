import { expectNoJargon } from '../testing/expectNoJargon';
import legacyHold from '../jobs/cadRefusedJob.fixture.json';
import type { CadReturnIngestRecord } from '../api/cadlink';
import { archivedRequest, workspaceFor } from './cadlink/selection.fixtures';
import { useRunFilters } from '../jobs/runFilters';
import { resetWorkspaceFolderStore } from '../stores/workspaceFolder';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { JobModelProtectionError, jobsSocket, type JobItem, type JobsSnapshot } from '../api/jobsSocket';
import { compareSelection } from '../api/results';
import { preferencesStore } from '../prefs/preferences';
import { resetCadReturnStore, useCadReturnStore } from '../stores/cadReturn';
import { designForFamily, resetDesignStore } from '../stores/design';
import { resetDocumentStore, useDocumentStore } from '../stores/document';
import { resetSolveOptionsStore } from '../stores/solveOptions';
import { workspaceModeStore } from '../stores/workspaceMode';
import { importedMeshStore } from '../viewport/importedMeshStore';
import { jobCardPropsEqual, JobsPanel, selectJob, type JobCardProps } from './JobsPanel';
import { cadWorkspace } from '../stores/cadWorkspace';
import { resetSolveStageClocksForTests } from './solveProgress';
import { useRunExportStore } from '../stores/runExports';

const designMocks = vi.hoisted(() => ({ replaceWithJobDesign: vi.fn() }));
vi.mock('../jobs/jobDesign', () => ({
  canLoadJobDesign: () => true,
  canOpenJobModel: (job: JobItem) => job.config_summary.geometry_type === 'imported' || job.script_snapshot !== null,
  hydrateJobDesign: () => designForFamily('OSSE'),
  jobDesignAvailability: () => ({ reopenable: true, source: 'v2-snapshot', reason_code: 'ok', reason: null, note: null }),
  jobRerunState: () => ({ enabled: true, reason: null }),
  jobDesignWire: () => null,
  openJobDesign: async (...args: unknown[]) => designMocks.replaceWithJobDesign(...args),
  replaceWithJobDesign: designMocks.replaceWithJobDesign,
}));

function job(runNumber: number, label: string | null, formula = 'OSSE', rating = 0): JobItem {
  return {
    id: `${runNumber.toString(16).padStart(6, '0')}abcdef`, run_number: runNumber, parent_job_id: null,
    label, rating, status: 'complete', progress: 1, stage: null, stage_message: null,
    created_at: '2026-08-08T00:00:00Z', queued_at: '2026-08-08T00:00:00Z', started_at: '2026-08-08T00:00:00Z', completed_at: '2026-08-08T00:00:01Z',
    config_summary: { formula_type: formula }, solve_options: {} as JobItem['solve_options'], has_results: true,
    has_mesh_artifact: false, error_message: null, cancellation_requested: false, mesh_stats: null,
    script_snapshot: {}, design_revision: 1, polar_grid: {}, exported_files: [], auto_export_completed_at: null,
    auto_export_formats: {}, raw_results_file: null, mesh_artifact_file: null, log_tail: [],
  };
}

function publishJobs(jobs: JobItem[]): void {
  const manager = jobsSocket as unknown as { snapshot: JobsSnapshot; listeners: Set<() => void> };
  manager.snapshot = { connection: 'connected', epoch: 1, cursor: 1, jobs, error: null };
  manager.listeners.forEach((listener) => listener());
}

function enter(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, value);
  input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
}

describe('jobs panel run list', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    localStorage.clear();
    useRunFilters.setState({ query: '', source: 'all', project: '', model: '' });
    preferencesStore.resetForTests();
    resetCadReturnStore();
    resetDesignStore();
    resetDocumentStore();
    resetSolveOptionsStore();
    resetSolveStageClocksForTests();
    useRunExportStore.getState().resetForTests();
    importedMeshStore.clear();
    compareSelection.setPrimary(null);
    workspaceModeStore.setMode('parametric');
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  it('only renders the card whose comparison boolean changed', async () => {
    const rows = [job(1, 'A'), job(2, 'B'), job(3, 'C')];
    publishJobs(rows);
    compareSelection.setPrimary(rows[0].id);
    await act(async () => root.render(<JobsPanel/>));
    const formats = vi.spyOn(Intl.DateTimeFormat.prototype as unknown as { readonly format: unknown }, 'format', 'get');
    const Formatter = Intl.DateTimeFormat;
    const constructors = vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(function (locales, options) {
      return new Formatter(locales, options);
    });
    await act(async () => compareSelection.toggleOverlay(rows[1].id));
    expect(formats.mock.calls.length).toBeGreaterThan(0);
    expect(formats.mock.calls.length).toBeLessThanOrEqual(2);
    expect(constructors).not.toHaveBeenCalled();
    formats.mockClear();
    await act(async () => compareSelection.toggleOverlay('outside-this-list'));
    expect(formats).not.toHaveBeenCalled();
  });

  it('excludes held and legacy waiting requests from Runs and failed counts', async () => {
    const waiting = { ...job(1, 'Waiting request'), ...legacyHold, id: 'waiting', status: 'held',
      cad_state: { ...legacyHold.cad_state, held: true } } as JobItem;
    const old = { ...waiting, id: 'legacy-waiting', status: 'error', cad_state: { ...waiting.cad_state!, held: undefined } } as JobItem;
    const failed = { ...job(3, 'Real failure'), status: 'error', error_message: 'Could not solve' } as JobItem;
    publishJobs([waiting, old, failed]);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    expect(host.querySelector('.job-card')?.textContent).toContain('Real failure');
    expect(host.querySelector('[title="Remove 1 failed run"]')).not.toBeNull();
  });

  it('keeps regenerated-mesh notices on their own runs until dismissed', async () => {
    const first = job(1, 'Horn A');
    const second = job(2, 'Horn B');
    publishJobs([first, second]);
    useRunExportStore.getState().reportMeshNotice(first.id, 'Horn A was rebuilt');
    useRunExportStore.getState().reportMeshNotice(second.id, 'Horn B was rebuilt');
    await act(async () => root.render(<JobsPanel/>));
    const notices = [...host.querySelectorAll('.notice-warning')];
    expect(notices.map(notice => notice.textContent)).toEqual(expect.arrayContaining([
      expect.stringContaining('Horn A was rebuilt'), expect.stringContaining('Horn B was rebuilt'),
    ]));
    const firstNotice = notices.find(notice => notice.textContent?.includes('Horn A was rebuilt'))!;
    await act(async () => (firstNotice.querySelector('button') as HTMLButtonElement).click());
    expect(host.textContent).not.toContain('Horn A was rebuilt');
    expect(host.textContent).toContain('Horn B was rebuilt');
  });

  it('filters source, stable project and retained model without joining same-named imports', async () => {
    const imported = (number: number, lineage: string | null, ingest: string, origin = 'cadlink'): JobItem => ({
      ...job(number, 'same name'), config_summary: { geometry_type: 'imported', ...(origin === 'mesh-file' ? { import_origin: origin } : {}) },
      cad_source: { ingest_id: ingest, lineage_id: lineage, document_name: 'Same name',
        archive_stem: null, design_id: null, manifest_sha256: null, return_state_hash: null },
    } as JobItem);
    const runs = [imported(1, 'project-a', 'wgi_first'), imported(2, 'project-a', 'wgi_second'),
      imported(3, 'project-b', 'wgi_first'), imported(4, null, 'wgi_file', 'mesh-file'), job(5, 'parametric')];
    act(() => publishJobs(runs));
    await act(async () => { root.render(<JobsPanel/>); });
    const choose = (label: string, value: string) => {
      const select = host.querySelector<HTMLSelectElement>(`[aria-label="${label}"]`)!;
      act(() => { select.value = value; select.dispatchEvent(new Event('change', { bubbles: true })); });
    };
    choose('Run source', 'cadlink');
    expect(host.querySelectorAll('.job-card')).toHaveLength(3);
    choose('Run project', 'project-a');
    expect(host.querySelectorAll('.job-card')).toHaveLength(2);
    expect(host.querySelectorAll('.cad-model-divider')).toHaveLength(0);
    const model = host.querySelector<HTMLSelectElement>('[aria-label="Run model"]')!.options[1].value;
    choose('Run model', model);
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    act(() => publishJobs(runs.map(run => run.cad_source?.lineage_id === 'project-a'
      ? { ...run, cad_source: { ...run.cad_source, document_name: 'Renamed project' } } : run)));
    expect(host.querySelector<HTMLSelectElement>('[aria-label="Run project"]')?.value).toBe('project-a');
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    act(() => publishJobs([{ ...runs[0], cad_source: { ...runs[0].cad_source!, document_name: 'Newest name' } }, ...runs.slice(1)]));
    expect(host.querySelector<HTMLSelectElement>('[aria-label="Run project"]')?.selectedOptions[0].textContent).toContain('Newest name');
    act(() => useRunFilters.setState({ project: 'empty-project', model: '' }));
    expect(host.querySelector('.empty-state')?.textContent).toContain('Clear filters');
    expect(host.querySelector('.empty-state')?.textContent).not.toContain('kept-only');
  });

  it('keeps long Unicode titles intact and searches the source document', async () => {
    const title = '測定 🔊 ' + '長い波導管の名前'.repeat(8);
    const imported = { ...job(123456, title), config_summary: { geometry_type: 'imported' },
      cad_source: { document_name: 'Old Fusion document', ingest_id: 'retained', return_state_hash: 'old-hash', archive_stem: null, design_id: null, lineage_id: null, manifest_sha256: null } } as JobItem;
    publishJobs([imported, job(2, null)]);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.querySelector('.job-number')?.textContent).toBe('#123456 · ');
    expect(host.querySelector('.job-label')?.textContent).toBe(title);
    expect(host.querySelector('.job-title')?.getAttribute('title')).toBe(`#123456 · ${title}`);
    expect(host.querySelector('.job-source')?.textContent).toContain('Old Fusion document');
    expectNoJargon(host);
    const input = host.querySelector<HTMLInputElement>('[aria-label="Filter runs"]')!;
    act(() => enter(input, 'old fusion'));
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    expect(imported.label).toBe(title);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    act(() => publishJobs([]));
    vi.restoreAllMocks();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
  });

  it('limits one-second clock invalidation to active run cards', () => {
    const completed = job(1, 'Finished');
    const stable = vi.fn();
    const props: JobCardProps = {
      job: completed,
      now: 1_000,
      selected: false,
      retryJob: async () => undefined,
      onError: stable,
      onRemove: stable,
      onOpenExportSettings: stable,
    };
    expect(jobCardPropsEqual(props, { ...props, now: 2_000 })).toBe(true);

    const running = { ...completed, status: 'running' as const };
    const runningProps = { ...props, job: running };
    expect(jobCardPropsEqual(runningProps, { ...runningProps, now: 2_000 })).toBe(false);
    expect(jobCardPropsEqual(props, { ...props, job: { ...completed } })).toBe(false);
  });

  it('shows a preparing run as an active card that can be stopped and not removed', async () => {
    const stop = vi.spyOn(jobsSocket, 'stopJob').mockResolvedValue(undefined);
    const preparing: JobItem = {
      ...job(5, 'Preparing'), status: 'preparing', stage: 'preparing', completed_at: null,
      has_results: false, progress: 0, cad_intent: { type: 'cad_intent', operation_id: 'op_1' },
    };
    await act(async () => { root.render(<JobsPanel/>); });
    await act(async () => publishJobs([preparing]));
    expect(host.querySelector('.job-card.running')).not.toBeNull();
    expect(host.textContent).toContain('Preparing mesh');
    expect(host.querySelector('.job-remove')).toBeNull();
    const stopButton = Array.from(host.querySelectorAll('button')).find((button) => button.textContent === 'Stop');
    expect(stopButton).toBeDefined();
    await act(async () => { stopButton?.click(); });
    expect(stop).toHaveBeenCalledWith(preparing.id);
  });

  it('runs the one-second elapsed ticker only while a run is counting', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-08T00:00:10Z'));
    const schedule = vi.spyOn(globalThis, 'setInterval');
    const cancel = vi.spyOn(globalThis, 'clearInterval');
    const tickers = () => schedule.mock.calls.filter(([, delay]) => delay === 1_000).length;
    try {
      // A finished run's times all come from stored timestamps, so a tick would
      // re-render the list to paint what is already on it.
      publishJobs([job(1, 'Finished')]);
      await act(async () => root.render(<JobsPanel/>));
      expect(tickers()).toBe(0);
      const idle = host.textContent;
      await act(async () => { vi.advanceTimersByTime(60_000); });
      expect(tickers()).toBe(0);
      expect(host.textContent).toBe(idle);

      // Starting the ticker reads the clock straight away, so the card does not
      // spend its first second showing the minute the panel spent idle.
      const running: JobItem = { ...job(2, 'Solving'), status: 'running', completed_at: null, progress: 0.5 };
      await act(async () => publishJobs([running]));
      expect(tickers()).toBe(1);
      expect(host.querySelector('.job-card.running time')?.textContent).toBe('1:10');
      await act(async () => { vi.advanceTimersByTime(5_000); });
      expect(host.querySelector('.job-card.running time')?.textContent).toBe('1:15');

      // The last run finishing stops the ticker for good, and takes a final
      // reading on the way out rather than freezing a second stale.
      cancel.mockClear();
      await act(async () => publishJobs([{ ...running, status: 'complete', completed_at: '2026-08-08T00:00:15Z' }]));
      expect(cancel).toHaveBeenCalled();
      await act(async () => { vi.advanceTimersByTime(60_000); });
      expect(tickers()).toBe(1);
    } finally {
      schedule.mockRestore();
      cancel.mockRestore();
      vi.useRealTimers();
    }
  });

  it('commits rename on Enter and blur, preserves Unicode drafts, and reverts on Escape', async () => {
    const first = job(123, 'Shared title');
    const second = job(124, 'Shared title');
    publishJobs([first, second]);
    compareSelection.setPrimary(first.id);
    const patch = vi.spyOn(jobsSocket, 'patchMetadata').mockResolvedValue(undefined);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.textContent).toContain('#123 · Shared title');
    expect(host.textContent).toContain('#124 · Shared title');
    expect(host.querySelectorAll('.job-rename')).toHaveLength(1);

    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Rename #123 · Shared title"]')!.click());
    let input = host.querySelector<HTMLInputElement>('[aria-label="Title for run #123"]')!;
    act(() => enter(input, '  Þröstur – horn  '));
    expect(input.value).toBe('  Þröstur – horn  ');
    await act(async () => input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
    expect(patch).toHaveBeenLastCalledWith(first.id, { label: '  Þröstur – horn  ' });

    act(() => compareSelection.setPrimary(second.id));
    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Rename #124 · Shared title"]')!.click());
    input = host.querySelector<HTMLInputElement>('[aria-label="Title for run #124"]')!;
    act(() => enter(input, 'Blur title'));
    await act(async () => input.blur());
    expect(patch).toHaveBeenLastCalledWith(second.id, { label: 'Blur title' });

    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Rename #124 · Blur title"]')!.click());
    input = host.querySelector<HTMLInputElement>('[aria-label="Title for run #124"]')!;
    act(() => enter(input, 'Discard me'));
    act(() => input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    expect(patch).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('#124 · Blur title');
  });

  it('marks imported jobs without presenting a formula name', async () => {
    const imported = job(12, 'Returned speaker', 'cad-import');
    imported.config_summary = { geometry_type: 'imported', ingest_id: 'wgi_example' };
    publishJobs([imported]);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.querySelector('.job-card .pill')?.textContent).toBe('CAD');
    expect(host.textContent).not.toContain('cad-import');

    // In the CAD workspace every run in the rail is a CAD run, so the pill has
    // nothing left to say: it marks the exception, not the rule.
    await act(async () => { workspaceModeStore.setMode('cad'); });
    expect(host.querySelector('.job-card .pill')).toBeNull();
  });

  it('keeps collapsed CAD runs to one line and only reads operation detail after expansion', async () => {
    preferencesStore.update({ showDeveloperDetails: true });
    const fromFusion = job(14, 'Speaker', 'cad-import');
    fromFusion.config_summary = { geometry_type: 'imported', ingest_id: 'wgi_example' };
    fromFusion.client_request_id = null;
    fromFusion.cad_intent = { operation_id: 'op-7' };
    const byHand = job(13, 'Parametric');
    byHand.client_request_id = 'something-else';
    const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response(JSON.stringify({
      operationId: 'op-7', kind: 'prepare_and_solve', state: 'accepted', stage: 'submitted',
      reason: null, message: null, jobId: fromFusion.id, attemptGeneration: 1,
      setupRevisionId: null, preparationId: null, snapshot: null, legacy: true,
      createdAt: '2026-09-14T10:00:00Z', updatedAt: '2026-09-14T10:00:05Z',
      approvals: [], preparation: null,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetcher);
    publishJobs([fromFusion, byHand]);
    await act(async () => root.render(<JobsPanel/>));

    expect(host.querySelector('.job-cad-operation')).toBeNull();
    expect(fetcher.mock.calls.map(([input]) => String(input)))
      .not.toContain('/api/cadlink/operations/op-7');

    act(() => compareSelection.setPrimary(fromFusion.id));
    await vi.waitFor(() => expect(host.querySelector('.job-cad-operation')).not.toBeNull());
    const notes = [...host.querySelectorAll('.job-cad-operation')];
    expect(notes).toHaveLength(1);
    expect(notes[0].textContent).toContain('Solve inputs');
    expect(notes[0].textContent).toContain('Operationop-7');
    expect(fetcher.mock.calls.map(([input]) => String(input))
      .filter((path) => path === '/api/cadlink/operations/op-7')).toHaveLength(1);
  });

  it('shows inputs for a retried CAD job without a submission key while the operation endpoint is gone', async () => {
    preferencesStore.update({ showDeveloperDetails: true });
    const retried = job(17, 'Retried speaker', 'cad-import');
    retried.client_request_id = null;
    retried.parent_job_id = 'old-job';
    retried.cad_provenance = { operation_id: 'op-retained', setup: { revision_id: 'setup', digest: 'digest', origin: 'user' } };
    retried.cad_state = {
      operation_id: 'op-retained', job_id: retried.id, state: 'accepted', stage: 'submitted', reason: null, message: null,
      snapshot: { document_name: 'Retried speaker', manifest_sha256: 'retained-snapshot', artifact_sha256: 'artifact', project_lineage_id: 'project' },
      preparation: { preparation_id: 'retained-preparation', ingest_id: 'retained-ingest', blocking_finding_ids: [], report_sha256: 'report' },
      approvals: [], setup_defaults: false, frame_axis_automatic: null, received_at: 'received', updated_at: 'moved',
    };
    const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response('{}', { status: 404 }));
    vi.stubGlobal('fetch', fetcher);
    publishJobs([retried]); compareSelection.setPrimary(retried.id);
    await act(async () => root.render(<JobsPanel/>));
    const inputs = host.querySelector('.cad-solve-inputs')!;
    expect(inputs.textContent).toContain('SnapshotRetried speakerretained-snapshot');
    expect(inputs.textContent).toContain('Preparationretained-preparation');
    expect(inputs.textContent).toContain('Setup revisionsetup');
    expect(fetcher.mock.calls.some(([input]) => String(input).includes('/operations/'))).toBe(false);
  });

  it('shows imported geometry inputs when no operation identity was retained', async () => {
    preferencesStore.update({ showDeveloperDetails: true });
    const imported = job(18, 'Imported', 'cad-import');
    imported.client_request_id = null;
    imported.config_summary = { geometry_type: 'imported', ingest_id: 'ingest' };
    publishJobs([imported]); compareSelection.setPrimary(imported.id);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.querySelector('.cad-solve-inputs')?.textContent).toContain('Operationnot recorded');
  });

  it('names every bound input of a CAD-created solve from its operation and job', async () => {
    preferencesStore.update({ showDeveloperDetails: true });
    const fromFusion = job(16, 'Bound speaker', 'cad-import');
    fromFusion.config_summary = { geometry_type: 'imported', ingest_id: 'wgi_example' };
    fromFusion.client_request_id = null;
    fromFusion.cad_intent = { operation_id: 'op-bound' };
    fromFusion.solve_options = { ...fromFusion.solve_options, engine: 'beat-cpu' };
    const manifest = `sha256:${'a'.repeat(64)}`;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/cadlink/operations/op-bound') {
        return new Response(JSON.stringify({
          operationId: 'op-bound', kind: 'prepare_and_solve', state: 'accepted', stage: 'submitted',
          reason: null, message: null, jobId: fromFusion.id, attemptGeneration: 1,
          setupRevisionId: 'wgs_bound', preparationId: 'wgp_bound',
          snapshot: { manifestSha256: manifest, documentName: 'Bound speaker', projectLineageId: 'wgl_bound' },
          legacy: false, createdAt: '2026-09-14T10:00:00Z', updatedAt: '2026-09-14T10:00:05Z',
          approvals: [], preparation: null,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ path: null }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }));
    publishJobs([fromFusion]);
    compareSelection.setPrimary(fromFusion.id);

    await act(async () => root.render(<JobsPanel/>));

    await vi.waitFor(() => expect(host.querySelector('.cad-solve-inputs')).not.toBeNull());
    const inputs = host.querySelector<HTMLElement>('.cad-solve-inputs')!;
    expect(inputs.textContent).toContain(`SnapshotBound speaker${manifest}`);
    expect(inputs.textContent).toContain('Preparationwgp_bound');
    expect(inputs.textContent).toContain('Setup revisionwgs_bound');
    expect(inputs.textContent).toContain('Enginebeat-cpu');
  });

  it('does not infer a historical job engine from its bound setup revision', async () => {
    preferencesStore.update({ showDeveloperDetails: true });
    const fromFusion = job(17, 'Old speaker', 'cad-import');
    fromFusion.config_summary = { geometry_type: 'imported', ingest_id: 'wgi_example' };
    fromFusion.client_request_id = null;
    fromFusion.cad_intent = { operation_id: 'op-old' };
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toBe('/api/cadlink/operations/op-old');
      return new Response(JSON.stringify({
        operationId: 'op-old', kind: 'prepare_and_solve', state: 'accepted', stage: 'submitted',
        reason: null, message: null, jobId: fromFusion.id, attemptGeneration: 1,
        setupRevisionId: 'wgs_old', preparationId: 'wgp_old', snapshot: null, legacy: false,
        createdAt: '2026-09-14T10:00:00Z', updatedAt: '2026-09-14T10:00:05Z',
        approvals: [], preparation: null,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetcher);
    publishJobs([fromFusion]);
    compareSelection.setPrimary(fromFusion.id);

    await act(async () => root.render(<JobsPanel/>));
    await vi.waitFor(() => expect(host.textContent).toContain('Preparationwgp_old'));

    expect(host.textContent).toContain('Enginenot recorded');
    const requests = fetcher.mock.calls.map(([input]) => String(input));
    expect(requests.filter((path) => path === '/api/cadlink/operations/op-old')).toHaveLength(1);
    expect(requests.some((path) => path.includes('/setup-revisions/'))).toBe(false);
  });

  it('ignores a submission key or CAD operation that is not a string', async () => {
    const odd = job(15, 'Odd');
    Object.assign(odd, { client_request_id: 42, cad_intent: { operation_id: 42 } });
    preferencesStore.update({ showDeveloperDetails: true });
    const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response('{}', { status: 404 }));
    vi.stubGlobal('fetch', fetcher);
    publishJobs([odd]);
    await act(async () => root.render(<JobsPanel/>));
    await act(async () => { compareSelection.setPrimary(odd.id); await Promise.resolve(); });
    expect(host.querySelector('.job-card.selected')).not.toBeNull();
    expect(host.querySelector('.job-cad-operation')).toBeNull();
    expect(fetcher.mock.calls.filter(([input]) => String(input).includes('/operations/'))).toEqual([]);
  });

  it('recalls a CAD run ingestion into the CAD workspace and viewport', async () => {
    const imported = job(12, 'Returned speaker', 'cad-import');
    imported.config_summary = { geometry_type: 'imported' };
    imported.cad_source = {
      ingest_id: 'wgi_archived', design_id: 'wgd_archived', lineage_id: 'wgl_archived',
      archive_stem: 'returned-speaker', manifest_sha256: 'sha256:manifest',
      document_name: 'Returned speaker', return_state_hash: null,
    };
    const record = {
      ingest_id: 'wgi_archived', created_at: '2026-08-08T00:00:00Z', return_id: 'return-1',
      manifest_sha256: 'sha256:manifest', artifact_sha256: 'sha256:artifact', report_sha256: 'sha256:report',
      acoustic_domain: 'free-space', scope: { status: 'clean', degraded_skip_count: 0 },
      sources: [{ id: 'source-hf', role: 'HF', required: true, instance_id: null, default_drive_channel_id: 'drive-hf', suggested_resolution_mm: 2 }],
      mesh_sizes: { rigid_size_mm: 4, transition_mm: 3, source_size_mm: { 'source-hf': 2 } },
      skipped_source_ids: [], freshness: { verdict: 'per-instance', instances: [] }, findings: [],
      symmetry: { cut_planes: [], planes: {} }, healing: {}, sizing_estimate: {}, polar_grid_derivation: {}, tag_map: {},
    } satisfies CadReturnIngestRecord;
    const mesh = ['$MeshFormat', '2.2 0 8', '$EndMeshFormat', '$Nodes', '3', '1 0 0 0', '2 1 0 0', '3 0 1 0', '$EndNodes', '$Elements', '1', '1 2 2 1 1 1 2 3', '$EndElements', ''].join('\n');
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/viewport-mesh')
      ? new Response(mesh, { status: 200 })
      : new Response(JSON.stringify(String(input).endsWith('/workspace') ? workspaceFor(record.ingest_id, { ...archivedRequest(record.ingest_id), geometry: {
        ...archivedRequest(record.ingest_id).geometry, manifest_sha256: record.manifest_sha256, artifact_sha256: record.artifact_sha256 } }) : record),
        { status: 200, headers: { 'Content-Type': 'application/json' } })));
    publishJobs([imported]);
    await act(async () => root.render(<JobsPanel/>));

    await act(async () => {
      host.querySelector<HTMLButtonElement>('[aria-label="Select #12 · Returned speaker"]')!.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(workspaceModeStore.getSnapshot().mode).toBe('cad');
    expect(useCadReturnStore.getState().ingestRecord?.ingest_id).toBe('wgi_archived');
    expect(importedMeshStore.getSnapshot().cad?.ingestId).toBe('wgi_archived');
    expect(importedMeshStore.getSnapshot().cad?.name).toBe('Returned speaker');
  });

  it.each(['error', 'cancelled', 'complete'] satisfies JobItem['status'][])('asks for the retained setup of a %s run without results, and reports why it is unavailable', async status => {
    const imported = { ...job(19, 'Retained setup'), status, has_results: false, script_snapshot: null,
      config_summary: { geometry_type: 'imported' }, cad_source: { ingest_id: 'wgi_unavailable' } } as unknown as JobItem;
    const reportStatus = vi.spyOn(cadWorkspace.getSnapshot(), 'reportStatus');
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ detail: 'Specific retained input unavailable' }),
      { status: 404, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetcher);
    publishJobs([imported]);
    await act(async () => root.render(<JobsPanel/>));
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[aria-label="Select #19 · Retained setup"]')!.click();
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(fetcher).toHaveBeenCalledWith(`/api/runs/${imported.id}/workspace`, { signal: expect.any(AbortSignal) });
    expect(reportStatus.mock.calls.at(-1)?.[0]).toContain('Specific retained input unavailable');
    expect(useCadReturnStore.getState().ingestRecord).toBeNull();
  });

  it('reports when a selected CAD run no longer has archived ingestion artifacts', async () => {
    const imported = job(13, 'Missing speaker', 'cad-import');
    imported.config_summary = { geometry_type: 'imported' };
    imported.cad_source = {
      ingest_id: 'wgi_missing', design_id: null, lineage_id: null, archive_stem: null,
      manifest_sha256: null, document_name: 'Missing speaker', return_state_hash: null,
    };
    const reportStatus = vi.spyOn(cadWorkspace.getSnapshot(), 'reportStatus');
    const fetcher = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/workspace')
      ? new Response(JSON.stringify(workspaceFor('wgi_missing')), { status: 200, headers: { 'Content-Type': 'application/json' } })
      : new Response(JSON.stringify({ detail: 'Unknown ingestion record wgi_missing' }),
        { status: 404, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetcher);
    publishJobs([imported]);
    await act(async () => root.render(<JobsPanel/>));

    await act(async () => {
      host.querySelector<HTMLButtonElement>('[aria-label="Select #13 · Missing speaker"]')!.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(workspaceModeStore.getSnapshot().mode).toBe('cad');
    expect(fetcher.mock.calls.some(([input]) => String(input).includes('/ingest/wgi_missing'))).toBe(true);
    const said = reportStatus.mock.calls.at(-1)?.[0];
    expect(said).toContain('Cannot show Missing speaker');
    expect(said).toContain('The archived CAD model and mesh are no longer available.');
    expect(importedMeshStore.getSnapshot().cad).toBeNull();
  });

  // Setting .value in a test replaces the whole string no matter where the
  // caret is, so the rename tests above pass either way. A real keystroke does
  // not: with the caret merely placed at the end, the first character typed
  // appends to the old title instead of replacing it.
  it('selects the existing title when rename opens, so typing replaces it', async () => {
    const selected = job(42, 'horn_v12');
    publishJobs([selected]);
    compareSelection.setPrimary(selected.id);
    await act(async () => root.render(<JobsPanel/>));

    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Rename #42 · horn_v12"]')!.click());
    const input = host.querySelector<HTMLInputElement>('[aria-label="Title for run #42"]')!;

    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe('horn_v12'.length);
  });

  it('shows a failed rename and restores the server title', async () => {
    const selected = job(7, 'Original');
    publishJobs([selected]);
    compareSelection.setPrimary(selected.id);
    vi.spyOn(jobsSocket, 'patchMetadata').mockRejectedValue(new Error('offline'));
    await act(async () => root.render(<JobsPanel/>));
    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Rename #7 · Original"]')!.click());
    const input = host.querySelector<HTMLInputElement>('[aria-label="Title for run #7"]')!;
    act(() => enter(input, 'Stale draft'));
    await act(async () => input.blur());
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('offline');
    expect(host.textContent).toContain('#7 · Original');
    expect(host.textContent).not.toContain('Stale draft');
  });

  it('offers the radiation-impedance download only while the run still has one', async () => {
    const radiationLink = () => [...host.querySelectorAll<HTMLAnchorElement>('.job-card footer a')]
      .find((link) => link.textContent === 'Radiation Z');
    const plain = job(1, 'No campaign');
    const withArtifact = { ...job(2, 'Cardioid'), has_radiation_impedance_artifact: true };
    publishJobs([plain, withArtifact]);
    compareSelection.setPrimary(plain.id);
    await act(async () => root.render(<JobsPanel/>));
    expect(radiationLink()).toBeUndefined();

    act(() => compareSelection.setPrimary(withArtifact.id));
    expect(radiationLink()?.getAttribute('href')).toBe(`/api/radiation-impedance/${withArtifact.id}`);
    expect(radiationLink()?.hasAttribute('download')).toBe(true);
    expect(radiationLink()?.hasAttribute('target')).toBe(false);

    // Retention can clean the archive up under a run that once had one.
    act(() => publishJobs([plain, { ...withArtifact, has_radiation_impedance_artifact: false }]));
    expect(radiationLink()).toBeUndefined();
  });

  it('opens job logs in the in-app text dialog', async () => {
    const completed = job(8, 'Logged run');
    publishJobs([completed]);
    compareSelection.setPrimary(completed.id);
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    const fetchMock = vi.fn(async () => new Response('solver output\nfinished\n'));
    vi.stubGlobal('fetch', fetchMock);
    await act(async () => root.render(<JobsPanel/>));

    const log = [...host.querySelectorAll<HTMLButtonElement>('.job-card footer button')]
      .find((button) => button.textContent === 'Log')!;
    await act(async () => {
      log.click();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(open).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledWith(
      `/api/jobs/${completed.id}/log`,
      { signal: expect.any(AbortSignal) },
    );
    expect(document.querySelector('[role="dialog"] pre')?.textContent).toContain('solver output');
  });

  it('says why a passive-cardioid run pauses on its extra campaign stage', async () => {
    const running: JobItem = {
      ...job(9, 'Cardioid'),
      status: 'running', progress: 0.2, stage: 'radiation_impedance',
      stage_message: 'Solving passive-cardioid radiation impedance 32/160 at 400 Hz',
    };
    publishJobs([running]);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.textContent).toContain('Solving passive-cardioid radiation impedance 32/160 at 400 Hz');
    expect(host.textContent).toContain('own radiation-impedance matrix');

    act(() => publishJobs([{ ...running, stage: 'solve', stage_message: 'Solving 4/24' }]));
    expect(host.textContent).not.toContain('own radiation-impedance matrix');
  });

  it('walks a run through every stage word in adapter order', async () => {
    const base = { ...job(10, 'Stages'), status: 'queued' as const, completed_at: null, progress: 0 };
    publishJobs([{ ...base, stage: null, stage_message: null }]);
    await act(async () => root.render(<JobsPanel/>));
    // A job accepted but not yet running shows an active status right away,
    // not a silent gap between pressing Solve and something appearing.
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Preparing mesh');

    const running = { ...base, status: 'running' as const };
    act(() => publishJobs([{ ...running, stage: 'mesh', stage_message: 'Building the surface mesh', progress: 0.1 }]));
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Preparing mesh');

    act(() => publishJobs([{ ...running, stage: 'assemble', stage_message: 'Configuring Metal BEM solve', progress: 0.3 }]));
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Starting…');

    act(() => publishJobs([{ ...running, stage: 'solve', stage_message: 'Solving frequency 1/8 with Metal BEM', frequency_progress: { done: 1, total: 8 }, progress: 0.4 }]));
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');
    expect(host.querySelector('.job-frequency')?.textContent).toBe('frequency 1 of 8');

    act(() => publishJobs([{ ...running, stage: 'postprocess', stage_message: 'Packaging BEMPP BEM solver results', progress: 0.9 }]));
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Combining');
  });

  it('shows an ETA after a later frequency checkpoint, measured from when the solve stage began', async () => {
    resetSolveStageClocksForTests();
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-08T00:00:00Z'));
    try {
      const running: JobItem = {
        ...job(11, 'ETA'), status: 'running', completed_at: null,
        started_at: '2026-08-08T00:00:00Z', queued_at: '2026-08-08T00:00:00Z',
        stage: 'solve', stage_message: 'Solving frequency 1/10 with BEAT Engine', frequency_progress: { done: 1, total: 10 }, progress: 0.1,
      };
      publishJobs([running]);
      await act(async () => root.render(<JobsPanel/>));
      // One frequency done: no rate to average yet.
      expect(host.querySelector('.job-frequency')?.textContent).toBe('frequency 1 of 10');
      expect(host.querySelector('.job-frequency')?.textContent).not.toContain('ETA');

      // 20 s pass with the job still in its solve stage the whole time, then
      // a second frequency finishes: 1 new frequency in 20 s -> 20 s/freq -> 8
      // remaining -> 160 s -> 2:40. The clock is measured from when this job
      // entered the solve stage, not from its overall started_at, so a
      // meshing/warm-up interval before this stage began never inflates it.
      await act(async () => { vi.advanceTimersByTime(20_000); });
      act(() => publishJobs([{ ...running, stage_message: 'Solving frequency 2/10 with BEAT Engine', frequency_progress: { done: 2, total: 10 }, progress: 0.2 }]));
      expect(host.querySelector('.job-frequency')?.textContent).toBe('frequency 2 of 10 · ETA 2:40');
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    {
      name: 'plain BEAT sweep',
      firstMessage: 'Solving frequency 1/4 with BEAT Engine',
      firstCount: { done: 1, total: 4 },
      nextMessage: 'Solving frequency 2/4 with BEAT Engine',
      nextCount: { done: 2, total: 4 },
      firstProgress: 0.4,
      setupProgress: [0.42, 0.44],
      nextProgress: 0.48,
      setupLine: 'frequency 1 of 4',
      nextLine: 'frequency 2 of 4 · ETA 0:40',
    },
    {
      name: 'imported multi-channel BEAT sweep',
      firstMessage: 'Solving frequency 4/8 of drive channel 1/3 (hf) with BEAT Engine',
      firstCount: { done: 4, total: 8, channel: { index: 1, count: 3 } },
      nextMessage: 'Solving frequency 2/8 of drive channel 2/3 (mf) with BEAT Engine',
      nextCount: { done: 2, total: 8, channel: { index: 2, count: 3 } },
      firstProgress: 0.35 + 0.5 * 7 / 24,
      setupProgress: [0.35 + 0.5 * 8 / 24, 0.35 + 0.5 * 9 / 24],
      nextProgress: 0.35 + 0.5 * 10 / 24,
      setupLine: 'frequency 4 of 8 · channel 1 of 3 · work 38%',
      nextLine: 'frequency 2 of 8 · channel 2 of 3 · work 42% · ETA 1:33',
    },
  ])('keeps $name progress through interleaved setup logs in the parametric run list', async ({
    firstMessage, nextMessage, firstCount, nextCount, firstProgress, setupProgress, nextProgress, setupLine, nextLine,
  }) => {
    resetSolveStageClocksForTests();
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-08T00:00:00Z'));
    try {
      const start = '2026-08-08T00:00:00Z';
      const running: JobItem = {
        ...job(24, 'BEAT setup chatter'), status: 'running', completed_at: null,
        started_at: start, queued_at: start, progress: firstProgress,
        stage: 'solve', stage_message: firstMessage, frequency_progress: firstCount,
        config_summary: { drive_channel_ids: ['hf', 'mf', 'lf'] },
        solve_options: { engine: 'beat', num_frequencies: 4 } as JobItem['solve_options'],
      };
      publishJobs([running]);
      await act(async () => root.render(<JobsPanel/>));
      expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');

      await act(async () => { vi.advanceTimersByTime(4_000); });
      act(() => publishJobs([{
        ...running, stage: 'setup', stage_message: 'Setting up BEAT solver context', progress: setupProgress[0],
      }]));
      expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');
      expect(host.querySelector('.job-frequency')?.textContent).toContain(
        setupLine.split(' · work ')[0],
      );

      await act(async () => { vi.advanceTimersByTime(6_000); });
      act(() => publishJobs([{
        ...running, stage: 'setup', stage_message: 'Initializing BEAT sweep worker', progress: setupProgress[1],
      }]));
      expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');
      expect(host.querySelector('.job-frequency')?.textContent).toContain(
        setupLine.split(' · work ')[0],
      );
      if (setupLine.includes('work')) expect(host.querySelector('.job-frequency')?.textContent).toContain(setupLine);

      await act(async () => { vi.advanceTimersByTime(10_000); });
      act(() => publishJobs([{
        ...running, stage: 'solve', stage_message: nextMessage, frequency_progress: nextCount, progress: nextProgress,
      }]));
      expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');
      expect(host.querySelector('.job-frequency')?.textContent).toContain(nextLine);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows an indeterminate bar with no ETA when the solve stage reports no per-frequency count', async () => {
    const running: JobItem = {
      ...job(12, 'Batched'), status: 'running', completed_at: null,
      stage: 'solve', stage_message: 'Solving the sweep', progress: 0.3,
    };
    publishJobs([running]);
    await act(async () => root.render(<JobsPanel/>));
    const bar = host.querySelector('.progress');
    expect(bar?.className).toContain('indeterminate');
    expect(bar?.getAttribute('aria-valuenow')).toBeNull();
    expect(host.querySelector('.job-frequency')).toBeNull();
    // Elapsed time keeps counting even with no per-frequency progress: the
    // header clock, driven by started_at, is unaffected by indeterminate mode.
    expect(host.querySelector('.job-card.running time')?.textContent).not.toBe('');
  });

  it('shows overall progress and ETA across every drive channel for an imported multi-channel solve', async () => {
    // server/solver/beat_imported.py and bempp_imported.py solve one drive
    // channel's frequencies at a time and name both counts in their own
    // stage message; the run card reads overall progress across the whole
    // solve, not just the channel in flight, plus which channel that is.
    resetSolveStageClocksForTests();
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-08T00:00:00Z'));
    try {
      const base: JobItem = {
        ...job(14, 'Imported multi-channel'), status: 'running', completed_at: null,
        started_at: '2026-08-08T00:00:00Z', queued_at: '2026-08-08T00:00:00Z',
        stage: 'solve', stage_message: 'Solving frequency 1/8 of drive channel 1/3 (hf) with BEAT Engine', frequency_progress: { done: 1, total: 8, channel: { index: 1, count: 3 } }, progress: 0.35 + 0.5 / 24,
      };
      publishJobs([base]);
      await act(async () => root.render(<JobsPanel/>));
      expect(host.querySelector('.job-frequency')?.textContent).toBe('frequency 1 of 8 · channel 1 of 3 · work 4%');

      // First channel (8 frequencies) finishes, second channel is under way:
      // overall completed = 8 + 3 = 11 of 24.
      await act(async () => { vi.advanceTimersByTime(16_000); });
      act(() => publishJobs([{
        ...base, stage_message: 'Solving frequency 3/8 of drive channel 2/3 (mf) with BEMPP BEM', frequency_progress: { done: 3, total: 8, channel: { index: 2, count: 3 } }, progress: 0.35 + 0.5 * 11 / 24,
      }]));
      // 10 new units in 16 s -> 13 remaining -> ~21 s -> 0:21.
      expect(host.querySelector('.job-frequency')?.textContent).toBe('frequency 3 of 8 · channel 2 of 3 · work 46% · ETA 0:21');
    } finally {
      vi.useRealTimers();
    }
  });

  it('recovers the right stage purely from job state on a fresh mount, as after a page reload', async () => {
    // No local memory feeds this: a brand-new JobsPanel, mounted against a
    // job that was already mid-solve, must show the same stage a page that
    // had been open the whole time would.
    const running: JobItem = {
      ...job(13, 'Reloaded'), status: 'running', completed_at: null,
      stage: 'solve', stage_message: 'Solving frequency 5/9 with Metal BEM', frequency_progress: { done: 5, total: 9 }, progress: 0.5,
    };
    publishJobs([running]);
    await act(async () => root.render(<JobsPanel/>));
    expect(host.querySelector('.job-stage-word')?.textContent).toBe('Solving');
    expect(host.querySelector('.job-frequency')?.textContent).toContain('frequency 5 of 9');
    expect(host.querySelector('.progress[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('50');
  });

  it('filters by title, numbered handle, bare number, and formula with distinct empty states', async () => {
    publishJobs([job(123, 'Tritonia', 'OSSE'), job(456, 'Other', 'Le Cleac’h')]);
    await act(async () => root.render(<JobsPanel/>));
    const filter = host.querySelector<HTMLInputElement>('[aria-label="Filter runs"]')!;
    for (const query of ['trit', '#123', '123', 'osse']) {
      act(() => enter(filter, query));
      expect(host.textContent).toContain('#123 · Tritonia');
      expect(host.textContent).not.toContain('#456 · Other');
    }
    act(() => enter(filter, 'missing'));
    expect(host.textContent).toContain('No runs match the filter');
    expect(host.textContent).toContain('Clear the search');
    act(() => publishJobs([]));
    expect(host.textContent).toContain('No runs yet');
    expect(host.textContent).not.toContain('No runs match the filter');
  });

  it('toggles the kept-only list and restores all runs', async () => {
    publishJobs([job(1, 'Ordinary'), job(2, 'Kept', 'OSSE', 3)]);
    await act(async () => root.render(<JobsPanel/>));
    const toggle = host.querySelector<HTMLButtonElement>('[aria-label="Show kept runs only"]')!;
    act(() => toggle.click());
    expect(host.textContent).toContain('#2 · Kept');
    expect(host.textContent).not.toContain('#1 · Ordinary');
    act(() => toggle.click());
    expect(host.textContent).toContain('#1 · Ordinary');
    expect(host.textContent).toContain('#2 · Kept');
  });

  it('shows export controls only on the selected run', async () => {
    const first = job(1, 'First');
    const second = job(2, 'Second');
    publishJobs([first, second]);
    compareSelection.setPrimary(first.id);
    await act(async () => root.render(<JobsPanel/>));

    let exports = host.querySelectorAll<HTMLButtonElement>('button[aria-label^="More export options for"]');
    expect(exports).toHaveLength(1);
    expect(exports[0].ariaLabel).toBe('More export options for First');

    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Select #2 · Second"]')!.click());
    exports = host.querySelectorAll<HTMLButtonElement>('button[aria-label^="More export options for"]');
    expect(exports).toHaveLength(1);
    expect(exports[0].ariaLabel).toBe('More export options for Second');
  });

  it('identifies the run history and keeps current-row and button state aligned', async () => {
    const first = job(1, 'First');
    const second = job(2, 'Second');
    publishJobs([first, second]);
    compareSelection.setPrimary(first.id);
    await act(async () => root.render(<JobsPanel/>));

    const list = host.querySelector<HTMLElement>('[role="list"][aria-label="Run history"]')!;
    const items = [...list.querySelectorAll<HTMLElement>('[role="listitem"]')];
    const firstButton = list.querySelector<HTMLButtonElement>('[aria-label="Select #1 · First"]')!;
    const secondButton = list.querySelector<HTMLButtonElement>('[aria-label="Select #2 · Second"]')!;
    const firstItem = firstButton.closest<HTMLElement>('[role="listitem"]')!;
    const secondItem = secondButton.closest<HTMLElement>('[role="listitem"]')!;
    expect(items).toHaveLength(2);
    expect([firstItem.getAttribute('aria-current'), secondItem.getAttribute('aria-current')]).toEqual(['true', null]);
    expect([firstButton.getAttribute('aria-pressed'), secondButton.getAttribute('aria-pressed')]).toEqual(['true', 'false']);

    act(() => secondButton.click());

    expect([firstItem.getAttribute('aria-current'), secondItem.getAttribute('aria-current')]).toEqual([null, 'true']);
    expect([firstButton.getAttribute('aria-pressed'), secondButton.getAttribute('aria-pressed')]).toEqual(['false', 'true']);
  });

  it('restores the configured kept threshold and never hides active runs', async () => {
    preferencesStore.update({ minRating: 4 });
    const active = { ...job(3, 'Active'), status: 'running' as const, rating: 0 };
    publishJobs([job(1, 'Low', 'OSSE', 2), job(2, 'High', 'OSSE', 5), active]);
    await act(async () => root.render(<JobsPanel/>));
    const toggle = host.querySelector<HTMLButtonElement>('[aria-label="Show kept runs only"]')!;

    expect(host.textContent).toContain('#2 · High');
    expect(host.textContent).toContain('#3 · Active');
    expect(host.textContent).not.toContain('#1 · Low');
    act(() => toggle.click());
    expect(preferencesStore.getSnapshot().minRating).toBe(0);
    act(() => toggle.click());
    expect(preferencesStore.getSnapshot().minRating).toBe(4);
  });

  it.each(['cancel', 'confirm'] as const)('requires explicit confirmation after protection fails: %s', async (action) => {
    const run = job(1, 'Offline run');
    publishJobs([run]);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    const reason = 'The folder for this run is not available: /lost/Runs. Reconnect it and try again, or delete the run without protecting its Fusion model.';
    const remove = vi.spyOn(jobsSocket, 'deleteJob')
      .mockRejectedValueOnce(new JobModelProtectionError(reason))
      .mockImplementation(async () => publishJobs([]));
    await act(async () => root.render(<JobsPanel/>));
    await act(async () => host.querySelector<HTMLButtonElement>('.job-remove')!.click());
    expect(remove).toHaveBeenCalledExactlyOnceWith(run.id);
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog.textContent).toContain(reason);
    expect(dialog.textContent).toContain('No files on disk will be deleted.');
    const label = action === 'cancel' ? 'Cancel' : 'Delete anyway';
    const button = [...dialog.querySelectorAll('button')].find(button => button.textContent === label)!;
    await act(async () => button.click());
    if (action === 'cancel') {
      expect(remove).toHaveBeenCalledOnce();
      expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    } else {
      expect(remove).toHaveBeenLastCalledWith(run.id, { skipModelProtection: true });
      expect(host.querySelectorAll('.job-card')).toHaveLength(0);
    }
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });

  it('uses the shared cancelling word while a Stop request is pending', async () => {
    publishJobs([{ ...job(1, 'Pending stop'), status: 'running', cancellation_requested: true }]);
    await act(async () => root.render(<JobsPanel/>));
    const stop = host.querySelector<HTMLButtonElement>('.job-card footer button')!;
    expect(stop.textContent).toBe('Cancelling…');
    expect(stop.disabled).toBe(true);
  });

  it.each(['mesh', 'error', null])('labels failed runs calmly with their actual stage: %s', async stage => {
    publishJobs([{ ...job(1, 'Failed run'), status: 'error', stage, error_message: 'Could not build the surface mesh.' }]);
    await act(async () => root.render(<JobsPanel/>));
    const card = host.querySelector('.job-card.failed')!;
    expect(card.querySelector(':scope > p')?.textContent).toBe(`Failed after 1.0 s${stage === 'mesh' ? ' · mesh stage' : ''}`);
    const diagnostic = card.querySelector('.job-error')!;
    expect(diagnostic.textContent).toBe('Could not build the surface mesh.');
    expect(diagnostic.getAttribute('title')).toBe(diagnostic.textContent);
    expect([...card.querySelectorAll('footer button')].every(button => button.classList.contains('btn'))).toBe(true);
    expect(host.querySelector('.panel-text-action')?.className).toBe('panel-text-action');
  });

  it('confirms the global failed count including failures hidden by search', async () => {
    const visible = { ...job(1, 'Visible'), status: 'error' as const };
    const hidden = { ...job(2, 'Hidden'), status: 'error' as const };
    publishJobs([visible, hidden]);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const clear = vi.spyOn(jobsSocket, 'clearFailed').mockResolvedValue(undefined);
    await act(async () => root.render(<JobsPanel/>));
    const filter = host.querySelector<HTMLInputElement>('[aria-label="Filter runs"]')!;
    act(() => enter(filter, 'Visible'));

    const clearFailed = host.querySelector<HTMLButtonElement>('.panel-text-action')!;
    expect(clearFailed.closest('.jobs-history-actions')).not.toBeNull();
    expect(host.querySelector('.panel-meta .panel-text-action')).toBeNull();
    await act(async () => clearFailed.click());

    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Remove all 2 failed runs'));
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('1 failed run hidden'));
    expect(clear).toHaveBeenCalledOnce();
  });

  it('presents cancelled runs separately and only shows retention copy with provenance', async () => {
    const cancelled = { ...job(3, 'Stopped'), status: 'cancelled' as const, has_results: false };
    publishJobs([cancelled]);
    await act(async () => root.render(<JobsPanel/>));

    const card = host.querySelector('.job-card')!;
    expect(card.classList.contains('cancelled')).toBe(true);
    expect(card.textContent).toContain('Cancelled.');
    expect(card.textContent).toContain('Cancelled after');
    expect(card.textContent).not.toContain('cleaned up');

    act(() => publishJobs([{ ...job(4, 'Pruned'), has_results: false, results_discarded_at: '2026-08-11T00:00:00Z' }]));
    expect(host.textContent).toContain('Results were cleaned up to save space.');
  });

  it('does not rename the design when an older run is selected', () => {
    act(() => useDocumentStore.getState().setDesignName('next-design'));
    selectJob(job(9, '260808_old-design_v03'));
    expect(useDocumentStore.getState().designName).toBe('next-design');
    expect(designMocks.replaceWithJobDesign).toHaveBeenCalledOnce();
  });

  it.each(['parametric', 'cad'] as const)('heads %s history with the design name only in parametric', async mode => {
    workspaceModeStore.setMode(mode);
    publishJobs([]);
    await act(async () => root.render(<JobsPanel/>));
    if (mode === 'parametric') expect(host.querySelector('.run-name-field [aria-label="Design name"]')).not.toBeNull();
    else expect(host.querySelector('.run-name-field')).toBeNull();
    const actions = host.querySelector('[aria-label="Job preferences"]')!.closest('.run-name-field, .jobs-history-actions')!;
    expect(actions.querySelector('input, textarea, [role="textbox"], [contenteditable="true"]') !== null).toBe(mode === 'parametric');
    const names = [...host.querySelectorAll('input, textarea')].filter(field => /name/i.test(field.getAttribute('aria-label') ?? ''));
    expect(names.length > 0).toBe(mode === 'parametric');
  });

});

describe('jobs panel Runs folder', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    resetWorkspaceFolderStore();
    localStorage.clear();
    preferencesStore.resetForTests();
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    act(() => publishJobs([]));
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  // Every export is written by the backend into this folder, and the desktop
  // window has no download shelf to reveal where a file went. If this control
  // stops naming the folder, a successful export is indistinguishable from a
  // silent failure -- which is exactly how the v0.3.0 STEP reports read.
  it('names the output folder and changes it on click', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      calls.push(String(input));
      const chosen = calls.includes('/api/folders/select');
      return new Response(
        JSON.stringify({ path: chosen ? 'C:/Chosen' : 'C:/Documents/WG', selected: chosen }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }));

    await act(async () => root.render(<JobsPanel/>));
    expect(calls).toContain('/api/workspace/path');
    const folder = host.querySelector<HTMLButtonElement>('.jobs-output-folder-path')!;
    expect(folder.textContent).toBe('C:/Documents/WG');

    await act(async () => folder.click());
    expect(calls).toContain('/api/folders/select');
    expect(host.querySelector('.jobs-output-folder-path')?.textContent).toBe('C:/Chosen');
  });

  it('offers to choose a folder when the backend cannot name one', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('nope', { status: 500 })));

    await act(async () => root.render(<JobsPanel/>));

    expect(host.querySelector('.jobs-output-folder-path')?.textContent).toBe('Choose WG folder…');
    // A folder that could not be read is not an alert: it must not crowd out
    // the run errors that share this column.
    expect(host.querySelector('.jobs-output-folder [role="alert"]')).toBeNull();
  });
});
