import { beforeEach, expect, it } from 'vitest';
import { exteriorTransducerError, parseExteriorTransducer } from '../stores/exteriorTransducer';
import { resetCadReturnStore, useCadReturnStore } from '../stores/cadReturn';
import { resetSolveOptionsStore, useImportedSolveOptionsStore } from '../stores/solveOptions';
import { buildImportedSubmission, exteriorModeBlocker, resolveExteriorDriverPolicy, undrivenChannels } from './importedSubmission';
import { buildCadProjectSetup } from '../shell/cadSetupPublisher';
import { retainCadDraft, waitForCadProjectSettings } from '../stores/cadProjectSettings';
import { workspaceModeStore } from '../stores/workspaceMode';

const form = { version: 1, motion_axis: [1, 2, 3] as [number, number, number],
  re_ohm: 6, le_h: .0005, bl_n_per_a: 7, mmd_kg: .02, cms_m_per_n: .001, rms_n_s_per_m: 1.5 };
const inputs = { mms_g: 30, driver_id: 'library:driver', derived_mmd: {
  method: 'mms_free_air' as const, mms_g: 30, sd_cm2: 132, mmd_kg: .02,
  correction_kg: .01, correction_fraction: 1 / 3, rho_kg_m3: 1.2041 } };
beforeEach(() => { resetCadReturnStore(); resetSolveOptionsStore(); });

function enable() {
  useImportedSolveOptionsStore.getState().setEngine('beat-metal');
  useCadReturnStore.setState({ driveChannels: [{ id: 'd', source_ids: ['s'], motion: 'normal' }], combineEnabled: false,
    ingestRecord: { ingest_id: 'fixture', manifest_sha256: 'm', artifact_sha256: 'a', polar_grid_derivation: {}, findings: [] } as never,
    meshSizes: { ...useCadReturnStore.getState().meshSizes, source_size_mm: { s: 3 } }, needsIngest: false, driveVoltageV: 5.66 });
  useCadReturnStore.getState().setExteriorTransducer('d', form);
}

it('uses explicit SI values and voltage while omitting legacy LEM', () => {
  enable();
  expect(exteriorModeBlocker(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState())).toBeNull();
  const wire = buildImportedSubmission();
  expect(wire.geometry.drive_channels[0]).toEqual({ id: 'd', source_ids: ['s'], motion: 'axial', exterior_transducer: form });
  expect(wire.geometry.drive_voltage_v).toBe(5.66);
  expect(undrivenChannels(useCadReturnStore.getState())).toEqual([]);
  useCadReturnStore.getState().setChannelMotion('d', 'normal');
  expect(useCadReturnStore.getState().driveChannels[0].motion).toBe('axial');
  useCadReturnStore.getState().setExteriorTransducer('d', undefined);
  expect(buildImportedSubmission().geometry.drive_channels[0]).not.toHaveProperty('exterior_transducer');
});

it('never silently drops incomplete or unknown saved physics', () => {
  enable();
  for (const value of [{ version: 1, motion_axis: [0, 0, 1] }, { ...form, mmd_kg: 0 }, { ...form, mms_kg: .02 }]) {
    const parsed = parseExteriorTransducer(value);
    expect(exteriorTransducerError(parsed)).not.toBeNull();
    useCadReturnStore.getState().setExteriorTransducer('d', parsed);
    expect(() => buildImportedSubmission()).toThrow();
  }
  expect(parseExteriorTransducer(form)).toEqual(form);
});

it('admits hybrid jobs and automatic engine selection, and refuses adaptive jobs', () => {
  enable();
  useImportedSolveOptionsStore.getState().setEngine('auto');
  expect(buildImportedSubmission().options.engine).toBe('auto');
  useImportedSolveOptionsStore.getState().setEngine('beat-cpu');
  useCadReturnStore.setState({ driveChannels: [...useCadReturnStore.getState().driveChannels, { id: 'ideal', source_ids: ['other'], motion: 'normal' }] });
  expect(buildImportedSubmission().geometry.drive_channels).toHaveLength(2);
  useCadReturnStore.setState({ driveChannels: useCadReturnStore.getState().driveChannels.slice(0, 1) });
  useImportedSolveOptionsStore.getState().setAdaptiveFrequencySampling(true);
  expect(() => buildImportedSubmission()).toThrow('adaptive');
});

it('publishes and restores the exact opt-in setup and voltage', () => {
  enable();
  useCadReturnStore.setState({ selectedBundle: { sources: [{ id: 's', role: 'LF', required: true }] } as never });
  const setup = buildCadProjectSetup(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState(), 'lineage')!;
  expect(setup.setup.geometry.drive_channels).toEqual(buildImportedSubmission().geometry.drive_channels);
  expect(setup.setup.geometry.drive_voltage_v).toBe(5.66);
});

it('requires clearing the mechanical coordinate before source reassignment', () => {
  enable();
  useCadReturnStore.setState({ selectedBundle: { sources: [{ id: 's', defaultDriveChannelId: 'd' }] } as never });
  useCadReturnStore.getState().setSourceChannel('s', 'different');
  expect(useCadReturnStore.getState().driveChannels[0]).toEqual({ id: 'd', source_ids: ['s'], motion: 'axial', exterior_transducer: form });
});

const semi = { enabled: true, re_prime_ohm: 5.5, leb_h: .0001, le_h: .002, ke_semi_h: .03, rss_ohm: 20 };

it('passes and persists v2 physical models with a declared Sd', () => {
  enable();
  const extended = { ...form, version: 2, power_w: 100, xmax_mm: 2, sd_m2: .0132, semi_inductance: semi,
    lumped_sealed_rear_chamber: { enabled: true, volume_m3: .01 } };
  useCadReturnStore.getState().setExteriorTransducer('d', extended, inputs);
  expect(parseExteriorTransducer(JSON.parse(JSON.stringify(extended)))).toEqual(extended);
  expect(exteriorTransducerError(extended)).toBeNull();
  expect(buildImportedSubmission().geometry.drive_channels[0].exterior_transducer).toEqual(extended);
  expect(buildImportedSubmission().geometry.drive_channels[0].exterior_driver_inputs).toEqual(inputs);
  useCadReturnStore.setState({ selectedBundle: { sources: [{ id: 's', role: 'LF', required: true }] } as never });
  const setup = buildCadProjectSetup(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState(), 'lineage')!;
  const savedChannels = setup.setup.geometry.drive_channels as Array<{ exterior_transducer: unknown }>;
  const saved = JSON.parse(JSON.stringify(savedChannels[0].exterior_transducer));
  expect(parseExteriorTransducer(saved)).toEqual(extended);
  // Switching models off retains their editable values in a setup.
  const disabled = { ...extended, semi_inductance: { ...semi, enabled: false },
    lumped_sealed_rear_chamber: { enabled: false, volume_m3: .01 } };
  expect(parseExteriorTransducer(disabled)).toEqual(disabled);
  expect(exteriorTransducerError(disabled)).toBeNull();
  expect(parseExteriorTransducer(form)).toEqual(form);
});

it('blocks malformed, incomplete and unsupported v2 options rather than dropping them', () => {
  enable();
  for (const options of [
    { power_w: 0 },
    { power_w: true },
    { xmax_mm: -1 },
    { xmax_mm: Infinity },
    { semi_inductance: { enabled: true } },
    { semi_inductance: { ...semi, enabled: 1 } },
    { semi_inductance: { ...semi, le_h: 0 } },
    { semi_inductance: { ...semi, ke_semi_h: -1 } },
    { semi_inductance: { ...semi, leb_h: Infinity } },
    { semi_inductance: { ...semi, rss_ohm: true } },
    { semi_inductance: { ...semi, extra: 1 } },
    { lumped_sealed_rear_chamber: { enabled: true } },
    { lumped_sealed_rear_chamber: { enabled: true, volume_m3: 0 } },
    { lumped_sealed_rear_chamber: { enabled: true, volume_m3: .01, projected_area_m2: .02 } },
    { lumped_sealed_rear_chamber: null },
  ]) {
    const parsed = parseExteriorTransducer({ ...form, version: 2, ...options });
    expect(exteriorTransducerError(parsed)).not.toBeNull();
    useCadReturnStore.getState().setExteriorTransducer('d', parsed);
    expect(() => buildImportedSubmission()).toThrow();
  }
});

it('restores v2 driver options through the durable CAD draft parser', async () => {
  localStorage.clear();
  workspaceModeStore.setImportedInput('cad');
  const bundle = { name: 'driver.wgreturn', bundlePath: 'wgreturn/driver.wgreturn', modifiedAt: '2026-08-11T00:00:00Z', readable: true,
    documentName: 'Driver', requestId: null, sourceCount: 1, instanceCount: 1,
    sources: [{ id: 's', role: 'LF', required: true, suggestedResolutionMm: 3, defaultDriveChannelId: 'd' }] };
  const fetcher = async () => new Response(JSON.stringify({ setup: null, revision_id: null }));
  useCadReturnStore.getState().selectBundle(bundle, 'driver-project', false, fetcher);
  expect(await waitForCadProjectSettings()).toBe(true);
  const extended = { ...form, version: 2, power_w: 100, xmax_mm: 2, sd_m2: .0132, semi_inductance: semi,
    lumped_sealed_rear_chamber: { enabled: true, volume_m3: .01 } };
  useCadReturnStore.getState().setExteriorTransducer('d', extended, inputs);
  expect(retainCadDraft()).not.toBeNull();
  resetCadReturnStore();
  useCadReturnStore.getState().selectBundle(bundle, 'driver-project', false, fetcher);
  expect(await waitForCadProjectSettings()).toBe(true);
  expect(useCadReturnStore.getState().driveChannels[0].exterior_transducer).toEqual(extended);
  expect(useCadReturnStore.getState().driveChannels[0].exterior_driver_inputs).toEqual(inputs);
  localStorage.clear();
});


it.each(['auto', 'beat-cpu', 'beat-metal', 'beat-cuda', 'beat-rocm'] as const)(
  'admits full FEM driver submissions and setup publication on %s', (engine) => {
    enable();
    useImportedSolveOptionsStore.getState().setEngine(engine);
    useCadReturnStore.setState({
      ingestRecord: { ...useCadReturnStore.getState().ingestRecord!,
        evidence: { fem_regions: [{ region_id: 'air' }] } },
      exteriorOnly: false,
      driveChannels: [...useCadReturnStore.getState().driveChannels,
        { id: 'ideal-fem', source_ids: [], motion: 'normal' }],
    });
    expect(exteriorModeBlocker(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState())).toBeNull();
    expect(buildImportedSubmission().options.engine).toBe(engine);
    useCadReturnStore.setState({ selectedBundle: { sources: [{ id: 's', role: 'LF', required: true }] } as never });
    const setup = buildCadProjectSetup(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState(), 'lineage');
    expect(setup).not.toBeNull();
    expect(setup!.setup.geometry.drive_channels).toHaveLength(2);
    useCadReturnStore.setState({ exteriorOnly: true });
    expect(exteriorModeBlocker(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState())).not.toBeNull();
  },
);

it.each(['beat-cuda', 'beat-rocm'] as const)('keeps non-FEM driver restrictions on %s', (engine) => {
  enable();
  useImportedSolveOptionsStore.getState().setEngine(engine);
  expect(exteriorModeBlocker(useCadReturnStore.getState(), useImportedSolveOptionsStore.getState()))
    .toBe('Choose BEAT CPU, BEAT Metal or Metal-BEM for coupled exterior drivers.');
});

it.each(['bempp', 'beat-cuda', 'beat-rocm'] as const)('blocks unsupported drivers for every origin on %s', engine => {
  enable();
  const channels = useCadReturnStore.getState().driveChannels;
  const before = structuredClone(channels);
  const coupled = resolveExteriorDriverPolicy(channels, { engine }, 'cad');
  expect(coupled.blocker).toBe('Choose BEAT CPU, BEAT Metal or Metal-BEM for coupled exterior drivers.');
  expect(coupled.channels).toEqual(before);
  const fixed = resolveExteriorDriverPolicy(channels, { engine }, 'assembly');
  expect(fixed.blocker).toContain('cannot solve the woofer drivers. Choose BEAT CPU, BEAT Metal or Metal-BEM under Solver');
  expect(fixed.notice).toBeNull();
  expect(fixed.channels).toEqual(before);
  expect(channels).toEqual(before);
});

it('round-trips v2 Sd without altering v1 readers or allowing invalid Sd', async () => {
  const { parseExteriorTransducer, normalizeExteriorOptions, prefillExteriorDriver, exteriorTransducerError } = await import('../stores/exteriorTransducer');
  const original = { ...form };
  const filled = prefillExteriorDriver(original, { sd_cm2: 220, mms_g: 30 });
  expect(filled).toMatchObject({ version: 2, sd_m2: .022, mmd_kg: original.mmd_kg });
  expect(parseExteriorTransducer(filled)).toEqual(filled);
  expect(prefillExteriorDriver(filled, { sd_cm2: 500 })).toEqual(filled);
  expect(exteriorTransducerError({ ...filled, sd_m2: -1 })).toContain('positive Sd');
  expect(exteriorTransducerError({ ...filled, version: 1 })).toBe('WG cannot read this driver’s saved values. Clear the driver and enter it again.');
  expect(parseExteriorTransducer({ ...filled, sd_m2: 'bad' }).version).toBe(0);
  expect(normalizeExteriorOptions({ ...filled, sd_m2: undefined }).version).toBe(1);
  expect(prefillExteriorDriver({ version: 1, motion_axis: [0, 0, 1] }, { sd_cm2: 55, re_ohm: 6,
    mmd_g: 20, mms_g: 99, rms_kg_per_s: 1.5, le_mh: .5 })).toMatchObject({
    sd_m2: .0055, version: 2, re_ohm: 6, mmd_kg: .02, rms_n_s_per_m: 1.5, le_h: .0005 });
});

it('replaces driver A with driver B values and clears fields absent from B', async () => {
  const { prefillExteriorDriver } = await import('../stores/exteriorTransducer');
  const a = prefillExteriorDriver(form, { sd_cm2: 220, re_ohm: 6, le_mh: .5, bl_t_m: 7,
    mmd_g: 20, cms_m_per_n: .001, rms_kg_per_s: 1.5, power_w: 100, xmax_mm: 2 }, { replace: true });
  const b = prefillExteriorDriver(a, { sd_cm2: 55, re_ohm: 4, le_mh: 0, bl_t_m: 8,
    mmd_g: 12, cms_m_per_n: .002, rms_kg_per_s: 2 }, { replace: true });
  expect(b).toEqual({ version: 2, motion_axis: form.motion_axis, sd_m2: .0055,
    re_ohm: 4, le_h: 0, bl_n_per_a: 8, mmd_kg: .012, cms_m_per_n: .002, rms_n_s_per_m: 2 });
  expect(b).not.toHaveProperty('power_w');
  expect(b).not.toHaveProperty('xmax_mm');
});

it('blocks a lumped rear chamber without a declared Sd', () => {
  const base = {
    version: 2, motion_axis: [0, 0, 1] as [number, number, number], re_ohm: 3.3, le_h: 0.00029, bl_n_per_a: 7.9,
    mmd_kg: 0.0397, cms_m_per_n: 0.00086, rms_n_s_per_m: 1.25,
    lumped_sealed_rear_chamber: { enabled: true, volume_m3: 0.002 },
  };
  expect(exteriorTransducerError(base)).toContain('Enter Sd in the driver options');
  expect(exteriorTransducerError({ ...base, sd_m2: 0.0132 })).toBeNull();
  expect(exteriorTransducerError({ ...base, lumped_sealed_rear_chamber: { enabled: false } })).toBeNull();
});

it('preserves gap-fill options but clears semi-inductance when replacing a driver', async () => {
  const { prefillExteriorDriver } = await import('../stores/exteriorTransducer');
  const previous = { ...form, version: 2, semi_inductance: { enabled: true, re_prime_ohm: 5, leb_h: .001,
    le_h: .002, ke_semi_h: .003, rss_ohm: 4 }, lumped_sealed_rear_chamber: { enabled: true, volume_m3: .01 } };
  expect(prefillExteriorDriver(previous, { sd_cm2: 200 }).semi_inductance).toEqual(previous.semi_inductance);
  const replaced = prefillExteriorDriver(previous, { sd_cm2: 200 }, { replace: true });
  expect(replaced).not.toHaveProperty('semi_inductance');
  expect(replaced.lumped_sealed_rear_chamber).toEqual(previous.lumped_sealed_rear_chamber);
  expect(replaced.motion_axis).toEqual(previous.motion_axis);
});

it.each(['auto', 'beat-cpu', 'beat-metal', 'metal'] as const)('couples exterior and wired drivers on %s', engine => {
  enable();
  const channels = useCadReturnStore.getState().driveChannels;
  for (const origin of ['cad', 'assembly'] as const) {
    for (const wiring of [false, true]) {
      const policy = resolveExteriorDriverPolicy(channels, { engine }, origin, false, wiring);
      expect(policy.coupled).toBe(true);
      expect(policy.blocker).toBeNull();
    }
  }
});

it('keeps FEM drivers on BEAT, and wired FEM drivers on BEAT CPU or BEAT Metal', () => {
  enable();
  const channels = useCadReturnStore.getState().driveChannels;
  const fem = resolveExteriorDriverPolicy(channels, { engine: 'metal' }, 'cad', true);
  expect(fem.coupled).toBe(false);
  expect(fem.blocker).toBe('Choose Auto or BEAT CPU, BEAT Metal, BEAT CUDA or BEAT ROCm for FEM drivers.');
  for (const engine of ['beat-cuda', 'beat-rocm'] as const) {
    expect(resolveExteriorDriverPolicy(channels, { engine }, 'cad', true).coupled).toBe(true);
  }
  for (const engine of ['metal', 'beat-cuda'] as const) {
    expect(resolveExteriorDriverPolicy(channels, { engine }, 'cad', true, true).blocker)
      .toBe('Wired FEM drivers need BEAT CPU or BEAT Metal; choose Automatic or one of them in Advanced, or remove the wiring.');
  }
});
