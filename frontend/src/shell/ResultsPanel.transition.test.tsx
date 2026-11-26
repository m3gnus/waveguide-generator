import { serializeDesign, useDesignStore, resetDesignStore } from '../stores/design';
import { workspaceModeStore } from '../stores/workspaceMode';
import { useCadReturnStore } from '../stores/cadReturn';
import { importedMeshStore } from '../viewport/importedMeshStore';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { jobsSocket, type JobItem, type JobsSnapshot } from '../api/jobsSocket';
import { RETURNED_STEP_UNAVAILABLE } from '../api/returnedStep';
import { compareSelection, provisionalResults, resultsCache } from '../api/results';
import { preferencesStore } from '../prefs/preferences';
import { resultViewStore } from '../stores/resultView';
import { useRunExportStore } from '../stores/runExports';
import { provideExportDestinationPrompt } from './exportDestinationPrompt';
import * as coordinator from './JobsCoordinator';
import { ResultsPanel } from './ResultsPanel';

const exportMocks = vi.hoisted(() => ({
  runWorkspaceExportBundle: vi.fn(),
}));
vi.mock('../results/exporters', () => ({
  runWorkspaceExportBundle: exportMocks.runWorkspaceExportBundle,
}));

function job(id: string): JobItem {
  return {
    id, run_number: 1, parent_job_id: null,
    archive_folder: 'server-folder', archive_run: `7_recorded-${id}`,
    label: id, status: 'complete', progress: 1, stage: null,
    stage_message: null, created_at: '2026-08-08T00:00:00Z',
    queued_at: '2026-08-08T00:00:00Z', started_at: null,
    completed_at: '2026-08-08T00:00:01Z', config_summary: {}, solve_options: {} as JobItem['solve_options'],
    has_results: true, has_mesh_artifact: false, error_message: null,
    cancellation_requested: false, mesh_stats: null, script_snapshot: { version: 1, design: serializeDesign(useDesignStore.getState().design) },
    design_revision: 1, polar_grid: {}, rating: null, exported_files: [],
    auto_export_completed_at: null, auto_export_formats: {}, raw_results_file: null,
    mesh_artifact_file: null, log_tail: [],
  };
}

function publishJobs(jobs: JobItem[]): void {
  const manager = jobsSocket as unknown as {
    snapshot: JobsSnapshot;
    listeners: Set<() => void>;
  };
  manager.snapshot = {
    connection: 'connected', epoch: 1, cursor: 1, jobs, error: null,
  };
  manager.listeners.forEach((listener) => listener());
}

function response(frequencies: number[], ok = true): Response {
  const digest = 'a'.repeat(64);
  const result = {
    result_kind: 'parametric',
    result_contract_version: 1,
    client_request_id: null,
    client_metadata: {},
    provenance: {
      schema_version: 1,
      wg_version: 'test',
      dependency_shas: {},
      request_sha256: digest,
      geometry_sha256: digest,
      solve_options_sha256: digest,
      request_identity: 'execution',
      execution_request_sha256: digest,
      execution_geometry_sha256: digest,
      execution_solve_options_sha256: digest,
      effective_request_sha256: digest,
      effective_geometry_sha256: digest,
      effective_solve_options_sha256: digest,
      resolved_engine: 'test',
    },
    frequencies,
    metadata: {},
  };
  return new Response(JSON.stringify(ok ? result : { detail: 'result vanished' }), {
    status: ok ? 200 : 500,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('atomic results display transitions', () => {
  let host: HTMLDivElement;
  let root: Root;
  let pending: Map<string, (value: Response) => void>;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    resetDesignStore(); workspaceModeStore.setMode('parametric'); importedMeshStore.clear();
    useRunExportStore.getState().resetForTests();
    resultViewStore.resetForTests();
    resultsCache.clear();
    provisionalResults.clear();
    compareSelection.clear();
    preferencesStore.resetForTests();
    preferencesStore.update({ chartTypes: ['summary'] });
    exportMocks.runWorkspaceExportBundle.mockReset().mockResolvedValue({
      directory: 'C:\\Users\\tester\\AppData\\Roaming\\WaveguideGenerator\\workspace\\1_old',
      files: ['C:\\Users\\tester\\AppData\\Roaming\\WaveguideGenerator\\workspace\\1_old\\1_old.csv'],
      failures: [],
    });
    // The export dialog the top bar mounts, answered as the user would.
    provideExportDestinationPrompt(async () => ({
      token: 'destination-handle', directory: '/exports',
    }));
    pending = new Map();
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => new Promise<Response>((resolve) => {
      pending.set(String(input).split('/').at(-1)!, resolve);
    })));
    publishJobs([
      job('old'), job('old-overlay'), job('new'), job('new-overlay'), job('broken'),
    ]);
    compareSelection.setPrimary('old');
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    provideExportDestinationPrompt(null);
    act(() => root.unmount());
    host.remove();
    publishJobs([]);
    compareSelection.clear();
    useRunExportStore.getState().resetForTests();
    resultViewStore.resetForTests();
    resultsCache.clear();
    provisionalResults.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('retains active comparison payloads beyond the history cache and when removing an overlay', async () => {
    const rows = Array.from({ length: 18 }, (_, index) => ({ ...job(`compare-${index}`), has_radiation_impedance_artifact: true }));
    publishJobs(rows);
    compareSelection.setPrimary(rows[0].id);
    const fetcher = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/presentation')
      ? new Response(JSON.stringify({ schema_version: 1, frequencies: [100], aperture_names: [], matrix: { real: [], imaginary: [] } }))
      : response([100]));
    vi.stubGlobal('fetch', fetcher);
    await act(async () => root.render(<ResultsPanel/>));
    for (const row of rows.slice(1)) await act(async () => compareSelection.toggleOverlay(row.id));
    // Count only result and port-data reads. The setup's settings changes
    // schedule debounced /api/settings saves that may land mid-test on a slow
    // run; they are not result fetches.
    const payloadFetches = () => fetcher.mock.calls.filter(([url]) => /^\/api\/(results|radiation-impedance)\//.test(String(url)));
    expect(fetcher.mock.calls.filter(([url]) => String(url).startsWith('/api/results/'))).toHaveLength(18);
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith('/presentation'))).toHaveLength(18);
    expect(resultsCache.keys()).toHaveLength(15);
    const count = payloadFetches().length;
    expect(count).toBe(36);
    await act(async () => compareSelection.toggleOverlay(rows[1].id));
    expect(payloadFetches()).toHaveLength(count);
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe(rows[0].id);
  });

  it('shows a new warming solve once alongside the previous results', async () => {
    const control = vi.spyOn(coordinator, 'useOptionalSolveControl').mockReturnValue(null);
    await act(async () => root.render(<ResultsPanel/>));
    await act(async () => pending.get('old')!(response([100])));
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    expect(host.textContent).not.toContain('Loading results');
    control.mockReturnValue({
      plan: null, planPending: false, cadMode: false, importedGeometryActive: false, disabled: false, submitting: false, label: 'Solve',
      title: 'BEAT Metal is warming up.', readinessRequested: true, waitingForEngine: true, waitingEngine: 'beat-metal',
      readiness: { code: 'engine_unavailable', engine: 'beat-metal', message: 'BEAT Metal is warming up.',
        remedies: [{ kind: 'wait' }, { kind: 'use_engine', engine: 'beat-cpu', label: 'Use BEAT CPU', same_solver: true }] },
      solve: vi.fn(), prepareEngine: vi.fn(), prepareAndSolve: vi.fn(), useEngine: vi.fn(), stopWaiting: vi.fn(),
      preparationError: null, actionError: null, preparingEngine: null,
    });
    await act(async () => root.render(<ResultsPanel/>));
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    const progress = host.querySelectorAll('.solve-progress.solve-readiness');
    expect(progress).toHaveLength(1);
    expect(progress[0].textContent).toBe('BEAT Metal is warming up. The solve starts when it is ready.Stop');
    expect([...progress[0].querySelectorAll('button')].map(button => button.textContent)).toEqual(['Stop']);
  });

  it('says an accepted solve\'s engine notice as one dismissible information line above the charts', async () => {
    const notice = 'This engine solves every woofer at fixed velocity (1 m/s RMS), without its driver. To solve the drivers, set Advanced backend under Solver to Automatic, BEAT CPU, BEAT Metal or Metal-BEM.';
    vi.spyOn(coordinator, 'useOptionalSolveControl').mockReturnValue({
      plan: null, planPending: false, cadMode: false, importedGeometryActive: false, disabled: false, submitting: false, label: 'Solve',
      title: 'Solve', readinessRequested: false, waitingForEngine: false, waitingEngine: null, readiness: null,
      solve: vi.fn(), prepareEngine: vi.fn(), prepareAndSolve: vi.fn(), useEngine: vi.fn(), stopWaiting: vi.fn(),
      preparationError: null, actionError: null, preparingEngine: null, solveNotice: { id: 1, message: notice },
    });
    await act(async () => root.render(<ResultsPanel/>));
    await act(async () => pending.get('old')!(response([100])));
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    const area = host.querySelector('.results-panel > .results-messages')!;
    const line = area.querySelector('.results-message[data-severity="info"]')!;
    expect(line.textContent).toBe(notice);
    expect(line.getAttribute('role')).toBe('status');
    expect(host.querySelector('[role="alert"]')).toBeNull();
    await act(async () => line.querySelector<HTMLButtonElement>('.results-message-dismiss')!.click());
    expect(host.querySelector('.results-message')).toBeNull();
    const more = host.querySelector<HTMLButtonElement>('.results-messages-toggle')!;
    expect(more.textContent).toBe('+1 more');
    await act(async () => more.click());
    expect(host.querySelector('.results-message-info')?.textContent).toBe(notice);
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
  });

  it('keeps one complete previous set until the new set swaps atomically', async () => {
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');

    act(() => compareSelection.setPrimary('new'));
    expect(host.textContent).toContain('Showing previous results');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toBe('old');

    await act(async () => { pending.get('new')!(response([200, 400])); });
    expect(host.textContent).not.toContain('Showing previous results');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('new');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toBe('new');
  });

  it('clears the previous charts if the incoming result fetch fails', async () => {
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    act(() => compareSelection.setPrimary('broken'));
    expect(host.textContent).toContain('Showing previous results');

    await act(async () => { pending.get('broken')!(response([], false)); });
    expect(host.textContent).toContain('Results unavailable');
    expect(host.textContent).toContain('result vanished');
    expect(host.querySelector('.results-panel')?.hasAttribute('data-result-primary')).toBe(false);
    expect(host.querySelector('.result-grid')).toBeNull();

    // The old failure is keyed to `broken`; it must not flash under a new
    // selection during the render before that selection's effect clears it.
    act(() => compareSelection.setPrimary('new'));
    expect(host.textContent).not.toContain('Results unavailable');
    expect(host.textContent).not.toContain('result vanished');
    expect(host.textContent).toContain('Loading results');
    // Settle the module-level request dedupe before the next test.
    await act(async () => { pending.get('new')!(response([200])); });
  });

  it('retries a failed pinned result without changing the selection', async () => {
    compareSelection.setPrimary('broken');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('broken')!(response([], false)); });

    expect(host.textContent).toContain('Results unavailable');
    const retry = [...host.querySelectorAll('button')].find((button) => button.textContent === 'Retry');
    expect(retry).toBeDefined();

    await act(async () => { retry!.click(); });
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => { pending.get('broken')!(response([315])); });

    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'broken', following: false });
    expect(host.textContent).not.toContain('Results unavailable');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('broken');
  });

  it('retries a failed result while following the latest solve', async () => {
    publishJobs([job('broken'), job('old')]);
    compareSelection.followLatest('broken');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('broken')!(response([], false)); });

    expect(host.textContent).toContain('Results unavailable');
    const retry = [...host.querySelectorAll('button')].find((button) => button.textContent === 'Retry');
    expect(retry).toBeDefined();

    await act(async () => { retry!.click(); });
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => { pending.get('broken')!(response([400])); });

    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'broken', following: true });
    expect(host.textContent).not.toContain('Results unavailable');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('broken');
  });

  // The rail kept showing the previous run after a new solve finished: a
  // result picked by hand pins the primary slot, and the pin outlived every
  // later solve. A submitted run claims the slot at submission time and takes
  // it the moment it has something to show -- not before, so the pinned result
  // stays on screen for the length of the solve.
  it('hands a pinned slot to the run a new solve submitted, once it has results', async () => {
    publishJobs([job('old')]);
    compareSelection.setPrimary('old');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');

    const running = job('fresh');
    Object.assign(running, { status: 'running', progress: .2, has_results: false, completed_at: null });
    await act(async () => {
      compareSelection.awaitRun('fresh');
      publishJobs([running, job('old')]);
      await Promise.resolve();
    });
    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'old', following: false, awaiting: 'fresh' });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');

    await act(async () => { publishJobs([job('fresh'), job('old')]); await Promise.resolve(); });
    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'fresh', following: true, awaiting: null });
    await act(async () => { pending.get('fresh')!(response([200])); });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('fresh');
  });

  it('leaves the pinned result alone when the run it submitted fails', async () => {
    publishJobs([job('old')]);
    compareSelection.setPrimary('old');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });

    const failed = job('fresh');
    Object.assign(failed, { status: 'error', has_results: false, error_message: 'solver failed' });
    await act(async () => {
      compareSelection.awaitRun('fresh');
      publishJobs([failed, job('old')]);
      await Promise.resolve();
    });

    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'old', following: false, awaiting: null });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
  });

  it('does not mix a resolved new primary with a still-loading overlay', async () => {
    act(() => compareSelection.toggleOverlay('old-overlay'));
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    expect(host.querySelector('.result-grid')).toBeNull();
    await act(async () => { pending.get('old-overlay')!(response([125])); });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toContain('old-overlay');

    await act(async () => {
      compareSelection.toggleOverlay('old-overlay');
      compareSelection.setPrimary('new');
      compareSelection.toggleOverlay('new-overlay');
      await Promise.resolve();
    });
    expect(host.textContent).toContain('Showing previous results');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toContain('old-overlay');

    await act(async () => { pending.get('new')!(response([200])); });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('old');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toContain('old-overlay');

    await act(async () => { pending.get('new-overlay')!(response([250])); });
    expect(host.textContent).not.toContain('Showing previous results');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('new');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).toContain('new-overlay');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-set')).not.toContain('old');
  });

  it('follows the first streamed frequency, then swaps to the canonical result', async () => {
    publishJobs([job('old')]);
    compareSelection.followLatest('old');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });

    const liveJob = job('live');
    Object.assign(liveJob, {
      status: 'running', progress: .4, has_results: false, completed_at: null,
      solve_options: { num_frequencies: 2 } as JobItem['solve_options'],
    });
    await act(async () => {
      // The claim a submitted solve leaves behind: nothing else may take the
      // charts off the run on screen, so a streamed run has to be one this
      // window asked for.
      compareSelection.awaitRun('live');
      publishJobs([liveJob, job('old')]);
      provisionalResults.apply('live', 1, {
        frequencies: [200],
        metadata: { provisional: { completed_frequency_count: 1, expected_frequency_count: 2 } },
      });
      await Promise.resolve();
    });

    expect(compareSelection.getSnapshot()).toMatchObject({ primary: 'live', following: true });
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('live');
    expect(host.textContent).toContain('Live · 1/2 frequencies');
    expect(pending.has('live')).toBe(false);
    expect([...host.querySelectorAll('button')].find((button) => button.textContent?.startsWith('Export'))?.disabled).toBe(true);

    const completeLive = job('live');
    await act(async () => {
      publishJobs([completeLive, job('old')]);
      await Promise.resolve();
    });
    expect(pending.has('live')).toBe(true);
    await act(async () => { pending.get('live')!(response([200, 400])); });
    expect(host.textContent).not.toContain('Live ·');
    expect(host.querySelector('.results-panel')?.getAttribute('data-result-primary')).toBe('live');
    expect(provisionalResults.get('live')).toBeUndefined();
  });

  it.each([true, false])('labels adaptive snapshots with acquired frequencies, with provisional metadata=%s', async (withMetadata) => {
    preferencesStore.update({ chartTypes: ['summary', 'phase_response', 'impedance', 'directivity_index'] });
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    const liveJob = job('adaptive');
    Object.assign(liveJob, {
      status: 'running', progress: .4, has_results: false, completed_at: null,
      solve_options: { num_frequencies: 48 } as JobItem['solve_options'],
    });
    const frequencies = Array.from({ length: 48 }, (_, i) => 100 + i * 10);
    await act(async () => {
      compareSelection.awaitRun('adaptive');
      publishJobs([liveJob]);
      provisionalResults.apply('adaptive', 1, {
        frequencies,
        frequency_status: frequencies.map((_, i) => i < 8 ? 'solved' : 'interpolated'),
        ...(withMetadata ? { metadata: { provisional: { completed_frequency_count: 8, expected_frequency_count: 48 } } } : {}),
      });
      await Promise.resolve();
    });
    expect(host.textContent).toContain('Live · 8/48 frequencies');
    const cards = [...host.querySelectorAll('.result-card')];
    expect(cards.length).toBeGreaterThan(1);
    for (const card of cards) {
      const disclosure = card.querySelector('[role="note"][title*="Adaptive sampling"]');
      expect(disclosure?.textContent).toContain('reconstructed estimates');
      expect(disclosure?.getAttribute('title')).toContain('8 solved, 40 interpolated');
      expect(disclosure?.getAttribute('title')).toContain('narrow resonances can be missed');
    }
    vi.useFakeTimers();
    try {
      await act(async () => {
        provisionalResults.apply('adaptive', 2, {
          frequencies,
          frequency_status: frequencies.map((_, i) => i < 12 ? 'solved' : 'interpolated'),
          ...(withMetadata ? { metadata: { provisional: { completed_frequency_count: 12, expected_frequency_count: 48 } } } : {}),
        });
        await vi.advanceTimersByTimeAsync(250);
      });
      expect(host.textContent).toContain('Live · 12/48 frequencies');
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([false, true])('exports available preferences with skipped reasons and the shared CAD menu in the Results toolbar (returned STEP=%s)', async (stepAvailable) => {
    const fetcher = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation((input, init) => {
      if (String(input) === '/api/export/runs/old/step/availability') {
        return Promise.resolve(new Response(JSON.stringify({
          available: stepAvailable, reason: stepAvailable ? null : RETURNED_STEP_UNAVAILABLE,
        }), { headers: { 'Content-Type': 'application/json' } }));
      }
      return fetcher(input, init);
    });
    exportMocks.runWorkspaceExportBundle.mockResolvedValue({
      directory: '/exports',
      files: ['/exports/old.csv', ...(stepAvailable ? ['/exports/old.step'] : [])],
      failures: [],
    });
    vi.spyOn(jobsSocket, 'patchMetadata').mockResolvedValue(undefined);
    preferencesStore.update({ exportFormats: ['csv', 'step'] });
    workspaceModeStore.setImportedInput('cad'); workspaceModeStore.setMode('cad');
    useCadReturnStore.setState({ ingestRecord: { ingest_id: 'wgi_old' } as never });
    importedMeshStore.setCad({ source: 'cad', ingestId: 'wgi_old' } as never);
    publishJobs([{ ...job('old'), script_snapshot: null, cad_source: { ingest_id: 'wgi_old' } as JobItem['cad_source'],
      config_summary: { formula_type: 'cad-import', geometry_type: 'imported' },
      design_availability: { reopenable: false, source: 'cad-import', reason_code: 'imported_geometry',
        reason: 'Solved from a Fusion return; there are no WG parameters to edit.', note: null },
    }]);
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    const trigger = host.querySelector<HTMLButtonElement>('.results-panel .action-menu-primary')!;
    expect(trigger.textContent).toBe('Export CSV + STEP');
    expect(trigger.title).toContain('STEP solid (.step)');
    await act(async () => { trigger.click(); });
    expect(fetch).toHaveBeenCalledWith('/api/export/runs/old/step/availability', expect.objectContaining({ method: 'POST' }));
    expect(exportMocks.runWorkspaceExportBundle).toHaveBeenCalledOnce();
    expect(exportMocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ jobId: 'old', selectedRun: expect.objectContaining({ cad_source: { ingest_id: 'wgi_old' } }) }),
      stepAvailable ? ['csv', 'step'] : ['csv'], 'confirm',
    );
    if (stepAvailable) {
      expect(host.querySelector('[role="alert"]')).toBeNull();
      expect(host.querySelector('[role="status"]')?.textContent).toContain('2 files written');
    } else {
      expect(host.querySelector('[role="alert"]')?.textContent).toContain(RETURNED_STEP_UNAVAILABLE);
      expect(host.querySelector('[role="alert"]')?.textContent).toContain('Skipped STEP');
      expect(host.querySelector('[role="alert"]')?.textContent).toContain('1 file written');
    }
    expect(document.querySelector('[role="menu"]')).toBeNull();
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-chevron')!.click(); });
    const menu = document.querySelector('[role="menu"]')!;
    const step = [...menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((item) => item.textContent?.includes('STEP solid'))!;
    expect(step.getAttribute('aria-disabled')).toBe(stepAvailable ? null : 'true');
    if (!stepAvailable) expect(step.textContent).toContain(RETURNED_STEP_UNAVAILABLE);
    for (const label of ['Send to CAD', 'Parameter config', 'STL mesh', 'Fusion curves']) {
      expect(menu.textContent).not.toContain(label);
    }
  });

  it('explains why a CAD result cannot be exported after the viewport changes model', async () => {
    workspaceModeStore.setImportedInput('cad'); workspaceModeStore.setMode('cad');
    useCadReturnStore.setState({ ingestRecord: { ingest_id: 'wgi_old' } as never });
    importedMeshStore.setCad({ source: 'cad', ingestId: 'wgi_old' } as never);
    publishJobs([{ ...job('old'), script_snapshot: null, cad_source: { ingest_id: 'wgi_old' } as JobItem['cad_source'],
      config_summary: { formula_type: 'cad-import', geometry_type: 'imported' },
    }]);
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });
    expect(host.querySelector<HTMLButtonElement>('.action-menu-primary')?.disabled).toBe(false);
    await act(async () => {
      useCadReturnStore.setState({ ingestRecord: { ingest_id: 'wgi_other' } as never });
      importedMeshStore.setCad({ source: 'cad', ingestId: 'wgi_other' } as never);
    });
    const trigger = host.querySelector<HTMLButtonElement>('.action-menu-primary')!;
    expect(trigger.disabled).toBe(true);
    expect(trigger.title).toBe("Show this run's model to export its results");
  });

  it('forwards the full result envelope and active channel through the shared export control', async () => {
    preferencesStore.update({ exportFormats: ['csv'] });
    vi.spyOn(jobsSocket, 'patchMetadata').mockResolvedValue(undefined);
    const channel = await response([100]).json();
    const envelope = { ...channel, channel_order: ['drive-mf', 'drive-hf'],
      channels: { 'drive-mf': channel, 'drive-hf': { ...channel, frequencies: [200] } },
    };
    resultViewStore.setView('drive-hf');
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(new Response(JSON.stringify(envelope), {
      headers: { 'Content-Type': 'application/json' },
    })); });
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); });
    expect(exportMocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ result: envelope, channelId: 'drive-hf', jobId: 'old' }), ['csv'], 'confirm',
    );
  });

  it('writes the Results toolbar export through the selected Workspace', async () => {
    preferencesStore.update({ exportFormats: ['csv'] });
    const patchMetadata = vi.spyOn(jobsSocket, 'patchMetadata').mockResolvedValue(undefined);
    await act(async () => { root.render(<ResultsPanel/>); });
    await act(async () => { pending.get('old')!(response([100])); });

    const exportButton = [...host.querySelectorAll('button')]
      .find((button) => button.textContent === 'Export CSV');
    expect(exportButton).toBeDefined();
    await act(async () => { exportButton!.click(); });

    expect(exportMocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ jobId: 'old', jobStem: '1_old', workspaceSubdirectory: 'server-folder/7_recorded-old', destinationToken: 'destination-handle' }),
      ['csv'],
      'confirm',
    );
    expect(patchMetadata).toHaveBeenCalledWith('old', {
      exported_files: ['C:\\Users\\tester\\AppData\\Roaming\\WaveguideGenerator\\workspace\\1_old\\1_old.csv'],
    });
    expect(host.textContent).toContain('1 file written to C:\\Users\\tester\\AppData\\Roaming\\WaveguideGenerator\\workspace\\1_old');
  });
});
