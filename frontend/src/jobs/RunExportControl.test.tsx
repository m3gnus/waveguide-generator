import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { JobItem, JobsSnapshot } from '../api/jobsSocket';
import { jobsSocket } from '../api/jobsSocket';
import { compareSelection } from '../api/results';
import { EXPORT_FORMATS, preferencesStore } from '../prefs/preferences';
import { hydrateJobDesign } from './jobDesign';
import { designForFamily, serializeDesign } from '../stores/design';
import { useRunExportStore } from '../stores/runExports';
import { provideExportDestinationPrompt } from '../shell/exportDestinationPrompt';
import { ExportCancelledError } from '../api/exportDestination';
import { RunExportControl } from './RunExportControl';
import { RETURNED_STEP_UNAVAILABLE } from '../api/returnedStep';
import { resetSolveOptionsStore, useImportedSolveOptionsStore, useSolveOptionsStore } from '../stores/solveOptions';
import { JobsPanel } from '../shell/JobsPanel';
import { useCadSendOutcome } from '../design/useSendToCad';
import { activityStore } from '../shell/activity';

const mocks = vi.hoisted(() => ({
  fetchJobResults: vi.fn(),
  runWorkspaceExportBundle: vi.fn(),
  sendDesignToCad: vi.fn(),
  checkReturnedStep: vi.fn(),
}));

vi.mock('../api/designIo', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/designIo')>(),
  sendDesignToCad: mocks.sendDesignToCad,
}));

vi.mock('../api/results', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/results')>(),
  fetchJobResults: mocks.fetchJobResults,
}));

vi.mock('../api/returnedStep', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/returnedStep')>(),
  checkReturnedStep: mocks.checkReturnedStep,
}));

vi.mock('../results/exporters', () => ({
  runWorkspaceExportBundle: mocks.runWorkspaceExportBundle,
}));

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  const promise = new Promise<T>((resolvePromise) => { resolve = resolvePromise; });
  return { promise, resolve };
}

function completeJob(overrides: Partial<JobItem> = {}): JobItem {
  const design = designForFamily('OSSE');
  return {
    archive_folder: 'stored_horn_v07', archive_run: '1_stored_horn_v07',
    id: 'job-export-1', run_number: 1, parent_job_id: null,
    status: 'complete', progress: 1, stage: 'complete', stage_message: null,
    created_at: '2026-08-10T10:00:00Z', queued_at: '2026-08-10T10:00:00Z',
    started_at: '2026-08-10T10:00:01Z', completed_at: '2026-08-10T10:01:00Z',
    config_summary: { formula_type: 'OSSE' }, solve_options: {} as JobItem['solve_options'], has_results: true, has_mesh_artifact: true,
    label: 'stored_horn_v07', error_message: null, cancellation_requested: false, mesh_stats: null,
    script_snapshot: { version: 1, design: serializeDesign(design) }, design_revision: 42,
    polar_grid: {}, rating: null, exported_files: ['earlier.csv'], auto_export_completed_at: null,
    auto_export_formats: {}, raw_results_file: 'result.json', mesh_artifact_file: null, log_tail: [],
    ...overrides,
  };
}

function cadJob(): JobItem {
  return completeJob({
    config_summary: { formula_type: 'cad-import', geometry_type: 'imported' },
    script_snapshot: null,
    design_availability: {
      reopenable: false, source: 'cad-import', reason_code: 'imported_geometry',
      reason: 'Solved from a Fusion return; there are no WG parameters to edit.', note: null,
    },
  });
}

function directivityResult() {
  return {
    frequencies: [1000],
    spl_on_axis: { frequencies: [1000], spl: [90], phase_degrees: [5] },
    directivity: {
      horizontal: [[[-30, -6], [0, 0], [30, -6]]],
      vertical: [[[-20, -5], [0, 0], [20, -5]]],
    },
  };
}

function publishJobs(jobs: JobItem[]): void {
  const manager = jobsSocket as unknown as {
    snapshot: JobsSnapshot;
    listeners: Set<() => void>;
  };
  manager.snapshot = { connection: 'connected', epoch: 1, cursor: 1, jobs, error: null };
  manager.listeners.forEach((listener) => listener());
}

async function settle() {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

function menuItem(label: string): HTMLButtonElement {
  const item = [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
    .find((button) => button.textContent?.includes(label));
  if (!item) throw new Error(`Missing menu item: ${label}`);
  return item;
}

describe('RunExportControl', () => {
  let host: HTMLDivElement;
  let root: Root;
  let patchMetadata: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    preferencesStore.resetForTests();
    resetSolveOptionsStore();
    compareSelection.clear();
    publishJobs([]);
    useRunExportStore.getState().resetForTests();
    activityStore.reset();
    mocks.fetchJobResults.mockResolvedValue({ frequencies: [1000], spl_on_axis: { spl: [90] } });
    mocks.runWorkspaceExportBundle.mockResolvedValue({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: ['C:/chosen/1_stored_horn_v07/1_stored_horn_v07.csv'],
      failures: [],
    });
    mocks.sendDesignToCad.mockResolvedValue({
      bundlePath: '/cad-library/wglink/1_stored_horn_v07.wglink',
      bundleId: 'wgb_1', exportId: 'wge_1', sequence: 7,
      designHash: 'sha256:d', geometryHash: 'sha256:g', artifactSha256: 'sha256:a',
    });
    mocks.checkReturnedStep.mockResolvedValue({ available: false, reason: RETURNED_STEP_UNAVAILABLE });
    patchMetadata = vi.spyOn(jobsSocket, 'patchMetadata').mockResolvedValue(undefined);
    // The dialog the top bar mounts, standing in for the user answering it.
    provideExportDestinationPrompt(async () => ({
      token: 'destination-handle', directory: 'C:/chosen',
    }));
    vi.stubGlobal('fetch', vi.fn());
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    provideExportDestinationPrompt(null);
    act(() => root.unmount());
    host.remove();
    compareSelection.clear();
    publishJobs([]);
    document.querySelectorAll('.action-menu-popover, .design-menu-status').forEach((element) => element.remove());
    useRunExportStore.getState().resetForTests();
    activityStore.reset();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  const render = (job = completeJob(), onOpenExportSettings = vi.fn()) => act(() => {
    root.render(<RunExportControl job={job} onOpenExportSettings={onOpenExportSettings}/>);
  });

  const openMenu = () => act(() => {
    host.querySelector<HTMLButtonElement>('.action-menu-chevron')!.click();
  });

  it.each([false, true])('shows sizing warnings with the existing export notice (preferred=%s)', async preferred => {
    const warning = 'Sizing reached its backstop. Check fine detail in CAD.';
    preferencesStore.update({ exportFormats: ['step', 'stl'] });
    mocks.runWorkspaceExportBundle.mockResolvedValue({ files: ['/out/horn.step'], failures: [],
      replaced: ['/out/horn.step'], warnings: [warning] });
    render();
    await act(async () => {
      if (preferred) host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click();
      else { host.querySelector<HTMLButtonElement>('.action-menu-chevron')!.click(); }
      await settle();
    });
    if (!preferred) await act(async () => { menuItem('STEP solid').click(); await settle(); });
    expect(host.textContent).toContain(warning);
    expect(host.textContent).toContain('Replaced');
  });

  it('names the storage cause when the complex pressure basis could not be saved', () => {
    render(completeJob({ has_pressure_basis_artifact: false, persistence_warnings: ['Pressure-basis artifact could not be saved: disk full'] }));
    openMenu();
    const item = [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].find((element) => element.textContent?.includes('Complex pressure basis'))!;
    expect(document.querySelector('[role="menu"]')?.textContent).toContain('Pressure-basis artifact could not be saved: disk full');
    expect(item.getAttribute('aria-disabled')).toBe('true');
  });

  it('disables native CAD handoff on a historical run', async () => {
    render(completeJob({ script_snapshot: { version: 1, design: serializeDesign(designForFamily('OSSE-NATIVE')) } }));
    openMenu();
    const item = [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find((button) => button.textContent?.includes('Send to CAD'))!;
    expect(item.getAttribute('aria-disabled')).toBe('true');
    expect(document.body.textContent).toContain('Export STEP or STL');
    // aria-disabled leaves the item clickable: the menu itself must refuse it.
    await act(async () => { item.click(); });
    expect(mocks.sendDesignToCad).not.toHaveBeenCalled();
  });

  it('hides CAD-inapplicable items and gives STEP its own reason', () => {
    render(cadJob());
    openMenu();
    for (const label of ['Send to CAD', 'Parameter config', 'STL mesh', 'Fusion curves']) {
      expect(document.querySelector('[role="menu"]')?.textContent).not.toContain(label);
    }
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STEP solid').textContent).toContain(RETURNED_STEP_UNAVAILABLE);
    expect(menuItem('Frequency data').getAttribute('aria-disabled')).toBeNull();
    expect(document.body.textContent).not.toContain('Solved from a Fusion return');
  });

  function returnedCadJob(overrides: Partial<JobItem> = {}): JobItem {
    return { ...cadJob(), cad_source: { ingest_id: 'wgi_original', design_id: null, lineage_id: 'original',
      archive_stem: 'horn', manifest_sha256: 'sha256:original', document_name: 'horn', return_state_hash: 'sha256:model' }, ...overrides };
  }

  it.each([true, false])('exports a checksum-verified CAD return through the existing run destination flow (results=%s)', async (hasResults) => {
    mocks.checkReturnedStep.mockResolvedValue({ available: true, reason: null });
    const job = returnedCadJob({ has_results: hasResults, ...(!hasResults ? { results_discarded_at: '2026-11-03T10:00:00Z' } : {}) });
    render(job);
    await act(async () => { await settle(); });
    openMenu();
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBeNull();
    if (!hasResults) expect(menuItem('Frequency data').textContent).toContain('removed by retention');
    await act(async () => { menuItem('STEP solid').click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.objectContaining({
      selectedRun: job, jobId: job.id, design: undefined, destinationToken: 'destination-handle',
    }), ['step'], 'confirm');
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(patchMetadata).toHaveBeenCalledOnce();
  });

  it('shows the server’s factual missing-return remedy', async () => {
    render(returnedCadJob());
    await act(async () => { await settle(); });
    openMenu();
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STEP solid').textContent).toContain(RETURNED_STEP_UNAVAILABLE);
    expect(menuItem('STEP solid').textContent).not.toContain('parameters');
  });

  it('includes returned STEP in preferred CAD exports', async () => {
    preferencesStore.update({ exportFormats: ['step'] });
    mocks.checkReturnedStep.mockResolvedValue({ available: true, reason: null });
    render(returnedCadJob());
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['step'], 'confirm');
  });

  it.each(['selection', 'unmount', 'Stop'] as const)('keeps a pending preferred STEP check owned by the export across %s', async (change) => {
    preferencesStore.update({ exportFormats: ['step'] });
    mocks.checkReturnedStep.mockResolvedValue({ available: true, reason: null });
    const job = returnedCadJob();
    render(job);
    await act(async () => { await settle(); });

    // Exercise the real check and its Stop action while the response is pending.
    const { checkReturnedStep } = await vi.importActual<typeof import('../api/returnedStep')>('../api/returnedStep');
    mocks.checkReturnedStep.mockImplementationOnce(checkReturnedStep);
    const response = deferred<Response>();
    let requestSignal: AbortSignal | null | undefined;
    const fetcher = vi.fn<typeof fetch>((_url, init) => {
      requestSignal = init?.signal;
      return new Promise<Response>((resolve, reject) => {
        const abort = () => reject(requestSignal?.reason);
        if (requestSignal?.aborted) abort();
        else requestSignal?.addEventListener('abort', abort, { once: true });
        void response.promise.then(resolve, reject).finally(() => requestSignal?.removeEventListener('abort', abort));
      });
    });
    vi.stubGlobal('fetch', fetcher);
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    expect(fetcher).toHaveBeenCalledOnce();
    expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: true, busyFormats: ['step'] });

    if (change === 'Stop') {
      act(() => activityStore.getSnapshot()[0].cancel!());
    } else if (change === 'selection') {
      render(completeJob({ id: 'other-run' }));
    } else {
      act(() => root.render(<RunExportControl key="other-run" job={completeJob({ id: 'other-run' })} onOpenExportSettings={vi.fn()}/>));
    }
    await act(async () => {
      response.resolve(new Response(JSON.stringify({ available: true, reason: null })));
      await settle();
    });
    expect(requestSignal?.aborted).toBe(change === 'Stop');
    expect(activityStore.getSnapshot()).toHaveLength(0);
    if (change === 'Stop') {
      expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: false, lastNotice: 'Stopped', lastError: null });
      expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
      expect(patchMetadata).not.toHaveBeenCalled();
    } else {
      expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.objectContaining({
        selectedRun: job, jobId: job.id, destinationToken: 'destination-handle',
      }), ['step'], 'confirm');
      expect(patchMetadata).toHaveBeenCalledWith(job.id, { exported_files: [
        'earlier.csv', 'C:/chosen/1_stored_horn_v07/1_stored_horn_v07.csv',
      ] });
      expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: false, lastError: null });
      expect(useRunExportStore.getState().jobs[job.id].lastNotice).toContain('1 file written');
      expect(useRunExportStore.getState().jobs['other-run']).toBeUndefined();
    }
  });

  it('rechecks a previously unavailable STEP when the menu is reopened', async () => {
    render(returnedCadJob());
    await act(async () => { await settle(); });
    openMenu();
    await act(async () => { await settle(); });
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    openMenu();
    mocks.checkReturnedStep.mockResolvedValue({ available: true, reason: null });
    openMenu();
    await act(async () => { await settle(); });
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBeNull();
  });

  it('ignores a capability reply from the previously selected CAD run', async () => {
    const old = deferred<{ available: boolean; reason: null }>();
    const current = deferred<{ available: boolean; reason: string }>();
    mocks.checkReturnedStep.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
    render(returnedCadJob());
    render(returnedCadJob({ id: 'other-run' }));
    await act(async () => { old.resolve({ available: true, reason: null }); await settle(); });
    openMenu();
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    await act(async () => { current.resolve({ available: false, reason: RETURNED_STEP_UNAVAILABLE }); await settle(); });
    expect(menuItem('STEP solid').textContent).toContain(RETURNED_STEP_UNAVAILABLE);
  });

  it('exports an assembly run config from its snapshot while refusing whole-assembly geometry', async () => {
    const job = completeJob({ config_summary: { geometry_type: 'imported', import_origin: 'design-assembly' },
      design_availability: { reopenable: false, source: 'cad-import', reason_code: 'imported_geometry', reason: 'Retained assembly mesh.', note: null } });
    render(job);
    openMenu();
    expect(menuItem('Parameter config').getAttribute('aria-disabled')).toBeNull();
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STEP solid').textContent).toContain('STEP export is not available for imported models.');
    expect(menuItem('STL mesh').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STL mesh').textContent).toContain('STL export is not available for imported models.');
    expect(document.querySelector('[role="menu"]')?.textContent).not.toContain('Send to CAD');
    await act(async () => { menuItem('Parameter config').click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.objectContaining({ selectedRun: job,
      design: hydrateJobDesign(job), designRevision: 42 }), ['mwg_config'], 'confirm');
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
  });

  it('refuses an assembly config without a saved design, including preferred exports', async () => {
    preferencesStore.update({ exportFormats: ['mwg_config', 'step', 'stl', 'fusion_csv'] });
    render(completeJob({ config_summary: { geometry_type: 'imported', import_origin: 'design-assembly' }, script_snapshot: null }));
    openMenu();
    expect(menuItem('Parameter config').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('Parameter config').textContent).toContain('did not keep its design');
    act(() => host.querySelector<HTMLButtonElement>('.action-menu-chevron')!.click());
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    const alert = host.querySelector('[role="alert"]')?.textContent;
    expect(alert).toContain('did not keep its design');
    expect(alert).toContain('STEP export is not available');
    expect(alert).toContain('STL export is not available');
    expect(alert).toContain('no WG profiles');
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
  });

  it('distinguishes an imported mesh run and explains unavailable geometry formats', async () => {
    preferencesStore.update({ exportFormats: ['csv', 'stl'] });
    render(completeJob({ config_summary: { geometry_type: 'imported', import_origin: 'mesh-file' }, script_snapshot: null }));
    openMenu();
    expect(menuItem('Solve setup').getAttribute('aria-disabled')).toBeNull();
    expect(menuItem('STEP solid').textContent).toContain('imported mesh models');
    expect(menuItem('STL mesh').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STL mesh').textContent).toContain('Use Solve setup');
    expect(document.querySelector('[role="menu"]')?.textContent).not.toContain('Send to CAD');
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Use Solve setup');
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['csv'], 'confirm');
  });

  it.each([
    ['step', RETURNED_STEP_UNAVAILABLE],
    ['mwg_config', 'Imported models have no WG parameter config to export.'],
    ['stl', 'STL export is not available for imported models.'],
    ['fusion_csv', 'Imported models have no WG profiles to export.'],
  ] as const)('exports available preferences and explains skipped %s on CAD runs', async (format, reason) => {
    preferencesStore.update({ exportFormats: ['csv', format] });
    render(cadJob());
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain(reason);
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Skipped ');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('1 file written');
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['csv'], 'confirm');
    expect(mocks.fetchJobResults).toHaveBeenCalledOnce();
    expect(preferencesStore.getSnapshot().exportFormats).toEqual(['csv', format]);
    openMenu();
    expect(menuItem('Frequency data').getAttribute('aria-disabled')).toBeNull();
    expect(menuItem('Frequency data').textContent).not.toContain(reason);
    await act(async () => { menuItem('Frequency data').click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['csv'], 'confirm');
  });

  it('writes nothing and reports every reason when all preferences are unavailable', async () => {
    preferencesStore.update({ exportFormats: ['step', 'stl'] });
    render(cadJob());
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    const alert = host.querySelector('[role="alert"]')?.textContent;
    expect(alert).toContain(RETURNED_STEP_UNAVAILABLE);
    expect(alert).toContain('STL export is not available for imported models.');
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(document.querySelector('[role="menu"]')).toBeNull();
  });

  it('exports every available preference and reports skips alongside bundle failures', async () => {
    preferencesStore.update({ exportFormats: ['csv', 'png', 'step', 'stl'] });
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: '/exports', files: ['/exports/run.csv'],
      failures: [{ format: 'png', reason: 'Chart rendering failed.' }],
    });
    render(cadJob());
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['csv', 'png'], 'confirm');
    const alert = host.querySelector('[role="alert"]')?.textContent;
    expect(alert).toContain('1 file written');
    expect(alert).toContain(RETURNED_STEP_UNAVAILABLE);
    expect(alert).toContain('STL export is not available for imported models.');
    expect(alert).toContain('Chart rendering failed.');
  });

  it.each([false, true])('names two preferred formats and titles the trigger (compact=%s)', (compact) => {
    preferencesStore.update({ exportFormats: ['csv', 'png'] });
    act(() => root.render(<RunExportControl job={completeJob()} compact={compact} onOpenExportSettings={vi.fn()}/>));
    const trigger = host.querySelector<HTMLButtonElement>('.action-menu-primary')!;
    expect(trigger.textContent).toBe('Export CSV + PNG');
    expect(trigger.title).toBe('Export Frequency data (.csv) + Charts (.png)');
  });

  it('counts three formats and lists each in the title', () => {
    preferencesStore.update({ exportFormats: ['csv', 'png', 'step'] });
    render();
    const trigger = host.querySelector<HTMLButtonElement>('.action-menu-primary')!;
    expect(trigger.textContent).toBe('Export (3)');
    expect(trigger.title).toBe('Export Frequency data (.csv) + Charts (.png) + STEP solid (.step)');
  });

  it('does no network work or result fetch on hover', () => {
    vi.useFakeTimers();
    render();
    const control = host.querySelector('.action-menu')!;
    act(() => {
      control.dispatchEvent(new PointerEvent('pointerover', { bubbles: true, pointerType: 'mouse' }));
      vi.advanceTimersByTime(180);
    });

    expect(document.querySelector('[role="menu"]')).not.toBeNull();
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('shows export only on the selected run and keeps export separate from selection', () => {
    preferencesStore.update({ exportFormats: [] });
    const exportableOne = completeJob({ id: 'exportable-one', run_number: 1, label: 'exportable_one' });
    const exportableTwo = completeJob({ id: 'exportable-two', run_number: 2, label: 'exportable_two' });
    const running = completeJob({ id: 'running-one', run_number: 3, label: 'running_one', status: 'running' });
    const failed = completeJob({ id: 'failed-one', run_number: 4, label: 'failed_one', status: 'error' });
    publishJobs([exportableOne, exportableTwo, running, failed]);
    compareSelection.setPrimary(exportableOne.id);
    const selectSpy = vi.spyOn(compareSelection, 'setPrimary');

    act(() => { root.render(<JobsPanel/>); });

    const selected = host.querySelector<HTMLElement>('.job-card.selected')!;
    const collapsed = [...host.querySelectorAll<HTMLElement>('.job-card.collapsed')];
    expect(selected.querySelector('[aria-label="Select #1 · exportable_one"]')).not.toBeNull();
    expect(selected.querySelector('.run-export-control')).not.toBeNull();
    expect(collapsed).toHaveLength(1);
    expect(collapsed[0].querySelector('[aria-label="Select #2 · exportable_two"]')).not.toBeNull();
    expect(collapsed[0].querySelector('.run-export-control')).toBeNull();
    expect(host.querySelectorAll('.run-export-control')).toHaveLength(1);

    act(() => { selected.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); });

    expect(selectSpy).not.toHaveBeenCalled();
    expect(compareSelection.getSnapshot().primary).toBe(exportableOne.id);
    expect(document.querySelector('[role="menu"]')).not.toBeNull();
  });

  it('fetches results once for a result item and exports with the job design snapshot', async () => {
    const job = completeJob();
    render(job);
    openMenu();
    await act(async () => { menuItem('Frequency data').click(); await Promise.resolve(); });

    expect(mocks.fetchJobResults).toHaveBeenCalledOnce();
    expect(mocks.fetchJobResults).toHaveBeenCalledWith(job.id);
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledOnce();
    const [context, formats] = mocks.runWorkspaceExportBundle.mock.calls[0];
    expect(formats).toEqual(['csv']);
    expect(context.result).toEqual(await mocks.fetchJobResults.mock.results[0].value);
    expect(context.design).toEqual(hydrateJobDesign(job));
    expect(context.designRevision).toBe(42);
    expect(context.jobStem).toBe('1_stored_horn_v07');
    expect(context.designName).toBe('stored_horn_v07');
    expect(patchMetadata).toHaveBeenCalledWith(job.id, {
      exported_files: ['earlier.csv', 'C:/chosen/1_stored_horn_v07/1_stored_horn_v07.csv'],
    });
  });

  it('exports a CAD run using its own normalization while a file draft uses another angle', async () => {
    const job = cadJob();
    job.solve_options = { ...job.solve_options, polar_config: { norm_angle: 0 } } as JobItem['solve_options'];
    useImportedSolveOptionsStore.getState().updatePolar({ normAngle: 30 });
    render(job);
    openMenu();
    await act(async () => { menuItem('Frequency data').click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][0].normalizationAngle).toBe(0);
  });

  it.each(['parametric', 'imported'] as const)('exports legacy %s runs with their live kind reference', async (kind) => {
    useSolveOptionsStore.getState().updatePolar({ normAngle: 10 });
    useImportedSolveOptionsStore.getState().updatePolar({ normAngle: 30 });
    render(kind === 'imported' ? cadJob() : completeJob());
    openMenu();
    await act(async () => { menuItem('Frequency data').click(); await settle(); });
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][0].normalizationAngle).toBe(kind === 'imported' ? 30 : 10);
  });

  it('shows Stopped for an aborted run Send and records no problem', async () => {
    mocks.sendDesignToCad.mockRejectedValueOnce(new DOMException('Stopped', 'AbortError'));
    const job = completeJob();
    render(job);
    openMenu();
    await act(async () => { menuItem('Send to CAD').click(); await settle(); });
    expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: false, lastError: null, lastNotice: 'Stopped' });
    // A debounced preferences save may run here; cancellation must not log a problem.
    expect(fetch).not.toHaveBeenCalledWith('/api/diagnostics/client-log', expect.anything());
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it('puts Send to CAD first and hands off the selected run snapshot', async () => {
    const polarConfig = {
      angle_range: [0, 120, 25], angle_step: 5, distance: 3, norm_angle: 7,
      inclination: 35, enabled_axes: ['horizontal', 'diagonal'],
      observation_origin: 'mouth', spherical_sampling: false,
    };
    const job = completeJob({
      solve_options: { polar_config: polarConfig } as unknown as JobItem['solve_options'],
      design_uid: 'wgu_01K00000000000000000000000',
    });
    render(job);
    openMenu();

    const labels = [...document.querySelectorAll<HTMLElement>('.action-menu-item-label')]
      .map((element) => element.textContent);
    expect(labels[0]).toBe('Send to CAD');

    await act(async () => { menuItem('Send to CAD').click(); await settle(); });

    expect(mocks.sendDesignToCad).toHaveBeenCalledWith(
      hydrateJobDesign(job),
      42,
      '1_stored_horn_v07',
      null,
      fetch,
      undefined,
      null,
      polarConfig,
      undefined,
      job.design_uid,
    );
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
    expect(useCadSendOutcome.getState().outcome?.text).toContain('The model is ready. In Fusion, choose WGLink → Advanced → Insert');
  });

  it('keeps design-only exports after result retention and disables result formats', async () => {
    const job = completeJob({
      has_results: false,
      results_discarded_at: '2026-08-11T00:00:00Z',
    });
    render(job);
    openMenu();

    // ActionMenu marks unavailable items with aria-disabled, never the native
    // attribute, so the reason stays focusable and announced.
    expect(menuItem('Frequency data').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('Frequency data').textContent).toContain('removed by retention');
    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBeNull();
    await act(async () => { menuItem('STEP solid').click(); await settle(); });

    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ design: hydrateJobDesign(job), designRevision: 42 }),
      ['step'],
      'confirm',
    );
  });

  it('passes a multi-channel result to the bundle writer from a rail action', async () => {
    const wrapped = {
      frequencies: [], channel_order: ['drive-hf', 'drive-mf'],
      channels: { 'drive-hf': directivityResult(), 'drive-mf': directivityResult() },
    };
    mocks.fetchJobResults.mockResolvedValue(wrapped);
    mocks.runWorkspaceExportBundle.mockResolvedValue({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: [
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-hf.csv',
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-mf.csv',
      ],
      failures: [],
    });
    render();
    openMenu();
    await act(async () => { menuItem('Frequency data').click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ result: wrapped }),
      ['csv'],
      'confirm',
    );
    expect(patchMetadata).toHaveBeenCalledWith('job-export-1', {
      exported_files: [
        'earlier.csv',
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-hf.csv',
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-mf.csv',
      ],
    });
  });

  it.each([
    ['Electrical impedance (VituixCAD)', 'zma'],
    ['VituixCAD project', 'vxp'],
  ] as const)('registers %s in the result catalogue', async (label, format) => {
    render();
    openMenu();

    const item = menuItem(label);
    expect(item.getAttribute('aria-disabled')).toBeNull();
    await act(async () => { item.click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ result: expect.any(Object) }),
      [format],
      'confirm',
    );
  });

  it('enables radiation exports only for a job with the retained artifact', async () => {
    render();
    openMenu();
    expect(menuItem('Radiation matrix curves').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('Lossless radiation matrix').textContent).toContain('no port data');

    act(() => host.querySelector<HTMLButtonElement>('.action-menu-chevron')!.click());
    render(completeJob({
      has_radiation_impedance_artifact: true,
      radiation_impedance_artifact_bytes: 512,
    }));
    openMenu();
    const item = menuItem('Lossless radiation matrix');
    expect(item.getAttribute('aria-disabled')).toBeNull();
    await act(async () => { item.click(); await settle(); });

    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({
        jobId: 'job-export-1',
        hasRadiationImpedanceArtifact: true,
      }),
      ['radiation_impedance_npz'],
      'confirm',
    );
  });

  it('writes exactly one on-axis FRD file to the Workspace', async () => {
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    mocks.runWorkspaceExportBundle.mockResolvedValue({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: ['C:/chosen/1_stored_horn_v07/1_stored_horn_v07.frd'],
      failures: [],
    });
    render();
    openMenu();
    await act(async () => { menuItem('On-axis response').click(); await settle(); });

    expect(mocks.fetchJobResults).toHaveBeenCalledOnce();
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ result: directivityResult() }),
      ['on_axis_frd'],
      'confirm',
    );
    expect(patchMetadata).toHaveBeenCalledWith('job-export-1', {
      exported_files: ['earlier.csv', 'C:/chosen/1_stored_horn_v07/1_stored_horn_v07.frd'],
    });
  });

  it('writes one on-axis FRD per drive channel', async () => {
    const wrapped = {
      frequencies: [], channel_order: ['drive-hf', 'drive-mf'],
      channels: { 'drive-hf': directivityResult(), 'drive-mf': directivityResult() },
    };
    mocks.fetchJobResults.mockResolvedValue(wrapped);
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: [
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-hf.frd',
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-mf.frd',
      ],
      failures: [],
    });
    render();
    openMenu();
    await act(async () => { menuItem('On-axis response').click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(
      expect.objectContaining({ result: wrapped }),
      ['on_axis_frd'],
      'confirm',
    );
    expect(patchMetadata).toHaveBeenCalledWith('job-export-1', { exported_files: [
      'earlier.csv',
      'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-hf.frd',
      'C:/chosen/1_stored_horn_v07/1_stored_horn_v07-drive-mf.frd',
    ] });
  });

  it('posts the complete polar set to the workspace and reports its count', async () => {
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: Array.from({ length: 6 }, (_, index) => `C:/chosen/1_stored_horn_v07/${index}.frd`),
      failures: [],
    });
    render(completeJob({ polar_grid: { angle_step: 5 } }));
    openMenu();
    await act(async () => { menuItem('Polar set (VituixCAD)').click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['polar_frd'], 'confirm');
    expect(document.querySelector('[role="status"]')?.textContent).toContain('6 files written');
    expect(document.querySelector('[role="status"]')?.textContent).toContain('C:/chosen/1_stored_horn_v07');
  });

  it('uses the configured default Workspace without opening a picker', async () => {
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: 'C:/default/output/1_stored_horn_v07',
      files: Array.from({ length: 6 }, (_, index) => `C:/default/output/1_stored_horn_v07/${index}.frd`),
      failures: [],
    });
    render(completeJob({ polar_grid: { angle_step: 5 } }));
    openMenu();
    await act(async () => { menuItem('Polar set (VituixCAD)').click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['polar_frd'], 'confirm');
    expect(globalThis.fetch).not.toHaveBeenCalledWith('/api/workspace/select', expect.anything());
    expect(document.querySelector('[role="status"]')?.textContent).toContain('C:/default/output/1_stored_horn_v07');
  });

  it('disables the polar set with a reason when the run has no directivity data', () => {
    render(completeJob({ polar_grid: {} }));
    openMenu();

    const item = menuItem('Polar set (VituixCAD)');
    expect(item.getAttribute('aria-disabled')).toBe('true');
    expect(item.textContent).toContain('no directivity data');
  });

  it('explains a blocked preferred polar export without opening the menu', async () => {
    preferencesStore.update({ exportFormats: ['polar_frd'] });
    render(completeJob({ polar_grid: {} }));

    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });

    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('no directivity data');
    openMenu();
    expect(menuItem('Polar set (VituixCAD)').getAttribute('aria-disabled')).toBe('true');
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
  });

  it('dispatches both canonical chart images as one PNG format', async () => {
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: [
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07_frequency_response.png',
        'C:/chosen/1_stored_horn_v07/1_stored_horn_v07_directivity_map.png',
      ],
      failures: [],
    });
    render();
    openMenu();
    await act(async () => { menuItem('Charts').click(); await settle(); });

    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledWith(expect.any(Object), ['png'], 'confirm');
    expect(document.querySelector('[role="status"]')?.textContent).toContain('2 files');
    expect(document.querySelector('[role="status"]')?.textContent).toContain('C:/chosen/1_stored_horn_v07');
  });

  it('surfaces polar write failures without claiming success', async () => {
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    mocks.runWorkspaceExportBundle.mockResolvedValueOnce({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: [], failures: [{ format: 'polar_frd', reason: 'disk is full' }],
    });
    render(completeJob({ polar_grid: { angle_step: 5 } }));
    openMenu();
    await act(async () => { menuItem('Polar set (VituixCAD)').click(); await settle(); });

    expect(document.querySelector('[role="alert"]')?.textContent).toContain('disk is full');
    expect(document.body.textContent).not.toContain('polar FRD files written');
    expect(patchMetadata).not.toHaveBeenCalled();
  });

  it('opens the menu instead of exporting when preferred formats are empty', () => {
    preferencesStore.update({ exportFormats: [] });
    render();
    act(() => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); });

    expect(document.querySelector('[role="menu"]')).not.toBeNull();
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
    expect(mocks.fetchJobResults).not.toHaveBeenCalled();
  });

  it('runs the configured preferred-format bundle from the primary action', async () => {
    preferencesStore.update({ exportFormats: ['csv', 'step'] });
    render();
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await Promise.resolve(); });

    expect(mocks.fetchJobResults).toHaveBeenCalledOnce();
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledOnce();
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][1]).toEqual(['csv', 'step']);
    // A user asking for the export again gets the export again -- merging would
    // 409 on any format whose bytes carry a timestamp -- but files WG did not
    // write are named and asked about first, which is what `confirm` adds.
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][2]).toBe('confirm');
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][0].design).toEqual(hydrateJobDesign(completeJob()));
  });

  it('asks where the run export goes and carries the handle into the bundle', async () => {
    const asked: string[] = [];
    provideExportDestinationPrompt(async (request) => {
      asked.push(request.title);
      return { token: 'handle-run', directory: '/exports' };
    });
    preferencesStore.update({ exportFormats: ['csv'] });
    render();

    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await Promise.resolve(); });

    expect(asked).toEqual(['Export this run']);
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][0].destinationToken).toBe('handle-run');
  });

  it('writes nothing when the destination dialog is cancelled', async () => {
    provideExportDestinationPrompt(async () => null);
    preferencesStore.update({ exportFormats: ['csv'] });
    render();

    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await Promise.resolve(); });

    // Not even the result fetch: nothing is built for an export with nowhere
    // to go, and no run metadata is stamped with files that do not exist.
    expect(mocks.runWorkspaceExportBundle).not.toHaveBeenCalled();
    expect(patchMetadata).not.toHaveBeenCalled();
    expect(host.textContent).toContain('Export cancelled. No files were written.');
  });

  it('reports a declined replacement as a cancellation, not as a failure', async () => {
    // The user answered "do not replace those". Painting that red beside the
    // run says something went wrong, and nothing did.
    mocks.runWorkspaceExportBundle.mockRejectedValueOnce(new ExportCancelledError());
    preferencesStore.update({ exportFormats: ['csv'] });
    render();

    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await Promise.resolve(); });

    expect(host.textContent).toContain('Export cancelled. No files were written.');
    expect(patchMetadata).not.toHaveBeenCalled();
    expect(useRunExportStore.getState().jobs['job-export-1']?.lastError ?? null).toBeNull();
  });

  it('offers every selectable export format, so the primary action cannot be silently dead', async () => {
    // The preferred-format button requires a run-menu entry for each selected
    // format and offers nothing at all when one is missing. A format that the
    // preferences surface can select but this menu never listed therefore
    // disabled bulk export outright, with no visible reason -- which is what a
    // retired format left behind in a stored profile used to do.
    preferencesStore.update({ exportFormats: EXPORT_FORMATS.map(({ id }) => id) });
    mocks.fetchJobResults.mockResolvedValue(directivityResult());
    render(completeJob({
      polar_grid: { angle_step: 5 },
      has_pressure_basis_artifact: true,
      has_radiation_impedance_artifact: true,
    }));
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await settle(); });

    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(mocks.runWorkspaceExportBundle).toHaveBeenCalledOnce();
    expect(mocks.runWorkspaceExportBundle.mock.calls[0][1]).toEqual(EXPORT_FORMATS.map(({ id }) => id));
  });

  it('disables design formats with the stored reason while leaving result formats enabled', () => {
    const job = completeJob({ script_snapshot: null }) as JobItem & { design_availability: unknown };
    job.design_availability = {
      reopenable: false, source: 'none', reason_code: 'no_stored_design',
      reason: 'This historical run has no stored design.', note: null,
    };
    render(job);
    openMenu();

    expect(menuItem('STEP solid').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('STEP solid').textContent).toContain('no stored design');
    expect(menuItem('Parameter config').getAttribute('aria-disabled')).toBe('true');
    expect(menuItem('Frequency data').getAttribute('aria-disabled')).toBeNull();
  });

  it('reports partial bundle success with the failed format and reason', async () => {
    preferencesStore.update({ exportFormats: ['csv', 'step'] });
    mocks.runWorkspaceExportBundle.mockResolvedValue({
      directory: 'C:/chosen/1_stored_horn_v07',
      files: ['C:/chosen/1_stored_horn_v07/1_stored_horn_v07.csv'],
      failures: [{ format: 'step', reason: 'geometry service unavailable' }],
    });
    render();
    await act(async () => { host.querySelector<HTMLButtonElement>('.action-menu-primary')!.click(); await Promise.resolve(); });

    const alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('1 file written');
    expect(alert?.textContent).toContain('STEP solid (.step)');
    expect(alert?.textContent).toContain('geometry service unavailable');
  });

  it('keeps an in-flight export in the store after the control unmounts', async () => {
    const pending = deferred<{ files: string[]; failures: [] }>();
    mocks.runWorkspaceExportBundle.mockReturnValue(pending.promise);
    const job = completeJob();
    render(job);
    openMenu();
    await act(async () => { menuItem('Frequency data').click(); await Promise.resolve(); });
    expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: true, busyFormats: ['csv'] });

    act(() => root.unmount());
    expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: true, busyFormats: ['csv'] });

    await act(async () => { pending.resolve({ files: ['after-unmount.csv'], failures: [] }); await pending.promise; await Promise.resolve(); });
    expect(useRunExportStore.getState().jobs[job.id]).toMatchObject({ busy: false, busyFormats: [] });
    expect(patchMetadata).toHaveBeenCalledWith(job.id, { exported_files: ['earlier.csv', 'after-unmount.csv'] });
    root = createRoot(host);
  });

  it.each(['running', 'error'] as const)('does not render for a %s job', (status) => {
    render(completeJob({ status }));
    expect(host.querySelector('.run-export-control')).toBeNull();
  });
  it('exports a completed file mesh replay through the chosen output folder even without results', async () => {
    const job = completeJob({ config_summary: { geometry_type: 'imported', import_origin: 'mesh-file' },
      script_snapshot: null, has_results: false });
    const fetcher = vi.fn<typeof fetch>(async (url) => String(url).endsWith('/mesh-replay')
      ? Object.assign(new Response(), { blob: async () => new Blob(['{"schema_version":1,"exact":"retained"}'], { type: 'application/json' }) })
      : new Response(JSON.stringify({ directory: '/chosen', files: ['/chosen/1_stored_horn_v07.wgreplay'] })));
    vi.stubGlobal('fetch', fetcher);
    render(job);
    openMenu();
    const item = [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(button => button.textContent?.includes('Solve setup'))!;
    await act(async () => { item.click(); });
    await vi.waitFor(() => expect(useRunExportStore.getState().jobs[job.id]?.busy).toBe(false));
    expect(useRunExportStore.getState().jobs[job.id]?.lastError).toBeNull();
    expect(fetcher.mock.calls[0][0]).toBe('/api/jobs/job-export-1/mesh-replay');
    const write = fetcher.mock.calls.find(([url]) => url === '/api/workspace/write-export')!;
    const body = write[1]?.body as FormData;
    expect(body.get('destination')).toBe('destination-handle');
    expect(body.get('existing')).toBe('confirm');
    expect(body.get('relative_path')).toBe('1_stored_horn_v07.wgreplay');
    expect(await (body.get('file') as File).text()).toBe('{"schema_version":1,"exact":"retained"}');
    expect(patchMetadata).toHaveBeenCalledWith(job.id, { exported_files: ['earlier.csv', '/chosen/1_stored_horn_v07.wgreplay'] });
  });

  it('offers the existing solve setup export for a CAD imported job', () => {
    render(completeJob({ config_summary: { geometry_type: 'imported' }, script_snapshot: null }));
    openMenu();
    expect(document.querySelector('[role="menu"]')?.textContent).toContain('Solve setup');
  });

});
