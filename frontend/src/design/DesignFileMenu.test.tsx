import { showCadSendOutcome } from './useSendToCad';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { jobsSocket, type JobsSnapshot } from '../api/jobsSocket';
import { preferencesStore } from '../prefs/preferences';
import { toSolveDesign } from '../jobs/actions';
import { expandedPreset } from '../sketch/adapters/presetTestSupport';
import { addWoofer, emptyAssembly, HF_RADIATOR_ID } from '../stores/assembly';
import { NATIVE_FAMILIES, resetDesignStore, serializeDesign, useDesignStore, type DesignDocument } from '../stores/design';
import { resetDocumentStore, useDocumentStore } from '../stores/document';
import { resetSolveOptionsStore, useSolveOptionsStore } from '../stores/solveOptions';
import { wgSolveSettingsFromStore } from '../stores/designWire';
import { withWgSolveBlock } from '../stores/wgSolveBlock';
import { workspaceModeStore } from '../stores/workspaceMode';
import { resetImportedModelStore, useImportedModelStore } from '../stores/importedModel';
import { useMeshImportStore } from '../stores/meshImport';
import { importedMeshStore } from '../viewport/importedMeshStore';
import meshFixture from '../viewport/test-fixtures/tagged_sources-small.msh?raw';
import { cadWorkspace } from '../stores/cadWorkspace';
import { OutboundSupersededError } from '../shell/cadlink/outbound';
import { CadWorkspaceOwners } from '../shell/CadWorkspaceOwners';
import { provideExportDestinationPrompt } from '../shell/exportDestinationPrompt';
import { ExportDestinationDialog } from '../shell/ExportDestinationDialog';
import { DesignFileMenu } from './DesignFileMenu';
import { RunNameField } from '../shell/RunNameField';
import { applyOpenedDesign as applyOpenedDocument, takeDesignOpenTicket } from './openCadProject';
import { discardConfirmation } from './replacementCheck';
import { activityStore } from '../shell/activity';
import { ActivityStatus } from '../shell/ActivityStatus';
import { resetClientErrorReporting } from '../shell/clientErrors';

/**
 * The export menu is the whole point of the CAD path: someone who wants a
 * waveguide in Fusion 360 finds it here or not at all. These render the real
 * menu and check that the default item asks the server for the manufacturable
 * solid, with the old inner-surface body still one click away.
 */

let container: HTMLDivElement;
let root: Root;
const requested: string[] = [];

beforeEach(() => {
    showCadSendOutcome(null);
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  resetDesignStore();
  resetImportedModelStore();
  resetDocumentStore();
  resetSolveOptionsStore();
  preferencesStore.resetForTests();
  importedMeshStore.clear();
  workspaceModeStore.setMode('parametric');
  requested.length = 0;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  // Every manual export asks where it goes; the top bar's dialog is what
  // answers in the application, and this is the user answering it here.
  provideExportDestinationPrompt(async () => ({
    token: 'destination-handle', directory: '/chosen',
  }));
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    requested.push(String(url));
    return new Response('ISO-10303-21;', {
      status: 200,
      headers: { 'Content-Type': 'model/step' },
    });
  }));
  vi.stubGlobal('URL', Object.assign(globalThis.URL, {
    createObjectURL: vi.fn(() => 'blob:step'),
    revokeObjectURL: vi.fn(() => undefined),
  }));
});

afterEach(() => {
  provideExportDestinationPrompt(null);
  act(() => root.unmount());
  container.remove();
  importedMeshStore.clear();
  workspaceModeStore.setMode('parametric');
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function open(): HTMLButtonElement[] {
  // Send to CAD goes through the coordinator's unified path, so the real
  // coordinator is part of the unit under test. Its background status polls
  // are filtered out of request assertions with sendRequests().
  act(() => root.render(<><CadWorkspaceOwners/><DesignFileMenu/></>));
  const chip = container.querySelector<HTMLButtonElement>('button.file-chip');
  act(() => chip?.click());
  const items = [...container.querySelectorAll<HTMLButtonElement>('.design-menu-item')];
  // Exactly 'Export', so a label that only starts with it never opens instead.
  const exportItem = items.find((item) => item.querySelector('span')?.textContent === 'Export');
  // The submenu stays open between uses of the menu; a second click would close it.
  if (exportItem?.getAttribute('aria-expanded') !== 'true') act(() => exportItem?.click());
  return [...container.querySelectorAll<HTMLButtonElement>('.design-menu-item')];
}

it.each(['parametric', 'cad'] as const)('shows a measured import notice with the menu closed in %s mode', (mode) => {
  workspaceModeStore.setMode(mode);
  const notice = 'Rolled-back lip removed: axial length 5.21551 mm; radial extent 11.2769 mm; maximum distance 12.4332 mm. Kept wall change 0.009512 mm.';
  act(() => {
    useDesignStore.getState().replaceDocument(useDesignStore.getState().design, { notice });
    root.render(<DesignFileMenu />);
  });
  expect(container.querySelector('[role="menu"]')).toBeNull();
  const status = container.querySelector('[data-outcome="design-import"]')!;
  expect(status.textContent).toBe(notice);
  expect(status.closest('[role="status"]')).not.toBeNull();
  act(() => status.dispatchEvent(new MouseEvent('click', { bubbles: true })));
  expect(useDesignStore.getState().loadNotice).toBeNull();
  expect(container.querySelector('[data-outcome="design-import"]')).toBeNull();
});

function itemNamed(label: string): HTMLButtonElement {
  const found = open().find((item) => item.textContent?.startsWith(label));
  if (!found) throw new Error(`no export menu item named ${label}`);
  return found;
}

function sendRequests(): string[] {
  return requested.filter((path) => path === '/api/cad-workspace/path' || path === '/api/export/wglink');
}

/** A Fusion heartbeat the coordinator will accept, for the Send-to-CAD tests.
 *
 * These mount the real coordinator, and Send now refuses while WG has never
 * read a Fusion status -- a null status reads as `action: 'open'`, which is a
 * create send with nothing bound to the link. Before that guard existed these
 * tests passed with no heartbeat at all, which is exactly the hole. The state
 * is `not_linked`: the WG design carries a CAD link record while the active
 * Fusion document holds no managed instance of it, which is the case that
 * produces the create send they assert.
 */
function fusionStatusResponse(): Response {
  return new Response(JSON.stringify({
    cadApplication: 'fusion360', cadFolderConfigured: true, cadFolderPath: '/cad-library',
    state: 'not_linked', processRunning: true, running: true, updatedAt: null,
    documentName: 'Untitled', documentId: 'fusion:doc-1', currentFormula: 'OSSE',
    fusionFormula: null, link: null, wgChangesAvailable: false, fusionChangesAvailable: false,
    documentChanged: false, documentChangeDetectable: false, staleDetectionExplanation: null,
    realizedDimensions: { state: 'link_unavailable', instanceId: null, exportId: null, parameters: [] },
  }), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

function openedResponse(r: number) {
  return {
    dialect: 'ath', migrationsApplied: [],
    passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
    design: { ...useDesignStore.getState().design, R: r },
    cadlink: { identity: null, classification: 'missing', adoptionCandidate: null },
  };
}

async function chooseLocalDesign(file: { name: string; text: () => Promise<string> }) {
  const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });
}

it('shows the OSSE.Rot remedy on a normal open without changing the imported design or wire values', async () => {
  const opened = {
    ...openedResponse(150),
    ignoredSettings: [{ key: 'OSSE.Rot', value: '30', note: 'ATH ignores OSSE.Rot; use top-level Rot.' }],
    migrationsApplied: [{ name: 'technical-migration', note: 'Technical migration inventory.' }],
  };
  const responseBytes = JSON.stringify(opened);
  const wireBytes = JSON.stringify(serializeDesign(opened.design));
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/api/design/open') {
      expect(init?.body).toBe('OSSE = {\n  Rot = 30\n}\n');
      return Response.json(opened);
    }
    return Response.json({ items: [] });
  }));
  act(() => root.render(<DesignFileMenu/>));
  expect(preferencesStore.getSnapshot().showDeveloperDetails).toBe(false);
  await chooseLocalDesign({ name: 'horn.cfg', text: async () => 'OSSE = {\n  Rot = 30\n}\n' });

  const feedback = container.querySelector('[role="status"]')?.textContent;
  expect(feedback).toBe('Opened horn.cfg · ATH ignores OSSE.Rot; use top-level Rot.');
  expect(useDesignStore.getState().design).toEqual(opened.design);
  expect(JSON.stringify(serializeDesign(useDesignStore.getState().design))).toBe(wireBytes);
  expect(JSON.stringify(opened)).toBe(responseBytes);
});

it('puts many import notes behind a count that opens without closing the message', async () => {
  const opened = {
    ...openedResponse(150),
    ignoredSettings: [
      { key: 'Output.STL', value: '1', note: 'Exports are not used.' },
      { key: 'Output.MSH', value: '1', note: 'Exports are not used.' },
      { key: 'Slot.Length', value: '-7', note: 'WG leaves it out.' },
      { key: 'ABEC.f1', value: '', note: 'The file gives no frequency range.' },
    ],
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string) => Response.json(url === '/api/design/open' ? opened : { items: [] })));
  act(() => root.render(<DesignFileMenu/>));
  await chooseLocalDesign({ name: 'horn.cfg', text: async () => 'OSSE = {\n}\n' });

  const status = () => container.querySelector('[role="status"]')!;
  expect(status().textContent).toContain('Opened horn.cfg · 4 settings are not used, or differ from ATH.');
  const details = status().querySelector('details')!;
  expect(details.open).toBe(false);
  expect([...details.querySelectorAll('p')].map(line => line.textContent)).toEqual([
    'Output.STL, Output.MSH: Exports are not used.',
    'Slot.Length: WG leaves it out.',
    'ABEC.f1: The file gives no frequency range.',
  ]);
  act(() => details.querySelector('summary')!.click());
  expect(status().querySelector('details')).not.toBeNull();
});

describe('design file export menu', () => {
  it.each(['file', 'cad'] as const)('refuses parked parametric exports while %s B is shown', input => {
    useDocumentStore.getState().setDesignName('Parked A');
    workspaceModeStore.setImportedInput(input);
    workspaceModeStore.setMode('cad');
    useImportedModelStore.setState({ input, prepared: { ingest_id: 'B' } as never });
    if (input === 'file') importedMeshStore.setFile({ ingestId: 'B' } as never);
    else importedMeshStore.setCad({ ingestId: 'B' } as never);
    const items = open();
    const fetcher = vi.mocked(fetch);
    fetcher.mockClear();
    for (const label of ['Design file', 'STEP solid', 'STEP inner surface', 'STL', 'Profiles CSV', 'Send to CAD']) {
      const item = items.find(button => button.querySelector('span')?.textContent === label)!;
      expect(item.disabled, label).toBe(true);
      act(() => item.click());
    }
    expect(container.textContent).toContain('Imported models');
    expect(container.querySelector('.design-file-menu')?.textContent).not.toContain('Parked A');
    expect(container.querySelector('.cadlink-badge')).toBeNull();
    expect(fetcher).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('Parked A');
  });

  it.each(['STEP solid', 'STL', 'Profiles CSV', 'Design file'])('refuses %s if an imported arrival changes the model during the destination dialog', async label => {
    const items = open();
    provideExportDestinationPrompt(async () => {
      workspaceModeStore.setMode('cad');
      return { token: 'destination-handle', directory: '/chosen' };
    });
    requested.length = 0;
    await act(async () => { items.find(button => button.querySelector('span')?.textContent === label)!.click(); });
    expect(requested.some(path => path.startsWith('/api/export/') || path === '/api/design/serialize')).toBe(false);
    expect(container.querySelector('[role="status"]')?.textContent).toMatch(/imported models/i);
  });

  it('opens a cfg from Imported mode into the visible parametric document', async () => {
    workspaceModeStore.setMode('cad');
    const response = openedResponse(234);
    vi.stubGlobal('fetch', vi.fn(async (url: string) => String(url) === '/api/design/open'
      ? new Response(JSON.stringify(response), { headers: { 'Content-Type': 'application/json' } })
      : new Response(JSON.stringify({ jobs: [] }), { headers: { 'Content-Type': 'application/json' } })));
    open();
    await chooseLocalDesign({ name: 'opened.cfg', text: async () => 'cfg' });
    expect(workspaceModeStore.getSnapshot().mode).toBe('parametric');
    expect(useDesignStore.getState().design.R).toBe(234);
    expect(useDocumentStore.getState().designName).toBe('opened');
  });

  it('New from Imported mode shows the new parametric design', async () => {
    workspaceModeStore.setMode('cad');
    const items = open();
    await act(async () => { items.find(button => button.textContent?.startsWith('New'))!.click(); });
    expect(workspaceModeStore.getSnapshot().mode).toBe('parametric');
    expect(useDocumentStore.getState().designName).toBe('');
  });

  it.each([
    ['freestanding', 'throat'],
    ['infinite-baffle', 'mouth'],
  ] as const)('applies the unstamped ATH polar origin for %s on open', (simType, origin) => {
    useSolveOptionsStore.getState().updatePolar({ observationOrigin: origin === 'mouth' ? 'throat' : 'mouth' });
    const opened = openedResponse(150);
    // A fresh ATH import is stamped v2, which carries the ATH polar origin.
    opened.design.text_import_version = 'ath-2026-09a-v2';
    opened.design.simulation = { ...opened.design.simulation, sim_type: simType };
    opened.design.extra_blocks = {
      'ABEC.Polars:SPL_H': { items: { MapAngleRange: '0,90,19' }, lines: [] },
    };

    act(() => { applyOpenedDocument(opened, 'imported.cfg'); });

    expect(useSolveOptionsStore.getState().polar.observationOrigin).toBe(origin);
    expect(useDesignStore.getState().design.text_import_version).toBe('ath-2026-09a-v2');
  });

  it.each(['freestanding', 'infinite-baffle'] as const)(
    'keeps the polar origin of a saved v1 ATH design (%s) on open', (simType) => {
      useSolveOptionsStore.getState().updatePolar({ observationOrigin: 'mouth' });
      const opened = openedResponse(150);
      opened.design.text_import_version = 'ath-2026-08c-v1';
      opened.design.simulation = { ...opened.design.simulation, sim_type: simType };
      opened.design.extra_blocks = {
        'ABEC.Polars:SPL_H': { items: { MapAngleRange: '0,90,19' }, lines: [] },
      };

      act(() => { applyOpenedDocument(opened, 'imported.cfg'); });

      expect(useSolveOptionsStore.getState().polar.observationOrigin).toBe('mouth');
      expect(useDesignStore.getState().design.text_import_version).toBe('ath-2026-08c-v1');
    });

  it('confirms only after parsing before replacing an unsaved local design', async () => {
    useDesignStore.getState().updateField('R', 321);
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/design/open') return new Response(JSON.stringify(openedResponse(999)), { status: 200, headers: { 'Content-Type': 'application/json' } });
      return new Response('not found', { status: 404 });
    });
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);
    act(() => root.render(<DesignFileMenu/>));

    await chooseLocalDesign({ name: 'replacement.cfg', text: async () => 'R = 999' });
    expect(confirm).toHaveBeenLastCalledWith(discardConfirmation('open replacement.cfg'));
    expect(useDesignStore.getState().design.R).toBe(321);
    expect(useDesignStore.getState().designRevision).toBe(2);

    await chooseLocalDesign({ name: 'replacement.cfg', text: async () => 'R = 999' });
    expect(useDesignStore.getState().design.R).toBe(999);
    expect(useDocumentStore.getState()).toMatchObject({ designName: 'replacement' });
  });

  it('does not apply a delayed open response over an edit made while it was pending', async () => {
    let resolveOpen!: (response: Response) => void;
    const pendingOpen = new Promise<Response>((resolve) => { resolveOpen = resolve; });
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => (
      String(input) === '/api/design/open'
        ? pendingOpen
        : Promise.resolve(new Response('not found', { status: 404 }))
    ));
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [{ name: 'delayed.cfg', text: async () => 'R = 999' }],
    });
    act(() => input.dispatchEvent(new Event('change', { bubbles: true })));
    await Promise.resolve();

    act(() => useDesignStore.getState().updateField('R', 321));
    await act(async () => {
      resolveOpen(new Response(JSON.stringify(openedResponse(999)), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      // The decision also reads the run list, which this stub cannot answer.
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(confirm).toHaveBeenCalledWith(discardConfirmation('open delayed.cfg'));
    expect(useDesignStore.getState().design.R).toBe(321);
    expect(useDocumentStore.getState().designName).toBe('');
  });

  it('imports standalone meshes from the file menu instead of the viewport toolbar', async () => {
    const inspect = vi.fn(async () => new Response(JSON.stringify({ node_count: 6, triangle_count: 2,
      dimensions: [160, 419, 310], groups: [{ tag: 2, name: 'LF', triangle_count: 1 }, { tag: 4, name: 'HF', triangle_count: 1 }] }),
      { headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', inspect);
    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]');
    const file = new File([meshFixture], 'reference.msh', { type: 'text/plain' });
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });

    await act(async () => { input?.dispatchEvent(new Event('change', { bubbles: true })); });

    expect(importedMeshStore.getSnapshot().file?.name).toBe('reference.msh');
    expect(importedMeshStore.getSnapshot().showing).toBe('file');
    expect(inspect).toHaveBeenCalledWith('/api/models/files/inspect', expect.objectContaining({ method: 'POST' }));
    expect(container.querySelector('[role="status"]')).toBeNull();
  });

  it('keeps an inspection refusal message without an Error prefix', async () => {
    const message = 'The mesh contains no triangles.';
    const inspect = vi.fn(async () => new Response(JSON.stringify({ detail: message }), { status: 422 }));
    vi.stubGlobal('fetch', inspect);
    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]')!;
    Object.defineProperty(input, 'files', { configurable: true, value: [new File([meshFixture], 'broken.msh')] });
    await act(async () => input.dispatchEvent(new Event('change', { bubbles: true })));
    expect(useMeshImportStore.getState().error).toBe(message);
    expect(container.querySelector('[role="status"]')?.textContent).toBe(message);
    expect(inspect).toHaveBeenCalledOnce();
  });

  it('lists extensions only in file pickers, so the macOS window does not grey out .msh files', async () => {
    // pywebview's macOS open panel honours only the MIME types in `accept`.
    act(() => root.render(<DesignFileMenu/>));
    const accepts = [...container.querySelectorAll<HTMLInputElement>('input[type="file"]')].map((input) => input.accept);
    expect(accepts).toContain('.msh');
    expect(accepts).toContain('.wgreplay');
    for (const accept of accepts) expect(accept).not.toContain('/');

    const fetcher = vi.fn();
    vi.stubGlobal('fetch', fetcher);
    const input = container.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]');
    Object.defineProperty(input, 'files', { configurable: true, value: [new File(['x'], 'horn.step')] });
    await act(async () => { input?.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(fetcher).not.toHaveBeenCalled();
    expect(container.querySelector('[role="status"]')?.textContent).toContain('horn.step is not a Gmsh mesh. Choose a .msh file.');
  });

  it('hides the Fusion-transport Send to CAD while Onshape is the CAD application', () => {
    act(() => preferencesStore.update({ cadApplication: 'onshape' }));
    const labels = open().map((item) => item.textContent ?? '');
    expect(labels.some((label) => label.startsWith('Send to CAD'))).toBe(false);
    expect(labels.some((label) => label.startsWith('STEP solid'))).toBe(true);
  });

  it('requests the solid from the plain STEP item', async () => {
    const item = itemNamed('STEP solid');
    await act(async () => { item.click(); });
    expect(requested.filter((path) => path.startsWith('/api/export/'))).toEqual(['/api/export/step?body=solid']);
  });

  it('requests the inner surface from the surface item', async () => {
    const item = itemNamed('STEP inner surface');
    await act(async () => { item.click(); });
    expect(requested.filter((path) => path.startsWith('/api/export/'))).toEqual(['/api/export/step?body=surface']);
  });

  it.each(['STEP solid', 'STEP inner surface', 'STL', 'Profiles CSV'])('warns about just the HF sketch at %s export', async label => {
    useDesignStore.getState().commitEmbedded({ assembly: { ...emptyAssembly(), hf_source: {
      radiator_id: HF_RADIATOR_ID, kind: 'sketched', diaphragm: expandedPreset('flat', { radius_mm: 12.7 }),
    } } }, 'step');
    const details: string[] = [];
    provideExportDestinationPrompt(async request => { details.push(request.detail ?? ''); return null; });
    const item = itemNamed(label);
    expect(item.title).toContain('sketched HF diaphragm');
    await act(async () => { item.click(); });
    expect(details).toEqual([expect.stringContaining('sketched HF diaphragm')]);
    expect(details[0]).not.toContain('woofer');
  });

  it('says at a STEP export that enabled woofers are not in the file', async () => {
    const assembly = addWoofer(emptyAssembly(), { anchor: 'below' }).assembly;
    useDesignStore.getState().commitEmbedded({ assembly }, 'step');
    const details: string[] = [];
    provideExportDestinationPrompt(async request => { details.push(request.detail ?? ''); return null; });
    const item = itemNamed('STEP solid');
    expect(item.title).toContain('woofers and their baffle cutouts are not in it');
    await act(async () => { item.click(); });
    expect(details).toEqual([expect.stringContaining('woofers and their baffle cutouts are not in it')]);
  });

  it.each(['STL', 'STEP inner surface'])('describes the %s assembly export as an inner surface (DOC-05)', async label => {
    useDesignStore.getState().commitEmbedded({ assembly: addWoofer(emptyAssembly(), { anchor: 'below' }).assembly }, 'step');
    const details: string[] = [];
    provideExportDestinationPrompt(async request => { details.push(request.detail ?? ''); return null; });
    const item = itemNamed(label);
    expect(item.title).toContain('horn inner surface only');
    expect(item.title).toContain('no enclosure');
    if (label === 'STL') expect(item.title).toContain('woofers and their baffle cutouts are not in it');
    await act(async () => { item.click(); });
    expect(details).toEqual([expect.stringContaining('horn inner surface only')]);
    expect(details[0]).toContain('no enclosure');
    expect(details[0]).not.toContain('horn and enclosure only');
  });

  it('says nothing about woofers at an export when they are all disabled', async () => {
    const assembly = addWoofer(emptyAssembly(), { anchor: 'below' }).assembly;
    useDesignStore.getState().commitEmbedded({ assembly: { ...assembly, woofers: assembly.woofers!.map(woofer => ({ ...woofer, enabled: false })) } }, 'step');
    const details: string[] = [];
    provideExportDestinationPrompt(async request => { details.push(request.detail ?? ''); return null; });
    const item = itemNamed('STEP solid');
    await act(async () => { item.click(); });
    expect(details[0]).not.toContain('woofers');
  });

  describe('assembly mesh STL (experimental)', () => {
    const LABEL = 'Assembly mesh STL (experimental)';
    const withWoofer = () => useDesignStore.getState().commitEmbedded({ assembly: addWoofer(emptyAssembly(), { anchor: 'below' }).assembly }, 'step');
    const OMITS = 'Choose Assembly mesh STL (experimental)';
    /** Opens the menu once: a second open() would toggle it shut. */
    function menu() {
      const items = open();
      return {
        offered: items.some(item => item.textContent?.startsWith(LABEL)),
        notes: items.filter(item => item.getAttribute('role') === 'note').map(item => item.textContent ?? ''),
      };
    }

    it('is not offered, and warns of nothing, for a design without an assembly', () => {
      const { offered, notes } = menu();
      expect(offered).toBe(false);
      expect(notes.some(note => note.includes(OMITS))).toBe(false);
    });

    it('is offered for a parametric design with an assembly, and the other exports warn they leave it out', () => {
      withWoofer();
      const { offered, notes } = menu();
      expect(offered).toBe(true);
      expect(notes).toContain(
        'STEP, STL and Profiles CSV omit woofers and baffle cutouts. Choose Assembly mesh STL (experimental) for the full solver mesh.',
      );
    });

    it.each([true, false])('lists the HF sketch and only enabled woofers (enabled=%s)', enabled => {
      const assembly = addWoofer(emptyAssembly(), { anchor: 'below' }).assembly;
      useDesignStore.getState().commitEmbedded({ assembly: { ...assembly,
        woofers: assembly.woofers!.map(woofer => ({ ...woofer, enabled })),
        hf_source: { radiator_id: HF_RADIATOR_ID, kind: 'sketched', diaphragm: expandedPreset('flat', { radius_mm: 12.7 }) },
      } }, 'step');
      const items = open();
      const note = items.find(item => item.getAttribute('role') === 'note' && item.textContent?.includes('sketched HF'));
      for (const text of [note?.textContent, ...['Profiles CSV', 'Send to CAD'].map(label =>
        items.find(item => item.textContent?.startsWith(label))?.title)]) {
        expect(text).toContain('sketched HF diaphragm');
        expect(text?.includes('woofers')).toBe(enabled);
      }
    });

    it('is not offered while an imported model is shown', () => {
      withWoofer();
      workspaceModeStore.setImportedInput('file');
      workspaceModeStore.setMode('cad');
      useImportedModelStore.setState({ input: 'file', prepared: { ingest_id: 'B' } as never });
      importedMeshStore.setFile({ ingestId: 'B' } as never);
      const { offered, notes } = menu();
      expect(offered).toBe(false);
      expect(notes.some(note => note.includes(OMITS))).toBe(false);
    });

    it('does not warn about a horn-only assembly, whose exports leave nothing out', () => {
      useDesignStore.getState().commitEmbedded({ assembly: emptyAssembly() }, 'step');
      const { offered, notes } = menu();
      expect(offered).toBe(true);
      expect(notes.some(note => note.includes(OMITS))).toBe(false);
    });

    it('says what the file is before and after, and asks the assembly route', async () => {
      withWoofer();
      const details: string[] = [];
      const titles: string[] = [];
      provideExportDestinationPrompt(async request => {
        titles.push(request.title); details.push(request.detail ?? '');
        return { token: 'destination-handle', directory: '/chosen' };
      });
      const bodies: string[] = [];
      vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input);
        requested.push(path);
        if (path === '/api/export/assembly-stl') {
          bodies.push(String(init?.body));
          const response = new Response('stl', { status: 200, headers: { 'X-Export-Warning': 'Experimental assembly mesh STL: not for fabrication.' } });
          return Object.assign(response, { blob: async () => new Blob(['stl'], { type: 'application/sla' }) });
        }
        if (path === '/api/workspace/write-export') {
          return new Response(JSON.stringify({ directory: 'C:/Output/horn', files: ['horn_assembly.stl'] }),
            { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response('not found', { status: 404 });
      });
      const item = itemNamed(LABEL);
      for (const words of ['solver resolution', 'diaphragms included', 'no mechanical mounting holes', 'not for fabrication']) {
        expect(item.title).toContain(words);
      }
      await act(async () => { item.click(); });
      expect(titles).toEqual(['Export assembly mesh STL']);
      expect(details[0]).toContain('_assembly.stl');
      expect(details[0]).toContain('not for fabrication');
      // Its own route; the ordinary STL is not asked for.
      expect(requested.filter(path => path.startsWith('/api/export/'))).toEqual(['/api/export/assembly-stl']);
      expect(JSON.parse(bodies[0]).design.assembly.woofers).toHaveLength(1);
      const status = container.querySelector('[role="status"]')?.textContent ?? '';
      expect(status).toContain('Exported assembly mesh STL from revision');
      expect(status).toContain('to C:/Output/horn. Warning: Experimental assembly mesh STL: not for fabrication.');
    });

    it('writes nothing when the destination is cancelled', async () => {
      withWoofer();
      provideExportDestinationPrompt(async () => null);
      const item = itemNamed(LABEL);
      await act(async () => { item.click(); });
      expect(requested.filter(path => path.startsWith('/api/export/'))).toEqual([]);
      expect(container.querySelector('[role="status"]')?.textContent).toBe('Export cancelled. No files were written.');
    });
  });

  it('asks where a STEP export goes, and writes nothing when that is cancelled', async () => {
    const asked: string[] = [];
    provideExportDestinationPrompt(async (request) => { asked.push(request.title); return null; });
    const item = itemNamed('STEP solid');

    await act(async () => { item.click(); });

    expect(asked).toEqual(['Export STEP']);
    // Not even the geometry request: cancelling costs nothing, and the build
    // is not started for a file that is not going anywhere.
    expect(requested.filter((path) => path.startsWith('/api/export/'))).toEqual([]);
    expect(requested).not.toContain('/api/workspace/write-export');
    expect(container.querySelector('[role="status"]')?.textContent)
      .toBe('Export cancelled. No files were written.');
  });

  it('sends the chosen destination with the geometry it writes', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/workspace/write-export') {
        return new Response(JSON.stringify({
          directory: '/exports',
          files: ['/exports/horn.step'],
          replaced: ['/exports/horn.step'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      // jsdom's Response.blob() does not return a Blob this FormData accepts.
      return Object.assign(new Response('ISO-10303-21;', { status: 200 }), {
        blob: async () => new Blob(['ISO-10303-21;'], { type: 'model/step' }),
      });
    });
    const item = itemNamed('STEP solid');

    await act(async () => { item.click(); });

    const write = vi.mocked(fetch).mock.calls
      .find(([url]) => String(url) === '/api/workspace/write-export')!;
    const form = write[1]?.body as FormData;
    expect(form.get('destination')).toBe('destination-handle');
    // The chosen folder receives the file, not a design-named folder under it.
    expect(form.get('subdirectory')).toBe('');
    // Replacing a file in a folder that is the user's own is worth saying.
    expect(container.querySelector('[role="status"]')?.textContent)
      .toContain('Replaced 1 existing file.');
  });

  it('writes nothing when the chosen folder already holds those files and nothing can ask', async () => {
    // No dialog is mounted here, so the replace question answers "no" -- which
    // is the point: an unanswerable question must not become an overwrite of
    // files WG never wrote.
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/workspace/write-export') {
        return new Response(JSON.stringify({
          code: 'export_collision',
          detail: '1 file(s) would be replaced',
          directory: '/chosen',
          paths: ['/chosen/horn.step'],
        }), { status: 409, headers: { 'Content-Type': 'application/json' } });
      }
      return Object.assign(new Response('ISO-10303-21;', { status: 200 }), {
        blob: async () => new Blob(['ISO-10303-21;'], { type: 'model/step' }),
      });
    });
    const item = itemNamed('STEP solid');

    await act(async () => { item.click(); });

    // One attempt, refused: no second request repeating it as an overwrite.
    expect(requested.filter((path) => path === '/api/workspace/write-export')).toHaveLength(1);
    expect(container.querySelector('[role="status"]')?.textContent)
      .toBe('Export cancelled. No files were written.');
  });

  it('asks once for the profile pair, and replaces both on one answer', async () => {
    // The interaction the singleton dialog made possible to get wrong: two
    // files, one user action. Written as two requests, the second replacement
    // question was auto-declined because the first still held the dialog, so
    // half the export landed while the message claimed all of it had.
    const writes: FormData[] = [];
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/workspace/export-destination') {
        return new Response(JSON.stringify({
          path: '/chosen', token: 'handle-1', remembered: true, selected: false,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (path === '/api/workspace/write-export') {
        const body = init?.body as FormData;
        writes.push(body);
        if (String(body.get('existing')) === 'confirm') {
          return new Response(JSON.stringify({
            code: 'export_collision',
            detail: '2 file(s) would be replaced',
            directory: '/chosen',
            paths: ['/chosen/untitled_profiles.csv', '/chosen/untitled_slices.csv'],
          }), { status: 409, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          directory: '/chosen',
          files: ['/chosen/untitled_profiles.csv', '/chosen/untitled_slices.csv'],
          replaced: ['/chosen/untitled_profiles.csv', '/chosen/untitled_slices.csv'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return Object.assign(new Response('x,y\n0,1\n', { status: 200 }), {
        blob: async () => new Blob(['x,y\n0,1\n'], { type: 'text/csv' }),
      });
    });
    // The real dialog, not the stub: this test is about the singleton.
    act(() => root.render(<><DesignFileMenu/><ExportDestinationDialog/></>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const exportItem = [...container.querySelectorAll<HTMLButtonElement>('.design-menu-item')]
      .find((item) => item.querySelector('span')?.textContent === 'Export')!;
    act(() => exportItem.click());
    const profiles = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((item) => item.textContent?.startsWith('Profiles CSV'))!;

    await act(async () => { profiles.click(); });
    const dialogButton = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('.export-dialog button')]
      .find((button) => button.textContent?.trim() === label)!;
    await act(async () => { dialogButton('Export here').click(); });

    // One question about both names, not one dialog per file.
    expect([...document.querySelectorAll('.export-replace-list li')].map((item) => item.textContent))
      .toEqual(['untitled_profiles.csv', 'untitled_slices.csv']);
    await act(async () => { dialogButton('Replace').click(); });

    // Two builds, then exactly two writes: the refused `confirm` and its
    // answered `overwrite`, each carrying both members.
    expect(requested.filter((path) => path.startsWith('/api/export/profiles'))).toHaveLength(2);
    expect(writes.map((body) => String(body.get('existing')))).toEqual(['confirm', 'overwrite']);
    writes.forEach((body) => {
      expect(body.getAll('relative_path').map(String))
        .toEqual(['untitled_profiles.csv', 'untitled_slices.csv']);
      expect(String(body.get('destination'))).toBe('handle-1');
    });
    expect(container.querySelector('[role="status"]')?.textContent)
      .toMatch(/^Exported profiles and slices CSV from revision \d+ to \/chosen$/);
  });

  it('leaves both profile files untouched when the replacement is declined', async () => {
    const writes: string[] = [];
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/workspace/export-destination') {
        return new Response(JSON.stringify({
          path: '/chosen', token: 'handle-1', remembered: true, selected: false,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (path === '/api/workspace/write-export') {
        writes.push(String((init?.body as FormData).get('existing')));
        return new Response(JSON.stringify({
          code: 'export_collision',
          detail: '2 file(s) would be replaced',
          directory: '/chosen',
          paths: ['/chosen/untitled_profiles.csv', '/chosen/untitled_slices.csv'],
        }), { status: 409, headers: { 'Content-Type': 'application/json' } });
      }
      return Object.assign(new Response('x,y\n0,1\n', { status: 200 }), {
        blob: async () => new Blob(['x,y\n0,1\n'], { type: 'text/csv' }),
      });
    });
    act(() => root.render(<><DesignFileMenu/><ExportDestinationDialog/></>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const exportItem = [...container.querySelectorAll<HTMLButtonElement>('.design-menu-item')]
      .find((item) => item.querySelector('span')?.textContent === 'Export')!;
    act(() => exportItem.click());
    const profiles = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((item) => item.textContent?.startsWith('Profiles CSV'))!;
    const dialogButton = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('.export-dialog button')]
      .find((button) => button.textContent?.trim() === label)!;

    await act(async () => { profiles.click(); });
    await act(async () => { dialogButton('Export here').click(); });
    await act(async () => { dialogButton('Cancel').click(); });

    // The refusal, and no retry: neither half is written, so the pair cannot
    // land half-replaced.
    expect(writes).toEqual(['confirm']);
    expect(container.querySelector('[role="status"]')?.textContent)
      .toBe('Export cancelled. No files were written.');
  });

  it('surfaces a surface-STEP sizing warning after reporting the successful write', async () => {
    // The inner-surface STEP sizes itself and can ship a grid that missed its
    // target or was never measured against one. That used to reach the log and
    // stop there; this is the whole path, from the response header the route
    // now sets to the line the user reads.
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/export/step?body=surface') {
        const response = new Response('ISO-10303-21;', {
          status: 200,
          headers: {
            'X-Export-Warning':
              'This geometry did not reach its 0.1 mm target before the refinement budget ran out.',
          },
        });
        return Object.assign(response, {
          blob: async () => new Blob(['ISO-10303-21;'], { type: 'model/step' }),
        });
      }
      if (path === '/api/workspace/write-export') {
        return new Response(JSON.stringify({
          directory: 'C:/Output/horn', files: ['horn.step'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response('not found', { status: 404 });
    });

    const item = itemNamed('STEP inner surface');
    await act(async () => { item.click(); });

    expect(container.querySelector('[role="status"]')?.textContent).toBe(
      'Exported STEP from revision 1 to C:/Output/horn. Warning: This geometry did not '
      + 'reach its 0.1 mm target before the refinement budget ran out.',
    );
  });

  it('surfaces an STL fidelity warning after reporting the successful write', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      requested.push(path);
      if (path === '/api/export/stl') {
        const response = new Response('stl', {
          status: 200,
          headers: { 'X-Export-Warning': 'fine detail was coarsened' },
        });
        return Object.assign(response, {
          blob: async () => new Blob(['stl'], { type: 'application/sla' }),
        });
      }
      if (path === '/api/workspace/write-export') {
        return new Response(JSON.stringify({
          directory: 'C:/Output/horn', files: ['horn.stl'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response('not found', { status: 404 });
    });

    const item = itemNamed('STL');
    await act(async () => { item.click(); });

    expect(container.querySelector('[role="status"]')?.textContent).toBe(
      'Exported STL from revision 1 to C:/Output/horn. Warning: fine detail was coarsened',
    );
  });

  it('sends a linked design to CAD and reports its sequence and destination', async () => {
    useDocumentStore.getState().setCadLink({
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 3,
    }, 'current');
    vi.mocked(fetch).mockImplementation(async (url: string | URL | Request) => {
      const path = String(url);
      requested.push(path);
      if (path === '/api/cad-workspace/path') {
        return new Response(JSON.stringify({ selected: true, path: '/cad-library' }));
      }
      if (path.endsWith('/fusion-status')) return fusionStatusResponse();
      return new Response(JSON.stringify({
        bundlePath: '/cad-library/wglink/tritonia_mk2.wglink', bundleId: 'wgb_1',
        exportId: 'wge_1', sequence: 7, designHash: 'sha256:d',
        geometryHash: 'sha256:g', artifactSha256: 'sha256:a', cadHandoffRequestId: 'request-1',
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    const item = itemNamed('Send to CAD');
    // Let the coordinator's first heartbeat land: Send refuses while WG
    // has never read a Fusion status, which is what `open()` has just
    // started asking for.
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await act(async () => { item.click(); });

    expect(sendRequests()).toEqual(['/api/cad-workspace/path', '/api/export/wglink']);
    expect(container.querySelector('[role="status"]')?.textContent).toContain(
      'Waiting for Fusion to open this model.',
    );
  });

  it('never lets an earlier menu message hide a send outcome from elsewhere', async () => {
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(
      JSON.stringify({ detail: 'Could not serialize this design.' }),
      { status: 422, headers: { 'Content-Type': 'application/json' } },
    ));
    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    act(() => [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.querySelector('span')?.textContent === 'Export')!.click());
    const download = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('Design file'))!;
    await act(async () => { download.click(); });
    await act(async () => { showCadSendOutcome({ tone: 'error', text: 'Fusion could not open this model.' }); });
    const line = container.querySelector<HTMLElement>('.design-menu-status')!;
    expect(line.textContent).toContain('Could not serialize this design.');
    expect(line.querySelector('[data-outcome="cad-send"]')?.textContent).toBe('Fusion could not open this model.');
    expect(line.getAttribute('role')).toBe('alert');
    await act(async () => { line.click(); });
    expect(container.querySelector('.design-menu-status')).toBeNull();
  });

  it('does not start a second CAD export on a double click', async () => {
    useDocumentStore.getState().setCadLink({
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 3,
    }, 'current');
    vi.mocked(fetch).mockImplementation(async (url: string | URL | Request) => {
      const path = String(url);
      requested.push(path);
      if (path === '/api/cad-workspace/path') {
        return new Response(JSON.stringify({ selected: true, path: '/cad-library' }));
      }
      if (path.endsWith('/fusion-status')) return fusionStatusResponse();
      return new Response(JSON.stringify({
        bundlePath: '/cad-library/wglink/tritonia_mk2.wglink', bundleId: 'wgb_1',
        exportId: 'wge_1', sequence: 7, designHash: 'sha256:d',
        geometryHash: 'sha256:g', artifactSha256: 'sha256:a',
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    const item = itemNamed('Send to CAD');
    // Let the coordinator's first heartbeat land: Send refuses while WG
    // has never read a Fusion status, which is what `open()` has just
    // started asking for.
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await act(async () => {
      item.click();
      item.click();
    });

    expect(sendRequests()).toEqual(['/api/cad-workspace/path', '/api/export/wglink']);
  });

  it('sends an unsaved design and adopts the identity the server committed', async () => {
    vi.mocked(fetch).mockImplementation(async (url: string | URL | Request) => {
      const path = String(url);
      requested.push(path);
      if (path === '/api/cad-workspace/path') {
        return new Response(JSON.stringify({ selected: true, path: '/cad-library' }));
      }
      if (path.endsWith('/fusion-status')) return fusionStatusResponse();
      return new Response(JSON.stringify({
        bundlePath: '/cad-library/wglink/tritonia_mk2.wglink', bundleId: 'wgb_1',
        exportId: 'wge_1', sequence: 1, designHash: 'sha256:d',
        geometryHash: 'sha256:g', artifactSha256: 'sha256:a',
        identity: {
          designId: 'wgd_01K00000000000000000000000',
          lineageId: 'wgl_01K00000000000000000000000',
          baseEditVersion: 1,
        },
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    const item = itemNamed('Send to CAD');
    // Let the coordinator's first heartbeat land: Send refuses while WG
    // has never read a Fusion status, which is what `open()` has just
    // started asking for.
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await act(async () => { item.click(); });

    expect(sendRequests()).toEqual(['/api/cad-workspace/path', '/api/export/wglink']);
    expect(useDocumentStore.getState().identity?.baseEditVersion).toBe(1);
    expect(useDocumentStore.getState().classification).toBe('current');
  });

  it('names the next run from a successfully opened standalone config', async () => {
    const identity = {
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 3,
      editVersion: 3,
      savedAt: '2026-08-10T10:00:00Z',
      savedDesignHash: 'sha256:0123456789abcdef',
      schema: 1,
    };
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({
      dialect: 'ath', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
      design: useDesignStore.getState().design,
      cadlink: { identity, classification: 'stale_copy', adoptionCandidate: null },
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.spyOn(jobsSocket, 'getSnapshot').mockReturnValue({
      connection: 'connected', epoch: 1, cursor: 1, error: null,
      jobs: [
        { label: '260808_horn_v14' },
        { label: 'horn_v09' },
      ],
    } as unknown as JobsSnapshot);

    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [{ name: '260701_horn_v13.cfg', text: async () => 'Length = 120' }],
    });
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });

    // One name: the opened file names the design, and the design names the
    // runs and the filename of its design file.
    expect(useDocumentStore.getState()).toMatchObject({
      designName: '260701_horn_v13', filename: '260701_horn_v13.cfg',
    });
    expect(useDocumentStore.getState()).toMatchObject({ identity: {
      designId: identity.designId,
      lineageId: identity.lineageId,
      baseEditVersion: 3,
    }, classification: 'stale_copy' });
    expect(container.querySelector('.cadlink-badge')?.textContent).toBe('stale copy');
    expect(container.querySelector('.cadlink-badge')?.getAttribute('title')).toContain('Open the current head under CAD-linked designs');
  });

  it('restores directivity controls from old ATH polar blocks on open', async () => {
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({
      dialect: 'ath', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: ['ABEC.Polars:SPL_H', 'ABEC.Polars:SPL_V'], keyCount: 0, blockCount: 2 },
      design: {
        ...useDesignStore.getState().design,
        extra_blocks: {
          'ABEC.Polars:SPL_H': { items: { MapAngleRange: '-20,100,25', Distance: '3', NormAngle: '8' }, lines: [] },
          'ABEC.Polars:SPL_V': { items: { MapAngleRange: '-20,100,25', Distance: '3', NormAngle: '8', Inclination: '270' }, lines: [] },
        },
      },
      cadlink: { identity: null, classification: 'missing', adoptionCandidate: null },
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));

    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [{ name: 'old-ath.cfg', text: async () => 'old ATH text' }],
    });
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });

    expect(useSolveOptionsStore.getState().polar).toMatchObject({
      angleStart: -20, angleEnd: 100, angleStep: 5,
      distance: 3, normAngle: 8, enabledAxes: ['horizontal', 'vertical'],
    });
  });

  it('downloads a serialized copy without changing identity', async () => {
    const original = {
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 3,
    };
    useDocumentStore.getState().setDesignName('copied-horn');
    useDocumentStore.getState().setCadLink(original, 'stale_copy');
    useDesignStore.setState({ designRevision: 3 });
    const before = {
      identity: useDocumentStore.getState().identity,
      classification: useDocumentStore.getState().classification,
    };
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({
      text: 'serialized copy',
      suggestedFilename: 'copied-horn.cfg',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({
      directory: 'C:/Output/copied-horn',
      files: ['copied-horn.cfg'],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);

    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    act(() => [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.querySelector('span')?.textContent === 'Export')!.click());
    const download = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('Design file'))!;
    await act(async () => { download.click(); });

    const request = vi.mocked(fetch).mock.calls[0];
    expect(String(request[0])).toBe('/api/design/serialize');
    expect(JSON.parse(String(request[1]?.body))).not.toHaveProperty('identity');
    expect(useDocumentStore.getState()).toMatchObject(before);
    // The copy is written into the output folder, never handed to the browser:
    // an `<a download>` reaches nobody in the desktop WebView2 window, which is
    // how a successful export could look like one that never happened.
    const write = vi.mocked(fetch).mock.calls[1];
    expect(String(write[0])).toBe('/api/workspace/write-export');
    const form = write[1]?.body as FormData;
    // The folder the user chose receives the file itself: no design-named
    // subdirectory is invented inside it, and the handle is what names it.
    expect(form.get('subdirectory')).toBe('');
    expect(form.get('destination')).toBe('destination-handle');
    expect(form.get('relative_path')).toBe('copied-horn.cfg');
    expect(await (form.get('file') as File).text()).toBe('serialized copy');
    expect(click).not.toHaveBeenCalled();
    expect(container.querySelector('[role="status"]')?.textContent)
      .toBe('Exported a copy as copied-horn.cfg to C:/Output/copied-horn');
  });

  // Not "Save": the copy deliberately leaves the saved baseline alone (see
  // above), and not "Download" either -- it is written into the output folder,
  // and the desktop window has no download for it to mean.
  it('labels serialization as Design file, never Save', () => {
    const labels = open().map((item) => item.querySelector('span')?.textContent ?? '');

    expect(labels).toContain('Design file');
    expect(labels).not.toContain('Save');
  });

  // WG has no Save, so the file chip has no unsaved state to mark: whether a
  // design would be lost is asked when something is about to replace it.
  it('shows no unsaved indicator after an edit or a rename', () => {
    act(() => root.render(<DesignFileMenu/>));
    act(() => useDesignStore.getState().updateField('R', 321));
    act(() => useDocumentStore.getState().setDesignName('renamed horn'));

    expect(container.querySelector('button.file-chip')?.textContent).toBe('File⌄');
    expect(container.querySelector('.document-name')?.textContent).toBe('renamed horn.cfg');
    expect(container.querySelector('.unsaved-dot')).toBeNull();
    expect(container.querySelector('[aria-label="Unsaved changes"]')).toBeNull();
  });

  it('renames the design from its name in the top bar: Enter or leaving commits, Escape cancels', () => {
    act(() => useDocumentStore.getState().setDesignName('horn'));
    act(() => root.render(<><DesignFileMenu/><RunNameField/></>));
    const startRename = () => {
      act(() => container.querySelector<HTMLButtonElement>('.document-name-edit')!.click());
      const input = container.querySelector<HTMLInputElement>('[aria-label="Rename design"]')!;
      expect(document.activeElement).toBe(input);
      expect(input.value).toBe(useDocumentStore.getState().designName);
      return input;
    };
    const type = (input: HTMLInputElement, value: string) => act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
      input.dispatchEvent(new InputEvent('input', { bubbles: true }));
    });
    const key = (input: HTMLInputElement, name: string) => act(() => {
      input.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true }));
    });

    let input = startRename();
    type(input, 'horn 2');
    key(input, 'Escape');
    expect(useDocumentStore.getState().designName).toBe('horn');
    expect(container.querySelector('[aria-label="Rename design"]')).toBeNull();

    input = startRename();
    type(input, 'horn 2');
    key(input, 'Enter');
    // One name: the file, the Geometry field and the next run all follow.
    expect(useDocumentStore.getState()).toMatchObject({ designName: 'horn 2', filename: 'horn_2.cfg' });
    expect(container.querySelector('.document-name')?.textContent).toBe('horn 2.cfg');
    expect(container.querySelector<HTMLInputElement>('[aria-label="Design name"]')?.value).toBe('horn 2');

    input = startRename();
    type(input, 'horn 3');
    act(() => input.blur());
    expect(useDocumentStore.getState().designName).toBe('horn 3');
    // The file it writes is named in the tooltip, as the file system spells it.
    expect(container.querySelector<HTMLButtonElement>('.document-name-edit')?.title).toContain('Design file horn_3.cfg');
  });

  it('opens the current registry head from the CAD-linked design picker', async () => {
    const identity = {
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 7,
      editVersion: 7,
      savedAt: '2026-08-20T12:00:00Z',
      savedDesignHash: 'sha256:0123456789abcdef',
      schema: 1,
    };
    vi.mocked(fetch).mockImplementation(async (url: string | URL | Request) => {
      const path = String(url);
      if (path === '/api/cadlink/designs') return new Response(JSON.stringify({ items: [{
        designId: identity.designId, lineageId: identity.lineageId, editVersion: 7,
        designHash: 'sha256:full', filename: 'registry-head.cfg',
        branchedFromDesignId: null, branchedFromEditVersion: null,
        exportCount: 3, lastExportedAt: '2026-08-20T11:00:00Z',
        createdAt: '2026-08-19T10:00:00Z', updatedAt: '2026-08-20T12:00:00Z',
      }, {
        designId: 'wgd_01K000000000000000ABCDEF', lineageId: 'wgl_other', editVersion: 2,
        designHash: 'sha256:other', filename: 'registry-head.cfg',
        branchedFromDesignId: null, branchedFromEditVersion: null,
        exportCount: 1, lastExportedAt: '2026-08-18T11:00:00Z',
        createdAt: '2026-08-18T10:00:00Z', updatedAt: '2026-08-18T12:00:00Z',
      }] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === `/api/cadlink/designs/${identity.designId}`) return new Response(JSON.stringify({
        designId: identity.designId, lineageId: identity.lineageId, editVersion: 7,
        filename: 'registry-head.cfg', updatedAt: '2026-08-20T12:00:00Z', text: 'registry snapshot',
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/api/design/open') return new Response(JSON.stringify({
        dialect: 'ath', migrationsApplied: [],
        passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
        design: useDesignStore.getState().design,
        cadlink: { identity, classification: 'current', adoptionCandidate: null },
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      throw new Error(`Unexpected request ${path}`);
    });
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const picker = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('CAD-linked designs'))!;
    await act(async () => { picker.click(); await Promise.resolve(); });
    const project = [...container.querySelectorAll<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')][0];
    expect(project.textContent).toContain('registry-head.cfg');
    expect(project.textContent).toContain('v7 · 3 exports');
    expect(project.textContent).toContain('ID …000000');
    expect([...container.querySelectorAll<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')][1].textContent)
      .toContain('ID …ABCDEF');

    await act(async () => { project.click(); await Promise.resolve(); await Promise.resolve(); });

    expect(useDocumentStore.getState()).toMatchObject({
      designName: 'registry-head',
      identity: {
        designId: identity.designId,
        lineageId: identity.lineageId,
        baseEditVersion: 7,
      },
      classification: 'current',
    });
    expect(container.querySelector('[role="status"]')?.textContent)
      .toContain('Opened CAD-linked design registry-head.cfg');
  });

  it('reports serialization failure without downloading or changing identity', async () => {
    useDocumentStore.getState().setDesignName('keep-unsaved');
    useDocumentStore.getState().setCadLink({
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 4,
    }, 'current');
    useDesignStore.setState({ designRevision: 5 });
    const before = useDocumentStore.getState();
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(
      JSON.stringify({ detail: 'Could not serialize this design.' }),
      { status: 422, headers: { 'Content-Type': 'application/json' } },
    ));
    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    act(() => [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.querySelector('span')?.textContent === 'Export')!.click());
    const download = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('Design file'))!;
    await act(async () => { download.click(); });

    expect(String(vi.mocked(fetch).mock.calls[0][0])).toBe('/api/design/serialize');
    expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(useDocumentStore.getState()).toMatchObject({
      identity: before.identity,
      classification: before.classification,
    });
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Could not serialize this design.');
  });

  it('offers hash-based identity re-adoption without blocking open', async () => {
    const candidate = {
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 6,
      filename: 'registered.cfg',
    };
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({
      dialect: 'mwg', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
      design: useDesignStore.getState().design,
      cadlink: { identity: null, classification: 'missing', adoptionCandidate: candidate },
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));

    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [{ name: 'untagged.cfg', text: async () => 'Length = 120' }],
    });
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });

    expect(useDocumentStore.getState()).toMatchObject({ identity: null, classification: 'missing' });
    const adopt = container.querySelector<HTMLButtonElement>('[role="status"] button')!;
    expect(adopt.textContent).toBe('Re-adopt CAD link');
    act(() => adopt.click());
    expect(useDocumentStore.getState()).toMatchObject({ identity: {
      designId: candidate.designId,
      lineageId: candidate.lineageId,
      baseEditVersion: candidate.baseEditVersion,
    }, classification: 'current' });
  });

  it('does not rename the design when opening a config fails', async () => {
    useDocumentStore.getState().setDesignName('keep-me');
    vi.mocked(fetch).mockImplementationOnce(async () => new Response(
      JSON.stringify({ detail: 'invalid config' }),
      { status: 422, headers: { 'Content-Type': 'application/json' } },
    ));

    act(() => root.render(<DesignFileMenu/>));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [{ name: 'should_not_replace_v99.cfg', text: async () => 'invalid' }],
    });
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });

    expect(useDocumentStore.getState()).toMatchObject({
      designName: 'keep-me', filename: 'keep-me.cfg',
    });
  });

  it('starts New without carrying the previous file identity', async () => {
    useDocumentStore.getState().setDesignName('old');
    // Answered yes should New ask; a rename alone is not a loss, so it need not.
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    useDocumentStore.getState().setCadLink({
      designId: 'wgd_01K00000000000000000000000',
      lineageId: 'wgl_01K00000000000000000000000',
      baseEditVersion: 5,
    }, 'current');
    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const create = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('New'))!;
    await act(async () => {
      create.click();
      await new Promise((settle) => setTimeout(settle, 0));
    });
    // A new design is untitled. This used to assert the filename came back as
    // a specific .cfg, which is the bug written down: New produced a document
    // named after someone's test fixture, and the tab, the file chip and the
    // viewport title all repeated it.
    expect(useDocumentStore.getState()).toMatchObject({
      designName: '', filename: '', identity: null, classification: null,
    });
  });
});

/**
 * WG has no Save, so "does this differ from its file?" is the wrong question
 * before a replacement. What matters is whether the design on screen exists
 * anywhere else: as the design it was opened as, or as a stored run.
 */
describe('replacing the design on screen', () => {
  const OPENED_R = 150;

  function openRoutes(extra: (path: string) => Response | null = () => null) {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      requested.push(path);
      const answered = extra(path);
      if (answered) return answered;
      if (path === '/api/design/open') {
        return new Response(JSON.stringify(openedResponse(OPENED_R)), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response('not found', { status: 404 });
    });
  }

  async function openLocalDesign(name = 'horn.cfg') {
    await chooseLocalDesign({ name, text: async () => `R = ${OPENED_R}` });
    expect(useDesignStore.getState().design.R).toBe(OPENED_R);
  }

  async function chooseMenuItem(label: string) {
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const itemNamedHere = (name: string) => [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.querySelector('span')?.textContent === name);
    if (!itemNamedHere(label)) act(() => itemNamedHere('Export')!.click());
    const item = itemNamedHere(label)!;
    await act(async () => {
      item.click();
      await new Promise((settle) => setTimeout(settle, 0));
    });
  }

  function storedRun(design: DesignDocument, options: Record<string, unknown>) {
    const polar = options.polar_config as Record<string, unknown>;
    return {
      id: 'job-kept', run_number: 7, label: 'kept', status: 'complete', config_summary: {},
      script_snapshot: { version: 1, design: toSolveDesign(design) },
      // What the jobs list sends back: the options as submitted, with the
      // server's own defaults filled in.
      solve_options: {
        frequency_range: null, num_frequencies: null, frequencies_hz: null, stage_delay_ms: 30,
        ...options,
        polar_config: { spherical_theta_count: 37, spherical_phi_count: 72, ...polar },
      },
      design_availability: { reopenable: true, source: 'v2-snapshot', reason_code: 'ok', reason: null, note: null },
    };
  }

  it('does not ask before New when an edit was undone back to the opened design', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 321));
    act(() => useDesignStore.getState().undo());
    expect(useDesignStore.getState().design.R).toBe(OPENED_R);

    await chooseMenuItem('New design');

    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('');
    expect(useDesignStore.getState().design.R).toBe(140);
  });

  it('does not bring the previous design back when New is undone', async () => {
    openRoutes();
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    expect(useDesignStore.getState().design.R).toBe(OPENED_R);

    await chooseMenuItem('New design');
    expect(useDesignStore.getState().design.R).toBe(140);
    act(() => useDesignStore.getState().undo());

    // New starts a document; the one it replaced is not an undo step inside it.
    expect(useDesignStore.getState().design.R).toBe(140);
  });

  it('does not ask before opening another file when an edit was undone back to the opened design', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 321));
    act(() => useDesignStore.getState().undo());

    await chooseLocalDesign({ name: 'other.cfg', text: async () => 'R = 150' });

    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('other');
  });

  it('does not ask before New when a value was dragged away and back', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 999));
    act(() => useDesignStore.getState().updateField('R', OPENED_R));

    await chooseMenuItem('New design');

    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('');
  });

  it('does not ask before New when the design on screen is a stored run', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => useDesignStore.getState().updateField('R', 321));
    const options = JSON.parse(JSON.stringify(useSolveOptionsStore.getState().options())) as Record<string, unknown>;
    vi.spyOn(jobsSocket, 'getSnapshot').mockReturnValue({
      connection: 'connected', epoch: 1, cursor: 1, error: null,
      jobs: [storedRun(useDesignStore.getState().design, options)],
    } as unknown as JobsSnapshot);
    act(() => root.render(<DesignFileMenu/>));

    await chooseMenuItem('New design');

    expect(confirm).not.toHaveBeenCalled();
    expect(useDesignStore.getState().design.R).toBe(140);
  });

  it('does not ask before New when only the name changed', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDocumentStore.getState().setDesignName('Renamed horn'));

    await chooseMenuItem('New design');

    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('');
  });

  it('asks before New over an edit that exists nowhere else, and keeps it when declined', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 321));

    await chooseMenuItem('New design');

    expect(confirm).toHaveBeenCalledTimes(1);
    const message = String(confirm.mock.calls[0][0]);
    // There is no Save to point at: the ways to keep it are to solve it or
    // to export its design file.
    expect(message).not.toMatch(/save/i);
    expect(message).toMatch(/solve/i);
    expect(message).toMatch(/export its design file/i);
    expect(useDesignStore.getState().design.R).toBe(321);
    expect(useDocumentStore.getState().designName).toBe('horn');
  });

  it('does not ask before New once the design was exported as a copy, and asks again after an edit', async () => {
    openRoutes((path) => {
      const body = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/api/design/serialize') return body({ text: 'serialized copy', suggestedFilename: 'horn.cfg' });
      if (path === '/api/workspace/write-export') return body({ directory: '/chosen', files: ['horn.cfg'] });
      return null;
    });
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 321));

    // Exporting is one of the two things the question tells the user to do.
    await chooseMenuItem('Design file');
    expect(container.querySelector('[role="status"]')?.textContent).toContain('Exported a copy as horn.cfg');
    await chooseMenuItem('New design');
    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('');

    // A new edit is not in that file.
    act(() => useDesignStore.getState().updateField('R', 322));
    await chooseMenuItem('New design');
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(useDesignStore.getState().design.R).toBe(322);
  });

  it('asks, without throwing, before New over a half-typed directivity setting', async () => {
    openRoutes();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useSolveOptionsStore.setState((state) => ({ polar: { ...state.polar, angleStep: 0 } })));

    await chooseMenuItem('New design');

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(useDocumentStore.getState().designName).toBe('horn');
  });

  it('opens a CAD-linked design without asking when an edit was undone back to the opened design', async () => {
    const designId = 'wgd_01K00000000000000000000000';
    const linked = (path: string): Response | null => {
      const body = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/api/cadlink/designs') return body({ items: [{
        designId, lineageId: 'wgl_01K00000000000000000000000', editVersion: 2,
        designHash: 'sha256:full', filename: 'linked.cfg',
        branchedFromDesignId: null, branchedFromEditVersion: null,
        exportCount: 1, lastExportedAt: '2026-08-20T11:00:00Z',
        createdAt: '2026-08-19T10:00:00Z', updatedAt: '2026-08-20T12:00:00Z',
      }] });
      if (path === `/api/cadlink/designs/${designId}`) return body({
        designId, lineageId: 'wgl_01K00000000000000000000000', editVersion: 2,
        filename: 'linked.cfg', updatedAt: '2026-08-20T12:00:00Z', text: 'registry snapshot',
      });
      return null;
    };
    openRoutes(linked);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    await openLocalDesign();
    act(() => useDesignStore.getState().updateField('R', 321));
    act(() => useDesignStore.getState().undo());

    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const picker = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('CAD-linked designs'))!;
    await act(async () => { picker.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const project = container.querySelector<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')!;
    await act(async () => { project.click(); await new Promise((settle) => setTimeout(settle, 0)); });

    expect(confirm).not.toHaveBeenCalled();
    expect(useDocumentStore.getState().designName).toBe('linked');
  });

  it('asks once when New is clicked twice while the first click is still deciding', async () => {
    openRoutes();
    act(() => useDesignStore.getState().updateField('R', 321));
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const create = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.querySelector('span')?.textContent === 'New design')!;

    await act(async () => {
      create.click();
      create.click();
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(useDesignStore.getState().design.R).toBe(321);
  });
});

/**
 * Opening a CAD-linked design takes two round trips, and the design it was
 * decided against can change during either. The open is refused at the last
 * instant if anything newer happened; what the user did in the meantime stays.
 */
describe('a CAD-linked open overtaken while it loads', () => {
  const designId = 'wgd_01K00000000000000000000000';
  const lineageId = 'wgl_01K00000000000000000000000';

  function body(value: unknown): Response {
    return new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }

  function deferredResponse() {
    let resolve!: (value: Response) => void;
    const promise = new Promise<Response>((settle) => { resolve = settle; });
    return { promise, resolve };
  }

  /** The registry copy as the server parses it: its own geometry, and a
   * solve block that states the symmetry it was sent with. */
  function openedLinked() {
    const design = useDesignStore.getState().design;
    return {
      dialect: 'ath', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
      design: {
        ...design,
        R: 160,
        extra_blocks: withWgSolveBlock(design.extra_blocks, { ...wgSolveSettingsFromStore(), symmetry: 'full' }),
      },
      cadlink: { identity: { designId, lineageId, baseEditVersion: 2 }, classification: 'current', adoptionCandidate: null },
    };
  }

  function linkedRoutes(open: () => Response | Promise<Response>) {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === '/api/cadlink/designs') return body({ items: [{
        designId, lineageId, editVersion: 2, designHash: 'sha256:full', filename: 'linked.cfg',
        branchedFromDesignId: null, branchedFromEditVersion: null,
        exportCount: 1, lastExportedAt: '2026-08-20T11:00:00Z',
        createdAt: '2026-08-19T10:00:00Z', updatedAt: '2026-08-20T12:00:00Z',
      }] });
      if (path === `/api/cadlink/designs/${designId}`) return body({
        designId, lineageId, editVersion: 2, filename: 'linked.cfg',
        updatedAt: '2026-08-20T12:00:00Z', text: 'registry snapshot',
      });
      if (path === '/api/design/open') return open();
      return new Response('not found', { status: 404 });
    });
  }

  async function showLinkedDesigns(): Promise<HTMLButtonElement> {
    act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const picker = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('CAD-linked designs'))!;
    await act(async () => { picker.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    return container.querySelector<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')!;
  }

  it('keeps a solve-setting edit made while a CAD-linked design loads, and says the open was overtaken', async () => {
    const pending = deferredResponse();
    linkedRoutes(() => pending.promise);
    act(() => root.render(<DesignFileMenu/>));
    const project = await showLinkedDesigns();
    await act(async () => { project.click(); await new Promise((settle) => setTimeout(settle, 0)); });

    act(() => useSolveOptionsStore.setState({ symmetry: 'quarter' }));
    await act(async () => {
      pending.resolve(body(openedLinked()));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(useSolveOptionsStore.getState().symmetry).toBe('quarter');
    expect(useDocumentStore.getState().identity).toBeNull();
    expect(useDesignStore.getState().design.R).not.toBe(160);
    const status = container.querySelector('[role="status"]')?.textContent ?? '';
    expect(status).toContain('linked.cfg');
    expect(status).toContain('changed while linked.cfg was loading');
    expect(status).not.toMatch(/save/i);
  });

  it('asks once when a CAD-linked design is clicked twice while the first click is still deciding', async () => {
    linkedRoutes(() => body(openedLinked()));
    act(() => useDesignStore.getState().updateField('R', 321));
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => root.render(<DesignFileMenu/>));
    const project = await showLinkedDesigns();

    await act(async () => {
      project.click();
      project.click();
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(useDesignStore.getState().design.R).toBe(321);
  });

  function respondToDesignOpen(r: number) {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => (
      String(input) === '/api/design/open' ? body(openedResponse(r)) : new Response('not found', { status: 404 })
    ));
  }

  /** A file whose own read -- not the server round trip -- is the slow part:
   * the realistic case a large or remote file produces, and the one the
   * plain `.cfg` Open used to leave unticketed. */
  function slowLocalFile(name: string) {
    let resolveText!: (value: string) => void;
    const text = new Promise<string>((resolve) => { resolveText = resolve; });
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', { configurable: true, value: [{ name, text: () => text }] });
    act(() => input.dispatchEvent(new Event('change', { bubbles: true })));
    return resolveText;
  }

  it('does not let a slow local file replace a design another open already put on screen, and says so', async () => {
    respondToDesignOpen(777);
    act(() => root.render(<DesignFileMenu/>));
    const resolveText = slowLocalFile('slow.cfg');
    await Promise.resolve();

    // Another open -- a CAD Link project switch, elsewhere in the shell --
    // takes its own ticket and applies while this file is still being read,
    // exactly as `CadProjectPanel`'s own open flow does.
    act(() => {
      takeDesignOpenTicket();
      applyOpenedDocument(openedResponse(160), 'linked.cfg');
    });
    expect(useDesignStore.getState().design.R).toBe(160);

    await act(async () => {
      resolveText('R = 777');
      // The file's own decision also reads the run list and posts to
      // `/api/design/open`, neither of which this synchronous stub settles
      // in one microtask.
      await new Promise((settle) => setTimeout(settle, 0));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(useDesignStore.getState().design.R).toBe(160);
    const status = container.querySelector('[role="status"]')?.textContent ?? '';
    expect(status).toContain('slow.cfg');
    expect(status).toContain('another design');
  });

  it('keeps a solve-setting edit made while a slow local file is being read, and says the open was overtaken', async () => {
    respondToDesignOpen(777);
    act(() => root.render(<DesignFileMenu/>));
    const resolveText = slowLocalFile('slow.cfg');
    await Promise.resolve();

    act(() => useSolveOptionsStore.setState({ symmetry: 'quarter' }));

    await act(async () => {
      resolveText('R = 777');
      await new Promise((settle) => setTimeout(settle, 0));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(useSolveOptionsStore.getState().symmetry).toBe('quarter');
    expect(useDesignStore.getState().design.R).not.toBe(777);
    const status = container.querySelector('[role="status"]')?.textContent ?? '';
    expect(status).toContain('slow.cfg');
    expect(status).not.toMatch(/save/i);
  });
});


it('keeps an outbound supersession silent instead of reporting an export failure or conflict', async () => {
  open();
  const send = vi.fn(async () => { throw new OutboundSupersededError('newer design'); });
  await act(async () => { cadWorkspace.setState({ sendWgToFusion: send }); });
  const button = [...container.querySelectorAll<HTMLButtonElement>('.design-menu-item')]
    .find((item) => item.textContent?.includes('Send to CAD'))!;
  await act(async () => { button.click(); });
  expect(send).toHaveBeenCalledOnce();
  expect(container.textContent).not.toContain('newer design');
  expect(container.textContent).not.toContain('choose a direction');
});

it.each(NATIVE_FAMILIES)('disables Send to CAD with the reason for %s', (family) => {
  act(() => useDesignStore.getState().setFamily(family));
  const item = itemNamed('Send to CAD');
  expect(item.disabled).toBe(true);
  expect(item.title).toContain('Export STEP or STL');
});


it('guards the replay size before reading and captures its generation before file.text', async () => {
  act(() => root.render(<DesignFileMenu/>));
  const input = container.querySelector<HTMLInputElement>('[aria-label="Open solve setup file"]')!;
  const oversized = new File(['{}'], 'large.wgreplay');
  Object.defineProperty(oversized, 'size', { value: 64 * 1024 * 1024 + 1 });
  const readLarge = vi.spyOn(oversized, 'text');
  Object.defineProperty(input, 'files', { configurable: true, value: [oversized] });
  await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });
  expect(readLarge).not.toHaveBeenCalled();
  expect(container.textContent).toContain('64 MiB');
  const file = new File(['{}'], 'late.wgreplay');
  let finishRead!: (text: string) => void;
  vi.spyOn(file, 'text').mockReturnValue(new Promise(resolve => { finishRead = resolve; }));
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  act(() => { input.dispatchEvent(new Event('change', { bubbles: true })); });
  const generation = importedMeshStore.beginIntent();
  // A second input event while busy must not mint a new viewport intent.
  act(() => { input.dispatchEvent(new Event('change', { bubbles: true })); });
  expect(importedMeshStore.isCurrentGeneration(generation)).toBe(true);
  await act(async () => { finishRead('{}'); });
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => url === '/api/mesh-replay')).toHaveLength(0);
});


it.each(['parametric', 'cad'] as const)('offers Import mesh only inside the File menu in %s mode', (mode) => {
  workspaceModeStore.setMode(mode);
  const host = document.createElement('div'); const root = createRoot(host);
  act(() => root.render(<DesignFileMenu/>));
  // The closed menu leaves the menu button in the top bar, and a parametric
  // design's name, which renames it.
  expect([...host.querySelectorAll('button')].map(button => button.textContent))
    .toEqual(mode === 'parametric' ? ['File⌄', 'Untitled'] : ['File⌄']);
  const picker = vi.spyOn(host.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]')!, 'click').mockImplementation(() => undefined);
  act(() => host.querySelector<HTMLButtonElement>('button.file-chip')!.click());
  const item = [...host.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(button => button.textContent === 'Import mesh…msh')!;
  act(() => item.click());
  expect(picker).toHaveBeenCalledTimes(1);
  expect(host.querySelector('[role="menu"]')).toBeNull();
  act(() => root.unmount());
  workspaceModeStore.setMode('parametric');
});

it('imports a mesh into Imported mesh from Parametric without touching the design', async () => {
  const design = structuredClone(useDesignStore.getState().design);
  workspaceModeStore.setMode('parametric');
  const host = document.createElement('div'); const root = createRoot(host);
  act(() => root.render(<DesignFileMenu/>));
  const input = host.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]')!;
  Object.defineProperty(input, 'files', { configurable: true, value: [{ name: 'horn.msh', size: 100, text: async () => meshFixture }] });
  await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });
  expect(workspaceModeStore.getSnapshot()).toMatchObject({ mode: 'cad', importedInput: 'file' });
  expect(useDesignStore.getState().design).toEqual(design);
  expect(host.querySelector('.document-name')?.textContent).toBe('horn.msh');
  act(() => root.unmount());
  workspaceModeStore.setMode('parametric');
});

it('groups the menu as new and open, import, export, and has no duplicate command', () => {
  act(() => root.render(<DesignFileMenu/>));
  act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
  const rows = [...container.querySelector('[role="menu"]')!.children].map(row => (
    row.className === 'design-menu-divider' ? '|' : row.querySelector('span')?.textContent));
  expect(rows).toEqual([
    'New design', 'Open…', 'CAD-linked designs', '|',
    'Import mesh…', 'Open solve setup…', '|',
    'Export', '|',
    'Move earlier runs…',
  ]);
});

it('shows Check a design file only with developer details on', async () => {
  const label = () => [...container.querySelectorAll('[role="menuitem"]')].some(item => item.textContent?.startsWith('Check a design file'));
  act(() => root.render(<DesignFileMenu/>));
  act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
  expect(label()).toBe(false);
  act(() => preferencesStore.update({ showDeveloperDetails: true }));
  expect(label()).toBe(true);
  act(() => preferencesStore.update({ showDeveloperDetails: false }));
});

it('keeps the Move earlier runs dialog open through clicks inside it', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 503 })));
  act(() => root.render(<DesignFileMenu/>));
  act(() => container.querySelector<HTMLButtonElement>('button.file-chip')!.click());
  const item = [...container.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(button => button.textContent === 'Move earlier runs…')!;
  await act(async () => { item.click(); });
  const dialog = document.querySelector('.move-runs-dialog')!;
  expect(container.querySelector('[role="menu"]')).toBeNull();
  await act(async () => { dialog.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })); });
  expect(document.querySelector('.move-runs-dialog')).not.toBeNull();
  // The server refuses an empty name, so an untitled design is named for it.
  const preview = vi.mocked(fetch).mock.calls.find(([path]) => String(path).endsWith('/preview'))!;
  expect(JSON.parse(preview[1]!.body as string).name).toBe('Untitled');
  await act(async () => { document.querySelector<HTMLButtonElement>('[aria-label="Close move tool"]')!.click(); });
});


it('clears a superseded file-read busy state without taking the newer viewport', async () => {
  workspaceModeStore.setMode('cad');
  const host = document.createElement('div'); const root = createRoot(host);
  act(() => root.render(<DesignFileMenu/>));
  let finish!: (text: string) => void;
  const reading = new Promise<string>(resolve => { finish = resolve; });
  const input = host.querySelector<HTMLInputElement>('[aria-label="Import Gmsh mesh file"]')!;
  Object.defineProperty(input, 'files', { value: [{ name: 'late.msh', size: 100, text: () => reading }] });
  act(() => input.dispatchEvent(new Event('change', { bubbles: true })));
  act(() => { importedMeshStore.showParametric(); workspaceModeStore.setMode('parametric'); });
  await act(async () => { finish(meshFixture); await reading; });
  expect(importedMeshStore.getSnapshot().showing).toBe('parametric');
  expect(host.querySelector<HTMLButtonElement>('.file-chip')?.disabled).toBe(false);
  const { useMeshImportStore } = await import('../stores/meshImport');
  expect(useMeshImportStore.getState().busy).toBe(false);
  act(() => root.unmount());
});

describe('permanent design id lifecycle in the File menu', () => {
  const uid = 'wgu_01K00000000000000000000000';

  it('adopts stamped opens and mints on unstamped opens', () => {
    applyOpenedDocument({ ...openedResponse(150), dialect: 'mwg', designUid: uid } as never, 'original.cfg');
    expect(useDocumentStore.getState().designUid).toBe(uid);
    applyOpenedDocument(openedResponse(150) as never, 'legacy.cfg');
    expect(useDocumentStore.getState().designUid).not.toBe(uid);
    expect(useDocumentStore.getState().designUid).toMatch(/^wgu_/);
  });

  it.each(['Keep with original', 'New design'])('asks again for a browser copy after choosing %s', async (answer) => {
    const { durableSettings } = await import('../stores/durableSettings');
    durableSettings.set('designFiles', null);
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url) === '/api/design/open') return Response.json({ ...openedResponse(150), designUid: uid });
      return Response.json({ items: [] });
    }));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    act(() => root.render(<DesignFileMenu/>));
    await chooseLocalDesign({ name: 'original.cfg', text: async () => 'original' });
    await chooseLocalDesign({ name: 'copy.cfg', text: async () => 'copy' });
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.textContent).toContain("This looks like a copy of original. Keep it with the original's runs, or start it as a new design?");
    await act(async () => { [...dialog.querySelectorAll('button')].find((button) => button.textContent === answer)!.click(); });
    const chosen = useDocumentStore.getState().designUid;
    expect(chosen === uid).toBe(answer === 'Keep with original');
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    await chooseLocalDesign({ name: 'copy.cfg', text: async () => 'copy' });
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    await answerSharedCopy('Cancel');
    expect(useDocumentStore.getState().designUid).toBe(chosen);
  });
});

it('uses the native picker path to distinguish same-name copies', async () => {
  const { durableSettings } = await import('../stores/durableSettings');
  durableSettings.set('designFiles', null);
  const uid = 'wgu_01K00000000000000000000000';
  let source = '/original/same.cfg';
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (String(url) === '/api/design/choose') return Response.json({ selected: true, filename: 'same.cfg', source, fileKey: source === '/original/same.cfg' ? '1:1' : '1:2', text: 'cfg' });
    if (String(url) === '/api/design/open') return Response.json({ ...openedResponse(150), designUid: uid });
    return Response.json({ items: [] });
  }));
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  act(() => root.render(<DesignFileMenu/>));
  const nativeOpen = async () => {
    const button = open().find((candidate) => candidate.textContent?.startsWith('Open…'))!;
    await act(async () => button.click());
  };
  await nativeOpen();
  source = '/copy/same.cfg';
  await nativeOpen();
  const dialog = document.querySelector('[role="dialog"]')!;
  expect(dialog.textContent).toContain('copy of same.');
  await act(async () => { [...dialog.querySelectorAll('button')].find((button) => button.textContent === 'Keep with original')!.click(); });
  await nativeOpen();
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();
  await answerSharedCopy('Cancel');
  expect(useDocumentStore.getState().designUid).toBe(uid);
});


async function nativeOpen() {
  const button = open().find((candidate) => candidate.textContent?.startsWith('Open…'))!;
  await act(async () => { button.click(); await new Promise(resolve => setTimeout(resolve, 0)); });
}

async function answerSharedCopy(answer: string) {
  const dialog = document.querySelector('[role="dialog"]')!;
  await act(async () => {
    [...dialog.querySelectorAll('button')].find(button => button.textContent === answer)!.click();
    await new Promise(resolve => setTimeout(resolve, 0));
  });
}

it('keeps New design in memory until explicit export, asks on unsaved reopen, and reopens the saved id', async () => {
  const { durableSettings } = await import('../stores/durableSettings');
  durableSettings.set('designFiles', null);
  const uid = 'wgu_01K00000000000000000000000';
  const stamp = (id: string) => `; Waveguide Generator design-id: ${id}\n`;
  let diskText = stamp(uid) + 'cfg';
  let source = '/original/design.cfg';
  let fileKey = '1:1';
  const writes: string[] = [];
  const identity = { designId: 'wgd_original', lineageId: 'wgl_original', baseEditVersion: 3 };
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    if (path === '/api/design/choose') return Response.json({
      selected: true, filename: source.split('/').pop(), source, fileKey, text: diskText,
    });
    if (path === '/api/design/open') return Response.json({
      ...openedResponse(150), designUid: /design-id: (\S+)/.exec(init!.body as string)![1],
      cadlink: diskText.includes('CadLink')
        ? { identity, classification: 'current', adoptionCandidate: null }
        : { identity: null, classification: 'missing', adoptionCandidate: null },
    });
    if (path === '/api/design/serialize') {
      const payload = JSON.parse(init!.body as string);
      expect(payload.designUid).toBe(useDocumentStore.getState().designUid);
      expect(payload).not.toHaveProperty('identity');
      return Response.json({ text: stamp(payload.designUid) + 'cfg', suggestedFilename: 'design.cfg' });
    }
    if (path === '/api/design/save') throw new Error('Opening a copy must never save it');
    if (path === '/api/workspace/write-export') {
      const files = (init!.body as FormData).getAll('file') as File[];
      diskText = await files[0].text();
      writes.push(diskText);
      fileKey = '1:3';
      return Response.json({ directory: '/copy', files: ['/copy/design.cfg'] });
    }
    return Response.json({ items: [] });
  }));
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  diskText += '\nCadLink { original identity }';
  await nativeOpen();
  expect(useDocumentStore.getState().identity).toEqual(identity);
  const geometry = structuredClone(useDesignStore.getState().design);
  source = '/copy/design.cfg'; fileKey = '1:2';
  const originalText = diskText;
  await nativeOpen();
  await answerSharedCopy('New design');
  const newUid = useDocumentStore.getState().designUid;
  expect(newUid).toMatch(/^wgu_/);
  expect(newUid).not.toBe(uid);
  expect(useDocumentStore.getState().identity).toBeNull();
  expect(useDocumentStore.getState().classification).toBe('missing');
  expect(useDesignStore.getState().design).toEqual(geometry);
  expect(diskText).toBe(originalText);
  expect(writes).toHaveLength(0);
  expect(vi.mocked(fetch).mock.calls.some(([url]) => ['/api/design/save', '/api/workspace/write-export', '/api/design/serialize'].includes(String(url)))).toBe(false);
  const observed = durableSettings.get('designFiles');
  await nativeOpen();
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();
  await answerSharedCopy('Cancel');
  expect(useDocumentStore.getState().designUid).toBe(newUid);
  expect(durableSettings.get('designFiles')).toBe(observed);
  const exportCopy = itemNamed('Design file');
  await act(async () => { exportCopy.click(); });
  expect(writes).toEqual([stamp(newUid) + 'cfg']);
  expect(diskText.match(/Waveguide Generator design-id:/g)).toHaveLength(1);
  await nativeOpen();
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(useDocumentStore.getState().designUid).toBe(newUid);
  expect(useDocumentStore.getState().identity).toBeNull();
});

it.each([404, 'unavailable', 'cancelled'])('Open uses the browser input unless the native result is a real cancel: %s', async result => {
  vi.stubGlobal('fetch', vi.fn(async () => typeof result === 'number'
    ? new Response('', { status: result })
    : Response.json({ selected: false, outcome: result })));
  act(() => root.render(<DesignFileMenu/>));
  const click = vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(() => undefined);
  await nativeOpen();
  expect(click).toHaveBeenCalledTimes(result === 'cancelled' ? 0 : 1);
});


it.each(['STL', 'STEP solid', 'STEP inner surface'])('Stop on %s ends silently and records no problem', async label => {
  activityStore.reset();
  resetClientErrorReporting();
  let signal: AbortSignal | undefined;
  const fetcher = vi.fn<typeof fetch>((url, init) => {
    if (String(url).startsWith('/api/export/')) {
      signal = init!.signal!;
      return new Promise((_resolve, reject) => signal!.addEventListener('abort', () => reject(signal!.reason), { once: true }));
    }
    return Promise.resolve(Response.json({}));
  });
  vi.stubGlobal('fetch', fetcher);
  const item = open().find(button => button.querySelector('span')?.textContent === label)!;
  await act(async () => { item.click(); });
  await vi.waitFor(() => expect(signal).toBeDefined());
  await act(async () => { activityStore.getSnapshot().find(item => item.kind === 'export')!.cancel!(); });
  expect(signal!.aborted).toBe(true);
  expect(activityStore.getSnapshot()).toEqual([]);
  expect(container.querySelector('[role="status"]')).toBeNull();
  expect(fetcher.mock.calls.some(([url]) => /client-errors|write-export/.test(String(url)))).toBe(false);
});

it.each(['STEP solid', 'STEP inner surface'])('shows stages and Stop for a long %s menu export', async label => {
  activityStore.reset();
  vi.useFakeTimers();
  let stages = ['resolve'];
  let operationId: string | null = null;
  let exportSignal: AbortSignal | undefined;
  const fetcher = vi.fn<typeof fetch>(async (url, init) => {
    if (String(url).startsWith('/api/export/step')) {
      operationId = new Headers(init?.headers).get('X-WG-Operation-Id');
      exportSignal = init!.signal!;
      return new Promise((_resolve, reject) => exportSignal!.addEventListener('abort', () => reject(exportSignal!.reason), { once: true }));
    }
    if (String(url).startsWith('/api/operation-progress/')) {
      expect(String(url)).toBe(`/api/operation-progress/${operationId}`);
      return Response.json({ stages, total: 4 });
    }
    return Response.json({});
  });
  vi.stubGlobal('fetch', fetcher);
  try {
    const item = open().find(button => button.querySelector('span')?.textContent === label)!;
    act(() => root.render(<><CadWorkspaceOwners/><DesignFileMenu/><ActivityStatus/></>));
    await act(async () => { item.click(); });
    expect(operationId).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_100); });
    const bar = () => container.querySelector('[role="progressbar"]');
    expect(bar()?.getAttribute('aria-label')).toBe('Exporting STEP · Building geometry');
    expect(bar()?.getAttribute('aria-valuenow')).toBe('25');
    stages = ['resolve', 'mesh'];
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    expect(bar()?.getAttribute('aria-valuenow')).toBe('50');
    expect(container.textContent).toContain('Exporting STEP · Checking geometry');
    const stop = [...container.querySelectorAll('button')].find(button => button.textContent === 'Stop');
    expect(stop).toBeDefined();
    await act(async () => { stop!.click(); });
    expect(exportSignal!.aborted).toBe(true);
    expect(bar()).toBeNull();
    expect(fetcher.mock.calls.some(([url]) => /write-export|client-errors/.test(String(url)))).toBe(false);
  } finally { vi.useRealTimers(); activityStore.reset(); }
});

it('shows the LOOKUP outcome before collapsed measurement and limit details', () => {
  act(() => useDesignStore.setState({ loadNotice: 'Close to the original — the inside changes by at most 0.013 mm\nThe rear edge moves by 1.3 mm.\n\nH: 0.013 mm.\nThe wall conversion limit is 0.5 mm.' }));
  act(() => root.render(<DesignFileMenu />));
  const notice = container.querySelector('[data-outcome="design-import"]')!;
  expect(notice.firstElementChild?.textContent).toContain('Close to the original');
  const details = notice.querySelector('details')!;
  expect(details.open).toBe(false);
  expect(details.textContent).toContain('H: 0.013 mm.');
  expect(details.textContent).toContain('0.5 mm');
  act(() => details.querySelector('summary')!.click());
  expect(useDesignStore.getState().loadNotice).not.toBeNull();
});
