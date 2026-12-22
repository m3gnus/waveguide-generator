// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fetchFemField } from './femField';
import { femFieldFixture } from '../viewport/test-fixtures/femField';

afterEach(() => vi.restoreAllMocks());

describe('FEM result wire route', () => {
  it('requests one frequency/channel and decodes the F5 format', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(femFieldFixture(1000, 'rear'))));
    const controller = new AbortController();
    const field = await fetchFemField('run/id', 1000, 'rear', controller.signal);
    expect(fetchSpy).toHaveBeenCalledWith('/api/results/run%2Fid/fem-field?frequency=1000&channel=rear', { signal: expect.any(AbortSignal) });
    controller.abort();
    expect((fetchSpy.mock.calls[0][1] as RequestInit).signal?.aborted).toBe(true);
    expect(Array.from(field.values.real)).toEqual([1, 2, 3, 4]);
    expect(Array.from(field.values.imag)).toEqual([-1, -2, -3, -4]);
    expect(field.domain.surfaces[0].kind).toBe('rigid');
    expect(field.frequencyHz).toBe(1000);
  });

  it('accepts per-channel voltage normalization and requires the reference voltage', async () => {
    const payload = { ...femFieldFixture(), drive_normalization: 'voltage_rms', transducer_reference_voltage_v: 2.83 };
    const spy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(payload)));
    expect((await fetchFemField('one')).payload.drive_normalization).toBe('voltage_rms');
    spy.mockResolvedValue(new Response(JSON.stringify({ ...payload, transducer_reference_voltage_v: null })));
    await expect(fetchFemField('one')).rejects.toThrow('selection metadata');
    spy.mockResolvedValue(new Response(JSON.stringify({ ...payload, drive_normalization: 'unit_acceleration' })));
    expect((await fetchFemField('one')).payload.drive_normalization).toBe('unit_acceleration');
  });

  it('reports an unavailable/flag-off field', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 404 }));
    await expect(fetchFemField('ordinary')).rejects.toThrow('no saved field');
  });

  it('refuses mismatched axes and non-finite decoded values', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    fetchSpy.mockResolvedValue(new Response(JSON.stringify({ ...femFieldFixture(), channel_id: 'absent' })));
    await expect(fetchFemField('one')).rejects.toThrow('selection metadata');
    fetchSpy.mockResolvedValue(new Response(JSON.stringify({ ...femFieldFixture(), pressure_real: btoa('\x00\x00\xc0\x7f'.repeat(4)) })));
    await expect(fetchFemField('one')).rejects.toThrow('finite');
  });
});
