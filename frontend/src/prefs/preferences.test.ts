import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { JobItem } from '../api/jobsSocket';
import { applyJobPreferences, CHART_TYPES, DEFAULT_EXPORT_THEME, EXPORT_FORMATS, loadPreferences, MAP_REFERENCES, MATCH_INTERFACE_THEME, preferencesStore, readPreferences, runDisplayName, STORAGE_VERSION } from './preferences';

function job(id: string, rating: number | null, created: string, completed = created): JobItem {
  return { id, run_number: 1, parent_job_id: null, rating, created_at: created, completed_at: completed, label: id, status: 'complete', progress: 1, stage: null, stage_message: null, queued_at: created, started_at: created, config_summary: {}, solve_options: {} as JobItem['solve_options'], has_results: true, has_mesh_artifact: false, error_message: null, cancellation_requested: false, mesh_stats: null, script_snapshot: null, design_revision: 0, polar_grid: {}, exported_files: [], auto_export_completed_at: null, auto_export_formats: {}, raw_results_file: null, mesh_artifact_file: null, log_tail: [] };
}

describe('client preferences', () => {
  beforeEach(() => { localStorage.clear(); preferencesStore.resetForTests(); });
  it('uses the theme default for profiles without a theme and preserves durable choices', () => {
    preferencesStore.setChartThemeDefault('vellum');
    preferencesStore.adoptDurable(JSON.stringify({ version: STORAGE_VERSION, preferences: { smoothing: '1/3' } }));
    expect(preferencesStore.getSnapshot().chartTheme).toBe('vellum');
    preferencesStore.adoptDurable(JSON.stringify({ version: STORAGE_VERSION, preferences: { chartTheme: 'console' } }));
    expect(preferencesStore.getSnapshot().chartTheme).toBe('console');
    preferencesStore.setChartThemeDefault('vellum');
    expect(preferencesStore.getSnapshot().chartTheme).toBe('console');
    preferencesStore.adoptDurable(null);
    expect(preferencesStore.getSnapshot().chartTheme).toBe('vellum');
  });

  it('does not save the server default when another preference changes', () => {
    preferencesStore.setChartThemeDefault('vellum');
    preferencesStore.update({ smoothing: '1/3' });
    const stored = localStorage.getItem('waveguide-v2-g3-preferences');
    expect(JSON.parse(stored!).preferences).not.toHaveProperty('chartTheme');
    preferencesStore.resetForTests();
    preferencesStore.adoptDurable(stored);
    preferencesStore.setChartThemeDefault('console');
    expect(preferencesStore.getSnapshot()).toMatchObject({ chartTheme: 'console', smoothing: '1/3' });
  });

  it('does not save the startup fallback when another preference changes', () => {
    preferencesStore.update({ minRating: 2 });
    expect(JSON.parse(localStorage.getItem('waveguide-v2-g3-preferences')!).preferences).not.toHaveProperty('chartTheme');
  });

  it.each(['console', 'vellum', MATCH_INTERFACE_THEME])('persists the explicit theme %s across unrelated edits and reloads', (chartTheme) => {
    preferencesStore.setChartThemeDefault('vellum');
    preferencesStore.update({ chartTheme });
    preferencesStore.update({ minRating: 2 });
    const stored = localStorage.getItem('waveguide-v2-g3-preferences');
    expect(JSON.parse(stored!).preferences.chartTheme).toBe(chartTheme);
    preferencesStore.resetForTests();
    preferencesStore.adoptDurable(stored);
    preferencesStore.setChartThemeDefault('paper');
    expect(preferencesStore.getSnapshot()).toMatchObject({ chartTheme, minRating: 2 });
  });

  it.each([undefined, 'hornlab', 'vellum'])('preserves whether a theme was stored when migrating %s on startup', async (chartTheme) => {
    localStorage.setItem('waveguide-v2-g3-preferences', JSON.stringify({
      version: 8, preferences: { smoothing: '1/3', chartTheme },
    }));
    vi.resetModules();
    const { preferencesStore: reloaded } = await import('./preferences');
    const stored = JSON.parse(localStorage.getItem('waveguide-v2-g3-preferences')!);
    expect(stored.version).toBe(STORAGE_VERSION);
    if (chartTheme === undefined) expect(stored.preferences).not.toHaveProperty('chartTheme');
    // The old fixed default went to Match interface (v8->v9) and from there,
    // once, to the classic export theme.
    else expect(stored.preferences.chartTheme).toBe(chartTheme === 'hornlab' ? DEFAULT_EXPORT_THEME : chartTheme);
    reloaded.setChartThemeDefault('console');
    expect(reloaded.getSnapshot().chartTheme).toBe(chartTheme === undefined ? 'console' : chartTheme === 'hornlab' ? DEFAULT_EXPORT_THEME : chartTheme);
  });

  it('persists the complete format selection and clamps the run sequence', () => {
    // Written out here, so an id dropped from a catalogue is noticed; adding one is not a failure.
    const formats = EXPORT_FORMATS.map(({ id }) => id);
    const charts = CHART_TYPES.map(({ id }) => id);
    expect(new Set(formats).size).toBe(formats.length);
    expect(new Set(charts).size).toBe(charts.length);
    expect(formats).toEqual(expect.arrayContaining(['mwg_config', 'step', 'png', 'on_axis_frd', 'polar_frd', 'csv', 'json',
      'pressure_basis', 'derived_acoustics', 'html_report', 'txt', 'polar_csv', 'impedance_csv', 'radiation_impedance_csv',
      'radiation_impedance_npz', 'zma', 'vxp', 'stl', 'fusion_csv']));
    expect(charts).toEqual(expect.arrayContaining(['directivity_map_h', 'directivity_map_v', 'directivity_map_d', 'directivity_map',
      'frequency_response', 'directivity_index', 'power_response', 'beam_shape', 'beam_fit', 'beam_map', 'balloon', 'polar_response',
      'phase_response', 'group_delay', 'impedance', 'radiation_impedance', 'drive_power', 'excursion', 'max_output', 'summary']));
    expect(MAP_REFERENCES).toEqual([-3, -6, -9, -12]);
    preferencesStore.update({ exportFormats: [] });
    preferencesStore.toggleFormat('csv');
    preferencesStore.toggleFormat('stl');
    preferencesStore.update({ runSequenceName: ' Tritonia-M ', runSequenceNext: 2_000_000 });
    expect(preferencesStore.getSnapshot().exportFormats).toEqual(['csv', 'stl']);
    expect(preferencesStore.getSnapshot()).toMatchObject({ runSequenceName: 'Tritonia-M', runSequenceNext: 999_999 });
    const stored = localStorage.getItem('waveguide-v2-g3-preferences');
    expect(JSON.parse(stored ?? '{}').version).toBe(STORAGE_VERSION);
    expect(loadPreferences(stored)).toMatchObject({
      exportFormats: ['csv', 'stl'], runSequenceName: 'Tritonia-M', runSequenceNext: 999_999,
    });
  });
  it('uses useful manual defaults without opting into automatic file writing', () => {
    expect(loadPreferences(null)).toMatchObject({
      chartTypes: ['frequency_response', 'directivity_map_h', 'directivity_map_v', 'directivity_index', 'impedance', 'summary'],
      exportFormats: ['csv', 'png'],
      autoExportFormats: [],
      autoExportOnComplete: false,
      runNameDatePosition: 'off',
      runNameDateFormat: 'yymmdd',
      runNameNumberPosition: 'suffix',
      runNameNumberFormat: 'natural',
      directivityGuideInterval: 0,
    });
  });
  it('keeps the reverse-null overlay off until it is asked for', () => {
    expect(loadPreferences(null).showReverseNull).toBe(false);
    // Unlike the members overlay, absence means off: it is a diagnostic, so a
    // profile that never mentioned it must not acquire a fourth trace.
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: {} })).showReverseNull).toBe(false);
    preferencesStore.update({ showReverseNull: true });
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).showReverseNull).toBe(true);
  });
  it('keeps contour names off until requested and persists the choice', () => {
    expect(loadPreferences(null).showContourNames).toBe(false);
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: {} })).showContourNames).toBe(false);
    preferencesStore.update({ showContourNames: true });
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).showContourNames).toBe(true);
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { showContourNames: 'true' } })).showContourNames).toBe(false);
  });
  it('keeps developer details off unless explicitly turned on, persisted without a storage bump', () => {
    expect(loadPreferences(null).showDeveloperDetails).toBe(false);
    const older = readPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { archiveRunsOnComplete: false } }));
    expect(older.value.showDeveloperDetails).toBe(false);
    expect(older.migrated).toBe(false);
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { showDeveloperDetails: 'true' } })).showDeveloperDetails).toBe(false);
    preferencesStore.update({ showDeveloperDetails: true });
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).showDeveloperDetails).toBe(true);
  });
  it('keeps automatic result cleanup off unless explicitly turned on, without a storage bump', () => {
    // A user lost reference runs to the cleanup that used to run regardless.
    expect(loadPreferences(null).autoCleanupResults).toBe(false);
    // A profile written before the setting existed reads as off, at the current
    // version and at an older one carried through the migrations alike...
    const current = readPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { archiveRunsOnComplete: false } }));
    expect(current.value.autoCleanupResults).toBe(false);
    expect(current.migrated).toBe(false);
    expect(readPreferences(JSON.stringify({ version: 13, preferences: {} })).value.autoCleanupResults).toBe(false);
    // ...and nothing but an explicit true turns it on: the server reads the
    // same field with the same rule.
    for (const value of ['true', 1, null, {}]) {
      expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { autoCleanupResults: value } })).autoCleanupResults).toBe(false);
    }
    preferencesStore.update({ autoCleanupResults: true });
    const stored = JSON.parse(localStorage.getItem('waveguide-v2-g3-preferences') ?? '{}') as { version: number; preferences: Record<string, unknown> };
    // The persisted shape the server parses: `{version, preferences: {autoCleanupResults}}`.
    expect(stored.version).toBe(STORAGE_VERSION);
    expect(stored.preferences.autoCleanupResults).toBe(true);
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).autoCleanupResults).toBe(true);
  });
  it('reads group delay in milliseconds until cycles is asked for', () => {
    expect(loadPreferences(null).groupDelayUnit).toBe('ms');
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: {} })).groupDelayUnit).toBe('ms');
    preferencesStore.update({ groupDelayUnit: 'cycles' });
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).groupDelayUnit).toBe('cycles');
    // A hand-edited profile cannot invent a third unit for the axis to name.
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { groupDelayUnit: 'seconds' } })).groupDelayUnit).toBe('ms');
  });

  it('persists and bounds the directivity angular guide interval', () => {
    preferencesStore.update({ directivityGuideInterval: 15 });
    expect(loadPreferences(localStorage.getItem('waveguide-v2-g3-preferences')).directivityGuideInterval).toBe(15);
    // 0 is a real setting now -- the graticule off -- not a value to clamp up.
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { directivityGuideInterval: 0 } })).directivityGuideInterval).toBe(0);
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { directivityGuideInterval: -5 } })).directivityGuideInterval).toBe(0);
    expect(loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { directivityGuideInterval: 999 } })).directivityGuideInterval).toBe(180);
  });
  /**
   * The durable copy is a JSON file the user can open, so every field has to
   * survive being the wrong type. `chartTheme` used to be coerced with
   * `String`, which handed the exporter the literal "[object Object]" as a
   * theme name rather than falling back to the default export theme.
   */
  it('moves a saved Match interface export theme to classic once, and keeps a later choice', () => {
    const current = (preferences: Record<string, unknown>) => JSON.stringify({ version: STORAGE_VERSION, preferences });
    const first = readPreferences(current({ chartTheme: MATCH_INTERFACE_THEME, smoothing: '1/3' }));
    expect(first).toMatchObject({ migrated: true, value: { chartTheme: DEFAULT_EXPORT_THEME, classicThemeAdopted: true, smoothing: '1/3' } });
    // Every other saved theme is a deliberate choice and stays.
    expect(readPreferences(current({ chartTheme: 'vellum' })).value.chartTheme).toBe('vellum');
    // The old fixed default reaches classic through v8->v9 and this step.
    expect(readPreferences(JSON.stringify({ version: 8, preferences: { chartTheme: 'hornlab' } })).value.chartTheme).toBe(DEFAULT_EXPORT_THEME);
    // Once adopted, Match interface chosen again is kept and nothing is rewritten.
    expect(readPreferences(current({ chartTheme: MATCH_INTERFACE_THEME, classicThemeAdopted: true })))
      .toMatchObject({ migrated: false, value: { chartTheme: MATCH_INTERFACE_THEME } });
    // No version bump: a build rolled back to still reads the profile.
    expect(STORAGE_VERSION).toBe(14);
  });

  it('takes nothing on trust from a hand-edited payload', () => {
    const loaded = loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: {
      chartTheme: { name: 'console' },
      chartTypes: 'frequency_response',
      exportFormats: ['csv', 'not_a_format'],
      smoothing: '1/9',
      mapReference: -5,
      runSequenceNext: -3,
      minRating: 99,
      jobSort: 'oldest',
      cadApplication: 'solidworks',
      directivityGuideInterval: 'wide',
    } }));
    expect(loaded).toMatchObject({
      chartTheme: DEFAULT_EXPORT_THEME,
      exportFormats: ['csv'],
      smoothing: 'none',
      mapReference: -6,
      runSequenceNext: 1,
      minRating: 5,
      jobSort: 'completed_desc',
      cadApplication: 'fusion360',
      directivityGuideInterval: 0,
    });
    // A non-array chart list is unusable, so the shipped six panels stand.
    expect(loaded.chartTypes).toHaveLength(6);
  });
  it('migrates v7 naming preferences to opt-in date decoration', () => {
    const migrated = readPreferences(JSON.stringify({ version: 7, preferences: {
      outputName: 'horn12',
      nameSourceProjection: null,
    } }));
    expect(migrated.migrated).toBe(true);
    expect(migrated.value).toMatchObject({
      runNameDatePosition: 'off',
      runNameDateFormat: 'yymmdd',
      runNameNumberPosition: 'suffix',
      runNameNumberFormat: 'natural',
    });
  });
  it('drops the standalone run name, its projection, and the dead counter', () => {
    const migrated = readPreferences(JSON.stringify({ version: 12, preferences: {
      outputName: 'horn12', nameSourceProjection: { version: 1 }, counter: 7, minRating: 3,
    } }));
    expect(migrated.migrated).toBe(true);
    expect(migrated.value).not.toHaveProperty('outputName');
    expect(migrated.value).not.toHaveProperty('nameSourceProjection');
    expect(migrated.value).not.toHaveProperty('counter');
    // Unrelated settings are carried across untouched.
    expect(migrated.value.minRating).toBe(3);
  });
  it('copies a pre-split selection to both lists when auto-export was enabled', () => {
    const stored = JSON.stringify({ version: 5, preferences: {
      exportFormats: ['csv', 'json'], autoExportOnComplete: true,
    } });
    expect(loadPreferences(stored)).toMatchObject({
      exportFormats: ['csv', 'json'],
      autoExportFormats: ['csv', 'json'],
    });
  });
  it('keeps a pre-split selection manual-only when auto-export was disabled', () => {
    const stored = JSON.stringify({ version: 5, preferences: {
      exportFormats: ['json'], autoExportOnComplete: false,
    } });
    expect(loadPreferences(stored)).toMatchObject({
      exportFormats: ['json'],
      autoExportFormats: [],
    });
  });
  it('preserves an explicitly empty pre-split selection instead of applying the new default', () => {
    const stored = JSON.stringify({ version: 5, preferences: {
      exportFormats: [], autoExportOnComplete: true,
    } });
    expect(loadPreferences(stored)).toMatchObject({ exportFormats: [], autoExportFormats: [] });
  });
  it('applies the new manual default only when the pre-split key was absent', () => {
    const stored = JSON.stringify({ version: 5, preferences: { autoExportOnComplete: false } });
    expect(loadPreferences(stored)).toMatchObject({ exportFormats: ['csv', 'png'], autoExportFormats: [] });
  });
  it('makes the split-format migration idempotent after the v6 rewrite', () => {
    const v5 = JSON.stringify({ version: 5, preferences: {
      exportFormats: ['csv', 'json'], autoExportOnComplete: true,
    } });
    const first = readPreferences(v5);
    const second = readPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: first.value }));
    expect(first.migrated).toBe(true);
    expect(second.migrated).toBe(false);
    expect(second.value).toEqual(first.value);
  });
  it('falls back safely for corrupt stored data', () => {
    expect(() => loadPreferences('{not json')).not.toThrow();
    expect(loadPreferences('{not json')).toMatchObject({ exportFormats: ['csv', 'png'], autoExportFormats: [] });
    expect(() => loadPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: null }))).not.toThrow();
  });
  it('no longer offers the retired export formats', () => {
    const formats: string[] = EXPORT_FORMATS.map(({ id }) => id);
    expect(formats).not.toContain('vacs');
    expect(formats).not.toContain('radiation_package');
  });
  /**
   * Retiring a format must not bump the stored schema.
   *
   * A stored version above the reader's is not migrated, it is discarded for
   * the shipped defaults -- so a build that wrote 15 would cost anyone rolling
   * back to a 14 build their whole profile: panels, naming, sorting, all of it,
   * to retire one export format. The shape did not change, so the number must
   * not either, and these tests are what says so.
   */
  it('keeps the published storage version, so rolling back to an older build keeps the profile', () => {
    expect(STORAGE_VERSION).toBe(14);
    preferencesStore.update({ exportFormats: ['csv'], minRating: 2 });
    expect(JSON.parse(localStorage.getItem('waveguide-v2-g3-preferences') ?? '{}').version).toBe(14);
  });
  it('drops a stored VACS selection while keeping every other chosen format', () => {
    const stored = JSON.stringify({ version: 14, preferences: {
      exportFormats: ['csv', 'vacs', 'polar_csv'],
      autoExportFormats: ['vacs', 'json'],
      autoExportOnComplete: true,
      chartTypes: ['impedance', 'summary'],
      jobSort: 'name_asc',
      minRating: 3,
    } });
    const cleaned = readPreferences(stored);
    // Same version, so nothing migrated -- but the durable copy still names the
    // retired id, and this is the flag that gets it rewritten exactly once.
    expect(cleaned.migrated).toBe(true);
    expect(cleaned.value.exportFormats).toEqual(['csv', 'polar_csv']);
    expect(cleaned.value.autoExportFormats).toEqual(['json']);
    expect(cleaned.value).toMatchObject({
      autoExportOnComplete: true, chartTypes: ['impedance', 'summary'], jobSort: 'name_asc', minRating: 3,
    });
  });
  it('retires the experimental package selection without losing other preferences', () => {
    const stored = JSON.stringify({ version: STORAGE_VERSION, preferences: {
      exportFormats: ['radiation_package', 'csv'],
      autoExportFormats: ['json', 'radiation_package'],
      autoExportOnComplete: true,
      minRating: 3,
    } });
    const cleaned = readPreferences(stored);
    expect(cleaned.migrated).toBe(true);
    expect(cleaned.value).toMatchObject({
      exportFormats: ['csv'], autoExportFormats: ['json'], autoExportOnComplete: true, minRating: 3,
    });
    expect(readPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: cleaned.value })).migrated)
      .toBe(false);
  });
  it('leaves a VACS-only selection empty rather than reinstating formats that were turned off', () => {
    const stored = JSON.stringify({ version: 14, preferences: {
      exportFormats: ['vacs'], autoExportFormats: ['vacs'],
    } });
    expect(readPreferences(stored).value).toMatchObject({ exportFormats: [], autoExportFormats: [] });
  });
  it('adopts the manual default when a stored profile never named a selection', () => {
    const stored = JSON.stringify({ version: 14, preferences: { minRating: 2 } });
    expect(readPreferences(stored).value).toMatchObject({
      exportFormats: ['csv', 'png'], autoExportFormats: [], minRating: 2,
    });
  });
  it('carries every unrelated setting through the retired-format rewrite and back', () => {
    const kept = {
      chartTypes: ['balloon', 'impedance'],
      chartTheme: 'vellum',
      smoothing: '1/6',
      mapReference: -9,
      directivityGuideInterval: 15,
      impedanceDisplay: 'magnitude_phase',
      groupDelayUnit: 'cycles',
      measurementPlane: 'vertical',
      showReverseNull: true,
      autoExportOnComplete: true,
      archiveRunsOnComplete: false,
      autoDownloadMesh: true,
      runNameDatePosition: 'prefix',
      runSequenceName: 'tritonia',
      runSequenceNext: 7,
      jobSort: 'rating_desc',
      minRating: 4,
      cadApplication: 'onshape',
    };
    const stored = JSON.stringify({ version: 14, preferences: {
      ...kept, exportFormats: ['csv', 'vacs', 'polar_csv', 'stl'], autoExportFormats: ['json', 'vacs'],
    } });
    const first = readPreferences(stored);
    expect(first.migrated).toBe(true);
    expect(first.value).toMatchObject(kept);
    expect(first.value.exportFormats).toEqual(['csv', 'polar_csv', 'stl']);
    expect(first.value.autoExportFormats).toEqual(['json']);
    // Reopening the rewritten copy changes nothing further, and an older build
    // reads it as its own current version rather than resetting it.
    const rewritten = JSON.stringify({ version: STORAGE_VERSION, preferences: first.value });
    const second = readPreferences(rewritten);
    expect(second.migrated).toBe(false);
    expect(second.value).toEqual(first.value);
  });
  it.each([
    ['manual', 'vacs', ['vacs', 'csv'], []],
    ['automatic', 'vacs', ['csv'], ['json', 'vacs']],
    ['automatic', 'radiation_package', ['csv'], ['json', 'radiation_package']],
  ])('rewrites the durable copy once when only the %s list names the retired %s', async (_list, retired, exportFormats, autoExportFormats) => {
    const key = 'waveguide-v2-g3-preferences';
    // The export theme is already adopted, so only the retired id can ask for the rewrite.
    localStorage.setItem(key, JSON.stringify({ version: STORAGE_VERSION, preferences: {
      classicThemeAdopted: true, minRating: 3, exportFormats, autoExportFormats,
    } }));
    const writes = vi.spyOn(Storage.prototype, 'setItem');
    const rewrites = () => writes.mock.calls.filter(([name]) => name === key).length;
    try {
      for (const load of ['first', 'second']) {
        vi.resetModules();
        const { preferencesStore: reloaded } = await import('./preferences');
        expect(reloaded.getSnapshot()).toMatchObject({
          minRating: 3, exportFormats: ['csv'], autoExportFormats: autoExportFormats.filter((id) => id !== retired),
        });
        expect(rewrites(), `${load} load`).toBe(1);
        expect(localStorage.getItem(key)).not.toContain(retired);
      }
    } finally { writes.mockRestore(); }
  });
  it('does not claim a rewrite for a current profile that names no retired format', () => {
    // The detection has to be narrow: flagging every read would rewrite the
    // durable file on each launch and defeat the point of the version check.
    const stored = JSON.stringify({ version: 14, preferences: {
      exportFormats: ['csv', 'stl'], autoExportFormats: ['json'], minRating: 1, classicThemeAdopted: true,
    } });
    expect(readPreferences(stored).migrated).toBe(false);
  });
  it('still strips the retired format from a profile old enough to be migrated', () => {
    // The chain runs and normalize drops the id at the end of it, so no
    // dedicated migration step -- and no version bump -- is needed for that.
    // v5->v6 copies the manual selection into the automatic one first, which is
    // why the retired id has to be stripped after the chain rather than inside
    // any one step of it.
    const stored = JSON.stringify({ version: 1, preferences: {
      chartTypes: ['frequency_response', 'balloon'],
      exportFormats: ['csv', 'vacs'],
      autoExportOnComplete: true,
      minRating: 2,
    } });
    const migrated = readPreferences(stored);
    expect(migrated.migrated).toBe(true);
    expect(migrated.value.exportFormats).toEqual(['csv']);
    expect(migrated.value.autoExportFormats).toEqual(['csv']);
    expect(migrated.value.minRating).toBe(2);
  });
  it('migrates old version/date naming state without keeping the retired fields', () => {
    const stored = JSON.stringify({ version: 4, preferences: {
      outputName: 'tritonia', jobVersion: 12, datePrefix: false,
    } });
    const migrated = loadPreferences(stored);
    expect(migrated).not.toHaveProperty('outputName');
    expect(migrated).not.toHaveProperty('nameSourceProjection');
    expect(migrated).not.toHaveProperty('jobVersion');
    expect(migrated).not.toHaveProperty('datePrefix');
  });
  it('resets only the panel selection when migrating a v1 layout', () => {
    const stored = JSON.stringify({ version: 1, preferences: {
      chartTypes: ['frequency_response', 'directivity_map_h', 'balloon', 'beam_map', 'impedance', 'summary'],
      outputName: 'tritonia', exportFormats: ['csv'], mapReference: -9,
    } });
    const migrated = loadPreferences(stored);
    expect(migrated.chartTypes).not.toContain('balloon');
    expect(migrated.chartTypes).not.toContain('beam_map');
    expect(migrated.exportFormats).toEqual(['csv']);
    expect(migrated.mapReference).toBe(-9);
  });
  it('keeps a current-version layout exactly as stored', () => {
    const chartTypes = ['balloon', 'beam_map', 'power_response'];
    const stored = JSON.stringify({ version: STORAGE_VERSION, preferences: { chartTypes } });
    expect(loadPreferences(stored).chartTypes).toEqual(chartTypes);
    expect(readPreferences(stored).migrated).toBe(false);
  });
  it('migrates v2 chart choices to a variable list without resetting unrelated settings', () => {
    const chartTypes = ['directivity_map_h', 'summary', 'impedance'];
    const stored = JSON.stringify({ version: 2, preferences: {
      chartTypes,
      outputName: 'kept-name',
      exportFormats: ['csv', 'stl'],
      jobSort: 'name_asc',
      minRating: 4,
      mapReference: -12,
    } });
    const migrated = readPreferences(stored);
    expect(migrated.migrated).toBe(true);
    expect(migrated.value.chartTypes).toEqual(chartTypes);
    expect(migrated.value).toMatchObject({ exportFormats: ['csv', 'stl'], jobSort: 'name_asc', minRating: 4, mapReference: -12 });
  });
  it('keeps an explicitly empty current chart list and can grow it again', () => {
    const stored = JSON.stringify({ version: STORAGE_VERSION, preferences: { chartTypes: [] } });
    expect(loadPreferences(stored).chartTypes).toEqual([]);
    preferencesStore.update({ chartTypes: [] });
    preferencesStore.addChart();
    expect(preferencesStore.getSnapshot().chartTypes).toHaveLength(1);
  });
  it('migrates once: a rewritten layout is not reset again on the next load', () => {
    const v1 = JSON.stringify({ version: 1, preferences: { chartTypes: ['balloon', 'beam_map', 'summary', 'impedance', 'frequency_response', 'directivity_map_v'] } });
    const first = readPreferences(v1);
    expect(first.migrated).toBe(true);
    const rewritten = JSON.stringify({ version: STORAGE_VERSION, preferences: first.value });
    const second = readPreferences(rewritten);
    expect(second.migrated).toBe(false);
    expect(second.value.chartTypes).toEqual(first.value.chartTypes);
    expect(second.value.exportFormats).toEqual(first.value.exportFormats);
    expect(second.value.autoExportFormats).toEqual(first.value.autoExportFormats);
  });
  it('filters by minimum rating and applies each persisted sort', () => {
    const jobs = [job('beta', 2, '2026-01-01T00:00:00Z'), job('alpha', 5, '2026-01-02T00:00:00Z')];
    expect(applyJobPreferences(jobs, 'rating_desc', 3).map(({ id }) => id)).toEqual(['alpha']);
    expect(applyJobPreferences(jobs, 'name_asc', 0).map(({ id }) => id)).toEqual(['alpha', 'beta']);
  });
  it('keeps active runs visible through rating filters and uses descending run ties', () => {
    const timestamp = '2026-01-01T00:00:00Z';
    const jobs = [
      { ...job('old', 0, timestamp), run_number: 1 },
      { ...job('new', 0, timestamp), run_number: 2 },
      { ...job('active', 0, timestamp), run_number: 3, status: 'running' as const },
    ];
    expect(applyJobPreferences(jobs, 'created_desc', 5).map(({ id }) => id)).toEqual(['active']);
    const preparing = [...jobs, { ...job('prep', 0, timestamp), run_number: 4, status: 'preparing' as const }];
    expect(applyJobPreferences(preparing, 'created_desc', 5).map(({ id }) => id)).toEqual(['prep', 'active']);
    expect(applyJobPreferences(jobs.slice(0, 2), 'created_desc', 0).map(({ id }) => id)).toEqual(['new', 'old']);
  });
  it('sorts displayed names case-insensitively and naturally with run-number ties', () => {
    const jobs = [
      { ...job('a', 0, '2026-01-01T00:00:00Z'), run_number: 12, label: 'run10' },
      { ...job('b', 0, '2026-01-01T00:00:00Z'), run_number: 9, label: 'RUN9' },
      { ...job('c', 0, '2026-01-01T00:00:00Z'), run_number: 4, label: 'same' },
      { ...job('d', 0, '2026-01-01T00:00:00Z'), run_number: 2, label: 'Same' },
    ];
    expect(applyJobPreferences(jobs, 'name_asc', 0).map(({ id }) => id)).toEqual(['b', 'a', 'd', 'c']);
  });
  it('names a solve that has no run number by its title alone, and sorts it after the numbered runs', () => {
    const unnumbered = { ...job('9f8e7d6c', 0, '2026-01-01T00:00:00Z'), run_number: null, label: 'CAD solve' };
    expect(runDisplayName(unnumbered)).toBe('CAD solve');
    expect(runDisplayName({ ...unnumbered, label: null })).toBe('Run');
    const numbered = { ...job('a', 0, '2026-01-01T00:00:00Z'), run_number: 3, label: 'same' };
    const other = { ...job('b', 0, '2026-01-01T00:00:00Z'), run_number: null, label: 'Same' };
    expect(applyJobPreferences([other, numbered], 'name_asc', 0).map(({ id }) => id)).toEqual(['a', 'b']);
    expect(applyJobPreferences([other, numbered], 'rating_desc', 0).map(({ id }) => id)).toEqual(['a', 'b']);
    expect(applyJobPreferences([numbered, other], 'created_desc', 0).map(({ id }) => id)).toEqual(['a', 'b']);
  });
  it('uses the same untitled fallback in full and short run identities', () => {
    const untitled = { ...job('1a2b3c4d', 0, '2026-01-01T00:00:00Z'), run_number: 123, label: null };
    expect(runDisplayName(untitled)).toBe('Run #123');
    expect(runDisplayName(untitled, 'short')).toBe('Run #123');
    expect(runDisplayName({ ...untitled, cad_source: { document_name: '保存した 🔊 model' } } as JobItem)).toBe('#123 · 保存した 🔊 model');
    expect(runDisplayName({ ...untitled, cad_state: { snapshot: { document_name: 'Old snapshot' } } } as JobItem, 'short')).toBe('Old snapshot');
    expect(untitled.label).toBeNull();

  });
});

describe('angular graticule retirement', () => {
  it('turns off a profile that still holds the old shipped interval', () => {
    const stored = JSON.stringify({ version: 13, preferences: { directivityGuideInterval: 10 } });
    expect(readPreferences(stored).value.directivityGuideInterval).toBe(0);
    expect(readPreferences(stored).migrated).toBe(true);
  });

  it('leaves a deliberately chosen interval alone', () => {
    const stored = JSON.stringify({ version: 13, preferences: { directivityGuideInterval: 15 } });
    expect(readPreferences(stored).value.directivityGuideInterval).toBe(15);
    // Already off stays off, and a profile written at the current version is
    // never migrated at all.
    expect(readPreferences(JSON.stringify({ version: 13, preferences: { directivityGuideInterval: 0 } })).value.directivityGuideInterval).toBe(0);
    expect(readPreferences(JSON.stringify({ version: STORAGE_VERSION, preferences: { directivityGuideInterval: 10 } })).value.directivityGuideInterval).toBe(10);
  });

  it('reads a stored Onshape choice as Fusion while the server does not offer Onshape', () => {
    preferencesStore.update({ cadApplication: 'onshape' });
    expect(preferencesStore.getSnapshot().cadApplication).toBe('onshape');
    preferencesStore.setOnshapeAvailable(false);
    expect(preferencesStore.getSnapshot().cadApplication).toBe('fusion360');
    // The stored choice survives, and a stable snapshot is returned until something changes.
    expect(preferencesStore.getSnapshot()).toBe(preferencesStore.getSnapshot());
    preferencesStore.setOnshapeAvailable(true);
    expect(preferencesStore.getSnapshot().cadApplication).toBe('onshape');
  });
});
