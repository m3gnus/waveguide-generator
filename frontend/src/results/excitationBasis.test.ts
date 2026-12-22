import { describe, expect, it } from 'vitest';
import { channelExcitationBasis, excitationBasisFactor, withExcitationBasis, withRunExcitationBasis } from './excitationBasis';
import { compareResultChannels, selectResultChannels, splSeries } from './mappers';
import type { ResultPayload } from './types';

const frequencies = [100, 200, 400];
function channel(basis: string, legacy = false): ResultPayload {
  return {
    frequencies,
    spl_on_axis: { frequencies, spl: frequencies.map(f => 80 - (legacy ? 20 * Math.log10(2 * Math.PI * f) : 0)), phase_degrees: frequencies.map(() => legacy ? 90 : 0) },
    metadata: { source_normalization: basis, phase_time_convention: 'exp(+ikr)' },
  };
}
const rms = () => channel('native_rms_velocity');
const acceleration = () => channel('unit_normal_acceleration', true);

describe('stored excitation comparison', () => {
  it('aligns old CAD acceleration magnitude and phase with new RMS CAD', () => {
    const old = acceleration();
    const converted = withExcitationBasis(old, 'rms_velocity')!;
    converted.spl_on_axis!.spl!.forEach(level => expect(level).toBeCloseTo(80, 10));
    expect(converted.spl_on_axis!.phase_degrees).toEqual([0, 0, 0]);
    expect(old.spl_on_axis!.phase_degrees).toEqual([90, 90, 90]);
    const restored = withExcitationBasis(converted, 'acceleration_legacy')!;
    expect(restored.spl_on_axis!.phase_degrees).toEqual(old.spl_on_axis!.phase_degrees);
    restored.spl_on_axis!.spl!.forEach((level, i) => expect(level).toBeCloseTo(old.spl_on_axis!.spl![i]!, 10));
  });
  it('matches server pressure_per_velocity_scale and conjugates engineering factors', () => {
    expect(excitationBasisFactor('acceleration_legacy', 'rms_velocity', 100, 1)).toEqual([0, -2 * Math.PI * 100]);
    expect(excitationBasisFactor('acceleration_legacy', 'rms_velocity', 100, -1)).toEqual([0, 2 * Math.PI * 100]);
    expect(excitationBasisFactor('acceleration_legacy', 'rms_velocity', 0, 1)).toBeNull();
  });
  it('leaves voltage-driven channels unchanged even without a target basis', () => {
    for (const basis of ['native_rms_voltage', 'voltage_driven_driver_lem']) {
      const driven = channel(basis);
      expect(withExcitationBasis(driven, 'rms_velocity')).toBe(driven);
      expect(withExcitationBasis(driven, null)).toBe(driven);
    }
  });
  it('uses the selected comparison channel and primary stored basis', () => {
    const wrapper = { frequencies, channels: { hf: acceleration() } };
    const entries = compareResultChannels(selectResultChannels('old', 'Old CAD', wrapper, 'hf'), rms());
    expect(entries[0].notComparable).toBeUndefined();
    expect(splSeries(entries)[0].data).toEqual(frequencies.map(f => [f, 80]));
  });
  it('marks missing and unrecognized bases not comparable', () => {
    for (const source_normalization of [undefined, 'future']) {
      const unknown = { ...rms(), metadata: { source_normalization } };
      const [entry] = compareResultChannels([{ id: 'old', label: 'Old', result: unknown }], rms());
      expect(entry.notComparable).toContain('not comparable');
    }
  });
  it('converts homogeneous combined fields and retained member responses together', () => {
    const a = acceleration();
    const combined = { ...a, metadata: { ...a.metadata, combine: { members: ['a', 'b'], crossovers_hz: [200], member_responses: { a: { spl: a.spl_on_axis!.spl, phase_degrees: a.spl_on_axis!.phase_degrees } } } } };
    const converted = withRunExcitationBasis({ frequencies, channels: { a, b: a, combined } }, 'rms_velocity')!;
    expect(converted.channels!.combined.spl_on_axis!.spl).toEqual([80, 80, 80]);
    expect((converted.channels!.combined as ResultPayload).metadata!.combine!.member_responses!.a.phase_degrees).toEqual([0, 0, 0]);
  });
  it('converts complex polar fields and phase, and leaves normalized directivity alone', () => {
    const grid = [100, 200], omega = grid.map(f => 2 * Math.PI * f);
    const old = {
      frequencies: grid,
      spl_on_axis: { frequencies: grid, spl: [80, 80], phase_degrees: [90, 90] },
      directivity: { horizontal: omega.map(w => [[0, [0, 1 / w]], [30, -6]]) },
      directivity_phase: { horizontal: grid.map(() => [[0, 90], [30, null]]) },
      metadata: { source_normalization: 'unit_normal_acceleration', phase_time_convention: 'exp(+ikr)',
        spl_on_axis: { plane_reference_spl_db: { horizontal: [70, null], vertical: [60, 61] } } },
    } as unknown as ResultPayload;
    const before = structuredClone(old);
    const converted = withExcitationBasis(old, 'rms_velocity') as ResultPayload;
    const gain = omega.map(w => 20 * Math.log10(w));
    const rows = converted.directivity!.horizontal as unknown as Array<Array<[number, unknown]>>;
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      const [re, im] = row[0][1] as [number, number];
      expect(re).toBeCloseTo(1, 12); expect(im).toBeCloseTo(0, 12);
      expect(row[1]).toEqual([30, -6]);
    }
    expect(converted.directivity_phase!.horizontal).toEqual(grid.map(() => [[0, 0], [30, null]]));
    const levels = (converted.metadata!.spl_on_axis as { plane_reference_spl_db: Record<string, Array<number | null>> }).plane_reference_spl_db;
    expect(levels.horizontal[0]).toBeCloseTo(70 + gain[0], 10);
    expect(levels.horizontal[1]).toBeNull();
    levels.vertical.forEach((db, i) => expect(db).toBeCloseTo([60, 61][i] + gain[i], 10));
    expect(old).toEqual(before);
  });
  /** An acceleration member and a voltage member with the sum the server ships for them. */
  function mixedSum() {
    const a = acceleration();
    const b = channel('native_rms_voltage');
    const settings = { hp: null, lp: null, gain_db: 0, delay_ms: 0 };
    const combined = {
      frequencies,
      directivity: { horizontal: frequencies.map(() => [[0, 0], [30, -6]]) }, directivity_phase: { horizontal: frequencies.map(() => [[0, 0]]) },
      di: { frequencies, di: frequencies.map(() => 6) }, balloon: { theta: [0] },
      spl_on_axis: { frequencies,
        spl: frequencies.map(f => 80 + 20 * Math.log10(Math.hypot(1, 1 / (2 * Math.PI * f)))),
        phase_degrees: frequencies.map(f => Math.atan2(1 / (2 * Math.PI * f), 1) * 180 / Math.PI) },
      metadata: { phase_time_convention: 'exp(+ikr)', radiated_power: { watts: frequencies.map(() => 1) }, combine: { members: ['a', 'b'], crossovers_hz: [null], channels: { a: settings, b: settings } } },
    };
    return { a, b, combined: combined as unknown as ResultPayload };
  }
  it('rebuilds a mixed prescribed/voltage sum from each member in the target basis', () => {
    const { a, b, combined } = mixedSum();
    const before = structuredClone(combined);
    const converted = withRunExcitationBasis({ frequencies, channels: { a, b, combined } }, 'rms_velocity')!;
    const result = converted.channels!.combined as ResultPayload;
    expect(result.metadata!.excitation_comparison_on_axis_only).toBe(true);
    expect(result.spl_on_axis!.frequencies).toEqual(frequencies);
    expect(result.spl_on_axis!.spl).toHaveLength(frequencies.length);
    expect(result.spl_on_axis!.phase_degrees).toHaveLength(frequencies.length);
    result.spl_on_axis!.spl!.forEach(db => expect(db).toBeCloseTo(80 + 20 * Math.log10(2), 10));
    result.spl_on_axis!.phase_degrees!.forEach(phase => expect(phase).toBeCloseTo(0, 10));
    expect(converted.channels!.b).toBe(b);
    // Nothing here can rebuild angular or power data, so none of it may survive.
    expect([result.directivity, result.directivity_phase, result.di, (result as { balloon?: unknown }).balloon]).toEqual([undefined, undefined, undefined, undefined]);
    expect(result.metadata).not.toHaveProperty('radiated_power');
    expect(combined).toEqual(before);
  });

  it('refuses a mixed sum of the right level and the wrong phase', () => {
    const { a, b, combined } = mixedSum();
    const axis = combined.spl_on_axis!;
    const turned = { ...combined, spl_on_axis: { ...axis, phase_degrees: axis.phase_degrees!.map((degrees, i) => i === 1 ? degrees! - 180 : degrees) } };
    const converted = withRunExcitationBasis({ frequencies, channels: { a, b, combined: turned } }, 'rms_velocity')!;
    expect(Object.keys(converted.channels!)).toEqual(['a', 'b']);
    converted.channels!.a.spl_on_axis!.spl!.forEach(level => expect(level).toBeCloseTo(80, 10));
  });

  it('withholds a mixed combined field whose prescribed members need conversion', () => {
    const combined = { ...rms(), metadata: { combine: { members: ['a', 'b'], crossovers_hz: [200] } } };
    const converted = withRunExcitationBasis({ frequencies, channels: { a: acceleration(), b: channel('native_rms_voltage'), combined } }, 'rms_velocity')!;
    expect(converted.channels!.combined).toBeUndefined();
    expect(converted.channels!.b.metadata!.source_normalization).toBe('native_rms_voltage');
  });
});

it('never converts a voltage-driven LEM channel that kept a prescribed tag', () => {
  expect(channelExcitationBasis({ metadata: { source_normalization: 'native_rms_velocity', impedance_drive: 'voltage' } } as never)).toBe('voltage');
});
