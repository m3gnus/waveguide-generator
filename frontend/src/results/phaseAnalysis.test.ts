import { describe, expect, it } from 'vitest';
import {
  deEmbeddedPhaseRadians,
  displayPhaseDegrees,
  groupDelayMilliseconds,
  hasOnAxisPhase,
  median,
  phaseUnwrapIsResolved,
  passbandWeights,
  propagationReference,
  weightedLinearFit,
} from './phaseAnalysis';
import { buildOnAxisFrd } from './frd';
import { phaseSeries } from './mappers';
import { engineeringDisplayPhase } from './phaseConvention';
import type { ResultPayload } from './types';

const SPEED = 343;
const DISTANCE = 2;

/** A result whose observation metadata supports propagation de-embedding. */
function result(overrides: Partial<ResultPayload> = {}): ResultPayload {
  return {
    frequencies: [],
    metadata: {
      phase_time_convention: 'exp(+ikr)',
      observation: { effective_distance_m: DISTANCE, sound_speed_m_per_s: SPEED },
    },
    ...overrides,
  } as ResultPayload;
}

/**
 * Phase of a source at `distance` plus an extra `delaySeconds`, wrapped the way
 * the solver reports it. Under exp(+ikr) the phase grows as +kr.
 */
function wrappedPhaseDegrees(frequencies: number[], delaySeconds: number): number[] {
  return frequencies.map((frequency) => {
    const radians = 2 * Math.PI * frequency * (DISTANCE / SPEED + delaySeconds);
    const wrapped = ((radians + Math.PI) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) - Math.PI;
    return wrapped * 180 / Math.PI;
  });
}

const SWEEP = Array.from({ length: 60 }, (_, index) => 200 * 1.06 ** index);

describe('propagation reference', () => {
  it('reads distance, sound speed and spatial sign from the result contract', () => {
    expect(propagationReference(result())).toEqual({ distanceM: DISTANCE, speedOfSoundMps: SPEED, spatialSign: 1 });
  });

  it('refuses a result whose convention tag is unknown, rather than guessing a sign', () => {
    expect(propagationReference(result({
      metadata: { phase_time_convention: 'something-new', observation: { effective_distance_m: 2, sound_speed_m_per_s: 343 } },
    } as Partial<ResultPayload>))).toBeNull();
  });

  it('has no reference without observation metadata', () => {
    expect(propagationReference({ frequencies: [] } as ResultPayload)).toBeNull();
  });
});

describe('phase de-embedding', () => {
  it('recovers a linear residual from wrapped phase', () => {
    const delay = 0.0004;
    const points = deEmbeddedPhaseRadians(
      { frequencies: SWEEP, phaseDegrees: wrappedPhaseDegrees(SWEEP, delay) },
      propagationReference(result()),
    );
    expect(points).toHaveLength(SWEEP.length);
    // The propagation term is gone, so what remains is 2*pi*f*delay, unwrapped
    // and monotone rather than sawtoothed.
    points.forEach(({ frequencyHz, value }) => {
      expect(value).toBeCloseTo(2 * Math.PI * frequencyHz * delay, 6);
    });
  });

  it('drops null phase samples rather than interpolating a branch across the gap', () => {
    const frequencies = [100, 200, 300];
    const points = deEmbeddedPhaseRadians({ frequencies, phaseDegrees: [10, null, 30] }, null);
    expect(points.map(({ frequencyHz }) => frequencyHz)).toEqual([100, 300]);
  });

  it('leaves the phase alone when no reference is available', () => {
    const points = deEmbeddedPhaseRadians({ frequencies: [1_000], phaseDegrees: [90] }, null);
    expect(points[0].value).toBeCloseTo(Math.PI / 2, 12);
  });
});

describe('group delay', () => {
  it('reports a pure excess delay in milliseconds, time-of-flight removed', () => {
    const delay = 0.00025;
    const points = groupDelayMilliseconds(
      { frequencies: SWEEP, phaseDegrees: wrappedPhaseDegrees(SWEEP, delay) },
      propagationReference(result()),
    );
    expect(points).toHaveLength(SWEEP.length);
    points.forEach(({ value }) => expect(value).toBeCloseTo(delay * 1_000, 6));
  });

  it('refuses a sweep too coarse to unwrap rather than drawing a fabricated curve', () => {
    // Without de-embedding, a 2 m path advances the phase by about two full
    // turns between adjacent log-spaced samples. The unwrap cannot recover the
    // branch, so a group delay derived from it would be confidently wrong.
    const aliased = deEmbeddedPhaseRadians({ frequencies: SWEEP, phaseDegrees: wrappedPhaseDegrees(SWEEP, 0) }, null);
    expect(phaseUnwrapIsResolved(aliased, null)).toBe(false);
    expect(groupDelayMilliseconds({ frequencies: SWEEP, phaseDegrees: wrappedPhaseDegrees(SWEEP, 0) }, null)).toEqual([]);
  });

  it('refuses a referenced sweep whose widest step may hide half a turn', () => {
    const reference = { spatialSign: 1 as const, distanceM: 0, speedOfSoundMps: SPEED };
    const samples = { frequencies: [100, 200, 16_000], phaseDegrees: [0, 179, -2] };
    expect(phaseUnwrapIsResolved(deEmbeddedPhaseRadians(samples, reference), reference)).toBe(false);
    expect(groupDelayMilliseconds(samples, reference)).toEqual([]);
  });

  it('accepts the same sweep once the propagation term is de-embedded', () => {
    const resolved = deEmbeddedPhaseRadians(
      { frequencies: SWEEP, phaseDegrees: wrappedPhaseDegrees(SWEEP, 0.00025) },
      propagationReference(result()),
    );
    expect(phaseUnwrapIsResolved(resolved, propagationReference(result()))).toBe(true);
  });

  it('yields nothing from fewer than three samples, however well they unwrap', () => {
    const reference = propagationReference(result());
    const samples = (count: number) => ({ frequencies: SWEEP.slice(0, count), phaseDegrees: wrappedPhaseDegrees(SWEEP.slice(0, count), 0.00025) });
    expect(phaseUnwrapIsResolved(deEmbeddedPhaseRadians(samples(2), reference), reference)).toBe(true);
    expect(groupDelayMilliseconds(samples(2), reference)).toEqual([]);
    expect(groupDelayMilliseconds(samples(3), reference)).toHaveLength(3);
  });

  it('does not catch a residual that aliases so badly it under-reports itself', () => {
    // A known and documented limitation, pinned so a future strengthening of
    // the check is a deliberate change rather than an accident. The residual
    // delay is estimated from the same unwrap it is meant to validate, so a
    // 20 ms delay sampled far too coarsely looks like a ~0 ms one and passes.
    // Requiring a propagation reference is what keeps this unreachable in
    // practice: real excess delays are a fraction of a millisecond.
    const coarse = [1_000, 1_400, 1_960, 2_744, 3_842];
    const points = groupDelayMilliseconds(
      { frequencies: coarse, phaseDegrees: wrappedPhaseDegrees(coarse, 0.02) },
      propagationReference(result()),
    );
    expect(points).not.toEqual([]);
    expect(Math.abs(points[0].value)).toBeLessThan(1);
  });
});

describe('display phase', () => {
  it('detrends a pure delay to a flat trace', () => {
    const frequencies = SWEEP;
    const points = displayPhaseDegrees(
      { frequencies, phaseDegrees: wrappedPhaseDegrees(frequencies, 0.0004) },
      frequencies.map(() => 90),
      propagationReference(result()),
    );
    // A constant group delay is exactly the slope the weighted fit removes, so
    // nothing should be left: this is what makes the curve readable.
    expect(points.map(({ frequencyHz }) => frequencyHz)).toEqual(frequencies);
    points.forEach(({ value }) => expect(Math.abs(value)).toBeLessThan(1e-6));
  });

  it('keeps a deviation that is not a constant delay', () => {
    const frequencies = SWEEP;
    const phase = wrappedPhaseDegrees(frequencies, 0.0004);
    const bumped = phase.map((value, index) => index === 30 ? value + 40 : value);
    const points = displayPhaseDegrees(
      { frequencies, phaseDegrees: bumped },
      frequencies.map(() => 90),
      propagationReference(result()),
    );
    expect(Math.abs(points[30].value)).toBeGreaterThan(20);
  });

  it('falls back to a median offset when SPL cannot weight the fit', () => {
    const frequencies = [100, 200, 300];
    const points = displayPhaseDegrees({ frequencies, phaseDegrees: [10, 20, 30] }, [], null);
    expect(points.map(({ frequencyHz }) => frequencyHz)).toEqual(frequencies);
    points.map(({ value }) => value).forEach((value, index) => expect(value).toBeCloseTo([-10, 0, 10][index], 9));
  });

  it('keeps each level with its own frequency after a phase sample is dropped', () => {
    // 400 Hz is 60 dB down, so the slope comes from 100 and 300 Hz alone.
    const points = displayPhaseDegrees({ frequencies: [100, 200, 300, 400], phaseDegrees: [10, null, 30, 80] }, [90, 90, 90, 30], null);
    expect(points.map(({ frequencyHz }) => frequencyHz)).toEqual([100, 300, 400]);
    points.forEach(({ value }, index) => expect(value).toBeCloseTo([0, 0, 40][index], 9));
  });

  it('returns nothing when there is no phase at all', () => {
    expect(displayPhaseDegrees({ frequencies: [100], phaseDegrees: [null] }, [], null)).toEqual([]);
  });
});

describe('passband weighting', () => {
  it('weights only within 12 dB of the peak', () => {
    const weights = passbandWeights([90, 89, 40], 3);
    expect(weights).not.toBeNull();
    expect(weights![0]).toBeCloseTo(1, 12);
    expect(weights![1]).toBeGreaterThan(0);
    expect(weights![2]).toBe(0);
  });

  it('widens to every finite sample when the 12 dB band is too narrow to fit', () => {
    const weights = passbandWeights([90, 40, 20], 3);
    expect(weights!.every((weight) => weight > 0)).toBe(true);
  });

  it('declines to weight when fewer than two levels are present', () => {
    expect(passbandWeights([90], 1)).toBeNull();
    expect(passbandWeights([], 3)).toBeNull();
  });
});

describe('weighted linear fit', () => {
  it('recovers a known slope and intercept', () => {
    const x = [1, 2, 3, 4];
    const y = x.map((value) => 3 * value + 7);
    const { slope, intercept } = weightedLinearFit(x, y, [1, 1, 1, 1]);
    expect(slope).toBeCloseTo(3, 12);
    expect(intercept).toBeCloseTo(7, 12);
  });

  it('degenerates safely when every weight is zero', () => {
    expect(weightedLinearFit([1, 2], [1, 2], [0, 0])).toEqual({ slope: 0, intercept: 0 });
  });
});

describe('phase availability', () => {
  it('detects usable phase and rejects an all-null block', () => {
    expect(hasOnAxisPhase([null, 12])).toBe(true);
    expect(hasOnAxisPhase([null, null])).toBe(false);
    expect(hasOnAxisPhase(undefined)).toBe(false);
  });
});

describe('median matches numpy', () => {
  it('averages the two middle values on an even count', () => {
    // The detrending fallback subtracts this, so taking the upper middle
    // instead offsets the whole on-screen curve against the exported PNG.
    expect(median([1, 2, 3, 4])).toBe(2.5);
    expect(median([4, 1, 3, 2])).toBe(2.5);
  });

  it('takes the middle value on an odd count, and zero on an empty one', () => {
    expect(median([3, 1, 2])).toBe(2);
    expect(median([])).toBe(0);
  });
});

describe('group delay sign follows the spatial convention', () => {
  const sweep = Array.from({ length: 40 }, (_, index) => 300 * 1.06 ** index);

  it('reports a positive delay as positive under exp(-ikr) too', () => {
    // Latent: no server writer emits a negative-spatial tag today. But the sign
    // belongs to the tag, and under exp(-ikr) a delay is a *falling* phase, so
    // the raw dφ/dω would render a real +0.3 ms as -0.3 ms.
    const delaySeconds = 0.0003;
    const phaseDegrees = sweep.map((frequency) => {
      const radians = -2 * Math.PI * frequency * (DISTANCE / SPEED + delaySeconds);
      const wrapped = ((radians + Math.PI) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) - Math.PI;
      return wrapped * 180 / Math.PI;
    });
    const negative = result({ metadata: {
      phase_time_convention: 'exp(-ikr)',
      observation: { effective_distance_m: DISTANCE, sound_speed_m_per_s: SPEED },
    } } as Partial<ResultPayload>);
    const reference = propagationReference(negative);
    expect(reference?.spatialSign).toBe(-1);
    const delays = groupDelayMilliseconds({ frequencies: sweep, phaseDegrees }, reference);
    expect(delays.length).toBe(sweep.length);
    delays.forEach(({ value }) => expect(value).toBeCloseTo(0.3, 6));
  });

  it('is unchanged under exp(+ikr), which is what every current result tags', () => {
    const delays = groupDelayMilliseconds(
      { frequencies: sweep, phaseDegrees: wrappedPhaseDegrees(sweep, 0.0003) },
      propagationReference(result()),
    );
    delays.forEach(({ value }) => expect(value).toBeCloseTo(0.3, 6));
  });
});

describe('screen phase agrees with the FRD', () => {
  // A horn whose acoustic centre is 100 mm behind the 2 m reference, plus a
  // resonance-like bump the detrend cannot remove.
  const c = 343;
  const frequencies = Array.from({ length: 41 }, (_, index) => 200 * 10 ** (index / 40));
  const bumpDeg = (frequency: number) => 40 * Math.exp(-((Math.log2(frequency / 900)) ** 2) / 0.1);
  const wrap = (degrees: number) => ((degrees % 360) + 540) % 360 - 180;
  const result: ResultPayload = {
    frequencies,
    spl_on_axis: {
      frequencies,
      spl: frequencies.map(() => 90),
      // Raw exp(+ikr): a later arrival and a lagging bump both *raise* the stored angle.
      phase_degrees: frequencies.map((frequency) => wrap(360 * frequency * 2.1 / c + bumpDeg(frequency))),
    },
    metadata: {
      phase_time_convention: 'exp(+ikr)',
      observation: { effective_distance_m: 2, sound_speed_m_per_s: c },
    },
  };

  it('draws exactly the FRD phase, detrended the same way', () => {
    const frdPhase = buildOnAxisFrd(result).trim().split('\n')
      .filter((line) => !line.startsWith('*')).map((line) => Number(line.split('\t')[2]));
    const expected = displayPhaseDegrees({ frequencies, phaseDegrees: frdPhase }, result.spl_on_axis!.spl ?? [], null);
    const [shown] = phaseSeries([{ id: 'run', label: 'run', result }]);
    expect(shown.points).toHaveLength(expected.length);
    shown.points.forEach(([, value], index) => expect(value).toBeCloseTo(expected[index].value, 3));
  });

  it('shows a later arrival as a phase lag on screen and in the FRD', () => {
    const shown = engineeringDisplayPhase(result);
    const deEmbedded = deEmbeddedPhaseRadians({ frequencies, phaseDegrees: shown.phaseDegrees }, shown.reference);
    const frdPhase = buildOnAxisFrd(result).trim().split('\n')
      .filter((line) => !line.startsWith('*')).map((line) => Number(line.split('\t')[2]));
    // 0.1 m excess path at 200 Hz: about -21 deg, before the small bump.
    expect(deEmbedded[0].value * 180 / Math.PI).toBeLessThan(0);
    expect(Math.sign(frdPhase[0])).toBe(Math.sign(deEmbedded[0].value));
    expect(deEmbedded[deEmbedded.length - 1].value).toBeLessThan(deEmbedded[0].value);
  });

  it('leaves raw phase unconverted when the convention tag is unknown, as the FRD does', () => {
    const untagged = { ...result, metadata: { observation: result.metadata!.observation } };
    const shown = engineeringDisplayPhase(untagged);
    expect(shown.reference).toBeNull();
    expect(shown.phaseDegrees).toEqual(untagged.spl_on_axis!.phase_degrees);
  });
});
