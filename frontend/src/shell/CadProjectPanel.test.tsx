import { expectNoJargon } from '../testing/expectNoJargon';
import { act, isValidElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { compareSelection } from '../api/results';
import { jobsSocket, type JobItem } from '../api/jobsSocket';
import { resetCadReturnStore, useCadReturnStore } from '../stores/cadReturn';
import { resetDocumentStore, useDocumentStore } from '../stores/document';
import { resetDesignStore, useDesignStore } from '../stores/design';
import { applyOpenedDesign } from '../design/openCadProject';
import { DesignFileMenu } from '../design/DesignFileMenu';
import { resetWorkspaceFolderStore } from '../stores/workspaceFolder';
import { cadProjectReference } from '../api/cadProjects';
import { CadProjectHeader, CadProjectHistory, projectName } from './CadProjectPanel';
import { newestReturnForProject } from '../api/cadProjects';
import { cadWorkspace } from '../stores/cadWorkspace';
import { JobsPanel } from './JobsPanel';
import { RunModelDetails } from './RunModelDetails';
import { jobsCoordinatorBridge } from './JobsCoordinator';
import { navigationGeneration } from './workspaceNavigation';
import { preferencesStore } from '../prefs/preferences';
import { useRunFilters } from '../jobs/runFilters';
import type { CadReturnBundle } from '../api/cadlink';

const LINEAGE = 'wgl_project';

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((settle) => { resolve = settle; });
  return { promise, resolve };
}

function run(overrides: Partial<JobItem> & { id: string; returnStateHash?: string | null }): JobItem {
  return {
    run_number: 1, queued_at: '2026-08-21T09:00:00Z', started_at: '2026-08-21T09:00:00Z',
    solve_options: {}, auto_export_formats: {}, exported_files: [], log_tail: [],
    has_mesh_artifact: false, mesh_stats: null, polar_grid: {},
    design_availability: { reopenable: false },
    label: overrides.label ?? `run ${overrides.id}`,
    status: 'complete',
    has_results: true,
    rating: null,
    created_at: '2026-08-21T09:00:00Z',
    completed_at: '2026-08-21T09:05:00Z',
    config_summary: { geometry_type: 'imported' },
    cad_source: {
      ingest_id: `wgi_${overrides.id}`,
      lineage_id: LINEAGE,
      return_state_hash: overrides.returnStateHash ?? 'sha256:aaa',
    },
    ...overrides,
  } as unknown as JobItem;
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const projects = {
  items: [
    {
      designId: 'wgd_project',
      lineageId: LINEAGE,
      filename: 'hans-rosse.cfg',
      documentName: 'Tritonia M',
      archiveStem: 'Tritonia',
      exportCount: 1,
      createdAt: '2026-08-20T08:00:00Z',
      updatedAt: '2026-08-21T08:00:00Z',
    },
  ],
};

const documents = {
  archiveStem: 'Tritonia',
  folder: '/runs/Tritonia',
  items: [
    { returnStateHash: 'sha256:bbb', documentName: 'Tritonia', ingestId: null, returnId: null, capturedAt: '2026-08-21T08:00:00Z', filename: 'sha256_bbb.f3d', bytes: 10 },
    { returnStateHash: 'sha256:aaa', documentName: 'Tritonia', ingestId: null, returnId: null, capturedAt: '2026-08-20T08:00:00Z', filename: 'sha256_aaa.f3d', bytes: 10 },
  ],
};

describe('CAD project history', () => {
  let host: HTMLDivElement;
  let root: Root;

  const setJobs = (jobs: JobItem[]) => {
    vi.spyOn(jobsSocket, 'getSnapshot').mockReturnValue({
      ...jobsSocket.getSnapshot(), connection: 'connected', cursor: 1, jobs,
    });
  };

  const reportError = vi.fn();
  const render = async (node: React.ReactNode) => {
    await act(async () => { root.render(node); });
    host.querySelectorAll('.cad-project, .cad-project-history').forEach(element => expectNoJargon(element));
    if (isValidElement(node) && node.type === CadProjectHistory) {
      const link = host.querySelector<HTMLButtonElement>('.cad-project-history button');
      if (link) {
        // The CAD panel now navigates to the actual shared Runs owner.
        act(() => { link.click(); });
        const first = jobsSocket.getSnapshot().jobs.find(job => job.cad_source?.lineage_id === useRunFilters.getState().project);
        if (first) act(() => compareSelection.setPrimary(first.id));
        await act(async () => { root.render(<>{node}<JobsPanel/></>); });
      }
    }
    await act(async () => { await Promise.resolve(); });
  };

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    resetCadReturnStore(); resetDocumentStore(); resetDesignStore(); resetWorkspaceFolderStore();
    preferencesStore.resetForTests();
    useRunFilters.setState({ query: '', source: 'all', project: '', model: '' });
    reportError.mockClear();
    vi.spyOn(jobsCoordinatorBridge, 'getSnapshot').mockReturnValue({ ...jobsCoordinatorBridge.getSnapshot(), reportError });
    compareSelection.clear();
    host = document.createElement('div'); document.body.append(host); root = createRoot(host);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/documents')) return json(documents);
      if (String(input).includes('/api/cadlink/designs')) return json(projects);
      return json({});
    }));
    useDocumentStore.getState().setCadLink(
      { designId: 'wgd_project', lineageId: LINEAGE, baseEditVersion: 1 }, 'current',
    );
  });
  afterEach(() => {
    act(() => root.unmount());
    compareSelection.clear();
    vi.restoreAllMocks(); vi.unstubAllGlobals(); host.remove();
  });

  it('lists this project’s runs, newest first, and nobody else’s', async () => {
    setJobs([
      // Finished first, although it was made later and carries the higher number.
      run({ id: 'mine-old', run_number: 8, created_at: '2026-08-21T09:03:00Z', completed_at: '2026-08-21T09:05:00Z' }),
      { ...run({ id: 'other', run_number: 9 }), cad_source: { lineage_id: 'wgl_other', return_state_hash: 'sha256:aaa' } } as JobItem,
      run({ id: 'mine-new', run_number: 7, created_at: '2026-08-21T09:01:00Z', completed_at: '2026-08-21T09:45:00Z' }),
    ]);

    await render(<CadProjectHistory/>);

    const names = [...host.querySelectorAll('.job-select .job-title')].map((node) => node.textContent);
    // Named exactly as the jobs rail names them: one run has one name.
    expect(names).toEqual(['#7 \u00b7 run mine-new', '#8 \u00b7 run mine-old']);
  });

  it('keeps alternating models in plain history and offers the selected attachment', async () => {
    setJobs([
      run({ id: 'b1', returnStateHash: 'sha256:bbb' }),
      run({ id: 'a1', returnStateHash: 'sha256:aaa' }),
      run({ id: 'b2', returnStateHash: 'sha256:bbb' }),
    ]);

    await render(<CadProjectHistory/>);

    const downloads = [...host.querySelectorAll<HTMLAnchorElement>('.cad-model-download')];
    expect(host.querySelectorAll('.cad-model-divider')).toHaveLength(0);
    expect(downloads).toHaveLength(1);
    expect(host.textContent).toContain('Model captured 2026-08-21');
    expect(downloads[0].getAttribute('href')).toBe(`/api/cadlink/projects/${LINEAGE}/documents/sha256%3Abbb`);
    expect(compareSelection.getSnapshot().primary).toBe('b1');
    const row = [...host.querySelectorAll<HTMLButtonElement>('.job-select')].find(item => item.textContent?.includes('run a1'))!;
    await act(async () => { row.click(); });
    expect(compareSelection.getSnapshot().primary).toBe('a1');
    expect(host.querySelector('.cad-model-download')?.getAttribute('href')).toBe(`/api/cadlink/projects/${LINEAGE}/documents/sha256%3Aaaa`);
  });

  it('says why a model has no Fusion file rather than offering a broken link', async () => {
    setJobs([run({ id: 'x', returnStateHash: 'sha256:missing' })]);

    await render(<CadProjectHistory/>);

    expect(host.querySelector('.cad-model-download')).toBeNull();
    const missing = host.querySelector('.cad-model-missing');
    expect(missing?.textContent).toBe('no Fusion file');
    expect(missing?.getAttribute('title')).toContain('may have been removed');
  });
  it('keeps runs usable when the attachment listing has an invalid items shape', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ items: 'invalid' })));
    setJobs([run({ id: 'x' })]);
    await render(<CadProjectHistory/>);
    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    expect(host.textContent).not.toContain('Loading model attachment');
    expect(host.querySelector('.cad-model-missing')?.textContent).toBe('no Fusion file');
  });

  it('compares a run against the one being shown', async () => {
    setJobs([run({ id: 'a' }), run({ id: 'b' })]);
    await render(<CadProjectHistory/>);

    const compare = host.querySelectorAll<HTMLButtonElement>('.job-compare');
    act(() => compare[1].click());

    expect(compareSelection.getSnapshot().overlays).toEqual(['b']);
  });

  /**
   * The same removal as the jobs rail, on the same confirmation and the same
   * endpoint. The list is a projection of the jobs snapshot, so nothing here
   * has to remove the row: `deleteJob` drops it from that snapshot.
   */
  it('removes a run on the same confirmed deletion as the jobs rail', async () => {
    const deleteJob = vi.spyOn(jobsSocket, 'deleteJob').mockResolvedValue(undefined);
    setJobs([run({ id: 'a' }), run({ id: 'b', status: 'running', has_results: false, completed_at: null })]);
    await render(<CadProjectHistory/>);

    // A run still in flight is stopped from the jobs rail, not removed here.
    const remove = host.querySelectorAll<HTMLButtonElement>('.job-remove');
    expect(remove).toHaveLength(1);
    expect(remove[0].getAttribute('aria-label')).toBe('Remove #1 · run a');

    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => remove[0].click());
    expect(confirm).toHaveBeenCalledWith('Remove “#1 · run a” and its saved results?');
    expect(deleteJob).not.toHaveBeenCalled();

    confirm.mockReturnValue(true);
    act(() => remove[0].click());
    expect(deleteJob).toHaveBeenCalledWith('a');
  });

  it('reports a removal the server refused instead of losing it', async () => {
    vi.spyOn(jobsSocket, 'deleteJob').mockRejectedValue(new Error('Run is still exporting.'));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    setJobs([run({ id: 'a' })]);
    await render(<CadProjectHistory/>);

    const actionNavigation = navigationGeneration();
    await act(async () => {
      host.querySelector<HTMLButtonElement>('.job-remove')!.click();
      await Promise.resolve();
    });

    expect(reportError).toHaveBeenCalledExactlyOnceWith('Run is still exporting.', actionNavigation);
  });

  it('keeps the run list when the archived models cannot be read', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ detail: 'This run has no archive folder. Choose the WG folder in Settings, then solve again.' }), { status: 409 },
    )));
    setJobs([run({ id: 'a' })]);

    await render(<CadProjectHistory/>);

    expect(host.querySelectorAll('.job-card')).toHaveLength(1);
    expect(host.textContent).toContain('This run has no archive folder. Choose the WG folder in Settings, then solve again.');
  });

  it('invites a first run rather than showing an empty list', async () => {
    setJobs([]);

    await render(<CadProjectHistory/>);

    expect(host.querySelector('.job-list')).toBeNull();
    expect(host.textContent).toContain('No runs yet');
    // Positive control for the case below: with no model on screen, it says how to get one.
    expect(host.textContent).toContain('Prepare the CAD model and press Solve');
  });

  it('says only "No runs yet." once a model is on screen: its geometry is already in', async () => {
    setJobs([]);
    useCadReturnStore.setState({ ingestRecord: { ingest_id: 'wgi_on_screen' } as never });

    await render(<CadProjectHistory/>);

    expect(host.querySelector('.empty-state')?.textContent).toContain('No runs yet');
  });

  it('renders nothing at all when no project is open', async () => {
    resetDocumentStore();
    setJobs([run({ id: 'a' })]);

    await render(<CadProjectHistory/>);

    expect(host.textContent).toBe('');
  });

  it('names the project by the Fusion document and counts its runs', async () => {
    setJobs([run({ id: 'a' }), run({ id: 'b' })]);

    await render(<CadProjectHeader/>);

    expect(host.querySelector('.cad-project-name')?.textContent).toBe('Tritonia M');
    expect(host.textContent).toContain('2 runs in this project');
  });

  it('names the project the ingested return belongs to, not the design file', async () => {
    // The regression this closes: the heading was filled from whatever document
    // Fusion had open while the rest of the panel pointed at the open `.cfg`,
    // so one project showed two names.
    useCadReturnStore.setState({
      ingestRecord: {
        project: {
          lineage_id: 'wgl_cad_first',
          design_id: null,
          document_native_id: 'urn:adsk:lineage:1',
          document_name: '260627 - BoxHorn v10',
          archive_stem: '260627 - BoxHorn v10',
        },
      } as never,
    });
    setJobs([]);

    await render(<CadProjectHeader/>);

    expect(host.querySelector('.cad-project-name')?.textContent).toBe('260627 - BoxHorn v10');
  });

  it('shows the folder projects are archived in, and can change it', async () => {
    let stored = '/exports';
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === '/api/workspace/path') return json({ selected: true, path: stored });
      if (path === '/api/folders/select' && init?.method === 'POST') {
        stored = '/picked/projects';
        return json({ selected: true, path: stored });
      }
      if (path === '/api/workspace/open' && init?.method === 'POST') return json({ status: 'opened', path: stored });
      if (path.includes('/documents')) return json(documents);
      if (path.includes('/api/cadlink/designs')) return json(projects);
      return json({});
    }));
    setJobs([run({ id: 'a' })]);

    await render(<CadProjectHeader/>);
    // The folder plumbing lives behind the project card's overflow menu now.
    act(() => host.querySelector<HTMLButtonElement>('.cad-overflow-trigger')!.click());
    const menu = host.querySelector<HTMLElement>('.cad-overflow-menu')!;
    expect(menu.textContent).toContain('/exports');

    const open = [...menu.querySelectorAll<HTMLButtonElement>('button')]
      .find((button) => button.textContent?.includes('Open Runs folder'))!;
    await act(async () => { open.click(); await Promise.resolve(); });
    expect(globalThis.fetch).toHaveBeenCalledWith('/api/workspace/open', { method: 'POST' });

    // Chosen through the server, not the browser: the same v1 mechanism the
    // output and WGLink folders use, so it works away from Chromium.
    act(() => host.querySelector<HTMLButtonElement>('.cad-overflow-trigger')!.click());
    const change = [...host.querySelectorAll<HTMLButtonElement>('.cad-overflow-menu button')]
      .find((button) => button.textContent?.includes('Change WG folder'))!;
    await act(async () => { change.click(); await Promise.resolve(); });
    expect(globalThis.fetch).toHaveBeenCalledWith('/api/folders/select', { method: 'POST' });
    act(() => host.querySelector<HTMLButtonElement>('.cad-overflow-trigger')!.click());
    expect(host.querySelector<HTMLElement>('.cad-overflow-menu')!.textContent).toContain('/picked/projects');
  });

  it('offers to open a project when none is', async () => {
    resetDocumentStore();
    setJobs([]);

    await render(<CadProjectHeader/>);

    expect(host.textContent).toContain('No CAD project open');
  });

  it.each([
    ['Open Runs folder', '/api/workspace/open'],
    ['Change WG folder', '/api/folders/select'],
  ])('shows %s failures after closing the menu and clears them on a successful retry', async (label, endpoint) => {
    let fail = true;
    const remedy = 'Folder access was denied. Choose a folder your account can modify, then try again.';
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === endpoint) {
        if (fail) throw new Error(remedy);
        return json({ selected: true, path: '/runs' });
      }
      if (path === '/api/workspace/path') return json({ selected: true, path: '/runs' });
      if (path === '/api/cadlink/designs') return json(projects);
      return json({});
    });
    vi.stubGlobal('fetch', fetchMock);
    setJobs([]);
    await render(<CadProjectHeader/>);
    const choose = async () => {
      act(() => host.querySelector<HTMLButtonElement>('.cad-overflow-trigger')!.click());
      const button = [...host.querySelectorAll<HTMLButtonElement>('.cad-overflow-menu button')]
        .find(button => button.textContent?.includes(label))!;
      await act(async () => button.click());
    };
    await choose();
    expect(host.querySelector('.cad-overflow-menu')).toBeNull();
    const feedback = host.querySelector('[role="status"]');
    expect(feedback?.textContent).toBe(remedy);
    expect(feedback?.closest('[role="menu"]')).toBeNull();
    fail = false;
    await choose();
    expect(host.querySelector('.cad-overflow-menu')).toBeNull();
    expect(host.textContent).not.toContain(remedy);
    expect(fetchMock.mock.calls.filter(([url]) => url === endpoint)).toHaveLength(2);
  });
  it('clears the previous project documents while the new lineage loads and after failure', async () => {
    const nextLineage = 'wgl_next_project';
    setJobs([
      run({ id: 'old', returnStateHash: 'sha256:aaa' }),
      {
        ...run({ id: 'next', returnStateHash: 'sha256:aaa' }),
        cad_source: {
          ingest_id: 'wgi_next', lineage_id: nextLineage, return_state_hash: 'sha256:aaa',
        },
      } as JobItem,
    ]);
    await render(<CadProjectHistory/>);
    expect(host.querySelector('.cad-model-download')).not.toBeNull();

    const failedRefresh = deferred<Response>();
    vi.stubGlobal('fetch', vi.fn(() => failedRefresh.promise));
    await act(async () => {
      useDocumentStore.getState().setCadLink(
        { designId: 'wgd_next', lineageId: nextLineage, baseEditVersion: 1 }, 'current',
      );
      await Promise.resolve();
      host.querySelector<HTMLButtonElement>('.cad-project-history button')?.click();
      compareSelection.setPrimary('next');
    });

    expect(host.querySelector('.cad-model-download')).toBeNull();
    await act(async () => {
      failedRefresh.resolve(new Response(
        JSON.stringify({ detail: 'archive unavailable' }), { status: 409 },
      ));
      await failedRefresh.promise;
      await Promise.resolve();
    });
    expect(host.querySelector('.cad-model-download')).toBeNull();
    expect(host.textContent).toContain('archive unavailable');
  });

  it('ignores a document response for a lineage that is no longer current', async () => {
    const nextLineage = 'wgl_next_project';
    const listings: Record<string, ReturnType<typeof deferred<Response>>> = { [LINEAGE]: deferred<Response>(), [nextLineage]: deferred<Response>() };
    const asked: string[] = [];
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const lineage = Object.keys(listings).find(id => String(input).includes(`/${id}/documents`));
      if (!lineage) return Promise.resolve(json({}));
      asked.push(lineage);
      return listings[lineage].promise;
    }));
    const settle = (lineage: string) => act(async () => {
      listings[lineage].resolve(json(documents));
      await listings[lineage].promise;
      await Promise.resolve();
    });
    const job = (lineage_id: string) => ({ ...run({ id: 'same' }), cad_source: { ingest_id: 'wgi_same', lineage_id, return_state_hash: 'sha256:aaa' } } as JobItem);
    const link = () => host.querySelector('.cad-model-download')?.getAttribute('href');
    await render(<RunModelDetails job={job(LINEAGE)}/>);
    await render(<RunModelDetails job={job(nextLineage)}/>);
    expect(asked).toEqual([LINEAGE, nextLineage]);

    await settle(nextLineage);
    expect(link()).toBe(`/api/cadlink/projects/${nextLineage}/documents/sha256%3Aaaa`);
    await settle(LINEAGE);
    expect(link()).toBe(`/api/cadlink/projects/${nextLineage}/documents/sha256%3Aaaa`);
    expect(host.textContent).not.toContain('Loading model attachment');
  });

  it('reopens a CAD-only project from the newest return its document sent', async () => {
    // After a reload nothing on the client remembers a CAD-authored project:
    // it has no design snapshot to open, and the switcher used to grey it out
    // with advice to send from Fusion again although its returns were there.
    const bundle = (name: string, modifiedAt: string): CadReturnBundle => ({
      name, bundlePath: `wgreturn/${name}`, modifiedAt, readable: true,
      documentName: '260627 - BoxHorn v10', requestId: null, sourceCount: 3, instanceCount: 1, designIds: [], sources: [],
    });
    const older = bundle('260627 - BoxHorn v10-4.wgreturn', '2026-08-23T15:09:02Z');
    const newest = bundle('260627 - BoxHorn v10-5.wgreturn', '2026-08-23T19:14:58Z');
    const selectBundle = vi.fn();
    vi.spyOn(cadWorkspace, 'getSnapshot').mockReturnValue({
      ...cadWorkspace.getSnapshot(), bundles: [], selectBundle,
    });
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/cadlink/returns')) return json({ items: [older, newest], cadFolderConfigured: true });
      if (String(input).includes('/documents')) return json(documents);
      if (String(input).includes('/api/cadlink/designs')) {
        return json({ items: [{
          designId: null, lineageId: 'wgl_cad_first', filename: null, documentName: '260627 - BoxHorn v10',
          archiveStem: '260627 - BoxHorn v10', exportCount: 0, createdAt: '2026-08-23T14:34:20Z', updatedAt: '2026-08-23T19:15:10Z',
        }] });
      }
      return json({});
    }));
    setJobs([]);
    await render(<CadProjectHeader/>);

    const toggle = host.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]')!;
    await act(async () => { toggle.click(); await Promise.resolve(); await Promise.resolve(); });
    await act(async () => { await Promise.resolve(); });
    const item = host.querySelector<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')!;
    expect(item.textContent).toContain('BoxHorn');
    expect(item.disabled).toBe(false);
    await act(async () => { item.click(); await Promise.resolve(); await Promise.resolve(); });

    // Named: the project being opened owns the settings from here on, not
    // whichever one the workspace happened to be showing.
    expect(selectBundle).toHaveBeenCalledWith(newest, 'wgl_cad_first');
    expect(newestReturnForProject([older, newest], { documentName: '260627 - BoxHorn v10', archiveStem: null })).toBe(newest);
    expect(newestReturnForProject([older, newest], { documentName: 'Other', archiveStem: null })).toBeNull();
  });

  /** The design as it was opened, from the registry: what the switcher keeps. */
  function openedProject(r: number) {
    return {
      dialect: 'ath', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
      design: { ...useDesignStore.getState().design, R: r },
      cadlink: {
        identity: { designId: 'wgd_project', lineageId: LINEAGE, baseEditVersion: 1 },
        classification: 'current',
      },
    } as unknown as Parameters<typeof applyOpenedDesign>[0];
  }

  async function chooseSwitcherProject() {
    const toggle = host.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]')!;
    await act(async () => { toggle.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const item = host.querySelector<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')!;
    await act(async () => { item.click(); await new Promise((settle) => setTimeout(settle, 0)); });
  }

  it('switches project without asking when an edit was undone back to the opened design', async () => {
    setJobs([]);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => { applyOpenedDesign(openedProject(150), 'hans-rosse.cfg'); });
    act(() => useDesignStore.getState().updateField('R', 321));
    act(() => useDesignStore.getState().undo());
    await render(<CadProjectHeader/>);

    await chooseSwitcherProject();

    expect(confirm).not.toHaveBeenCalled();
  });

  it('asks before switching project over an edit that exists nowhere else, without mentioning Save', async () => {
    setJobs([]);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => { applyOpenedDesign(openedProject(150), 'hans-rosse.cfg'); });
    act(() => useDesignStore.getState().updateField('R', 321));
    await render(<CadProjectHeader/>);

    await chooseSwitcherProject();

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(String(confirm.mock.calls[0][0])).not.toMatch(/save/i);
    expect(useDesignStore.getState().design.R).toBe(321);
  });

  it('asks once when a project is clicked twice while the first click is still deciding', async () => {
    setJobs([]);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    act(() => { applyOpenedDesign(openedProject(150), 'hans-rosse.cfg'); });
    act(() => useDesignStore.getState().updateField('R', 321));
    await render(<CadProjectHeader/>);
    const toggle = host.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]')!;
    await act(async () => { toggle.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const item = host.querySelector<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')!;

    await act(async () => {
      item.click();
      item.click();
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(useDesignStore.getState().design.R).toBe(321);
  });

  /** Two registry projects, each with a snapshot the server parses into its
   * own geometry. `open` answers each design-text request in turn. */
  function twoProjectRoutes(open: (call: number) => Response | Promise<Response>) {
    const listed = (id: string, lineage: string, name: string) => ({
      designId: id, lineageId: lineage, filename: `${name}.cfg`, documentName: name, archiveStem: name,
      editVersion: 1, designHash: `sha256:${name}`, branchedFromDesignId: null, branchedFromEditVersion: null,
      exportCount: 1, lastExportedAt: '2026-08-21T08:00:00Z',
      createdAt: '2026-08-20T08:00:00Z', updatedAt: '2026-08-21T08:00:00Z',
    });
    let openCalls = 0;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path.includes('/documents')) return json(documents);
      if (path.endsWith('/designs/wgd_a')) return json({ designId: 'wgd_a', lineageId: 'wgl_a', editVersion: 1, filename: 'alpha.cfg', text: 'A' });
      if (path.endsWith('/designs/wgd_b')) return json({ designId: 'wgd_b', lineageId: 'wgl_b', editVersion: 1, filename: 'beta.cfg', text: 'B' });
      if (path.endsWith('/api/cadlink/designs')) return json({ items: [listed('wgd_a', 'wgl_a', 'alpha'), listed('wgd_b', 'wgl_b', 'beta')] });
      if (path === '/api/design/open') { openCalls += 1; return open(openCalls); }
      return json({});
    }));
  }

  function openedAs(designId: string, lineageId: string, r: number) {
    return {
      dialect: 'ath', migrationsApplied: [],
      passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
      design: { ...useDesignStore.getState().design, R: r },
      cadlink: { identity: { designId, lineageId, baseEditVersion: 1 }, classification: 'current' },
    };
  }

  it('keeps a rename made while the switcher loads a project, and says the open was overtaken', async () => {
    setJobs([]);
    const pending = deferred<Response>();
    twoProjectRoutes(() => pending.promise);
    await render(<CadProjectHeader/>);
    const toggle = host.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]')!;
    await act(async () => { toggle.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const alpha = [...host.querySelectorAll<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')]
      .find((button) => button.textContent?.includes('alpha'))!;
    await act(async () => { alpha.click(); await new Promise((settle) => setTimeout(settle, 0)); });

    act(() => useDocumentStore.getState().setDesignName('Renamed while loading'));
    await act(async () => {
      pending.resolve(json(openedAs('wgd_a', 'wgl_a', 160)));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(useDocumentStore.getState().designName).toBe('Renamed while loading');
    expect(useDocumentStore.getState().identity?.designId).toBe('wgd_project');
    expect(useDesignStore.getState().design.R).not.toBe(160);
    const alert = host.querySelector('[role="alert"]')?.textContent ?? '';
    expect(alert).toContain('alpha.cfg');
    expect(alert).toContain('changed while alpha.cfg was loading');
  });

  /** The most recent open request wins, whichever surface made it and
   * whichever answer arrives last. */
  it('keeps the design opened second when the one opened first finishes loading last', async () => {
    setJobs([]);
    const first = deferred<Response>();
    twoProjectRoutes((call) => (call === 1 ? first.promise : json(openedAs('wgd_b', 'wgl_b', 222))));
    await render(<><DesignFileMenu/><CadProjectHeader/></>);

    // Alpha from the File menu; its design text is still loading.
    act(() => host.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const picker = [...host.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('CAD-linked designs'))!;
    await act(async () => { picker.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const alphaInMenu = [...host.querySelectorAll<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')]
      .find((button) => button.textContent?.includes('alpha'))!;
    await act(async () => { alphaInMenu.click(); await new Promise((settle) => setTimeout(settle, 0)); });

    // Then beta from the project switcher, which finishes first.
    const toggle = host.querySelector<HTMLButtonElement>('.cad-project-trigger')!;
    await act(async () => { toggle.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const beta = [...host.querySelectorAll<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')]
      .find((button) => button.textContent?.includes('beta'))!;
    await act(async () => { beta.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    expect(useDocumentStore.getState().identity?.designId).toBe('wgd_b');

    await act(async () => {
      first.resolve(json(openedAs('wgd_a', 'wgl_a', 111)));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(useDocumentStore.getState().identity?.designId).toBe('wgd_b');
    expect(useDocumentStore.getState().designName).toBe('beta');
    expect(useDesignStore.getState().design.R).toBe(222);
  });

  /** The request order, not only the document generation: the design asked
   * for first finishes loading while the one asked for second is still
   * loading, and nothing has been put on screen yet. It must not apply. */
  it('does not apply the design opened first when it finishes loading while the one opened second is still loading', async () => {
    setJobs([]);
    const first = deferred<Response>();
    const second = deferred<Response>();
    twoProjectRoutes((call) => (call === 1 ? first.promise : second.promise));
    await render(<><DesignFileMenu/><CadProjectHeader/></>);

    act(() => host.querySelector<HTMLButtonElement>('button.file-chip')!.click());
    const picker = [...host.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
      .find((button) => button.textContent?.startsWith('CAD-linked designs'))!;
    await act(async () => { picker.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const alphaInMenu = [...host.querySelectorAll<HTMLButtonElement>('[aria-label="CAD-linked designs"] button')]
      .find((button) => button.textContent?.includes('alpha'))!;
    await act(async () => { alphaInMenu.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const toggle = host.querySelector<HTMLButtonElement>('.cad-project-trigger')!;
    await act(async () => { toggle.click(); await new Promise((settle) => setTimeout(settle, 0)); });
    const beta = [...host.querySelectorAll<HTMLButtonElement>('.cad-project-menu [role="menuitem"]')]
      .find((button) => button.textContent?.includes('beta'))!;
    await act(async () => { beta.click(); await new Promise((settle) => setTimeout(settle, 0)); });

    await act(async () => {
      first.resolve(json(openedAs('wgd_a', 'wgl_a', 111)));
      await new Promise((settle) => setTimeout(settle, 0));
    });
    expect(useDocumentStore.getState().identity?.designId).toBe('wgd_project');
    expect(useDesignStore.getState().design.R).not.toBe(111);
    expect(host.querySelector('.design-file-menu [role="status"]')?.textContent ?? '')
      .toContain('Did not open alpha.cfg: another design was asked for after it.');

    await act(async () => {
      second.resolve(json(openedAs('wgd_b', 'wgl_b', 222)));
      await new Promise((settle) => setTimeout(settle, 0));
    });
    expect(useDocumentStore.getState().identity?.designId).toBe('wgd_b');
    expect(useDesignStore.getState().design.R).toBe(222);
  });

  /** A CAD-only project replaces no design, so renaming the design while its
   * returns are read is no reason to refuse the switch. */
  it('switches to a CAD-only project although the design was renamed while its returns were read', async () => {
    setJobs([]);
    const returns = deferred<Response>();
    const selectBundle = vi.fn();
    vi.spyOn(cadWorkspace, 'getSnapshot').mockReturnValue({
      ...cadWorkspace.getSnapshot(), bundles: [], selectBundle,
    });
    const bundle: CadReturnBundle = {
      name: 'cad-only.wgreturn', bundlePath: 'wgreturn/cad-only.wgreturn', modifiedAt: '2026-08-23T19:14:58Z', readable: true,
      documentName: 'CAD only', requestId: null, sourceCount: 1, instanceCount: 1, designIds: [], sources: [],
    };
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/cadlink/returns')) return returns.promise;
      if (String(input).includes('/documents')) return json(documents);
      if (String(input).includes('/api/cadlink/designs')) {
        return json({ items: [{
          designId: null, lineageId: 'wgl_cad_only', filename: null, documentName: 'CAD only',
          archiveStem: 'CAD only', exportCount: 0, createdAt: '2026-08-23T14:34:20Z', updatedAt: '2026-08-23T19:15:10Z',
        }] });
      }
      return json({});
    }));
    await render(<CadProjectHeader/>);
    await chooseSwitcherProject();

    act(() => useDocumentStore.getState().setDesignName('Renamed while reading'));
    await act(async () => {
      returns.resolve(json({ items: [bundle], cadFolderConfigured: true }));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(selectBundle).toHaveBeenCalledWith(bundle, 'wgl_cad_only');
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it('does not select a CAD-only project whose returns arrive after another design was opened', async () => {
    setJobs([]);
    const returns = deferred<Response>();
    const selectBundle = vi.fn();
    vi.spyOn(cadWorkspace, 'getSnapshot').mockReturnValue({
      ...cadWorkspace.getSnapshot(), bundles: [], selectBundle,
    });
    const bundle: CadReturnBundle = {
      name: 'cad-only.wgreturn', bundlePath: 'wgreturn/cad-only.wgreturn', modifiedAt: '2026-08-23T19:14:58Z', readable: true,
      documentName: 'CAD only', requestId: null, sourceCount: 1, instanceCount: 1, designIds: [], sources: [],
    };
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/cadlink/returns')) return returns.promise;
      if (String(input).includes('/documents')) return json(documents);
      if (String(input).includes('/api/cadlink/designs')) {
        return json({ items: [{
          designId: null, lineageId: 'wgl_cad_only', filename: null, documentName: 'CAD only',
          archiveStem: 'CAD only', exportCount: 0, createdAt: '2026-08-23T14:34:20Z', updatedAt: '2026-08-23T19:15:10Z',
        }] });
      }
      return json({});
    }));
    await render(<CadProjectHeader/>);
    await chooseSwitcherProject();

    act(() => { applyOpenedDesign(openedProject(333), 'elsewhere.cfg'); });
    await act(async () => {
      returns.resolve(json({ items: [bundle], cadFolderConfigured: true }));
      await new Promise((settle) => setTimeout(settle, 0));
    });

    expect(selectBundle).not.toHaveBeenCalled();
    expect(useDesignStore.getState().design.R).toBe(333);
    expect(host.querySelector('[role="alert"]')?.textContent ?? '').toContain('CAD only');
  });
});

describe('what the history calls things', () => {
  it('names a project by its CAD document, then the folder, then its design file', () => {
    // The document name leads: in CAD mode the Fusion document owns the name,
    // and the archive stem is frozen against renames so it goes stale as a label.
    expect(projectName({ documentName: 'BoxHorn v10', archiveStem: 'BoxHorn v9', filename: 'other.cfg' })).toBe('BoxHorn v10');
    expect(projectName({ documentName: null, archiveStem: 'Tritonia', filename: 'other.cfg' })).toBe('Tritonia');
    expect(projectName({ documentName: null, archiveStem: null, filename: 'Big Horn.cfg' })).toBe('Big Horn');
    expect(projectName({ documentName: '  ', archiveStem: '   ', filename: 'Big Horn.cfg' })).toBe('Big Horn');
    expect(projectName({ documentName: null, archiveStem: null, filename: null })).toBe('Untitled project');
  });

  it('gives same-named registry heads a stable visible reference', () => {
    expect(cadProjectReference({ designId: 'wgd_01K000000000000000ABCDEF' }))
      .toBe('ID …ABCDEF');
  });


});
