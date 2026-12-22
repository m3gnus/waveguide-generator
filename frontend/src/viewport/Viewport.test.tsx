import { expectNoJargon } from '../testing/expectNoJargon';
import '../shell/cadlink/restores';
import { adoptDesignBuild, openImported, type ImportedDisplay } from '../stores/importedModel';
import { bundle as cadBundle, deferred, job as archivedJob, json, mesh as archivedMesh, record as archivedRecord, workspaceFor } from '../shell/cadlink/selection.fixtures';
import { createCadArrivalActions } from '../shell/cadlink/arrivals';
import { activityStore } from '../shell/activity';
/** Reopen a CAD run as history does: `openImported` of the run, shown by the CAD rail. */
const restoreCadJobModel = (run: JobItem, display: ImportedDisplay = {}, fetcher: typeof fetch = fetch) =>
  openImported({ kind: 'run', job: run, display }, fetcher).catch(() => false);

import { currentModel, shownResult, spatialResult } from '../model/currentModel';
import { selectJob } from '../jobs/selectJob';
import { useMeshFreshnessStore } from '../jobs/meshFreshness';
import unreadable from '../model/fixtures/unreadable.json';
import { readFileSync } from 'node:fs';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { SolvePlan } from '../jobs/actions';
import type { DecodedFrame } from '../api/frame';
import type { CadReturnIngestRecord } from '../api/cadlink';
import { jobsSocket, type JobItem, type JobsSnapshot } from '../api/jobsSocket';
import type { PreviewSnapshot } from '../api/previewSocket';
import { compareSelection } from '../api/results';
import { resetCadReturnStore, useCadReturnStore } from '../stores/cadReturn';
import { preferencesStore } from '../prefs/preferences';
import { viewerPreferences } from '../viewerprefs/viewerPreferences';
import { currentDocumentLoad, resetDesignStore, serializeDesign, useDesignStore } from '../stores/design';
import { useDocumentStore } from '../stores/document';
import { workspaceModeStore } from '../stores/workspaceMode';
import { createImportedMeshScene } from './importedMesh';
import { resetSolveOptionsStore, useSolveOptionsStore } from '../stores/solveOptions';
import { importedMeshStore } from './importedMeshStore';
import { parseMSH } from './mshParser';
import { useFieldPlaneStore } from './fieldPlaneStore';
import { useFieldPlaneProbeStore } from './fieldPlaneProbe';
import { SOLVER_MESH_DEBOUNCE_MS } from './solverMeshRefresh';
import meshFixture from './test-fixtures/tagged_sources-small.msh?raw';
import { femFieldFixture } from './test-fixtures/femField';
import { femPlaneReply } from './femPlane.fixtures';
import { FieldPlane } from './FieldPlane';
import { ParamPanel } from '../design/ParamPanel';
import { DemandRenderScheduler } from './demandRender';
import * as canvasModule from './ViewportCanvas';
import * as femSceneModule from './FemFieldScene';

const coordinator = vi.hoisted(() => ({ plan: null as SolvePlan | null, planPending: false }));
vi.mock('../shell/JobsCoordinator', async (original) => ({
  ...await original<typeof import('../shell/JobsCoordinator')>(),
  useOptionalSolveControl: () => ({ plan: coordinator.plan, planPending: coordinator.planPending }),
}));

const frame: DecodedFrame = {
  header: {
    v: 1,
    kind: 'preview',
    epoch: 4,
    seq: 9,
    designRevision: 0,
    lod: 'fine',
    evalMs: 1_388,
    sections: [],
    surfaces: [{
      role: 'horn.inner',
      positions: 'horn.positions',
      normals: 'horn.normals',
      indices: 'horn.indices',
      shading: 'smooth',
      normalMethod: 'analytic-parametric',
    }],
  },
  sections: {
    'horn.positions': new Float32Array([0, 0, 0, 1, 0, 0, 0, 1, 0]),
    'horn.normals': new Float32Array([0, 0, 1, 0, 0, 1, 0, 0, 1]),
    'horn.indices': new Uint32Array([0, 1, 2]),
  },
};

const previewSnapshot: PreviewSnapshot = {
  connection: 'connected',
  epoch: 4,
  frame,
  displayedRevision: 0,
  lastValidRevision: 0,
  stale: true,
  dropped: 0,
  error: 'ATH expression is unsupported',
  errorFields: null,
  errorRevision: 0,
};

const initialPreviewSnapshot = { ...previewSnapshot };
const refreshCalls: number[] = [];

function setInputValue(input: HTMLInputElement, value: string): void {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, value);
}

// Run coherence is decided by the design a run stored, so a run that stands
// for "the model in the viewport" has to carry the design that is on screen.
function completeJob(id: string, fieldPlaneAvailable: boolean): JobItem {
  // Field controls exercise the shown result: its model is also the accepted
  // viewport frame, rather than the stale/error frame used by preview tests.
  const revision = useDesignStore.getState().designRevision;
  Object.assign(previewSnapshot, { frame: { ...frame, documentLoad: currentDocumentLoad(), header: { ...frame.header, designRevision: revision } },
    displayedRevision: revision, awaitingDocumentFrame: false, stale: false, error: null });
  return {
    id,
    status: 'complete', has_results: true,
    config_summary: {},
    design_revision: 1,
    script_snapshot: { version: 1, design: serializeDesign(useDesignStore.getState().design) },
    field_plane_available: fieldPlaneAvailable,
  } as unknown as JobItem;
}

/** Control timeouts only: animation frames and the performance clock stay as each test sets them. */
const controlTimeouts = () => { vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] }); };
const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
afterEach(() => { vi.useRealTimers(); });

function publishJobs(jobs: JobItem[]): void {
  const manager = jobsSocket as unknown as {
    snapshot: JobsSnapshot;
    listeners: Set<() => void>;
  };
  manager.snapshot = { connection: 'connected', epoch: 1, cursor: 1, jobs, error: null };
  manager.listeners.forEach((listener) => listener());
}

const fieldPlane = {
  origin_m: [0, 0, 0] as [number, number, number],
  axis_u: [1, 0, 0] as [number, number, number],
  axis_v: [0, 0, 1] as [number, number, number],
  width_m: 0.2,
  height_m: 0.4,
  nx: 96,
  ny: 96,
};

vi.mock('../api/previewSocket', () => ({
  PREVIEW_FINE_IDLE_MS: 140,
  previewSocket: {
    subscribe: () => () => undefined,
    getSnapshot: () => previewSnapshot,
    refresh: () => refreshCalls.push(1),
    setCurvatureWanted: vi.fn(),
  },
}));

import { femFieldJob, cadViewportEmptyCopy, refitsCamera, Viewport } from './Viewport';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

/** Viewport resolves auto symmetry through React Query, as it does under the app's provider. */
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
function ViewportUnderTest() {
  return <QueryClientProvider client={queryClient}><Viewport /></QueryClientProvider>;
}
afterEach(() => queryClient.clear());
import { assemblyMeshScene } from './solverMeshScene';
import type { CompiledAssembly } from '../api/assembly';
import type { FrameScene } from './frameScene';
import { FACT_DROP } from './ViewportFact';
import { workspaceNavigation } from '../shell/workspaceNavigation';
import { addWoofer, emptyAssembly } from '../stores/assembly';
import { assemblyContentKey, resetAssemblyBuild, useAssemblyBuildStore } from '../stores/assemblyBuild';

describe('CAD viewport empty-state copy', () => {
  it('names the model and points to Results, never repeating its status line', () => {
    expect(cadViewportEmptyCopy({ selected: true, label: 'Tritonia' }))
      .toEqual({ title: 'Tritonia', detail: 'Its status and next step are in Results.' });
    expect(cadViewportEmptyCopy({ selected: false, label: '' }))
      .toEqual({ title: 'No CAD model yet', detail: 'Send a design from Fusion 360 or Onshape to see it here.' });
  });
});

describe('Viewport preview errors', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    Object.assign(previewSnapshot, initialPreviewSnapshot);
    delete previewSnapshot.awaitingDocumentFrame;
    resetDesignStore();
    resetCadReturnStore();
    compareSelection.clear();
    publishJobs([]);
    useFieldPlaneStore.getState().disable();
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    useDocumentStore.setState({ designName: 'loaded-design', filename: 'loaded-design.cfg' });
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    act(() => root.render(<ViewportUnderTest />));
  });

  afterEach(() => {
    const wording = [...host.querySelectorAll('.viewport-empty')].map(element => element.cloneNode(true) as Element);
    act(() => root.unmount());
    vi.restoreAllMocks();
    useDocumentStore.setState({ filename: 'tritonia_mk2.cfg' });
    compareSelection.clear();
    publishJobs([]);
    useFieldPlaneStore.getState().disable();
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    host.remove();
    wording.forEach(element => expectNoJargon(element));
  });

  it('shows a dismissible alert while a retained scene is present', () => {
    const alert = host.querySelector<HTMLElement>('[role="alert"]');
    expect(alert?.textContent).toContain('The view still shows the last design that worked');
    expect(host.textContent).toContain('The 3D view is not available');
    expect(host.textContent).not.toContain('Waiting for geometry');
    expect(host.querySelector('.error-badge')?.textContent).toContain('ERROR');
    expect(host.querySelector('.viewport-name')?.textContent).toBe('loaded-design');

    act(() => alert?.querySelector<HTMLButtonElement>('[aria-label="Dismiss preview error"]')?.click());
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it('renders the design-size readout in the parametric viewport and removes it in CAD mode', () => {
    const saved = { ...previewSnapshot };
    try {
      const revision = useDesignStore.getState().designRevision;
      Object.assign(previewSnapshot, { frame: { ...frame, documentLoad: currentDocumentLoad(), header: { ...frame.header, designRevision: revision,
        previewMetadata: { dimensions_mm: { mouth_opening: [411.7, 320], horn_overall: [411.7, 320, 176.5], enclosure_overall: [450, 360, 240] } } } },
        dimensionsFrame: null, displayedRevision: revision, stale: false, error: null });
      act(() => root.render(<ViewportUnderTest />));
      const readout = host.querySelector('[data-testid="design-dimensions"]')!;
      expect(readout.closest('.wg2-viewport')).not.toBeNull();
      expect([...readout.querySelectorAll('.viewport-fact')].map((fact) => fact.textContent))
        .toEqual(['Mouth 411.7 × 320.0 mm', 'Depth 176.5 mm', 'Enclosure 450.0 × 360.0 × 240.0 mm']);
      expect(readout.classList.contains('stale')).toBe(false);
      // The normal live state needs no badge; only the states that are not normal have one.
      expect(host.querySelector('.viewport-live')?.textContent).toBe('');
      expect([...readout.querySelectorAll<HTMLElement>('.viewport-fact')].map((fact) => fact.dataset.drop))
        .toEqual([undefined, String(FACT_DROP.depth), String(FACT_DROP.enclosure)]);
      act(() => workspaceModeStore.setMode('cad'));
      expect(host.querySelector('[data-testid="design-dimensions"]')).toBeNull();
    } finally { Object.assign(previewSnapshot, saved); }
  });

  it('names the family, and the design only to a screen reader: the File menu shows the name', () => {
    act(() => useDesignStore.getState().setFamily('OSSE-ARC'));
    act(() => root.render(<ViewportUnderTest />));
    expect(host.querySelector('.viewport-kind')?.textContent).toBe('OSSE-ARC');
    expect(host.querySelector('.viewport-name')?.classList.contains('sr-only')).toBe(true);
  });

  it('offers one Refresh that re-requests the current design', () => {
    refreshCalls.length = 0;
    const retry = [...host.querySelectorAll<HTMLButtonElement>('[role="alert"] button')]
      .find((button) => button.textContent === 'Refresh');
    expect(retry).toBeDefined();
    act(() => retry?.click());
    expect(refreshCalls).toHaveLength(1);
    expect(host.querySelector('.error-badge')?.textContent).toContain('REFRESHING');
  });

  it('offers a refresh beside the badge when the view lags without a notice', () => {
    const saved = previewSnapshot.error;
    previewSnapshot.error = null;
    act(() => root.render(<ViewportUnderTest />));
    refreshCalls.length = 0;
    const refresh = host.querySelector<HTMLButtonElement>('.viewport-refresh');
    expect(refresh?.textContent).toContain('Refresh');
    act(() => refresh?.click());
    expect(refreshCalls).toHaveLength(1);
    previewSnapshot.error = saved;
  });

  it('keeps geometry evaluation and on-screen time behind developer details', () => {
    expect(host.querySelector('.viewport-timing')).toBeNull();
    try {
      act(() => preferencesStore.update({ showDeveloperDetails: true }));
      act(() => root.render(<ViewportUnderTest />));
      const timing = host.querySelector('.viewport-timing');
      // 'request→paint' was developer telemetry sitting in a user-facing readout.
      expect(timing?.textContent).toBe('Geometry 1388.0 msOn screen —');
      expect(timing?.textContent).not.toContain('+ client');
    } finally {
      act(() => preferencesStore.update({ showDeveloperDetails: false }));
    }
  });

  it('starts in an untilted orthographic front view for precise shape inspection', () => {
    const projection = host.querySelector<HTMLButtonElement>('.projection-toggle');

    expect(projection?.textContent).toBe('Ortho');
  });

  it('cycles display modes from one compact toolbar control', () => {
    const mode = host.querySelector<HTMLButtonElement>('.display-mode-tools button');
    expect(host.querySelectorAll('.display-mode-tools button')).toHaveLength(1);
    // Six view controls plus the two-way Geometry/Mesh source switch.
    expect(host.querySelectorAll('.viewport-tools button')).toHaveLength(8);
    expect(host.querySelectorAll('.mesh-source-tools button')).toHaveLength(2);
    expect(host.querySelector('.viewport-tools [aria-label="Import Gmsh 2.2 mesh"]')).toBeNull();
    expect(host.querySelector('.viewport-tools [aria-label="View presets"]')).toBeNull();
    expect(mode?.getAttribute('aria-label')).toContain('Display mode: Clay');
    act(() => mode?.click());
    expect(mode?.getAttribute('aria-label')).toContain('Display mode: Solid + wireframe');
  });

  it('hides all field-plane controls when the selected/latest complete job has no data', () => {
    act(() => publishJobs([completeJob('unavailable', false)]));
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).toBeNull();
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).toBeNull();
    expect(host.querySelector('[aria-label="Invert field-plane clip side"]')).toBeNull();
    expect(host.querySelector<HTMLButtonElement>('.section-cut-toggle')).not.toBeNull();
    expect(host.querySelectorAll('.viewport-tools .viewport-tool-group:empty')).toHaveLength(0);
  });

  it('renders a run field on the live assembly compile in its metre frame, and withdraws it after an edit', async () => {
    vi.spyOn(canvasModule, 'canRenderWebGL').mockReturnValue(true);
    const canvas = vi.spyOn(canvasModule.ViewportCanvas as unknown as { type: (props: { scene: FrameScene; spatialResultId: string | null }) => import('react').ReactNode }, 'type')
      .mockImplementation(() => null);
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 404 }));
    let counter = 0;
    const ids = () => `00000000-0000-4000-8000-${String(counter += 1).padStart(12, '0')}`;
    const { assembly } = addWoofer(emptyAssembly(ids), { anchor: 'below' }, ids);
    const record = { ingest_id: 'wgi_field', solve_model_sha256: 'sha256:assembly-field',
      producer: 'design-assembly', radiators: [], sources: [], source_tags: {}, msh_text: meshFixture } as unknown as CompiledAssembly;
    const compiledScene = assemblyMeshScene('Field assembly', record, 'solver');
    let job!: JobItem;
    act(() => {
      useDesignStore.getState().replaceDocument({ ...useDesignStore.getState().design, assembly });
      const design = useDesignStore.getState().design;
      job = { ...completeJob('live-assembly-field', true),
        config_summary: { geometry_type: 'imported', import_origin: 'design-assembly',
          design_assembly: { design: { design_uid: useDocumentStore.getState().designUid } } },
        cad_source: { ingest_id: record.ingest_id, model_id: 'design-assembly:field', solve_model_sha256: record.solve_model_sha256 } } as unknown as JobItem;
      adoptDesignBuild({ record, model: { model_id: 'design-assembly:field', producer: 'design-assembly', display_name: 'Field assembly' } },
        { designUid: useDocumentStore.getState().designUid ?? null, revision: useDesignStore.getState().designRevision,
          load: currentDocumentLoad(), contentKey: assemblyContentKey(design) });
      importedMeshStore.setSolver(compiledScene, importedMeshStore.captureGeneration(), false);
      importedMeshStore.showParametric();
      publishJobs([job]);
      compareSelection.setPrimary(job.id);
      useFieldPlaneStore.setState({ enabled: true, source: 'exterior', jobId: job.id, plane: fieldPlane, status: 'ready' });
    });
    await act(async () => { await Promise.resolve(); });
    expect(currentModel().kind).toBe('parametric');
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')?.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).not.toBeNull();
    expect(canvas.mock.calls.at(-1)![0]).toMatchObject({ spatialResultId: job.id });
    expect(canvas.mock.calls.at(-1)![0].scene).toBe(compiledScene.scene);
    expect(compiledScene.scene.unitsPerMetre).toBe(1);
    expect(useFieldPlaneStore.getState().plane).toEqual(fieldPlane);
    act(() => useDesignStore.getState().updateValue('simulation.f1', 200));
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).toBeNull();
    expect(canvas.mock.calls.at(-1)![0].spatialResultId).toBeNull();
    expect(useFieldPlaneStore.getState().enabled).toBe(false);
  });

  it('keeps an enabled field while mesh freshness is checked, then removes it if stale', async () => {
    const job = { ...completeJob('freshness-pending', true), provenance: { mesher_version: '1', geometry_hash: 'sha256:old' } };
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>(resolve => { finish = resolve; });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => String(input).endsWith('/mesh-freshness')
      ? pending : new Response('', { status: 404 }));
    useMeshFreshnessStore.setState({ jobs: {} });
    act(() => {
      publishJobs([job]);
      compareSelection.setPrimary(job.id);
      useFieldPlaneStore.setState({ enabled: true, jobId: job.id, plane: fieldPlane, status: 'ready' });
    });
    await act(async () => { await Promise.resolve(); });
    expect(useMeshFreshnessStore.getState().jobs[job.id]).toBe('pending');
    expect(useFieldPlaneStore.getState().enabled).toBe(true);
    await act(async () => {
      finish(new Response(JSON.stringify({ freshness: 'stale' })));
      await pending;
    });
    await vi.waitFor(() => expect(useFieldPlaneStore.getState().enabled).toBe(false));
    useMeshFreshnessStore.setState({ jobs: {} });
  });

  it.each(['exterior', 'fem'] as const)('withdraws fallback %s artifacts when their delayed freshness check becomes pending/stale', async source => {
    const historical = { ...unreadable } as unknown as JobItem;
    const response = deferred<Response>();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      const url = String(input);
      if (url.endsWith('/mesh-freshness')) return response.promise;
      if (url.endsWith('/fem-field')) return new Response(JSON.stringify(femFieldFixture()));
      return new Response('', { status: 404 });
    });
    vi.spyOn(canvasModule, 'canRenderWebGL').mockReturnValue(true);
    const canvas = vi.spyOn(canvasModule.ViewportCanvas as unknown as { type: (props: { children: import('react').ReactNode; spatialResultId: string | null }) => import('react').ReactNode }, 'type')
      .mockImplementation(({ children }) => <>{children}</>);
    vi.spyOn(femSceneModule, 'FemFieldScene').mockImplementation(() => <div data-testid="fem-scene"/>);
    let fallback!: JobItem;
    act(() => {
      selectJob(historical);
      // Editing after pinning the unreadable run removes its standalone-chart
      // exception. The selection stays A while the shown model resolves to B.
      useDesignStore.getState().setFamily('OSSE-ARC');
      fallback = { ...completeJob(`fallback-${source}`, source === 'exterior'),
        has_fem_field_artifact: source === 'fem',
        provenance: { mesher_version: '1', geometry_hash: 'sha256:fallback' } };
      useMeshFreshnessStore.setState({ jobs: { [fallback.id]: 'current' } });
      publishJobs([historical, fallback]);
    });
    // The viewport itself must check B, rather than the pinned legacy run A.
    expect(fetchSpy.mock.calls.filter(([url]) => String(url).endsWith('/mesh-freshness'))
      .map(([url]) => String(url))).toEqual([`/api/jobs/${fallback.id}/mesh-freshness`]);
    expect(useMeshFreshnessStore.getState().jobs[fallback.id]).toBe('pending');
    await act(async () => { response.resolve(new Response(JSON.stringify({ freshness: 'current' }))); });
    expect(useMeshFreshnessStore.getState().jobs[fallback.id]).toBe('current');
    act(() => useFieldPlaneStore.setState({ enabled: true, source, jobId: fallback.id, plane: fieldPlane, status: 'ready' }));
    await act(async () => { await Promise.resolve(); });
    const overlay = source === 'fem' ? 'FEM interior field overlay' : 'Acoustic field plane overlay';
    expect(host.querySelector(`[aria-label="${overlay}"]`)).not.toBeNull();
    expect(canvas.mock.calls.at(-1)![0].spatialResultId).toBe(fallback.id);

    const staleResponse = deferred<Response>();
    fetchSpy.mockImplementation(async input => String(input).endsWith('/mesh-freshness')
      ? staleResponse.promise : new Response('', { status: 404 }));
    act(() => useMeshFreshnessStore.getState().check(fallback, true, 1));
    const assertWithdrawn = () => {
      expect(compareSelection.getSnapshot().primary).toBe(historical.id);
      expect(shownResult(currentModel(), compareSelection.getSnapshot(), [historical, fallback]))
        .toMatchObject({ job: fallback, canRender: true });
      expect(spatialResult(currentModel(), compareSelection.getSnapshot(), [historical, fallback])).toBeNull();
      expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).toBeNull();
      expect(host.querySelector('[aria-label="FEM field controls"]')).toBeNull();
      expect(host.querySelector('[data-testid="fem-scene"]')).toBeNull();
      expect(canvas.mock.calls.at(-1)![0].spatialResultId).toBeNull();
    };
    expect(useMeshFreshnessStore.getState().jobs[fallback.id]).toBe('pending');
    assertWithdrawn();
    await act(async () => { staleResponse.resolve(new Response(JSON.stringify({ freshness: 'stale' }))); });
    expect(useMeshFreshnessStore.getState().jobs[fallback.id]).toBe('stale');
    assertWithdrawn();
    expect(useFieldPlaneStore.getState().enabled).toBe(false);
    act(() => useMeshFreshnessStore.setState({ jobs: {} }));
  });

  it('preserves field clipping while a current mesh is rechecked', async () => {
    const job = { ...completeJob('freshness-clip', true), provenance: { mesher_version: '1', geometry_hash: 'sha256:mesh' } };
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>(resolve => { finish = resolve; });
    let reads = 0;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      if (!String(input).endsWith('/mesh-freshness')) return new Response('', { status: 404 });
      reads += 1;
      return reads === 1 ? new Response(JSON.stringify({ freshness: 'current' })) : pending;
    });
    useMeshFreshnessStore.setState({ jobs: {} });
    act(() => {
      publishJobs([job]);
      compareSelection.setPrimary(job.id);
      useFieldPlaneStore.setState({ enabled: true, jobId: job.id, plane: fieldPlane, status: 'ready' });
    });
    await vi.waitFor(() => expect(useMeshFreshnessStore.getState().jobs[job.id]).toBe('current'));
    // Opening the field plane cuts the model at it without a click.
    const clip = host.querySelector<HTMLButtonElement>('[aria-label="Clip model to field plane"]')!;
    expect(clip.getAttribute('aria-pressed')).toBe('true');
    act(() => useMeshFreshnessStore.getState().check(job, true, 1));
    expect(useMeshFreshnessStore.getState().jobs[job.id]).toBe('pending');
    await act(async () => {
      finish(new Response(JSON.stringify({ freshness: 'current' })));
      await pending;
    });
    await vi.waitFor(() => expect(useMeshFreshnessStore.getState().jobs[job.id]).toBe('current'));
    expect(host.querySelector('[aria-label="Clip model to field plane"]')?.getAttribute('aria-pressed')).toBe('true');
    useMeshFreshnessStore.setState({ jobs: {} });
  });

  it('cycles the section cut through three axes and back off from one button', () => {
    const section = host.querySelector<HTMLButtonElement>('.section-cut-toggle');
    const axis = () => section?.querySelector('.section-cut-axis')?.textContent ?? null;

    expect(section?.getAttribute('aria-pressed')).toBe('false');
    expect(axis()).toBeNull();
    // The tooltip has to say the button cycles; three presses is not something
    // to discover by accident.
    expect(section?.title).toContain('cycles X, Y, Z, off');

    for (const expected of ['X', 'Y', 'Z']) {
      act(() => section?.click());
      expect(section?.getAttribute('aria-pressed')).toBe('true');
      expect(axis()).toBe(expected);
      expect(section?.getAttribute('aria-label')).toContain(`Section cut on ${expected}`);
    }

    act(() => section?.click());
    expect(section?.getAttribute('aria-pressed')).toBe('false');
    expect(axis()).toBeNull();
    expect(section?.getAttribute('aria-label')).toContain('Section cut off');
  });

  it('keeps the interior scene mounted while a combined plane loads and after it fails', async () => {
    controlTimeouts();
    vi.spyOn(canvasModule, 'canRenderWebGL').mockReturnValue(true);
    vi.spyOn(canvasModule.ViewportCanvas as unknown as { type: (props: { children: import('react').ReactNode }) => import('react').ReactNode }, 'type')
      .mockImplementation(({ children }) => <>{children}</>);
    vi.spyOn(femSceneModule, 'FemFieldScene').mockImplementation(() => <div data-testid="fem-scene"/>);
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname.endsWith('/fem-field/plane')) return pending;
      if (url.pathname.endsWith('/fem-field')) return new Response(JSON.stringify({ ...femFieldFixture(),
        plane_scopes: ['interior', 'exterior', 'combined'] }));
      return new Response('', { status: 404 });
    });
    act(() => {
      compareSelection.setPrimary('fem');
      publishJobs([{ ...completeJob('fem', false), has_fem_field_artifact: true }]);
      useFieldPlaneStore.getState().enableFem('fem', fieldPlane);
    });
    await wait(0);
    act(() => {
      const scope = host.querySelector<HTMLSelectElement>('[aria-label="FEM plane region"]')!;
      scope.value = 'combined'; scope.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await wait(250);
    expect(host.textContent).toContain('Loading FEM field');
    expect(host.querySelector('[data-testid="fem-scene"]')).not.toBeNull();
    await act(async () => { finish(new Response(JSON.stringify({ detail: 'BEAT runtime unavailable' }), { status: 409 })); });
    expect(host.textContent).toContain('BEAT runtime unavailable');
    expect(host.querySelector('[data-testid="fem-scene"]')).not.toBeNull();
  });

  it.each(['unit_acceleration', 'voltage_rms'] as const)('mounts FEM controls with %s and selects only the requested frequency/channel', async (normalization) => {
    controlTimeouts();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname.endsWith('/fem-field')) return new Response(JSON.stringify({ ...femFieldFixture(
        Number(url.searchParams.get('frequency') ?? 100), url.searchParams.get('channel') ?? 'front'),
        drive_normalization: normalization, transducer_reference_voltage_v: normalization === 'voltage_rms' ? 2.83 : undefined }));
      return new Response('', { status: 404 });
    });
    act(() => {
      compareSelection.setPrimary('fem');
      publishJobs([{ ...completeJob('fem', false), has_fem_field_artifact: true }]);
      useFieldPlaneStore.getState().enableFem('fem', fieldPlane);
    });
    await wait(0);
    const femRequests = () => fetchSpy.mock.calls.map(([url]) => String(url)).filter(url => url.includes('/fem-field'));
    const first = '/api/results/fem/fem-field?', second = `${first}frequency=1000`, third = `${second}&channel=rear`;
    expect(femRequests()).toEqual([first]);
    expect(host.querySelector('[aria-label="FEM field controls"]')).not.toBeNull();
    expect(host.textContent).toContain(normalization === 'voltage_rms' ? '2.83 V RMS (Pa)' : 'Pa per m/s²');
    expect(host.querySelector('.experimental-badge')).toBeNull();
    expect(host.textContent).not.toContain('Experimental');
    expect(host.querySelector('[aria-label="FEM field plane presets"]')?.getAttribute('role')).toBe('group');
    expect(host.querySelector('[aria-label="FEM interior field overlay"]')?.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector('[aria-label="Field plane controls"]')).toBeNull();
    const slider = host.querySelector<HTMLInputElement>('[aria-label="FEM field frequency"]')!;
    act(() => { setInputValue(slider, '1'); slider.dispatchEvent(new Event('input', { bubbles: true })); });
    await wait(249);
    expect(femRequests()).toEqual([first]);
    await wait(1);
    expect(femRequests()).toEqual([first, second]);
    expect(slider.getAttribute('aria-valuetext')).toBe('1000 Hz');
    const channel = host.querySelector<HTMLSelectElement>('[aria-label="FEM field channel"]')!;
    act(() => { channel.value = 'rear'; channel.dispatchEvent(new Event('change', { bubbles: true })); });
    await wait(250);
    expect(femRequests()).toEqual([first, second, third]);
    expect(fetchSpy.mock.calls.some(([url]) => String(url).includes('/field-plane'))).toBe(false);
    const rendering = host.querySelector<HTMLSelectElement>('[aria-label="FEM field rendering"]')!;
    act(() => { rendering.value = 'element'; rendering.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(rendering.value).toBe('element');
    const display = host.querySelector<HTMLSelectElement>('[aria-label="FEM field display mode"]')!;
    act(() => { display.value = 'normalized'; display.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(useFieldPlaneStore.getState().displayMode).toBe('normalized');
    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Play FEM phase animation"]')!.click());
    expect(useFieldPlaneStore.getState()).toMatchObject({ animating: true, displayMode: 'instantaneous' });
    expect(host.querySelector('[aria-label="FEM phase animation speed"]')).not.toBeNull();
    act(() => {
      const quantity = host.querySelector<HTMLSelectElement>('[aria-label="FEM field quantity"]')!;
      quantity.value = 'velocity_normal'; quantity.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(host.textContent).toContain(normalization === 'voltage_rms' ? '2.83 V RMS (m/s)' : '(m/s) per m/s²');

    act(() => {
      publishJobs([completeJob('ordinary', false)]);
      compareSelection.setPrimary('ordinary');
    });
    expect(host.querySelector('[aria-label="FEM field controls"]')).toBeNull();
  });

  it.each(['instantaneous', 'phase'] as const)('keeps the interior animation playing when its speed changes (saved outside view: %s)', async (outside) => {
    controlTimeouts();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => String(input).includes('/fem-field')
      ? new Response(JSON.stringify(femFieldFixture(100, 'front'))) : new Response('', { status: 404 }));
    const saved = viewerPreferences.getSnapshot();
    try {
      act(() => {
        viewerPreferences.update({ fieldPlaneDisplayMode: outside, fieldPlaneAnimationSpeed: 1 });
        compareSelection.setPrimary('fem');
        publishJobs([{ ...completeJob('fem', false), has_fem_field_artifact: true }]);
        useFieldPlaneStore.getState().enableFem('fem', fieldPlane);
      });
      await wait(0);
      act(() => host.querySelector<HTMLButtonElement>('[aria-label="Play FEM phase animation"]')!.click());
      const speed = host.querySelector<HTMLInputElement>('[aria-label="FEM phase animation speed"]')!;
      act(() => { setInputValue(speed, '2'); speed.dispatchEvent(new Event('input', { bubbles: true })); });
      const { animationSpeed, animating, displayMode } = useFieldPlaneStore.getState();
      expect({ animationSpeed, animating, displayMode }).toEqual({ animationSpeed: 2, animating: true, displayMode: 'instantaneous' });
      expect(viewerPreferences.getSnapshot().fieldPlaneDisplayMode).toBe(outside);
      act(() => useFieldPlaneStore.getState().disable());
      expect(useFieldPlaneStore.getState().displayMode).toBe(outside);
    } finally {
      act(() => viewerPreferences.update({ fieldPlaneDisplayMode: saved.fieldPlaneDisplayMode, fieldPlaneAnimationSpeed: saved.fieldPlaneAnimationSpeed }));
    }
  });

  it('retries a failed plane without loading the interior again, and a failed interior by itself', async () => {
    controlTimeouts();
    vi.spyOn(canvasModule, 'canRenderWebGL').mockReturnValue(true);
    vi.spyOn(canvasModule.ViewportCanvas as unknown as { type: (props: { children: import('react').ReactNode }) => import('react').ReactNode }, 'type')
      .mockImplementation(({ children }) => <>{children}</>);
    vi.spyOn(femSceneModule, 'FemFieldScene').mockImplementation(() => <div data-testid="fem-scene"/>);
    const interior: string[] = [], planes: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname.endsWith('/fem-field/plane')) {
        planes.push(String(init?.body));
        return planes.length === 1 ? new Response(JSON.stringify({ detail: 'BEAT runtime unavailable' }), { status: 409 })
          : new Response(JSON.stringify(femPlaneReply()));
      }
      if (url.pathname.endsWith('/fem-field')) {
        interior.push(url.search);
        return interior.length === 1 ? new Response(JSON.stringify({ detail: 'Field file is busy' }), { status: 503 })
          : new Response(JSON.stringify({ ...femFieldFixture(), plane_scopes: ['interior', 'exterior', 'combined'] }));
      }
      return new Response('', { status: 404 });
    });
    const status = () => host.querySelector('[aria-label="FEM field controls"] [role="status"]')!;
    const retry = async () => { act(() => status().querySelector<HTMLButtonElement>('button')!.click()); await wait(250); };
    act(() => {
      compareSelection.setPrimary('fem');
      publishJobs([{ ...completeJob('fem', false), has_fem_field_artifact: true }]);
      useFieldPlaneStore.getState().enableFem('fem', fieldPlane);
    });
    await wait(0);
    expect(status().textContent).toContain('Field file is busy');
    await retry();
    expect(interior).toHaveLength(2);
    expect(planes).toHaveLength(0);
    expect(status().textContent).toBe('');
    act(() => {
      const scope = host.querySelector<HTMLSelectElement>('[aria-label="FEM plane region"]')!;
      scope.value = 'combined'; scope.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await wait(250);
    expect(status().textContent).toContain('BEAT runtime unavailable');
    const scene = host.querySelector('[data-testid="fem-scene"]');
    expect(scene).not.toBeNull();
    await retry();
    expect(planes).toHaveLength(2);
    expect(planes[1]).toBe(planes[0]);
    expect(interior).toHaveLength(2);
    expect(status().textContent).toBe('');
    expect(host.querySelector('[data-testid="fem-scene"]')).toBe(scene);
  });

  it.each(['no-marker', 'flag-off', 'running', 'stale', 'unselected'] as const)(
    'does not load a FEM field for a %s result', async (reason) => {
      const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 404 }));
      const job = { ...completeJob('fem', false), has_fem_field_artifact: true };
      if (reason === 'no-marker') delete (job as Partial<JobItem>).has_fem_field_artifact;
      if (reason === 'flag-off') job.has_fem_field_artifact = false;
      if (reason === 'running') job.status = 'running';
      if (reason === 'stale') job.script_snapshot = null;
      act(() => {
        publishJobs(reason === 'unselected' ? [job, completeJob('other', false)] : [job]);
        compareSelection.setPrimary(reason === 'unselected' ? 'other' : 'fem');
        useFieldPlaneStore.getState().enableFem('fem', fieldPlane);
      });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
      expect(host.querySelector('[aria-label="FEM field controls"]')).toBeNull();
      expect(fetchSpy.mock.calls.some(([url]) => String(url).includes('/fem-field'))).toBe(false);
    },
  );

  it.each([undefined, false])('makes zero FEM-field requests for a non-FEM CAD result (marker %s)', async (marker) => {
    const ingestId = 'wgi_non_fem_field';
    const job: JobItem = {
      ...completeJob('ordinary-cad', false),
      config_summary: { geometry_type: 'imported' },
      cad_source: { ingest_id: ingestId, archive_stem: null, design_id: null,
        document_name: null, lineage_id: null, manifest_sha256: null, return_state_hash: null },
      has_fem_field_artifact: marker,
    };
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 404 }));
    act(() => {
      useCadReturnStore.setState({ ingestRecord: { ingest_id: ingestId } as CadReturnIngestRecord });
      importedMeshStore.setCad(createImportedMeshScene('CAD model', parseMSH(meshFixture), 'cad', ingestId));
      workspaceModeStore.setMode('cad');
      publishJobs([job]);
      compareSelection.setPrimary(job.id);
      useFieldPlaneStore.getState().enableFem(job.id, fieldPlane);
    });
    await act(async () => { await Promise.resolve(); });
    // It is selected, complete and coherent; only the field advertisement is absent.
    expect(femFieldJob([{ ...job, has_fem_field_artifact: true }], job.id)?.id).toBe(job.id);
    expect(fetchSpy.mock.calls.filter(([url]) => String(url).includes('/fem-field'))).toHaveLength(0);
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(host.querySelector('[aria-label="FEM field controls"]')).toBeNull();
  });

  it.each(['exterior', 'fem'] as const)('keeps unreadable-run charts but draws no %s fields on another model', async source => {
    const visible = completeJob('visible-model', false);
    const visibleKey = currentModel().key;
    const historical = { ...unreadable, field_plane_available: true, has_fem_field_artifact: true } as unknown as JobItem;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 404 }));
    const femScene = vi.spyOn(femSceneModule, 'FemFieldScene');
    vi.spyOn(canvasModule, 'canRenderWebGL').mockReturnValue(true);
    const canvas = vi.spyOn(canvasModule.ViewportCanvas as unknown as { type: (props: { children: import('react').ReactNode; spatialResultId: string | null }) => import('react').ReactNode }, 'type')
      .mockImplementation(({ children }) => <>{children}</>);
    act(() => {
      publishJobs([historical, visible]);
      selectJob(historical);
      // Fields can already be enabled when the history selection changes.
      useFieldPlaneStore.setState({ enabled: true, source, jobId: historical.id, plane: fieldPlane, status: 'ready' });
    });
    await act(async () => { await Promise.resolve(); });
    expect(currentModel().key).toBe(visibleKey);
    expect(shownResult(currentModel(), compareSelection.getSnapshot(), [historical, visible])).toMatchObject({
      job: historical, canRender: true, modelNotLoaded: true,
    });
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).toBeNull();
    expect(host.querySelector('[aria-label="Field plane controls"]')).toBeNull();
    expect(host.querySelector('[aria-label="FEM field controls"]')).toBeNull();
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).toBeNull();
    expect(femScene).not.toHaveBeenCalled();
    expect(canvas).toHaveBeenCalled();
    expect(canvas.mock.calls.at(-1)![0].spatialResultId).toBeNull();
    expect(useFieldPlaneStore.getState().enabled).toBe(false);
    expect(fetchSpy.mock.calls.filter(([url]) => /field-plane|fem-field/.test(String(url)))).toHaveLength(0);
  });

  it('does not mount cached acoustic geometry before the unavailable-field cleanup effect', () => {
    completeJob('visible-model', false);
    const historical = { ...unreadable, field_plane_available: true } as unknown as JobItem;
    // Exercise the renderer without Viewport's cleanup effect: correspondence
    // must gate cached geometry synchronously, even while the store is enabled.
    act(() => root.render(<span/>));
    selectJob(historical);
    const allowed = spatialResult(currentModel(), compareSelection.getSnapshot(), [historical]);
    const resume = vi.spyOn(useFieldPlaneStore.getState(), 'resume');
    act(() => {
      useFieldPlaneStore.setState({ enabled: true, source: 'exterior', jobId: historical.id, plane: fieldPlane,
        status: 'ready', geometrySha256: 'historical-geometry', field: {
          header: { version: 2, request_id: 'cached-request', job_id: historical.id, frequency_index: 0, frequency_hz: 1000,
            nx: 2, ny: 2, ordering: 'v-major-row-major', phase_convention: 'solver_exp_plus_ikr', pressure_unit: 'Pa',
            response_id: 'system', symmetry_plane: null, geometry_sha256: 'historical-geometry', synthesis_revision: 'historical-synthesis' },
          real: new Float32Array(4), imag: new Float32Array(4),
        } });
      root.render(<FieldPlane active={allowed !== null} unitsPerMetre={1000} clipPlane={null} colormap={[]}
        scheduler={new DemandRenderScheduler(() => undefined)}/>);
    });
    expect(useFieldPlaneStore.getState().enabled).toBe(true);
    expect(resume).not.toHaveBeenCalled();
    expect(host.innerHTML).toBe('');
  });

  it('shows overlay alone until enabled, then shows clip and invert', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
    });
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).toBeNull();
    expect(host.querySelector('[aria-label="Invert field-plane clip side"]')).toBeNull();

    act(() => useFieldPlaneStore.setState({
      enabled: true,
      jobId: 'available',
      plane: fieldPlane,
      status: 'ready',
    }));
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Invert field-plane clip side"]')).not.toBeNull();
  });

  it('discloses fields evaluated from reconstructed surface traces', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true, jobId: 'available', plane: fieldPlane, status: 'ready',
        frequenciesHz: [500, 1000, 2000], frequencyIndex: 1,
        frequencyStatus: ['solved', 'interpolated', 'solved'],
      });
    });
    expect(host.textContent).toContain('Adaptive sampling · interpolated frequency');
    expect(host.textContent).toContain('reconstructed surface traces');
    expect(host.textContent).toContain('narrow resonances can be missed');
  });

  it('scrubs solved frequencies with a slider instead of a dropdown', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
        frequenciesHz: [500, 1_000, 2_000],
        frequencyIndex: 1,
      });
    });
    const slider = host.querySelector<HTMLInputElement>('[aria-label="Field plane frequency"]')!;
    expect(slider.type).toBe('range');
    expect(slider.max).toBe('2');
    expect(slider.value).toBe('1');
    expect(host.querySelector('.field-plane-legend-title span')?.textContent).toBe(`${(1000).toLocaleString()} Hz`);

    const setFrequencyIndex = vi.spyOn(useFieldPlaneStore.getState(), 'setFrequencyIndex');
    act(() => {
      setInputValue(slider, '2');
      slider.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(setFrequencyIndex).toHaveBeenCalledWith(2);
  });

  it('snaps a typed frequency to the nearest solved one and says when they differ', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
        frequenciesHz: [500, 987, 2_000],
        frequencyIndex: 0,
      });
    });
    const noticeText = () => [...host.querySelectorAll('.field-plane-note')]
      .map((note) => note.textContent)
      .find((text) => text?.includes('requested'));
    const input = host.querySelector<HTMLInputElement>('[aria-label="Field plane frequency in hertz"]')!;
    expect(input).not.toBeNull();
    const enter = (value: string) => {
      act(() => {
        input.focus();
        setInputValue(input, value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      act(() => input.blur());
    };

    enter('1000');
    expect(useFieldPlaneStore.getState().frequencyIndex).toBe(1);
    expect(noticeText()).toBe(`requested ${(1000).toLocaleString()} Hz → showing 987 Hz`);

    // Moving the slider away retires the notice; retyping the exact solved
    // frequency never raises one.
    const slider = host.querySelector<HTMLInputElement>('[aria-label="Field plane frequency"]')!;
    act(() => {
      setInputValue(slider, '2');
      slider.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(noticeText()).toBeUndefined();
    enter('987');
    expect(useFieldPlaneStore.getState().frequencyIndex).toBe(1);
    expect(noticeText()).toBeUndefined();
  });

  it('offers the combined run, its crossover ways and its raw drivers', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
        responseOptions: [{ id: 'system', label: 'Combined', group: 'system' }],
      });
    });
    expect(host.querySelector('[aria-label="Field plane response"]')).toBeNull();

    act(() => useFieldPlaneStore.setState({
      responseOptions: [
        { id: 'system', label: 'Combined', group: 'system' },
        { id: 'member:left', label: 'LF', group: 'member' },
        { id: 'member:right', label: 'HF', group: 'member' },
        { id: 'channel:left', label: 'LF (raw)', group: 'channel' },
        { id: 'channel:right', label: 'HF (raw)', group: 'channel' },
      ],
    }));
    const select = host.querySelector<HTMLSelectElement>('[aria-label="Field plane response"]')!;
    expect([...select.options].map((option) => [option.value, option.textContent])).toEqual([
      ['system', 'Combined'],
      ['member:left', 'LF'],
      ['member:right', 'HF'],
      ['channel:left', 'LF (raw)'],
      ['channel:right', 'HF (raw)'],
    ]);
    expect([...select.querySelectorAll('optgroup')].map((group) => [
      group.label, [...group.querySelectorAll('option')].map((option) => option.value),
    ])).toEqual([
      ['Crossover ways (filtered, as heard)', ['member:left', 'member:right']],
      ['Drivers (unfiltered)', ['channel:left', 'channel:right']],
    ]);
    expect(select.value).toBe('system');

    const setResponseId = vi.spyOn(useFieldPlaneStore.getState(), 'setResponseId');
    act(() => {
      select.value = 'channel:left';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(setResponseId).toHaveBeenCalledWith('channel:left');
  });

  it('shows only raw drivers, and names the shown one, for a run without a crossover', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'loading',
        field: null,
        responseId: 'channel:left',
        responseOptions: [
          { id: 'channel:left', label: 'LF (raw)', group: 'channel' },
          { id: 'channel:right', label: 'HF (raw)', group: 'channel' },
        ],
      });
    });
    const select = host.querySelector<HTMLSelectElement>('[aria-label="Field plane response"]')!;
    expect([...select.options].map((option) => option.value)).toEqual(['channel:left', 'channel:right']);
    expect([...select.querySelectorAll('optgroup')].map((group) => group.label)).toEqual(['Drivers (unfiltered)']);
    expect(select.value).toBe('channel:left');
    expect(host.querySelector('.field-plane-meta')?.textContent).toContain('response channel:left');
  });

  it('moves and resizes the plane from the numeric transform inputs', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
      });
    });
    const enter = (label: string, value: string) => {
      const input = host.querySelector<HTMLInputElement>(`[aria-label="${label}"]`)!;
      act(() => {
        input.focus();
        setInputValue(input, value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      act(() => input.blur());
    };

    enter('Field plane centre Y in millimetres', '25');
    expect(useFieldPlaneStore.getState().plane?.origin_m).toEqual([0, 0.025, 0]);

    enter('Field plane width in millimetres', '600');
    expect(useFieldPlaneStore.getState().plane?.width_m).toBeCloseTo(0.6);

    // Below the request validator's floor, so the store keeps the clamp.
    enter('Field plane height in millimetres', '0');
    expect(useFieldPlaneStore.getState().plane?.height_m).toBeCloseTo(0.005);
  });

  it('labels the pressure under the pointer while the plane is shown', () => {
    act(() => {
      compareSelection.setPrimary('available');
      publishJobs([completeJob('available', true)]);
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
      });
      useFieldPlaneProbeStore.getState().show({
        localX: 120,
        localY: 90,
        hostWidth: 900,
        hostHeight: 700,
        offsetU_m: 0.05,
        offsetV_m: -0.02,
        point_m: [0.05, 0, -0.02],
        real: 2,
        imag: 0,
        masked: false,
      });
    });
    const probe = host.querySelector('.field-plane-probe')!;
    expect(probe.querySelector('b')?.textContent).toBe('100.0 dB');
    expect(probe.textContent).toContain('0° phase');
    expect(probe.textContent).toContain('u 50 · v -20 mm');

    act(() => useFieldPlaneProbeStore.getState().hide());
    expect(host.querySelector('.field-plane-probe')).toBeNull();
  });

  it.each(['unreadable', 'different-run'])('hides a cached probe for %s before field cleanup', selection => {
    const available = completeJob('available', true);
    // Leave cached state intact to exercise the synchronous render gate.
    const { reportUnavailable, selectJob: selectFieldJob } = useFieldPlaneStore.getState();
    try {
      useFieldPlaneStore.setState({ reportUnavailable: vi.fn(), selectJob: vi.fn() });
      act(() => {
        const historical = { ...unreadable, field_plane_available: true } as unknown as JobItem;
        publishJobs(selection === 'unreadable' ? [historical] : [available]);
        if (selection === 'unreadable') selectJob(historical);
        else compareSelection.setPrimary(available.id);
        useFieldPlaneStore.setState({ enabled: true, source: 'exterior', jobId: 'cached-run',
          plane: fieldPlane, status: 'ready' });
        useFieldPlaneProbeStore.getState().show({ localX: 120, localY: 90, hostWidth: 900, hostHeight: 700,
          offsetU_m: 0.05, offsetV_m: -0.02, point_m: [0.05, 0, -0.02], real: 2, imag: 0, masked: false });
      });
      expect(useFieldPlaneStore.getState()).toMatchObject({ enabled: true, jobId: 'cached-run' });
      expect(useFieldPlaneProbeStore.getState().reading).not.toBeNull();
      expect(host.querySelector('.field-plane-probe')).toBeNull();
    } finally {
      useFieldPlaneStore.setState({ reportUnavailable, selectJob: selectFieldJob });
    }
  });

  it('retries a blocked field plane once per solve-busy transition', () => {
    const retryIfBlocked = vi.spyOn(useFieldPlaneStore.getState(), 'retryIfBlocked')
      .mockImplementation(() => undefined);
    const running = { ...completeJob('running', false), status: 'running' as const };

    act(() => publishJobs([running]));
    expect(retryIfBlocked).not.toHaveBeenCalled();

    act(() => publishJobs([]));
    expect(retryIfBlocked).toHaveBeenCalledOnce();

    act(() => publishJobs([]));
    expect(retryIfBlocked).toHaveBeenCalledOnce();
  });

  it('resets overlay and clip when the selected job loses availability', () => {
    act(() => {
      publishJobs([completeJob('available', true), completeJob('unavailable', false)]);
      compareSelection.setPrimary('available');
      useFieldPlaneStore.setState({
        enabled: true,
        jobId: 'available',
        plane: fieldPlane,
        status: 'ready',
      });
    });
    // Opening the field plane cuts the model at it without a click.
    const clip = host.querySelector<HTMLButtonElement>('[aria-label="Clip model to field plane"]')!;
    expect(clip.getAttribute('aria-pressed')).toBe('true');

    act(() => compareSelection.setPrimary('unavailable'));
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')).toBeNull();
    expect(useFieldPlaneStore.getState().enabled).toBe(false);

    act(() => compareSelection.setPrimary('available'));
    expect(host.querySelector('[aria-label="Acoustic field plane overlay"]')?.getAttribute('aria-pressed')).toBe('false');
    expect(host.querySelector('[aria-label="Clip model to field plane"]')).toBeNull();
    expect(host.querySelector('[aria-label="Invert field-plane clip side"]')).toBeNull();
  });

  it('keeps enclosure and frame stats in viewer preferences', () => {
    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Viewer preferences"]')?.click());
    const labels = [...host.querySelectorAll<HTMLLabelElement>('.viewer-pref-toggle')].map((label) => label.textContent);
    expect(labels).toContain('Show enclosure');
    expect(labels).toContain('Show frame stats');
  });

  it('keys the CAD scene\'s source colours, and only where the colours are on screen', () => {
    const ingestId = 'wgi_viewport_legend';
    act(() => {
      useCadReturnStore.setState({
        ingestRecord: { ingest_id: ingestId } as CadReturnIngestRecord,
        selectedBundle: { documentName: 'Speaker CAD', name: 'speaker.wgreturn' } as never,
      });
      importedMeshStore.setCad(createImportedMeshScene('Speaker CAD', parseMSH(meshFixture), 'cad', ingestId));
      workspaceModeStore.setMode('cad');
    });
    const legend = () => host.querySelector('[aria-label="Acoustic source colours"]');
    // The fixture paints one HF group and one LF group; role order is fixed,
    // so HF leads whichever way round the mesh lists them.
    expect([...legend()!.querySelectorAll('li span')].map((entry) => entry.textContent)).toEqual(['HF', 'LF']);

    // Zebra replaces every surface colour with a reflection pattern, so a
    // colour key there would be describing something that is not on screen.
    const modeButton = () => host.querySelector<HTMLButtonElement>('[aria-label^="Display mode"]')!;
    for (let step = 0; step < 8 && !modeButton().getAttribute('aria-label')?.startsWith('Display mode: Zebra'); step += 1) {
      act(() => modeButton().click());
    }
    expect(modeButton().getAttribute('aria-label')).toContain('Display mode: Zebra');
    expect(legend()).toBeNull();

    act(() => workspaceModeStore.setMode('parametric'));
  });

  it('handles Stop in the concurrent viewport caller while the preparation owner still rejects', async () => {
    const reached = deferred<void>();
    const status = vi.fn();
    const fetcher = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const path = String(input);
      if (path.endsWith('/ingest')) return json(archivedRecord);
      if (path.endsWith('/viewport-mesh')) {
        const signal = init!.signal!;
        reached.resolve();
        return new Promise<Response>((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(signal.reason), { once: true });
        });
      }
      return new Response(null, { status: 404 });
    });
    const actions = createCadArrivalActions({ setStatus: status });
    act(() => actions.selectBundleAs(cadBundle));
    let outcome!: Promise<unknown>;
    let preparationGeneration!: number;
    await act(async () => {
      outcome = actions.ingestSelected({
        onStarted: (_intent, viewport) => { preparationGeneration = viewport; },
      }).catch(error => error);
      await reached.promise;
    });
    // The mounted viewport started its own load after preparation applied the record.
    expect(importedMeshStore.captureGeneration()).toBeGreaterThan(preparationGeneration);
    expect(fetcher.mock.calls.filter(([input]) => String(input).endsWith('/viewport-mesh'))).toHaveLength(1);
    expect(activityStore.getSnapshot()).toHaveLength(1);

    await act(async () => {
      activityStore.getSnapshot()[0].cancel!();
      expect(await outcome).toMatchObject({ name: 'AbortError' });
      // Allow an uncaught background rejection to reach Vitest's global handler.
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(useCadReturnStore.getState().ingestRecord).toEqual(archivedRecord);
    expect(status).toHaveBeenLastCalledWith('Display loading stopped. The prepared mesh is retained. Try again to display it.');
    expect(status.mock.calls.some(([message]) => message?.startsWith('Received'))).toBe(false);
    expect(activityStore.getSnapshot()).toHaveLength(0);
  });

  it.each(['request', 'record', 'viewport'] as const)('lets shared CAD restoration own a mounted viewport during the %s read', async stage => {
    const pending = deferred<Response>();
    const reached = deferred<void>();
    const fetcher = vi.fn<typeof fetch>(async input => {
      const path = String(input);
      if ((stage === 'request' && path.endsWith('/workspace'))
        || (stage === 'record' && path.endsWith(`/ingest/${archivedRecord.ingest_id}`))
        || (stage === 'viewport' && path.endsWith('/viewport-mesh'))) {
        reached.resolve(); return pending.promise;
      }
      if (path.endsWith('/workspace')) return json(workspaceFor());
      if (path.endsWith('/viewport-mesh')) return new Response(archivedMesh);
      return json(archivedRecord);
    });
    vi.stubGlobal('fetch', fetcher);
    let restoring!: Promise<boolean>;
    await act(async () => { restoring = restoreCadJobModel(archivedJob(), {}, fetcher); await reached.promise; });
    const intent = importedMeshStore.captureGeneration();
    // Both no-record and new-record effects run while the adapter awaits input.
    expect(importedMeshStore.isCurrentGeneration(intent)).toBe(true);
    await act(async () => {
      pending.resolve(stage === 'request' ? json(workspaceFor())
        : stage === 'record' ? json(archivedRecord) : new Response(archivedMesh));
      expect(await restoring).toBe(true);
    });
    expect(importedMeshStore.getSnapshot().cad?.ingestId).toBe(archivedRecord.ingest_id);
    expect(fetcher.mock.calls.filter(([input]) => String(input).endsWith('/viewport-mesh'))).toHaveLength(1);
    expect(host.querySelector('.viewport-name')?.textContent).toBe('Archived speaker');
    vi.unstubAllGlobals();
  });

  it.each([
    [[], 'Full model'], [['x0'], 'Half model · x ≥ 0'],
    [['y0'], 'Half model · y ≥ 0'], [['x0', 'y0'], 'Quarter model · x ≥ 0, y ≥ 0'],
  ])('always identifies the CAD solve domain %j', (planes, label) => {
    const ingestId = 'wgi_domain';
    act(() => {
      useCadReturnStore.setState({ ingestRecord: {
        ingest_id: ingestId, findings: [], symmetry: { cut_planes: planes },
      } as unknown as CadReturnIngestRecord });
      importedMeshStore.setCad(createImportedMeshScene('Speaker', parseMSH(meshFixture), 'cad', ingestId, planes as string[]));
      workspaceModeStore.setMode('cad');
    });
    expect(host.querySelector('[aria-label="Solved domain"]')?.textContent).toBe(`Solve domain ${label}`);
  });

  it('shows one calm fallback line after a CAD solve, without diagnostic ids or reasons', () => {
    const ingestId = 'wgi_recovery';
    act(() => {
      useCadReturnStore.setState({ ingestRecord: {
        ingest_id: ingestId, findings: [{
          id: 'internal-finding-123', kind: 'symmetry-cut-unverified', blocking: false,
          detail: '11 free edges lie off the cut planes',
        }], symmetry: { cut_planes: [] },
      } as unknown as CadReturnIngestRecord });
      importedMeshStore.setCad(createImportedMeshScene('Speaker', parseMSH(meshFixture), 'cad', ingestId));
      workspaceModeStore.setMode('cad');
      publishJobs([{ ...archivedJob(ingestId), id: 'recovered', status: 'complete', has_results: true }]);
    });
    const line = 'Solved the whole model; WG could not use symmetry for this one.';
    expect(host.textContent?.split(line)).toHaveLength(2);
    expect(host.textContent).not.toContain('internal-finding-123');
    expect(host.textContent).not.toContain('free edges');
    expect(host.querySelector('[aria-label="Solved domain"]')?.textContent).toContain('Full model');
  });

  it.each([
    [1234, false], [14, false], [12, false], [1, false],
    [1234, true], [14, true], [12, true], [1, true],
  ] as const)('uses result domain %s in solver mesh view %s after options change', (quadrants, solverMesh) => {
    act(() => {
      useSolveOptionsStore.setState({ symmetry: 'full' });
      if (solverMesh) importedMeshStore.setSolver({
        ...createImportedMeshScene('Live full mesh', parseMSH(meshFixture), 'solver'),
        modelKey: currentModel().key ?? undefined,
      });
      publishJobs([{ ...completeJob('recorded-domain', false), symmetry: { resolved_quadrants: quadrants } }]);
    });
    const label = host.querySelector('[aria-label="Solved domain"]')?.textContent;
    expect(label).toContain(quadrants === 1234 ? 'Full model' : quadrants === 1 ? 'Quarter model' : 'Half model');
  });

  it('gives a CAD model without a mesh no status subtitle or overlay line, only the way to Results', () => {
    act(() => {
      useCadReturnStore.setState({ ingestRecord: null, selectedBundle: { documentName: 'Speaker CAD', name: 'speaker.wgreturn' } as never });
      workspaceModeStore.setMode('cad');
    });
    expect(host.querySelector('.viewport-name')?.textContent).toBe('Speaker CAD');
    expect(host.querySelector('.viewport-kind')?.textContent).toBe('');
    const empty = host.querySelector('.viewport-empty')!;
    expect(empty.querySelector('b')?.textContent).toBe('Speaker CAD');
    expect(empty.querySelector('.empty-state-detail')?.textContent).toBe('Its status and next step are in Results.');
    expect(host.textContent).not.toMatch(/Preparing|Ready to solve|needs your choice|not prepared/);
    const navigate = vi.spyOn(workspaceNavigation, 'navigate').mockReturnValue(true);
    act(() => empty.querySelector<HTMLButtonElement>('button.btn')!.click());
    expect(navigate).toHaveBeenCalledWith('results');
  });

  it('switches between the parametric scene and matching CAD slot', () => {
    const ingestId = 'wgi_viewport_mode';
    act(() => {
      useCadReturnStore.setState({
        ingestRecord: { ingest_id: ingestId } as CadReturnIngestRecord,
        selectedBundle: { documentName: 'Speaker CAD', name: 'speaker.wgreturn' } as never,
      });
      importedMeshStore.setCad(createImportedMeshScene('Speaker CAD', parseMSH(meshFixture), 'cad', ingestId));
    });
    expect(host.querySelector('.viewport-name')?.textContent).toBe('loaded-design');

    expect(host.querySelector('.mesh-source-tools')).not.toBeNull();

    act(() => workspaceModeStore.setMode('cad'));
    expect(host.querySelector('.viewport-name')?.textContent).toBe('Speaker CAD');
    // This return carries no independent display artifact, so the geometry on
    // screen already is the solve mesh and there is nothing to switch between.
    expect(host.querySelector('.mesh-source-tools')).toBeNull();

    act(() => workspaceModeStore.setMode('parametric'));
    expect(host.querySelector('.viewport-name')?.textContent).toBe('loaded-design');
  });

  it('shows the ingested solve mesh in CAD Link when a display artifact exists', async () => {
    const ingestId = 'wgi_viewport_cadmesh';
    const meshUrl = `/api/cadlink/ingest/${ingestId}/mesh`;
    // Other requests (status polls, and the settings this file's stores persist,
    // such as the last model and the imported input) may run meanwhile on a busy
    // machine: they are answered, and only the mesh reads are counted.
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => (
      String(input) === meshUrl ? new Response(meshFixture, { status: 200 }) : new Response('{}', { status: 200 })));
    const meshFetches = () => fetchSpy.mock.calls.filter(([input]) => String(input) === meshUrl).length;
    act(() => {
      useCadReturnStore.setState({
        ingestRecord: {
          ingest_id: ingestId,
          symmetry: { cut_planes: [] },
          viewport_mesh: { available: true },
        } as unknown as CadReturnIngestRecord,
        selectedBundle: { documentName: 'Speaker CAD', name: 'speaker.wgreturn' } as never,
      });
      importedMeshStore.setCad(createImportedMeshScene('Speaker CAD', parseMSH(meshFixture), 'cad', ingestId));
      workspaceModeStore.setMode('cad');
    });

    const buttons = () => [...host.querySelectorAll<HTMLButtonElement>('.mesh-source-tools button')];
    expect(buttons().map((button) => button.textContent)).toEqual(['Geometry', 'Mesh']);
    expect(buttons()[0].getAttribute('aria-pressed')).toBe('true');
    const displayMode = () => host.querySelector<HTMLButtonElement>('.display-mode-tools button')!;
    for (let press = 0; press < 3; press += 1) act(() => displayMode().click());
    expect(displayMode().getAttribute('aria-label')).toContain('Display mode: X-ray');

    await act(async () => {
      buttons()[1].click();
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(importedMeshStore.getSnapshot().cadSolver?.ingestId).toBe(ingestId));
    expect(meshFetches()).toBe(1);
    expect(buttons()[1].getAttribute('aria-pressed')).toBe('true');
    expect(displayMode().getAttribute('aria-label')).toContain('Display mode: Solid + wireframe');

    // The artifact is immutable: reselecting it must re-serve the cached scene
    // rather than fetching the same mesh again.
    await act(async () => {
      buttons()[0].click();
      await Promise.resolve();
    });
    // Back on the geometry, its own display mode returns, not the mesh's.
    expect(displayMode().getAttribute('aria-label')).toContain('Display mode: X-ray');
    await act(async () => {
      buttons()[1].click();
      await Promise.resolve();
    });
    expect(meshFetches()).toBe(1);

    fetchSpy.mockRestore();
    act(() => {
      workspaceModeStore.setMode('parametric');
      importedMeshStore.clear();
      resetCadReturnStore();
    });
  });

  it('keeps the CAD mesh view through the record refreshes CAD Link polls out', async () => {
    const ingestId = 'wgi_viewport_cadpoll';
    // CAD Link re-publishes an equal record while it polls the CAD
    // application. Keying the fetch on the record object made every poll
    // cancel it, so the view sat on "loading solve mesh…" forever.
    const record = () => ({
      ingest_id: ingestId,
      symmetry: { cut_planes: [] },
      viewport_mesh: { available: true },
    } as unknown as CadReturnIngestRecord);
    let release: (() => void) | null = null;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
      await new Promise<void>((resolve) => { release = resolve; });
      return new Response(meshFixture, { status: 200 });
    });
    act(() => {
      useCadReturnStore.setState({
        ingestRecord: record(),
        selectedBundle: { documentName: 'Speaker CAD', name: 'speaker.wgreturn' } as never,
      });
      importedMeshStore.setCad(createImportedMeshScene('Speaker CAD', parseMSH(meshFixture), 'cad', ingestId));
      workspaceModeStore.setMode('cad');
    });
    const buttons = () => [...host.querySelectorAll<HTMLButtonElement>('.mesh-source-tools button')];
    act(() => buttons()[1].click());
    expect(host.querySelector('.viewport-facts')?.textContent).toContain('Solve mesh loading…');

    // Three polls land while the fetch is still open.
    act(() => useCadReturnStore.setState({ ingestRecord: record() }));
    act(() => useCadReturnStore.setState({ ingestRecord: record() }));
    act(() => useCadReturnStore.setState({ ingestRecord: record() }));
    expect(fetchSpy).toHaveBeenCalledOnce();
    expect(buttons()[1].getAttribute('aria-pressed')).toBe('true');

    await act(async () => {
      release!();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(importedMeshStore.getSnapshot().cadSolver?.ingestId).toBe(ingestId);
    expect(host.querySelector('.viewport-facts')?.textContent).toContain('Solve mesh prepared');
    expect(host.querySelector('.model-source-badge')?.textContent).toBe('CAD LINK');

    fetchSpy.mockRestore();
    act(() => {
      workspaceModeStore.setMode('parametric');
      importedMeshStore.clear();
      resetCadReturnStore();
    });
  });
});

describe('Viewport auto symmetry', () => {
  const resolution = {
    quadrants: 14, xz: false, yz: true,
    reasons: { xz: ['the profile is not mirrored about XZ'], yz: [] },
    tolerance_mm: 1e-7, relative_tolerance: 2e-4,
  };
  let host: HTMLDivElement;
  let root: Root;
  let symmetryCalls: string[];

  beforeEach(() => {
    vi.useFakeTimers();
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    Object.assign(previewSnapshot, initialPreviewSnapshot);
    resetDesignStore();
    resetCadReturnStore();
    publishJobs([]);
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    useSolveOptionsStore.getState().setSymmetry('auto');
    symmetryCalls = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/api/design/symmetry')) {
        symmetryCalls.push(String(init?.body));
        return new Response(JSON.stringify(resolution), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ engines: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    resetSolveOptionsStore();
    vi.unstubAllGlobals();
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  const advance = (milliseconds: number) => act(async () => {
    await vi.advanceTimersByTimeAsync(milliseconds);
  });
  const mount = () => act(async () => {
    root.render(<QueryClientProvider client={queryClient}><ParamPanel tab="simulation" /><Viewport /></QueryClientProvider>);
  });

  it('shares one request per settled edit with the parameter panel, not one per preview frame', async () => {
    await mount();
    await advance(0);
    expect(symmetryCalls).toHaveLength(1);
    expect(host.querySelector('[aria-label="Solved domain"]')?.textContent).toContain('Half model');

    // Coarse then fine frames of the same design re-render the viewport with a new scene.
    for (const [seq, lod] of [[10, 'coarse'], [11, 'fine']] as const) {
      previewSnapshot.frame = { ...frame, header: { ...frame.header, seq, lod } };
      await mount();
      await advance(500);
    }
    expect(symmetryCalls).toHaveLength(1);

    act(() => useDesignStore.getState().updateValue('mesh.wall_thickness', 9));
    await advance(400);
    await advance(0);
    expect(symmetryCalls).toHaveLength(2);
  });
});

describe('Viewport geometry warnings', () => {
  let host: HTMLDivElement;
  let root: Root;
  const savedError = previewSnapshot.error;

  const render = (warnings: string[] | undefined, { error = null as string | null, dimensions = false } = {}) => {
    previewSnapshot.error = error;
    frame.header.previewMetadata = warnings ? { warnings, ...(dimensions ? { dimensions_mm: { mouth_opening: [411.7, 320], horn_overall: [421.7, 330, 176.5], enclosure_overall: [500, 400, 200] } } : {}) } : undefined;
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    act(() => root.render(<ViewportUnderTest />));
  };

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    Object.assign(previewSnapshot, initialPreviewSnapshot);
    delete previewSnapshot.awaitingDocumentFrame;
    resetDesignStore();
    resetCadReturnStore();
    workspaceModeStore.setMode('parametric');
  });

  afterEach(() => {
    const wording = [...host.querySelectorAll('.viewport-empty')].map(element => element.cloneNode(true) as Element);
    act(() => root.unmount());
    host.remove();
    previewSnapshot.error = savedError;
    frame.header.previewMetadata = undefined;
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    wording.forEach(element => expectNoJargon(element));
  });

  // The mesher reports a guiding curve its coverage solver could not reach.
  // The geometry still builds, so nothing else in the viewport would say that
  // the mouth is off the guide shape and the coverage angle is pinned.
  const UNREACHABLE =
    'guiding curve unreachable at every probed azimuth: the coverage angle is pinned at 0.5 deg, '
    + 'so the mouth radius is 581.3 mm instead of the requested 500.0 mm; shorten the horn (Length), '
    + 'reduce the termination shape s, or widen the guiding curve';

  it('keeps a mesher geometry warning behind a compact disclosure', () => {
    render([UNREACHABLE]);
    const warning = host.querySelector<HTMLDetailsElement>('.viewport-warning');
    expect(warning).not.toBeNull();
    expect(warning?.getAttribute('role')).toBe('status');
    expect(warning?.open).toBe(false);
    expect(warning?.querySelector('summary')?.textContent).toContain('1 warning');

    act(() => warning?.querySelector('summary')?.click());
    expect(warning?.open).toBe(true);
    expect(warning?.textContent).toContain('guiding curve unreachable');
    expect(warning?.textContent).toContain('581.3 mm instead of the requested 500.0 mm');
  });

  it('writes one header above the model and floats nothing over it', () => {
    render([UNREACHABLE], { error: 'Invalid draft', dimensions: true });
    const header = host.querySelector('.viewport-header')!;
    expect(header.querySelector('.viewport-facts > .viewport-kind')).not.toBeNull();
    expect(header.querySelector('.viewport-facts [data-testid="design-dimensions"]')?.textContent).toContain('Enclosure 500.0 × 400.0 × 200.0');
    expect(header.querySelector('.viewport-facts [aria-label="Solved domain"]')?.textContent).toContain('Solve domain');
    expect(header.querySelector('.viewport-live .viewport-warning')).not.toBeNull();
    const notices = host.querySelector('.viewport-top > .viewport-notices')!;
    expect(notices.querySelector('.viewport-error-banner')).not.toBeNull();
    const css = new TextDecoder().decode(readFileSync('src/viewport/viewport.css'));
    for (const selector of ['viewport-top', 'viewport-header', 'viewport-notices', 'viewport-note', 'viewport-connection-banner']) {
      expect(css.match(new RegExp(`\\.${selector} \\{([^}]+)\\}`))![1]).not.toContain('position: absolute');
    }
    expect(css).toContain('top: calc(var(--viewport-header-height, 34px) + 9px)');
    expect(css).toContain('.wg2-viewport .wg2-stats { top: calc(var(--viewport-header-height, 34px) + 18px)');
  });

  it('moves the HUD below the measured header in every workspace', () => {
    let resize: () => void = () => {};
    const observe = vi.fn();
    const disconnect = vi.fn();
    vi.stubGlobal('ResizeObserver', class {
      constructor(callback: () => void) { resize = callback; }
      observe = observe;
      disconnect = disconnect;
    });
    try {
      render([UNREACHABLE], { dimensions: true });
      const top = host.querySelector<HTMLElement>('.viewport-top')!;
      const viewport = host.querySelector<HTMLElement>('.wg2-viewport')!;
      expect(observe).toHaveBeenCalledWith(top);
      const bounds = vi.spyOn(top, 'getBoundingClientRect');
      bounds.mockReturnValue(new DOMRect(0, 0, 600, 86));
      act(() => resize());
      expect(viewport.style.getPropertyValue('--viewport-header-height')).toBe('86px');
      act(() => workspaceModeStore.setMode('cad'));
      expect(disconnect).not.toHaveBeenCalled();
      expect(viewport.style.getPropertyValue('--viewport-header-height')).toBe('86px');
      bounds.mockReturnValue(new DOMRect(0, 0, 1200, 34));
      act(() => resize());
      expect(viewport.style.getPropertyValue('--viewport-header-height')).toBe('34px');
    } finally {
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    }
  });

  it('groups all geometry warnings under one compact indicator', () => {
    render([UNREACHABLE, 'canonical azimuth reference clamped to 4096 samples']);
    const warnings = host.querySelectorAll('.viewport-warning');
    expect(warnings).toHaveLength(1);
    expect(warnings[0]?.querySelector('summary')?.textContent).toContain('2 warnings');
    expect(warnings[0]?.querySelectorAll('li')).toHaveLength(2);
  });

  it('stays out of the way when the mesher reports nothing', () => {
    render(undefined);
    expect(host.querySelector('.viewport-warning')).toBeNull();
    act(() => root.unmount());
    host.remove();
    render([]);
    expect(host.querySelector('.viewport-warning')).toBeNull();
  });

  it('stays compact when a preview error is also present', () => {
    render([UNREACHABLE], { error: 'ATH expression is unsupported' });
    expect(host.querySelector('.viewport-error-banner')).not.toBeNull();
    expect(host.querySelector<HTMLDetailsElement>('.viewport-warning')?.open).toBe(false);
  });
});

describe('BEMPP wall plan-adjustment note', () => {
  let host: HTMLDivElement;
  let root: Root;

  function solvePlanWithAdjustments(adjustments: NonNullable<SolvePlan["adjustments"]>): SolvePlan {
    return {
      engine: 'bempp',
      formulation: 'full-3d',
      reason: 'free-standing BEMPP solve',
      eligibility_reasons: [],
      adjustments,
    };
  }

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    Object.assign(previewSnapshot, initialPreviewSnapshot);
    delete previewSnapshot.awaitingDocumentFrame;
    resetDesignStore();
    resetCadReturnStore();
    workspaceModeStore.setMode('parametric');
    coordinator.plan = null;
    coordinator.planPending = false;
    // The note is displayed only while the simulation mesh is selected.
    importedMeshStore.showSolver();
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    const wording = [...host.querySelectorAll('.viewport-empty')].map(element => element.cloneNode(true) as Element);
    act(() => root.unmount());
    host.remove();
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    vi.restoreAllMocks();
    wording.forEach(element => expectNoJargon(element));
  });

  async function renderWithAdjustments(adjustments: NonNullable<SolvePlan['adjustments']>) {
    coordinator.plan = solvePlanWithAdjustments(adjustments);
    const fetcher = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('not found', { status: 404 }));
    await act(async () => root.render(<ViewportUnderTest />));
    expect(fetcher.mock.calls.filter(([url]) => String(url) === '/api/solve/plan')).toHaveLength(0);
  }

  it('shows the override sentence for an explicit-zero wall', async () => {
    await renderWithAdjustments([{
      kind: 'bempp_wall_default',
      requested: 'explicit_zero',
      effective_mm: 5,
      reason_code: 'bempp_wall_default',
      policy_version: 1,
    }]);
    const note = host.querySelector('.solver-plan-adjustment-note');
    expect(note).not.toBeNull();
    expect(note?.textContent).toContain('0 mm wall thickness is overridden');
    expect(note?.textContent).toContain('5 mm closed wall');
  });

  it('shows the default sentence for an omitted wall', async () => {
    await renderWithAdjustments([{
      kind: 'bempp_wall_default',
      requested: 'omitted',
      effective_mm: 5,
      reason_code: 'bempp_wall_default',
      policy_version: 1,
    }]);
    const note = host.querySelector('.solver-plan-adjustment-note');
    expect(note).not.toBeNull();
    expect(note?.textContent).toContain('No wall thickness is set');
    expect(note?.textContent).toContain('5 mm closed-wall default');
  });

  it('renders coordinator plan updates without fetching a second plan', async () => {
    await renderWithAdjustments([]);
    coordinator.plan = solvePlanWithAdjustments([{
      kind: 'bempp_wall_default', requested: 'omitted', effective_mm: 5,
      reason_code: 'bempp_wall_default', policy_version: 1,
    }]);
    await act(async () => root.render(<ViewportUnderTest />));
    expect(host.querySelector('.solver-plan-adjustment-note')?.textContent).toContain('5 mm');
    coordinator.plan = null;
    coordinator.planPending = true;
    await act(async () => root.render(<ViewportUnderTest />));
    expect(host.querySelector('.solver-plan-adjustment-note')?.textContent).toContain('5 mm');
    coordinator.plan = solvePlanWithAdjustments([]);
    coordinator.planPending = false;
    await act(async () => root.render(<ViewportUnderTest />));
    expect(host.querySelector('.solver-plan-adjustment-note')).toBeNull();
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url) === '/api/solve/plan')).toHaveLength(0);
  });

  it('shows nothing when the plan has no adjustments', async () => {
    await renderWithAdjustments([]);
    expect(host.querySelector('.solver-plan-adjustment-note')).toBeNull();
  });
});

describe('solver-mesh refresh inputs and document loads', () => {
  let host: HTMLDivElement;
  let root: Root;

  function solverMeshResponse(key: string) {
    return {
      msh_text: meshFixture,
      stats: { triangle_count: 1, vertex_count: 1, warnings: [], mesh_cache_key: key, mesh_cache_hit: false },
      cut_planes: [],
      quadrants: 1,
    };
  }

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    resetDesignStore();
    resetSolveOptionsStore();
    resetCadReturnStore();
    workspaceModeStore.setMode('parametric');
    importedMeshStore.showSolver();
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    const wording = [...host.querySelectorAll('.viewport-empty')].map(element => element.cloneNode(true) as Element);
    act(() => root.unmount());
    host.remove();
    importedMeshStore.clear();
    workspaceModeStore.setMode('parametric');
    vi.restoreAllMocks();
    wording.forEach(element => expectNoJargon(element));
  });

  it.each(['same preview error', 'different preview error', 'dismissed preview error', 'reconnecting', 'stalled'] as const)(
    'shows one actionable failure notice with a %s', async (condition) => {
      const saved = { ...previewSnapshot };
      const wallFold = 'The 5 mm wall is thicker than the tightest bend of the horn allows, '
        + 'so the outer wall would fold over itself. Reduce Wall thickness, '
        + 'soften that bend (for example the throat or mouth angle), or use Bare shell / Infinite baffle.';
      const previewError = condition === 'different preview error' ? 'Invalid profile expression'
        : condition === 'stalled' ? null : wallFold;
      let builds = 0;
      vi.useFakeTimers();
      try {
        Object.assign(previewSnapshot, { error: previewError, stale: true,
          connection: condition === 'reconnecting' ? 'reconnecting' : 'connected' });
        refreshCalls.length = 0;
        vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
          if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
          builds += 1;
          return builds === 1
            ? new Response(JSON.stringify({ detail: wallFold }), { status: 422 })
            : new Response(JSON.stringify(solverMeshResponse('recovered')), { status: 200 });
        });
        await act(async () => root.render(<ViewportUnderTest />));
        if (condition === 'dismissed preview error') {
          act(() => host.querySelector<HTMLButtonElement>('[aria-label="Dismiss preview error"]')!.click());
        }
        await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
        const notices = host.querySelectorAll('.viewport-connection-banner, .viewport-error-banner');
        expect(notices).toHaveLength(1);
        expect(notices[0].textContent).toContain('Mesh build failed');
        expect(notices[0].textContent).toContain(wallFold);
        expect(notices[0].textContent?.split(wallFold)).toHaveLength(2);
        if (condition === 'different preview error') expect(notices[0].textContent).toContain(previewError);
        if (condition === 'dismissed preview error') expect(notices[0].textContent).toContain('could not show the latest edit');
        if (condition === 'reconnecting') expect(notices[0].textContent).toContain('Reconnecting to the preview');
        if (condition === 'stalled') expect(notices[0].textContent).toContain('still drawing this design');
        const refreshes = [...host.querySelectorAll<HTMLButtonElement>('button')].filter((button) => button.textContent === 'Refresh');
        expect(refreshes).toHaveLength(1);
        await act(async () => refreshes[0].click());
        expect(builds).toBe(2);
        expect(refreshCalls).toHaveLength(1);
        Object.assign(previewSnapshot, { error: null, stale: false, displayedRevision: useDesignStore.getState().designRevision, connection: 'connected' });
        act(() => root.render(<ViewportUnderTest />));
        expect(host.querySelector('.viewport-connection-banner, .viewport-error-banner')).toBeNull();
      } finally {
        Object.assign(previewSnapshot, saved);
        vi.useRealTimers();
      }
    },
  );

  it('shows an assembly design\'s compile as its Mesh, building it first instead of the horn-only mesh', async () => {
    let counter = 0;
    const ids = () => `00000000-0000-4000-8000-${String(counter += 1).padStart(12, '0')}`;
    resetAssemblyBuild();
    const { assembly } = addWoofer(emptyAssembly(ids), { anchor: 'below' }, ids);
    useDesignStore.getState().replaceDocument({ ...useDesignStore.getState().design, assembly });
    const compiled = deferred<Response>();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => String(input).includes('/assembly/compile')
      ? compiled.promise : new Response('not found', { status: 404 }));
    await act(async () => root.render(<ViewportUnderTest />));
    const urls = () => vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(urls().filter(url => url.includes('/assembly/compile'))).toHaveLength(1);
    expect(urls()).not.toContain('/api/solver-mesh');
    expect(host.textContent).toContain('building assembly…');
    expect(host.querySelector('[aria-label="Assembly build"]')?.textContent).toBe('Building the assembly…');
    await act(async () => {
      compiled.resolve(new Response(JSON.stringify({ status: 'published', reused: false,
        model: { model_id: 'design-assembly:x', producer: 'design-assembly', display_name: 'x' },
        prepared: { ingest_id: 'wgi_1', producer: 'design-assembly', radiators: [], sources: [], source_tags: {}, msh_text: meshFixture } }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }));
    });
    await act(async () => { await vi.waitFor(() => expect(host.textContent).toContain('display triangles')); });
    expect(host.querySelector('.solver-mesh-banner')).toBeNull();
    expect(host.querySelector('[aria-label="Assembly build"]')).toBeNull();
    // A Build pressed in the closed dialog for the next revision is refused: its words
    // show beside the retained mesh's label, in Mesh and in Geometry.
    act(() => useDesignStore.getState().updateValue('enclosure.depth', 321));
    act(() => useAssemblyBuildStore.setState({ status: 'refused', refusal: 'Set an enclosure depth.', failureDetail: null,
      requested: { revision: useDesignStore.getState().designRevision, contentKey: null, load: 0 } }));
    expect(host.querySelector('[aria-label="Assembly build failed"]')?.textContent).toBe('Could not build the assembly. Set an enclosure depth.');
    expect(host.querySelector('[aria-label="Assembly build"]')?.textContent).toMatch(/earlier revision/);
    act(() => importedMeshStore.showParametric());
    expect(host.querySelector('[aria-label="Assembly build failed"]')?.textContent).toContain('Set an enclosure depth.');
    resetAssemblyBuild();
  });

  it('sends mesh-relevant solve options and rebuilds after an engine edit', async () => {
    controlTimeouts();
    useSolveOptionsStore.getState().updateGroundPlane({ enabled: true, axis: 'y', height_m: 1 });
    const requests: Array<{ options: { engine: string; ground_plane: { enabled: boolean } } }> = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      requests.push(JSON.parse(String(init?.body)));
      return new Response(JSON.stringify(solverMeshResponse(String(requests.length))), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    expect(requests).toHaveLength(1);
    expect(requests[0].options.engine).toBe('auto');
    expect(requests[0].options.ground_plane.enabled).toBe(true);
    const revision = useDesignStore.getState().designRevision;
    act(() => useSolveOptionsStore.getState().setEngine('bempp'));
    await wait(SOLVER_MESH_DEBOUNCE_MS - 1);
    expect(requests).toHaveLength(1);
    await wait(1);
    expect(useDesignStore.getState().designRevision).toBe(revision);
    expect(requests).toHaveLength(2);
    expect(requests[1].options.engine).toBe('bempp');
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url) === '/api/solve/plan')).toHaveLength(0);
  });

  it('revalidates the preview when switching to strict without a design edit', async () => {
    controlTimeouts();
    const modes: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      modes.push(JSON.parse(String(init?.body)).options.mesh_validation_mode);
      return new Response(JSON.stringify(solverMeshResponse('same')), { status: 200 });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    const revision = useDesignStore.getState().designRevision;
    expect(modes).toEqual(['warn']);
    act(() => useSolveOptionsStore.getState().setMeshValidationMode('strict'));
    await wait(SOLVER_MESH_DEBOUNCE_MS);
    expect(useDesignStore.getState().designRevision).toBe(revision);
    expect(modes).toEqual(['warn', 'strict']);
  });

  it.each(['http', 'network', 'parse'] as const)('clears a previous solve refusal after a %s build failure', async (failure) => {
    controlTimeouts();
    let requests = 0;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      requests += 1;
      if (requests === 1) return new Response(JSON.stringify({
        ...solverMeshResponse('refused'),
        plan: { refusal: 'Turn off the ground plane' },
      }), { status: 200 });
      if (failure === 'network') throw new Error('network failed');
      if (failure === 'parse') return new Response(JSON.stringify({
        ...solverMeshResponse('invalid'), msh_text: 'invalid mesh',
        plan: { refusal: 'A different refusal' },
      }), { status: 200 });
      return new Response(JSON.stringify({ detail: 'build failed' }), { status: 422 });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    expect(host.textContent).toContain('Cannot solve this yet: Turn off the ground plane');
    act(() => useSolveOptionsStore.getState().setEngine('bempp'));
    await wait(SOLVER_MESH_DEBOUNCE_MS);
    expect(requests).toBe(2);
    expect(host.textContent).toContain('Mesh build failed');
    expect(host.textContent).not.toContain('Cannot solve this yet');
    expect(host.textContent).not.toContain('Turn off the ground plane');
    expect(host.textContent).not.toContain('A different refusal');
  });

  it.each(['slow build', 'running solve'] as const)('ignores frequency and polar edits after a %s', async (guard) => {
    controlTimeouts();
    const clock = vi.spyOn(performance, 'now').mockReturnValue(0);
    const fetcher = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      if (guard === 'slow build') clock.mockReturnValue(2000);
      return new Response(JSON.stringify(solverMeshResponse('same')), { status: 200 });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    if (guard === 'running solve') act(() => publishJobs([{ ...completeJob('running', false), status: 'running' }]));
    act(() => {
      useSolveOptionsStore.getState().setFrequencySpacing('linear');
      useSolveOptionsStore.getState().setSweep({ startHz: 400, endHz: 8000, count: 20 });
      useSolveOptionsStore.getState().updatePolar({ angleStep: 10 });
      useDesignStore.getState().updateField('simulation.f1', 400);
    });
    await wait(SOLVER_MESH_DEBOUNCE_MS);
    expect(fetcher.mock.calls.filter(([url]) => String(url) === '/api/solver-mesh')).toHaveLength(1);
    expect(host.querySelector('.solver-mesh-banner')).toBeNull();
    act(() => importedMeshStore.showParametric());
    act(() => useDesignStore.getState().updateField('simulation.f2', 9000));
    await act(async () => importedMeshStore.showSolver());
    expect(fetcher.mock.calls.filter(([url]) => String(url) === '/api/solver-mesh')).toHaveLength(1);
    expect(host.querySelector('.solver-mesh-banner')).toBeNull();
    act(() => useSolveOptionsStore.getState().setEngine('bempp'));
    expect(host.querySelector('.solver-mesh-banner')?.textContent).toContain('Mesh out of date');
    act(() => publishJobs([]));
  });

  it('previews independently of an invalid frequency list and its correction', async () => {
    controlTimeouts();
    useSolveOptionsStore.getState().setFrequencyMode('list');
    useSolveOptionsStore.getState().setFrequencyListText('unfinished');
    const fetcher = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      expect(JSON.parse(String(init?.body)).options.frequencies_hz).toBeUndefined();
      return new Response(JSON.stringify(solverMeshResponse('same')), { status: 200 });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    expect(importedMeshStore.getSnapshot().solver).not.toBeNull();
    act(() => useSolveOptionsStore.getState().setFrequencyListText('100 200 400'));
    await wait(SOLVER_MESH_DEBOUNCE_MS);
    expect(fetcher.mock.calls.filter(([url]) => String(url) === '/api/solver-mesh')).toHaveLength(1);
    expect(host.querySelector('.solver-mesh-banner')).toBeNull();
  });

  it('shows the mesh with its solve-refusal note and rebuilds an option fix after a build failure', async () => {
    controlTimeouts();
    let requests = 0;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input) !== '/api/solver-mesh') return new Response('not found', { status: 404 });
      requests += 1;
      if (requests === 1) return new Response(JSON.stringify({ detail: 'build failed' }), { status: 422 });
      return new Response(JSON.stringify({
        ...solverMeshResponse('refused'),
        plan: { refusal: 'Turn off the ground plane' },
      }), { status: 200 });
    });
    await act(async () => root.render(<ViewportUnderTest />));
    expect(host.textContent).toContain('Mesh build failed');
    act(() => useSolveOptionsStore.getState().setEngine('bempp'));
    await wait(SOLVER_MESH_DEBOUNCE_MS);
    expect(requests).toBe(2);
    expect(importedMeshStore.getSnapshot().solver).not.toBeNull();
    expect(host.textContent).toContain('Cannot solve this yet: Turn off the ground plane');
    expect(host.querySelector('.solver-mesh-banner')).toBeNull();
  });

  // `resetDesignStore` always rewinds the revision counter to the same value
  // (1), so a solver-mesh build already in flight when New replaces the
  // design is -- by revision number alone -- indistinguishable from one that
  // would answer the new document. `SolverMeshRefreshController.designChanged`
  // trusts the revision number and no-ops when it has not moved, so nothing
  // else asks for a fresh build either: without a separate identity, the
  // stale build's mesh would be shown and nothing would ever correct it.
  it('never shows a solver-mesh build answering the design New already replaced', async () => {
    let resolveOld!: (value: Response) => void;
    const oldResponse = new Promise<Response>((resolve) => { resolveOld = resolve; });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => (
      String(input) === '/api/solver-mesh' ? oldResponse : new Response('not found', { status: 404 })
    ));

    act(() => root.render(<ViewportUnderTest />));
    expect(importedMeshStore.getSnapshot().solver).toBeNull();

    act(() => resetDesignStore());

    await act(async () => {
      resolveOld(new Response(JSON.stringify(solverMeshResponse('old')), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(importedMeshStore.getSnapshot().solver).toBeNull();
  });
});

describe('camera refit', () => {
  const scene = (source: 'cad' | 'solver' | 'file', ingestId: string | null) =>
    createImportedMeshScene('Speaker', parseMSH(meshFixture), source, ingestId);

  it('re-frames for a new subject and holds the framing for a re-render of the same one', () => {
    // Nothing on screen yet, or a genuinely different model: frame it.
    expect(refitsCamera(null, scene('cad', 'wgi_a'))).toBe(true);
    expect(refitsCamera(scene('cad', 'wgi_a'), scene('cad', 'wgi_b'))).toBe(true);
    expect(refitsCamera(scene('file', null), scene('cad', 'wgi_a'))).toBe(true);

    // A solver mesh rebuilt after a parametric edit is the same subject.
    expect(refitsCamera(scene('solver', null), scene('solver', null))).toBe(false);

    // So is a CAD return whose solve mesh is replaced by the display
    // tessellation that finished building behind it.
    expect(refitsCamera(scene('cad', 'wgi_a'), scene('cad', 'wgi_a'))).toBe(false);

    // Two CAD scenes with no ingestion identity are not known to be the same
    // model, so they keep the safe answer rather than pinning a stale framing.
    expect(refitsCamera(scene('cad', null), scene('cad', null))).toBe(true);
  });
});
