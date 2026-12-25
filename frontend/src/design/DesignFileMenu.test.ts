import { buildGeometryExport } from '../api/designIo';
import { designForFamily } from '../stores/design';
import { activityStore } from '../shell/activity';
import { describe, expect, it, vi } from 'vitest';
import { exportProfileArtifacts, openedMessage, openedNotes, reportText } from './DesignFileMenu';
import type { GeometryExportFile, ImportReport } from '../api/designIo';

describe('profile artifact export', () => {
  const file = (kind: string) => ({
    filename: `horn_${kind}.csv`,
    blob: new Blob([kind], { type: 'text/csv' }),
  });

  it('builds both halves and writes them as one set', async () => {
    // One write, so the pair asks about its destination once and about
    // replacing existing files once. Two writes raced for a dialog that
    // answers one question at a time, and the loser was auto-declined.
    const build = vi.fn(async (kind: 'profiles' | 'slices') => file(kind));
    const written: GeometryExportFile[][] = [];
    const write = vi.fn(async (files: GeometryExportFile[]) => {
      written.push(files);
      return { directory: 'C:/Output/horn' };
    });

    const message = await exportProfileArtifacts(build, write, 7);

    expect(build).toHaveBeenCalledTimes(2);
    expect(write).toHaveBeenCalledTimes(1);
    expect(written[0].map(({ filename }) => filename))
      .toEqual(['horn_profiles.csv', 'horn_slices.csv']);
    expect(message).toBe('Exported profiles and slices CSV from revision 7 to C:/Output/horn');
  });

  it('reports partial success with the completed and failed artifact names', async () => {
    const build = vi.fn(async (kind: 'profiles' | 'slices') => {
      if (kind === 'slices') throw new Error('disk full');
      return file(kind);
    });
    const written: GeometryExportFile[][] = [];
    const write = vi.fn(async (files: GeometryExportFile[]) => {
      written.push(files);
      return { directory: 'C:/Output/horn' };
    });

    await expect(exportProfileArtifacts(build, write, 7))
      .rejects.toThrow('Exported profiles CSV to C:/Output/horn; failed slices: disk full');
    expect(build).toHaveBeenCalledTimes(2);
    // The half that built is still written: a reported failure must not also
    // lose the work that succeeded.
    expect(written[0].map(({ filename }) => filename)).toEqual(['horn_profiles.csv']);
  });

  it('writes nothing when neither half builds', async () => {
    const build = vi.fn(async (): Promise<GeometryExportFile> => { throw new Error('no geometry'); });
    const write = vi.fn(async () => ({ directory: 'C:/Output/horn' }));

    await expect(exportProfileArtifacts(build, write, 7)).rejects.toThrow('failed profiles');
    expect(write).not.toHaveBeenCalled();
  });
});

describe('opened-file report line', () => {
  const base: ImportReport = {
    dialect: 'ath',
    migrationsApplied: [],
    passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 0, blockCount: 0 },
  };

  it('shows ignored-setting remedies while keeping technical details optional', () => {
    const report = { ...base, ignoredSettings: [{ key: 'Mesh.SubdomainSlices', value: '', note: 'Mesh.SubdomainSlices is not applied.' }] };
    expect(openedMessage('a.cfg', report, false)).toBe('Opened a.cfg · Mesh.SubdomainSlices is not applied.');
    expect(openedMessage('a.cfg', report, true)).toBe(`Opened a.cfg · ${reportText(report)}`);
    expect(openedMessage('a.cfg', report, true)).toContain('Mesh.SubdomainSlices is not applied.');
    expect(openedMessage('a.cfg', base, false)).toBe('Opened a.cfg');
    expect(openedMessage('a.cfg', { ...base, ignoredSettings: [{ key: 'empty', value: '', note: '  ' }] }, false)).toBe('Opened a.cfg');
  });

  it('counts many notes in the line and lists them grouped by explanation', () => {
    const files = "ATH's own file settings are not used.";
    const report = {
      ...base,
      ignoredSettings: [
        { key: 'Output.STL', value: '1', note: files },
        { key: 'ABEC.Abscissa', value: '2', note: 'ABEC.Abscissa = 2 is not used.' },
        { key: 'MeshCmd', value: 'x', note: files },
      ],
    };
    // Two explanations still fit in the line, each once.
    expect(openedNotes(report)).toEqual([]);
    expect(openedMessage('a.cfg', report, false)).toBe(`Opened a.cfg · ${files} ABEC.Abscissa = 2 is not used.`);
    report.ignoredSettings.push({ key: 'Slot.Length', value: '-7', note: 'WG leaves it out.' });
    expect(openedMessage('a.cfg', report, false)).toBe('Opened a.cfg · 4 settings are not used, or differ from ATH.');
    expect(openedNotes(report)).toEqual([
      { keys: ['Output.STL', 'MeshCmd'], note: files },
      { keys: ['ABEC.Abscissa'], note: 'ABEC.Abscissa = 2 is not used.' },
      { keys: ['Slot.Length'], note: 'WG leaves it out.' },
    ]);
    expect(openedMessage('a.cfg', report, true)).toContain('WG leaves it out.');
  });

  it('says what a migration did, not which identifier it has', () => {
    const text = reportText({
      ...base,
      migrationsApplied: [{
        name: '006_machine_solver_mode_not_portable',
        note: 'Dropped Simulation.SolverMode. Set the solver path in Solve options.',
      }],
    });
    expect(text).toContain('Dropped Simulation.SolverMode. Set the solver path in Solve options.');
    // The identifier is server-side vocabulary; showing it was the defect.
    expect(text).not.toContain('006_machine_solver_mode_not_portable');
    expect(text).toContain('migrations: 1');
  });

  it('keeps the counts and says none when nothing was migrated', () => {
    expect(reportText({ ...base, dialect: 'mwg', passthrough: { keysPreserved: [], blocksPreserved: [], keyCount: 3, blockCount: 1 } }))
      .toBe('MWG · migrations: none · passthrough: 1 blocks, 3 keys preserved');
  });

  it('names the preserved keys and blocks instead of only counting them', () => {
    const text = reportText({
      ...base,
      passthrough: {
        keysPreserved: ['Coverage.Angel', 'Output.ABECProject'],
        blocksPreserved: ['GridExport:s1'],
        keyCount: 2,
        blockCount: 1,
      },
    });
    expect(text).toContain('1 blocks (GridExport:s1), 2 keys preserved (Coverage.Angel, Output.ABECProject)');
  });

  it('shortens a long list of preserved names', () => {
    const keysPreserved = Array.from({ length: 11 }, (_, index) => `K${index}`);
    const text = reportText({
      ...base,
      passthrough: { keysPreserved, blocksPreserved: [], keyCount: 11, blockCount: 0 },
    });
    expect(text).toContain('(K0, K1, K2, K3, K4, K5, K6, K7, +3 more)');
  });

  it('carries an ignored-setting note alongside the migration explanation', () => {
    const text = reportText({
      ...base,
      migrationsApplied: [{
        name: '006_machine_solver_mode_not_portable',
        note: 'Dropped Simulation.SolverMode. Set the solver path in Solve options.',
      }],
      ignoredSettings: [{
        key: 'WG.Solve.Engine',
        value: 'metal',
        note: "WG.Solve.Engine states 'metal'. Which backend runs a solve depends on the host, so the solve ignores it. Choose the engine in Solve options.",
      }],
    });
    expect(text).toContain('Dropped Simulation.SolverMode.');
    expect(text).toContain("WG.Solve.Engine states 'metal'.");
    // The two are different things: one key was migrated away, the other is
    // still in the file and simply not read.
    expect(text).toContain('migrations: 1');
  });

  it('is unchanged by a server that sends no ignoredSettings at all', () => {
    const withField = reportText({ ...base, ignoredSettings: [] });
    const withoutField = reportText(base);
    expect(withField).toBe(withoutField);
    expect(withoutField).toBe('ATH · migrations: none · passthrough: 0 blocks, 0 keys preserved');
  });

  it('reports every note when more than one migration applied', () => {
    const text = reportText({
      ...base,
      migrationsApplied: [
        { name: '001_a', note: 'First thing changed.' },
        { name: '002_b', note: 'Second thing changed.' },
      ],
    });
    expect(text).toContain('First thing changed. Second thing changed.');
    expect(text).toContain('migrations: 2');
  });
});

it.each([false, true])('tracks both profile builds and publication once (failure=%s)', async fail => {
  activityStore.reset();
  const started = vi.spyOn(activityStore, 'start');
  const fetcher: typeof fetch = async () => {
    expect(activityStore.getSnapshot()).toHaveLength(1);
    return new Response('CSV');
  };
  const pending = exportProfileArtifacts(
    (kind, scoped) => buildGeometryExport('profiles', designForFamily('OSSE'), 0, 'horn', kind, 'solid', scoped),
    async () => {
      expect(activityStore.getSnapshot()).toMatchObject([{ kind: 'export', progress: { done: 2, total: 3 } }]);
      if (fail) throw new Error('write failed');
      return { directory: 'out' };
    }, 0, fetcher,
  );
  await pending.catch(error => error);
  expect(started).toHaveBeenCalledTimes(1);
  expect(activityStore.getSnapshot()).toHaveLength(0);
  expect(activityStore.typicalMs('export') === null).toBe(fail);
  vi.restoreAllMocks();
});
