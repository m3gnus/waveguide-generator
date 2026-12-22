import { keepRefusalOriginals, LOST_CONTACT, ProgramFault } from '../api/httpError';
import { Box3, Vector3 } from 'three';
import { describe, expect, it, vi } from 'vitest';
import {
  FIELD_PLANE_HEADER_VERSION,
  FIELD_PLANE_ORDERING,
  FieldPlaneHttpError,
  type FieldPlaneRequest,
  type FieldPlaneSpec,
  type DecodedFieldPlane,
} from '../api/fieldPlane';
import type { ResultData } from '../api/results';
import type { FrameScene } from './frameScene';
import { DEFAULT_VIEWER_PREFERENCES } from '../viewerprefs/viewerPreferences';
import { maxFieldSplDb } from './fieldPlaneColor';
import {
  createFieldPlaneStore,
  defaultFieldPlane,
  fieldPlaneCacheKey,
  fieldPlaneErrorMessage,
  fieldPlaneMemberResponses,
  fieldPlaneResponseOptions,
  FieldPlaneLruCache,
  LatestFieldPlaneRequestQueue,
  nearestFieldPlaneFrequencyIndex,
  shouldApplyFieldPlaneGeneration,
} from './fieldPlaneStore';
import { useFieldPlaneMaskStore } from './fieldPlaneMaskStore';

const plane: FieldPlaneSpec = {
  origin_m: [0, 0, 0],
  axis_u: [1, 0, 0],
  axis_v: [0, 0, 1],
  width_m: 0.4,
  height_m: 0.8,
  nx: 96,
  ny: 96,
};

function response(jobId: string, request: FieldPlaneRequest): DecodedFieldPlane {
  const count = request.plane.nx * request.plane.ny;
  return {
    header: {
      version: FIELD_PLANE_HEADER_VERSION,
      request_id: request.request_id,
      job_id: jobId,
      frequency_index: request.frequency_index,
      frequency_hz: [200, 800, 1_600][request.frequency_index] ?? 200,
      nx: request.plane.nx,
      ny: request.plane.ny,
      ordering: FIELD_PLANE_ORDERING,
      phase_convention: 'solver_exp_plus_ikr',
      pressure_unit: 'Pa',
      response_id: request.response.id,
      geometry_sha256: 'geometry',
      synthesis_revision: 'synthesis-a',
      symmetry_plane: 'yz',
    },
    real: new Float32Array(count),
    imag: new Float32Array(count),
  };
}

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let resolvePromise: (() => void) | undefined;
  const promise = new Promise<void>((resolve) => { resolvePromise = resolve; });
  return { promise, resolve: () => resolvePromise?.() };
}

describe('field-plane state', () => {
  it.each(['disable', 'unavailable', 'exterior'] as const)(
    'keeps FEM display selection local and restores the saved mode on %s', (exit) => {
      const updatePreferences = vi.fn();
      const store = createFieldPlaneStore({
        fetchPlane: vi.fn(), fetchResults: async () => ({ frequencies: [800] }),
        preferences: {
          getSnapshot: () => ({ ...DEFAULT_VIEWER_PREFERENCES, fieldPlaneDisplayMode: 'phase' }),
          update: updatePreferences,
        },
      });
      store.getState().enableFem('fem', plane);
      store.getState().setDisplayMode('normalized');
      expect(store.getState().displayMode).toBe('normalized');
      expect(updatePreferences).not.toHaveBeenCalled();
      if (exit === 'disable') store.getState().disable();
      else if (exit === 'unavailable') store.getState().reportUnavailable('no field');
      else store.getState().enable('ordinary', plane);
      expect(store.getState()).toMatchObject({ source: 'exterior', displayMode: 'phase' });
      store.getState().setDisplayMode('spl');
      expect(updatePreferences).toHaveBeenCalledExactlyOnceWith({ fieldPlaneDisplayMode: 'spl' });
    },
  );

  it.each(['disable', 'unavailable', 'exterior'] as const)(
    'keeps FEM phase playback local and restores the saved mode on %s', (exit) => {
      const updatePreferences = vi.fn();
      const store = createFieldPlaneStore({
        fetchPlane: vi.fn(),
        fetchResults: async () => ({ frequencies: [800] }),
        preferences: {
          getSnapshot: () => ({ ...DEFAULT_VIEWER_PREFERENCES, fieldPlaneDisplayMode: 'phase' }),
          update: updatePreferences,
        },
      });
      store.getState().enableFem('fem', plane);
      store.getState().setAnimating(true);
      expect(store.getState()).toMatchObject({ animating: true, displayMode: 'instantaneous' });
      expect(updatePreferences).not.toHaveBeenCalled();
      if (exit === 'disable') store.getState().disable();
      else if (exit === 'unavailable') store.getState().reportUnavailable('no field');
      else store.getState().enable('ordinary', plane);
      expect(store.getState()).toMatchObject({ source: 'exterior', displayMode: 'phase', animating: false });
    },
  );

  it('shares the plane and display state for FEM without exterior evaluation', async () => {
    const fetchPlane = vi.fn();
    const fetchResults = vi.fn();
    const store = createFieldPlaneStore({ fetchPlane, fetchResults,
      preferences: { getSnapshot: () => ({ ...DEFAULT_VIEWER_PREFERENCES }), update: vi.fn() } });
    store.getState().enableFem('fem-one', plane);
    store.getState().setPlane({ ...plane, origin_m: [0, 0, 0.01] });
    store.getState().beginPlaneDrag();
    store.getState().updatePlaneDrag({ ...plane, origin_m: [0, 0, 0.02] });
    store.getState().endPlaneDrag();
    store.getState().resume();
    store.getState().retry();
    store.getState().setAnimating(true);
    await Promise.resolve();
    expect(store.getState()).toMatchObject({ enabled: true, source: 'fem', jobId: 'fem-one',
      plane: { origin_m: [0, 0, 0.02] }, displayMode: 'instantaneous', animating: true });
    expect(fetchPlane).not.toHaveBeenCalled();
    expect(fetchResults).not.toHaveBeenCalled();
    store.getState().disable();
  });

  it('keeps display, lock, animation, and isoline state client-side', async () => {
    const updatePreferences = vi.fn();
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
      preferences: {
        getSnapshot: () => ({
          ...DEFAULT_VIEWER_PREFERENCES,
          fieldPlaneDisplayMode: 'phase',
          fieldPlaneRangeLocked: true,
          fieldPlaneAnimationSpeed: 1.8,
        }),
        update: updatePreferences,
      },
    });

    expect(store.getState()).toMatchObject({
      displayMode: 'phase',
      rangeLocked: true,
      animationSpeed: 1.8,
      animating: false,
      isolines: false,
    });

    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setIsolines(true);
    store.getState().setAnimating(true);
    store.getState().setAnimationSpeed(2.5);

    expect(store.getState()).toMatchObject({
      displayMode: 'instantaneous',
      animating: true,
      isolines: true,
      animationSpeed: 2.5,
    });
    expect(fetchPlane).toHaveBeenCalledOnce();
    expect(updatePreferences).toHaveBeenCalledWith({ fieldPlaneDisplayMode: 'instantaneous' });
    expect(updatePreferences).toHaveBeenCalledWith({ fieldPlaneAnimationSpeed: 2.5 });

    store.getState().setDisplayMode('spl');
    expect(store.getState()).toMatchObject({ displayMode: 'spl', animating: false });
    store.getState().disable();
    expect(store.getState().animating).toBe(false);
  });

  it('freezes dynamic per-mode windows while locked and refreshes them on unlock', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      const field = response(jobId, request);
      field.real[0] = request.frequency_index === 1 ? 1 : 10;
      return field;
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [200, 800, 1_600] }),
      preferences: {
        getSnapshot: () => ({ ...DEFAULT_VIEWER_PREFERENCES }),
        update: vi.fn(),
      },
    });

    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const splMaximum = store.getState().windows.spl?.maximum;
    const pressureMaximum = store.getState().windows.instantaneous?.maximum;
    store.getState().setRangeLocked(true);
    store.getState().setFrequencyIndex(2);
    await vi.waitFor(() => expect(store.getState().field?.header.frequency_index).toBe(2));

    expect(store.getState().windows.spl?.maximum).toBe(splMaximum);
    expect(store.getState().windows.instantaneous?.maximum).toBe(pressureMaximum);

    store.getState().setRangeLocked(false);
    expect(store.getState().windows.spl?.maximum).toBeGreaterThan(splMaximum ?? -Infinity);
    expect(store.getState().windows.instantaneous?.maximum).toBe(10);
  });

  it.each([
    ['request_id', 'another-request'], ['job_id', 'job-2'], ['frequency_index', 0],
    ['response_id', 'channel:another'], ['nx', 95], ['ny', 95],
  ] as const)('never shows a field that answers another request (%s)', async (key, value) => {
    keepRefusalOriginals(() => {});
    let wrong = false;
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      const answer = response(jobId, request);
      return wrong ? { ...answer, header: { ...answer.header, [key]: value } } : answer;
    });
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => ({ frequencies: [200, 800, 1_600] }) });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const { field: shown, lastAppliedGeneration } = store.getState();

    wrong = true;
    store.getState().setFrequencyIndex(2);
    await vi.waitFor(() => expect(store.getState().status).toBe('error'));
    expect(store.getState().field).toBe(shown);
    expect(store.getState().lastAppliedGeneration).toBe(lastAppliedGeneration);
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    // The refused answer was not kept: asking again fetches, and the right answer shows.
    wrong = false;
    store.getState().retry();
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(fetchPlane).toHaveBeenCalledTimes(3);
    expect(store.getState().field?.header).toMatchObject({ job_id: 'job-1', frequency_index: 2, nx: 96, ny: 96 });
  });

  it('chooses the solved frequency nearest 1 kHz and refetches on selection change', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [200, 800, 1_600] }),
    });

    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().frequencyIndex).toBe(1);
    expect(fetchPlane).toHaveBeenCalledTimes(1);

    store.getState().setFrequencyIndex(2);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().field?.header.frequency_index).toBe(2);
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    store.getState().setFrequencyIndex(1);
    expect(store.getState().field?.header.frequency_index).toBe(1);
    expect(fetchPlane).toHaveBeenCalledTimes(2);
  });

  it('remembers the ephemeral frequency selection for the same job', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [200, 800, 1_600] }),
    });

    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setFrequencyIndex(2);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().disable();
    store.getState().enable('job-1', { ...plane, width_m: 9 });
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    expect(store.getState().frequencyIndex).toBe(2);
    expect(store.getState().plane?.width_m).toBe(plane.width_m);
  });

  it.each(['setPlane', 'updatePlaneDrag', 'endPlaneDrag'] as const)(
    'fences activation when %s moves the plane before results arrive', async (move) => {
      const firstResults = deferred();
      const latestResults = deferred();
      const fieldGate = deferred();
      const fetchResults = vi.fn()
        .mockImplementationOnce(async () => {
          await firstResults.promise;
          return { frequencies: [200, 800, 1_600] };
        })
        .mockImplementationOnce(async () => {
          await latestResults.promise;
          return { frequencies: [200, 800, 1_600] };
        });
      const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
        await fieldGate.promise;
        const field = response(jobId, request);
        field.real[0] = request.plane.origin_m[0];
        return field;
      });
      const store = createFieldPlaneStore({ fetchResults, fetchPlane });
      const moved: FieldPlaneSpec = { ...plane, origin_m: [0.25, 0, 0] };

      store.getState().enable('job-moving', plane);
      if (move !== 'setPlane') store.getState().beginPlaneDrag();
      store.getState()[move](moved);
      expect(fetchResults).toHaveBeenCalledTimes(2);
      expect(fetchPlane).not.toHaveBeenCalled();

      firstResults.resolve();
      await firstResults.promise;
      await Promise.resolve();
      expect(fetchPlane).not.toHaveBeenCalled();
      expect(store.getState()).toMatchObject({ plane: moved, status: 'loading', field: null, frequenciesHz: [] });

      latestResults.resolve();
      await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledOnce());
      const requestedPlane = move === 'updatePlaneDrag' ? { ...moved, nx: 48, ny: 48 } : moved;
      expect(fetchPlane.mock.calls[0][1]).toMatchObject({ plane: requestedPlane, frequency_index: 1 });
      expect(store.getState()).toMatchObject({ plane: moved, status: 'loading', field: null });
      fieldGate.resolve();
      await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
      expect(store.getState().field?.real[0]).toBe(0.25);
      store.getState().disable();
    });

  it('fully disables the overlay when its selected job becomes unavailable', async () => {
    const store = createFieldPlaneStore({
      fetchPlane: async (jobId, request) => response(jobId, request),
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setAnimating(true);

    store.getState().reportUnavailable('disabled by selected job');

    expect(store.getState()).toMatchObject({
      enabled: false,
      jobId: null,
      plane: null,
      field: null,
      animating: false,
      error: 'disabled by selected job',
    });
  });

  it('records the replacement request id without clearing the displayed field', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      if (request.plane.origin_m[0] !== 0) {
        throw new FieldPlaneHttpError(429, 'superseded', 'superseded', 'replacement-request');
      }
      return response(jobId, request);
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const displayed = store.getState().field;

    store.getState().setPlane({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(store.getState().lastSupersededBy).toBe('replacement-request'));

    expect(store.getState()).toMatchObject({
      status: 'ready',
      error: null,
      lastErrorCode: null,
      field: displayed,
    });
  });

  it.each([false, true])('retries failed activation metadata (plane edited: %s)', async (editPlane) => {
    const fetchResults = vi.fn()
      .mockRejectedValueOnce(new TypeError('Failed to fetch'));
    if (editPlane) fetchResults.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    fetchResults.mockResolvedValueOnce({ frequencies: [200, 800, 1600] });
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({ fetchResults, fetchPlane });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('error'));
    const latest = editPlane ? { ...plane, origin_m: [0.1, 0, 0] as [number, number, number] } : plane;
    if (editPlane) {
      store.getState().setPlane(latest);
      await vi.waitFor(() => expect(store.getState().status).toBe('error'));
    }
    expect(store.getState().frequenciesHz).toEqual([]);
    store.getState().retry();
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(fetchResults).toHaveBeenCalledTimes(editPlane ? 3 : 2);
    expect(fetchPlane).toHaveBeenCalledOnce();
    expect(fetchPlane.mock.calls[0][1].plane).toEqual(latest);
    expect(store.getState().plane).toEqual(latest);
  });

  it('retries a solve-blocked request once it is still the current error', async () => {
    let attempts = 0;
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      attempts += 1;
      if (attempts === 1) {
        throw new FieldPlaneHttpError(503, 'busy', 'solve_running_or_queued');
      }
      return response(jobId, request);
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('error'));
    expect(store.getState().lastErrorCode).toBe('solve_running_or_queued');

    store.getState().retryIfBlocked();
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().retryIfBlocked();

    expect(fetchPlane).toHaveBeenCalledTimes(2);
    expect(store.getState().lastErrorCode).toBeNull();
  });

  it('recovers from loading when a stale response empties the queue', async () => {
    const staleGate = deferred();
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      if (request.plane.origin_m[0] !== 0) await staleGate.promise;
      return response(jobId, request);
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const displayed = store.getState().field;

    store.getState().setPlane({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(2));
    store.setState({ jobId: 'job-2' });
    staleGate.resolve();
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    expect(store.getState().field).toBe(displayed);
  });

  it('keeps one drag request running and collapses pending transforms to the latest', async () => {
    const dragGate = deferred();
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      if (request.plane.nx === 48 && request.plane.origin_m[0] === 0.1) {
        await dragGate.promise;
      }
      return response(jobId, request);
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    store.getState().beginPlaneDrag();
    store.getState().updatePlaneDrag({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(2));
    store.getState().updatePlaneDrag({ ...plane, origin_m: [0.2, 0, 0] });
    store.getState().updatePlaneDrag({ ...plane, origin_m: [0.3, 0, 0] });
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    dragGate.resolve();
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(3));
    expect(fetchPlane.mock.calls[2][1].plane.origin_m).toEqual([0.3, 0, 0]);
    expect(fetchPlane.mock.calls[2][1].plane.nx).toBe(48);

    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().endPlaneDrag();
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(4));
    expect(fetchPlane.mock.calls[3][1].plane.origin_m).toEqual([0.3, 0, 0]);
    expect(fetchPlane.mock.calls[3][1].plane.nx).toBe(96);
  });

  it('does not request an unchanged full-resolution plane when a drag ends', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    store.getState().beginPlaneDrag();
    store.getState().endPlaneDrag();

    expect(fetchPlane).toHaveBeenCalledOnce();
    expect(store.getState()).toMatchObject({
      dragging: false,
      frozenNormalizationDb: null,
      status: 'ready',
    });
  });

  it('freezes the normalized reference across drag fields and releases it on drag end', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      const field = response(jobId, request);
      field.real[0] = request.plane.nx === 48 ? 10 : request.plane.origin_m[0] === 0 ? 1 : 100;
      return field;
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const initialReference = maxFieldSplDb(
      store.getState().field?.real ?? new Float32Array(),
      store.getState().field?.imag ?? new Float32Array(),
    );

    store.getState().beginPlaneDrag();
    expect(store.getState().frozenNormalizationDb).toBeCloseTo(initialReference, 5);
    store.getState().updatePlaneDrag({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(store.getState().field?.header.nx).toBe(48));

    expect(maxFieldSplDb(
      store.getState().field?.real ?? new Float32Array(),
      store.getState().field?.imag ?? new Float32Array(),
    )).toBeGreaterThan(initialReference);
    expect(store.getState().frozenNormalizationDb).toBeCloseTo(initialReference, 5);

    store.getState().endPlaneDrag();
    expect(store.getState().frozenNormalizationDb).toBeNull();
    await vi.waitFor(() => expect(store.getState().field?.header.nx).toBe(96));
    expect(store.getState().frozenNormalizationDb).toBeNull();
  });

  it('never freezes normalization for setPlane updates', async () => {
    const store = createFieldPlaneStore({
      fetchPlane: async (jobId, request) => {
        const field = response(jobId, request);
        field.real[0] = request.plane.origin_m[0] === 0 ? 1 : 2;
        return field;
      },
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    store.getState().setPlane({ ...plane, origin_m: [0.1, 0, 0] });
    expect(store.getState()).toMatchObject({ dragging: false, frozenNormalizationDb: null });
    await vi.waitFor(() => expect(store.getState().field?.real[0]).toBe(2));
    expect(store.getState().frozenNormalizationDb).toBeNull();

    store.getState().beginPlaneDrag();
    expect(store.getState().frozenNormalizationDb).not.toBeNull();
    store.getState().setPlane(plane);
    expect(store.getState()).toMatchObject({ dragging: false, frozenNormalizationDb: null });
  });

  it('clears a frozen normalization reference on cancellation, job change, and disable', async () => {
    const store = createFieldPlaneStore({
      fetchPlane: async (jobId, request) => {
        const field = response(jobId, request);
        field.real[0] = jobId === 'job-1' ? 1 : 2;
        return field;
      },
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    store.getState().beginPlaneDrag();
    expect(store.getState().frozenNormalizationDb).not.toBeNull();
    store.getState().cancelPending();
    expect(store.getState().frozenNormalizationDb).toBeNull();

    store.getState().beginPlaneDrag();
    store.getState().selectJob('job-2', plane);
    expect(store.getState().frozenNormalizationDb).toBeNull();
    await vi.waitFor(() => expect(store.getState().jobId).toBe('job-2'));
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));

    store.getState().beginPlaneDrag();
    expect(store.getState().frozenNormalizationDb).not.toBeNull();
    store.getState().disable();
    expect(store.getState().frozenNormalizationDb).toBeNull();
  });

  it('does not let an older in-flight response replace a newer cached field', async () => {
    const movedGate = deferred();
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      if (request.plane.nx === 48 && request.plane.origin_m[0] === 0.1) {
        await movedGate.promise;
      }
      const field = response(jobId, request);
      field.real[0] = request.plane.origin_m[0];
      return field;
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().beginPlaneDrag();
    store.getState().updatePlaneDrag(plane);
    await vi.waitFor(() => expect(store.getState().field?.header.nx).toBe(48));

    store.getState().updatePlaneDrag({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(3));
    store.getState().updatePlaneDrag(plane);
    const cachedGeneration = store.getState().lastAppliedGeneration;
    expect(store.getState().field?.real[0]).toBe(0);

    movedGate.resolve();
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().lastAppliedGeneration).toBe(cachedGeneration);
    expect(store.getState().field?.real[0]).toBe(0);
  });

  it('clears cached transforms when the response geometry hash changes', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      const field = response(jobId, request);
      field.header.geometry_sha256 = request.plane.origin_m[0] === 0 ? 'geometry-a' : 'geometry-b';
      return field;
    });
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => ({ frequencies: [800] }),
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setPlane({ ...plane, origin_m: [0.1, 0, 0] });
    await vi.waitFor(() => expect(store.getState().geometrySha256).toBe('geometry-b'));
    store.getState().setPlane(plane);
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(3));
  });

  it('invalidates only pressure generations and refetches the current plane', async () => {
    let synthesisRevision = 'synthesis-a';
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
      const field = response(jobId, request);
      field.header.geometry_sha256 = 'geometry-a';
      field.header.synthesis_revision = synthesisRevision;
      return field;
    });
    const fetchResults = vi.fn(async () => ({ frequencies: [800] }));
    const store = createFieldPlaneStore({ fetchPlane, fetchResults });

    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(fetchPlane).toHaveBeenCalledOnce();

    useFieldPlaneMaskStore.getState().begin({
      type: 'classify',
      generation: 7,
      jobId: 'job-1',
      geometrySha256: 'geometry-a',
      symmetryPlane: 'yz',
      plane,
    });
    useFieldPlaneMaskStore.getState().apply({
      type: 'result',
      generation: 7,
      jobId: 'job-1',
      geometrySha256: 'geometry-a',
      symmetryPlane: 'yz',
      nx: plane.nx,
      ny: plane.ny,
      watertight: true,
      snappedVertexCount: 4,
      mask: new Uint8Array(plane.nx * plane.ny).buffer,
    });
    const maskState = useFieldPlaneMaskStore.getState();
    const classificationInputs = {
      dragging: store.getState().dragging,
      enabled: store.getState().enabled,
      geometrySha256: store.getState().geometrySha256,
      jobId: store.getState().jobId,
      plane: store.getState().plane,
    };

    synthesisRevision = 'synthesis-b';
    store.getState().applyRecombined('job-1', { frequencies: [800] });
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(store.getState().synthesisRevision).toBe('synthesis-b'));

    expect(store.getState()).toMatchObject(classificationInputs);
    expect(store.getState().geometrySha256).toBe('geometry-a');
    expect(fetchResults).toHaveBeenCalledOnce();
    expect(useFieldPlaneMaskStore.getState()).toMatchObject({
      jobId: maskState.jobId,
      geometrySha256: maskState.geometrySha256,
      generation: maskState.generation,
      watertight: maskState.watertight,
      snappedVertexCount: maskState.snappedVertexCount,
    });
    expect(useFieldPlaneMaskStore.getState().mask).toBe(maskState.mask);
    useFieldPlaneMaskStore.getState().clear();
  });
});

const multiChannelResults: ResultData = {
  frequencies: [800],
  channels: {
    combined: {
      frequencies: [800],
      metadata: { combine: { members: ['left', 'right'], crossovers_hz: [1_000] } },
    },
    left: { frequencies: [800], metadata: { role: 'LF' } },
    right: { frequencies: [800], metadata: { role: 'HF' } },
  },
  channel_order: ['combined', 'left', 'right'],
};

describe('field-plane per-driver responses', () => {
  it('derives member views from the combine record and none for single channels', () => {
    expect(fieldPlaneMemberResponses(multiChannelResults)).toEqual([
      { id: 'left', label: 'LF' },
      { id: 'right', label: 'HF' },
    ]);
    expect(fieldPlaneMemberResponses({ frequencies: [800] })).toEqual([]);
    expect(fieldPlaneMemberResponses({
      frequencies: [800],
      channels: {
        combined: {
          frequencies: [800],
          metadata: { combine: { members: ['only'], crossovers_hz: [] } },
        },
        only: { frequencies: [800] },
      },
      channel_order: ['combined', 'only'],
    })).toEqual([]);
  });

  it('requests the selected member view and refuses ids the run does not offer', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async () => multiChannelResults,
    });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().responseOptions.map(({ id }) => id)).toEqual([
      'system', 'member:left', 'member:right', 'channel:left', 'channel:right',
    ]);
    expect(store.getState().responseId).toBe('system');
    expect(fetchPlane.mock.calls[0][1].response.id).toBe('system');

    store.getState().setResponseId('member:left');
    expect(store.getState().responseId).toBe('member:left');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('member:left'));
    expect(fetchPlane).toHaveBeenCalledTimes(2);
    expect(fetchPlane.mock.calls[1][1].response.id).toBe('member:left');
    expect(fetchPlane.mock.calls[1][1].plane.nx).toBe(plane.nx);

    store.getState().setResponseId('member:unknown');
    expect(store.getState().responseId).toBe('member:left');
    store.getState().setResponseId('member:left');
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    // Selecting the combined view again returns to the system synthesis.
    store.getState().setResponseId('system');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('system'));
    expect(fetchPlane).toHaveBeenCalledTimes(2); // served from the cache
  });

  it('remembers the member selection per job and resets it for single-channel runs', async () => {
    const fetchPlane = vi.fn(async (jobId: string, request: FieldPlaneRequest) => response(jobId, request));
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: async (jobId: string) => jobId === 'multi' ? multiChannelResults : { frequencies: [800] },
    });
    store.getState().enable('multi', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setResponseId('member:right');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('member:right'));

    store.getState().selectJob('single', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState()).toMatchObject({ responseId: 'system' });
    expect(store.getState().responseOptions.map(({ id }) => id)).toEqual(['system']);
    store.getState().setResponseId('member:right');
    expect(store.getState().responseId).toBe('system');

    store.getState().selectJob('multi', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().responseId).toBe('member:right');
    expect(store.getState().field?.header.response_id).toBe('member:right');
  });
});

const rawOnlyResults: ResultData = {
  frequencies: [800],
  channels: {
    left: { frequencies: [800], metadata: { role: 'LF' } },
    right: { frequencies: [800], metadata: { role: 'HF' } },
    passive_cardioid: { frequencies: [800], metadata: { role: 'PASSIVE_CARDIOID' } },
  },
  channel_order: ['left', 'right', 'passive_cardioid'],
};

function recombined(members: string[]): ResultData {
  return {
    frequencies: [800],
    channels: {
      combined: {
        frequencies: [800],
        metadata: { combine: { members, crossovers_hz: members.slice(1).map((_, index) => 1_000 * (index + 1)) } },
      },
      ...Object.fromEntries(members.map((id) => [id, { frequencies: [800], metadata: { role: id === 'left' ? 'LF' : id === 'mid' ? 'MF' : 'HF' } }])),
    },
    channel_order: ['combined', ...members],
  };
}

/** A server stand-in: synthesis views carry the current combine revision,
 * raw channel views the fixed no-synthesis digest. */
function revisionedFetch(revision: () => string) {
  return vi.fn(async (jobId: string, request: FieldPlaneRequest) => {
    const field = response(jobId, request);
    field.header.synthesis_revision = request.response.id.startsWith('channel:') ? 'no-synthesis' : revision();
    return field;
  });
}

describe('field-plane response options', () => {
  it('lists the combined view, the crossover ways and the raw drivers', () => {
    expect(fieldPlaneResponseOptions(multiChannelResults)).toEqual([
      { id: 'system', label: 'Combined', group: 'system' },
      { id: 'member:left', label: 'LF', group: 'member' },
      { id: 'member:right', label: 'HF', group: 'member' },
      { id: 'channel:left', label: 'LF (raw)', group: 'channel' },
      { id: 'channel:right', label: 'HF (raw)', group: 'channel' },
    ]);
  });

  it('offers only raw drivers when a multi-channel run has no crossover', () => {
    expect(fieldPlaneResponseOptions(rawOnlyResults).map(({ id }) => id)).toEqual(['channel:left', 'channel:right']);
  });

  it('offers only the run itself for a single channel', () => {
    expect(fieldPlaneResponseOptions({ frequencies: [800] }).map(({ id }) => id)).toEqual(['system']);
    expect(fieldPlaneResponseOptions({
      frequencies: [800], channels: { only: { frequencies: [800] } }, channel_order: ['only'],
    }).map(({ id }) => id)).toEqual(['system']);
  });

  it('never lists derived channels as raw drivers, marked or not', () => {
    const grouped: ResultData = {
      frequencies: [800],
      channels: {
        combined: {
          frequencies: [800],
          metadata: { combine: { members: ['low', 'hf'], crossovers_hz: [900], member_channels: { low: ['lf1', 'lf2'], hf: ['hf'] } } },
        },
        low: { frequencies: [800], metadata: { label: 'Low array', wiring: {} } },
        lf1: { frequencies: [800], metadata: { role: 'LF' } },
        lf2: { frequencies: [800], metadata: { role: 'LF' } },
        hf: { frequencies: [800], metadata: { role: 'HF' } },
        passive_cardioid: { frequencies: [800] },
      },
      channel_order: ['combined', 'low', 'lf1', 'lf2', 'hf', 'passive_cardioid'],
    };
    const options = fieldPlaneResponseOptions(grouped);
    expect(options.filter(({ group }) => group === 'member').map(({ id }) => id)).toEqual(['member:low', 'member:hf']);
    expect(options.filter(({ group }) => group === 'channel').map(({ id }) => id))
      .toEqual(['channel:lf1', 'channel:lf2', 'channel:hf']);
  });

  it('opens a run without a crossover on its first driver and never asks for the system view', async () => {
    const fetchPlane = revisionedFetch(() => 'synthesis-a');
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => rawOnlyResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().responseId).toBe('channel:left');
    expect(fetchPlane.mock.calls.map(([, request]) => request.response.id)).toEqual(['channel:left']);

    store.getState().setResponseId('system');
    expect(store.getState().responseId).toBe('channel:left');
    store.getState().setResponseId('channel:right');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('channel:right'));
    expect(fetchPlane).toHaveBeenCalledTimes(2);
  });

  it('opens on the first driver even when the plane moved before the results arrived', async () => {
    let release: (results: ResultData) => void = () => {};
    const fetchPlane = revisionedFetch(() => 'synthesis-a');
    const store = createFieldPlaneStore({
      fetchPlane,
      fetchResults: () => new Promise<ResultData>((resolve) => { release = resolve; }),
    });
    store.getState().enable('job-1', plane);
    store.getState().setPlane({ ...plane, origin_m: [0.1, 0, 0] });
    release(rawOnlyResults);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(store.getState().responseId).toBe('channel:left');
    expect(fetchPlane.mock.calls.map(([, request]) => request.response.id)).toEqual(['channel:left']);
  });

  it('keeps raw and combined views cached side by side', async () => {
    const fetchPlane = revisionedFetch(() => 'synthesis-a');
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    for (const id of ['channel:left', 'system', 'channel:left', 'system'] as const) {
      store.getState().setResponseId(id);
      await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe(id));
      expect(store.getState().synthesisRevision).toBe(id === 'system' ? 'synthesis-a' : 'no-synthesis');
    }
    expect(fetchPlane).toHaveBeenCalledTimes(2);
  });
});

describe('field plane after a recombine', () => {
  it('refetches the shown plane and never serves a view cached under the old crossover', async () => {
    let revision = 'synthesis-a';
    const fetchPlane = revisionedFetch(() => revision);
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setResponseId('member:left');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('member:left'));
    store.getState().setResponseId('system');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('system'));
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    revision = 'synthesis-b';
    store.getState().applyRecombined('job-1', multiChannelResults);
    await vi.waitFor(() => expect(store.getState().field?.header.synthesis_revision).toBe('synthesis-b'));
    expect(fetchPlane).toHaveBeenCalledTimes(3);
    expect(fetchPlane.mock.calls[2][1].response.id).toBe('system');

    store.getState().setResponseId('member:left');
    await vi.waitFor(() => expect(store.getState().field?.header.synthesis_revision).toBe('synthesis-b'));
    expect(store.getState().field?.header.response_id).toBe('member:left');
    expect(fetchPlane).toHaveBeenCalledTimes(4);
  });

  it('keeps a raw driver plane through a recombine, but not the combined one', async () => {
    let revision = 'synthesis-a';
    const fetchPlane = revisionedFetch(() => revision);
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setResponseId('channel:left');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('channel:left'));
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    revision = 'synthesis-b';
    store.getState().applyRecombined('job-1', multiChannelResults);
    expect(store.getState()).toMatchObject({ status: 'ready', responseId: 'channel:left' });
    expect(fetchPlane).toHaveBeenCalledTimes(2);

    store.getState().setResponseId('system');
    await vi.waitFor(() => expect(store.getState().field?.header.synthesis_revision).toBe('synthesis-b'));
    expect(fetchPlane).toHaveBeenCalledTimes(3);
    store.getState().setResponseId('channel:left');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('channel:left'));
    expect(fetchPlane).toHaveBeenCalledTimes(3);
  });

  it('drops a plane requested under the old crossover that arrives after the recombine', async () => {
    let revision = 'synthesis-a';
    const gates: Array<() => void> = [];
    const fetchPlane = vi.fn((jobId: string, request: FieldPlaneRequest) => {
      const field = response(jobId, request);
      field.header.synthesis_revision = revision;
      return new Promise<DecodedFieldPlane>((resolve) => { gates.push(() => resolve(field)); });
    });
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledOnce());

    revision = 'synthesis-b';
    store.getState().applyRecombined('job-1', multiChannelResults);
    gates[0]();
    await vi.waitFor(() => expect(fetchPlane).toHaveBeenCalledTimes(2));
    expect(store.getState().field).toBeNull();
    gates[1]();
    await vi.waitFor(() => expect(store.getState().field?.header.synthesis_revision).toBe('synthesis-b'));
    expect(fetchPlane).toHaveBeenCalledTimes(2);
  });

  it('re-derives the ways a recombine adds or removes', async () => {
    const fetchPlane = revisionedFetch(() => 'synthesis-a');
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => recombined(['left', 'right']) });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    store.getState().setResponseId('member:right');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('member:right'));

    store.getState().applyRecombined('job-1', recombined(['left', 'mid', 'right']));
    expect(store.getState().responseOptions.filter(({ group }) => group === 'member').map(({ id }) => id))
      .toEqual(['member:left', 'member:mid', 'member:right']);
    expect(store.getState().responseId).toBe('member:right');

    store.getState().applyRecombined('job-1', recombined(['left', 'mid']));
    expect(store.getState().responseId).toBe('system');
    await vi.waitFor(() => expect(store.getState().field?.header.response_id).toBe('system'));
  });

  it('ignores a recombine of another run', async () => {
    const fetchPlane = revisionedFetch(() => 'synthesis-a');
    const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
    store.getState().enable('job-1', plane);
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    const options = store.getState().responseOptions;
    store.getState().applyRecombined('job-2', recombined(['left', 'mid', 'right']));
    expect(store.getState().responseOptions).toBe(options);
    expect(fetchPlane).toHaveBeenCalledOnce();
  });

  it.each(['disable', 'fem', 'unavailable'] as const)(
    'drops the old crossover even while the plane is off (%s)', async (exit) => {
      let revision = 'synthesis-a';
      const fetchPlane = revisionedFetch(() => revision);
      const store = createFieldPlaneStore({ fetchPlane, fetchResults: async () => multiChannelResults });
      store.getState().enable('job-1', plane);
      await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
      if (exit === 'disable') store.getState().disable();
      else if (exit === 'fem') store.getState().enableFem('job-1', plane);
      else store.getState().reportUnavailable('no field');

      revision = 'synthesis-b';
      store.getState().applyRecombined('job-1', multiChannelResults);
      expect(fetchPlane).toHaveBeenCalledOnce();
      store.getState().enable('job-1', plane);
      await vi.waitFor(() => expect(store.getState().field?.header.synthesis_revision).toBe('synthesis-b'));
      expect(fetchPlane).toHaveBeenCalledTimes(2);
    },
  );

  it('fences a results read that started before the recombine', async () => {
    let release: (results: ResultData) => void = () => {};
    const fetchResults = vi.fn(() => new Promise<ResultData>((resolve) => { release = resolve; }));
    const fetchPlane = revisionedFetch(() => 'synthesis-b');
    const store = createFieldPlaneStore({ fetchPlane, fetchResults });
    store.getState().enable('job-1', plane);
    expect(store.getState().frequenciesHz).toEqual([]);

    store.getState().applyRecombined('job-1', recombined(['left', 'mid', 'right']));
    await vi.waitFor(() => expect(store.getState().status).toBe('ready'));
    release(recombined(['left', 'right']));
    await Promise.resolve();
    await Promise.resolve();
    expect(store.getState().responseOptions.filter(({ group }) => group === 'member').map(({ id }) => id))
      .toEqual(['member:left', 'member:mid', 'member:right']);
    expect(fetchPlane).toHaveBeenCalledOnce();
  });
});

describe('field-plane cache and request primitives', () => {
  it('quantizes cache transforms to 1e-6 and separates geometry and grid identity', () => {
    const parts = {
      jobId: 'job-1',
      geometrySha256: 'geometry-a',
      synthesisRevision: 'synthesis-a',
      responseId: 'system' as const,
      frequencyIndex: 2,
      plane,
    };
    const key = fieldPlaneCacheKey(parts);
    expect(fieldPlaneCacheKey({
      ...parts,
      plane: { ...plane, origin_m: [0.0000004, 0, 0] },
    })).toBe(key);
    expect(fieldPlaneCacheKey({ ...parts, geometrySha256: 'geometry-b' })).not.toBe(key);
    expect(fieldPlaneCacheKey({ ...parts, synthesisRevision: 'synthesis-b' })).not.toBe(key);
    expect(fieldPlaneCacheKey({ ...parts, plane: { ...plane, nx: 48, ny: 48 } })).not.toBe(key);
  });

  it('evicts the least-recently-used decoded field', () => {
    const cache = new FieldPlaneLruCache<number>(2);
    cache.set('a', 1);
    cache.set('b', 2);
    expect(cache.get('a')).toBe(1);
    cache.set('c', 3);
    expect(cache.get('b')).toBeUndefined();
    expect(cache.get('a')).toBe(1);
    expect(cache.get('c')).toBe(3);
  });

  it('collapses queued work and rejects stale generations', () => {
    const queue = new LatestFieldPlaneRequestQueue<string>();
    expect(queue.enqueue('running')).toBe('running');
    expect(queue.enqueue('old pending')).toBeNull();
    expect(queue.enqueue('latest pending')).toBeNull();
    expect(queue.complete('running')).toBe('latest pending');
    expect(shouldApplyFieldPlaneGeneration(3, 4)).toBe(false);
    expect(shouldApplyFieldPlaneGeneration(4, 4)).toBe(true);
  });
});

describe('field-plane defaults and status copy', () => {
  it('uses explicit parametric scene units when sizing the origin-centred H-plane', () => {
    const scene: FrameScene = {
      surfaces: [],
      bounds: new Box3(new Vector3(-50, -30, 0), new Vector3(50, 30, 200)),
      unitsPerMetre: 1_000,
      hasCurvature: false,
    };

    expect(defaultFieldPlane(scene)).toMatchObject({
      origin_m: [0, 0, 0],
      axis_u: [1, 0, 0],
      axis_v: [0, 0, 1],
      width_m: 0.2,
      height_m: 0.4,
      nx: 192,
      ny: 192,
    });
    expect(nearestFieldPlaneFrequencyIndex([100, 900, 1_500])).toBe(1);
  });

  it('keeps a program fault off the screen and in the developer record', () => {
    const kept: string[] = [];
    keepRefusalOriginals(({ message }) => kept.push(message));
    const words = fieldPlaneErrorMessage(new ProgramFault('response metadata does not match the field-plane request'));
    keepRefusalOriginals(() => {});
    expect(words).not.toContain('metadata');
    expect(words).toContain('Select the run again');
    expect(kept).toEqual(['response metadata does not match the field-plane request']);
    expect(fieldPlaneErrorMessage(new TypeError('Failed to fetch'))).toBe(LOST_CONTACT);
  });

  it('maps every server error class to actionable viewport copy', () => {
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(404, 'missing'))).toBe('This run has no field data. Solve the design again to see it.');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(409, 'stale'))).toContain('changed');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(410, 'pruned'))).toBe('Solve the design again to see the field plane.');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(422, 'unsupported'))).toContain('Keep field plane data');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(
      422,
      'Axisymmetric meridian solves do not retain exterior field traces.',
      'unsupported_axisymmetric_formulation',
      null,
      'Set Solver mode to Full 3D and re-solve with Metal or BEMPP.',
    ))).toBe(
      'Axisymmetric meridian solves do not retain exterior field traces. '
      + 'Set Solver mode to Full 3D and re-solve with Metal or BEMPP.',
    );
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(
      422,
      'Coupled infinite-baffle solves do not retain exterior field traces.',
      'unsupported_coupled_infinite_baffle',
      null,
      'Set Simulation type to Free-standing and re-solve with Metal or BEMPP.',
    ))).toBe(
      'Coupled infinite-baffle solves do not retain exterior field traces. '
      + 'Set Simulation type to Free-standing and re-solve with Metal or BEMPP.',
    );
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(429, 'superseded'))).toContain('newer field plane');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(503, 'busy'))).toBe('Waiting for the solve to finish.');
    expect(fieldPlaneErrorMessage(new FieldPlaneHttpError(504, 'timeout'))).toContain('took too long');
  });
});
