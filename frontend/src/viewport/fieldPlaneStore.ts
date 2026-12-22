import { create, type StoreApi, type UseBoundStore } from 'zustand';
import {
  buildFieldPlaneRequest,
  fetchFieldPlane,
  FieldPlaneHttpError,
  type DecodedFieldPlane,
  type FieldPlaneRequest,
  type FieldPlaneResponseId,
  type FieldPlaneSpec,
} from '../api/fieldPlane';
import { fetchJobResults, type ResultData } from '../api/results';
import { jobsSocket } from '../api/jobsSocket';
import { channelLabel } from '../results/channelLabel';
import { combinedChannelId, combineMetadataOf, retainedDriveChannels, type ResultPayload } from '../results/types';
import { viewerPreferences, type ViewerPreferences } from '../viewerprefs/viewerPreferences';
import type { FrameScene } from './frameScene';
import {
  defaultFieldPlaneWindow,
  fieldPlaneWindowForMode,
  maxFieldSplDb,
  type FieldPlaneDisplayMode,
  type FieldPlaneValueWindow,
} from './fieldPlaneColor';
import { fieldPlanePreset } from './fieldPlaneMath';
import { ProgramFault, failureWords } from '../api/httpError';

export type FieldPlaneStatus = 'idle' | 'loading' | 'ready' | 'error';

/** One selectable per-driver view: a synthesis member with its display name. */
export interface FieldPlaneMemberResponse {
  id: string;
  label: string;
}

/** One entry of the field plane's Response selector. */
export interface FieldPlaneResponseOption {
  id: FieldPlaneResponseId;
  label: string;
  /** 'system' is the summed run, 'member' a crossover way as it plays in the
   * system (filtered), 'channel' a raw drive channel (unfiltered). */
  group: 'system' | 'member' | 'channel';
}

/** The selector's headings for the per-way and raw-driver views. */
export const FIELD_PLANE_RESPONSE_GROUPS = [
  { group: 'member', label: 'Crossover ways (filtered, as heard)' },
  { group: 'channel', label: 'Drivers (unfiltered)' },
] as const satisfies ReadonlyArray<{ group: FieldPlaneResponseOption['group']; label: string }>;

export type FieldPlaneWindows = Record<FieldPlaneDisplayMode, FieldPlaneValueWindow | null>;

export interface FieldPlaneRenderingPreferences {
  fieldPlaneDisplayMode: FieldPlaneDisplayMode;
  fieldPlaneRangeLocked: boolean;
  fieldPlaneAnimationSpeed: number;
}

export interface FieldPlaneStore {
  enabled: boolean;
  source: 'exterior' | 'fem';
  dragging: boolean;
  jobId: string | null;
  geometrySha256: string | null;
  synthesisRevision: string | null;
  plane: FieldPlaneSpec | null;
  frequencyIndex: number;
  frequenciesHz: number[];
  frequencyStatus: Array<'solved' | 'interpolated'> | null;
  responseId: FieldPlaneResponseId;
  responseOptions: FieldPlaneResponseOption[];
  generation: number;
  lastAppliedGeneration: number;
  status: FieldPlaneStatus;
  error: string | null;
  lastErrorCode: string | null;
  lastSupersededBy: string | null;
  field: DecodedFieldPlane | null;
  frozenNormalizationDb: number | null;
  displayMode: FieldPlaneDisplayMode;
  rangeLocked: boolean;
  animationSpeed: number;
  animating: boolean;
  isolines: boolean;
  windows: FieldPlaneWindows;
  enable: (jobId: string, defaultPlane: FieldPlaneSpec) => void;
  enableFem: (jobId: string, defaultPlane: FieldPlaneSpec) => void;
  selectJob: (jobId: string, defaultPlane: FieldPlaneSpec) => void;
  disable: () => void;
  setFrequencyIndex: (frequencyIndex: number) => void;
  setResponseId: (responseId: FieldPlaneResponseId) => void;
  setPlane: (plane: FieldPlaneSpec) => void;
  beginPlaneDrag: () => void;
  updatePlaneDrag: (plane: FieldPlaneSpec) => void;
  endPlaneDrag: (plane?: FieldPlaneSpec) => void;
  cancelPending: () => void;
  resume: () => void;
  reportUnavailable: (reason: string) => void;
  retry: () => void;
  retryIfBlocked: () => void;
  /** A recombine changed this run's stored crossover: drop every plane
   * computed under the old one and show the current one again. */
  applyRecombined: (jobId: string, results: ResultData) => void;
  setDisplayMode: (mode: FieldPlaneDisplayMode) => void;
  setRangeLocked: (locked: boolean) => void;
  setAnimationSpeed: (speed: number) => void;
  setAnimating: (animating: boolean) => void;
  setIsolines: (enabled: boolean) => void;
  applyRenderingPreferences: (preferences: FieldPlaneRenderingPreferences) => void;
}

interface RememberedPlane {
  plane: FieldPlaneSpec;
  frequencyIndex: number | null;
  responseId: FieldPlaneResponseId;
}

interface FieldPlaneStoreDependencies {
  fetchPlane?: typeof fetchFieldPlane;
  fetchResults?: (jobId: string) => Promise<ResultData>;
  cacheCapacity?: number;
  preferences?: {
    getSnapshot: () => ViewerPreferences;
    update: (patch: Partial<ViewerPreferences>) => void;
  };
}

export interface FieldPlaneCacheKeyParts {
  jobId: string;
  geometrySha256: string;
  synthesisRevision: string | null;
  responseId: FieldPlaneResponseId;
  frequencyIndex: number;
  plane: FieldPlaneSpec;
}

interface PendingFieldPlaneRequest {
  generation: number;
  jobId: string;
  plane: FieldPlaneSpec;
  frequencyIndex: number;
  responseId: FieldPlaneResponseId;
  coarsened: boolean;
  request: FieldPlaneRequest;
}

type DisplayedFieldPlaneRequest = Pick<
  PendingFieldPlaneRequest,
  'jobId' | 'plane' | 'frequencyIndex' | 'responseId' | 'coarsened'
>;

const TARGET_FREQUENCY_HZ = 1_000;
const DRAG_GRID_SIZE = 48;
const DEFAULT_CACHE_CAPACITY = 24;
/** Raw channel planes do not depend on the crossover, so they share one
 * cache revision whatever synthesis the run currently holds. */
const RAW_CHANNEL_CACHE_REVISION = 'raw-channel';
let requestCounter = 0;

function initialFieldPlaneWindows(): FieldPlaneWindows {
  return {
    spl: null,
    normalized: defaultFieldPlaneWindow('normalized'),
    phase: defaultFieldPlaneWindow('phase'),
    instantaneous: null,
  };
}

export function updateFieldPlaneWindows(
  windows: FieldPlaneWindows,
  field: DecodedFieldPlane,
  locked: boolean,
): FieldPlaneWindows {
  return {
    spl: !locked || windows.spl === null
      ? fieldPlaneWindowForMode('spl', field.real, field.imag)
      : windows.spl,
    normalized: defaultFieldPlaneWindow('normalized'),
    phase: defaultFieldPlaneWindow('phase'),
    instantaneous: !locked || windows.instantaneous === null
      ? fieldPlaneWindowForMode('instantaneous', field.real, field.imag)
      : windows.instantaneous,
  };
}

function nextRequestId(): string {
  requestCounter += 1;
  return `field-plane-${Date.now().toString(36)}-${requestCounter.toString(36)}`;
}

function clonePlane(plane: FieldPlaneSpec): FieldPlaneSpec {
  return {
    ...plane,
    origin_m: [...plane.origin_m],
    axis_u: [...plane.axis_u],
    axis_v: [...plane.axis_v],
  };
}

function samePlaneTransform(left: FieldPlaneSpec, right: FieldPlaneSpec): boolean {
  return left.width_m === right.width_m
    && left.height_m === right.height_m
    && left.origin_m.every((value, index) => value === right.origin_m[index])
    && left.axis_u.every((value, index) => value === right.axis_u[index])
    && left.axis_v.every((value, index) => value === right.axis_v[index]);
}

function quantized(value: number): string {
  const rounded = Math.round(value * 1e6) / 1e6;
  return (Object.is(rounded, -0) ? 0 : rounded).toFixed(6);
}

export function fieldPlaneCacheKey({
  jobId,
  geometrySha256,
  synthesisRevision,
  responseId,
  frequencyIndex,
  plane,
}: FieldPlaneCacheKeyParts): string {
  const transform = [...plane.origin_m, ...plane.axis_u, ...plane.axis_v, plane.width_m, plane.height_m]
    .map(quantized)
    .join(',');
  return `${jobId}|${geometrySha256}|${synthesisRevision ?? 'legacy'}|${responseId}|${frequencyIndex}|${transform}|${plane.nx}x${plane.ny}`;
}

export class FieldPlaneLruCache<Value> {
  private readonly entries = new Map<string, Value>();

  constructor(private readonly capacity = DEFAULT_CACHE_CAPACITY) {
    if (!Number.isSafeInteger(capacity) || capacity < 1) throw new ProgramFault('Field-plane cache capacity must be positive');
  }

  get size(): number { return this.entries.size; }

  get(key: string): Value | undefined {
    const value = this.entries.get(key);
    if (value === undefined) return undefined;
    this.entries.delete(key);
    this.entries.set(key, value);
    return value;
  }

  set(key: string, value: Value): void {
    this.entries.delete(key);
    this.entries.set(key, value);
    while (this.entries.size > this.capacity) {
      const oldest = this.entries.keys().next().value as string | undefined;
      if (oldest === undefined) break;
      this.entries.delete(oldest);
    }
  }

  clear(): void { this.entries.clear(); }

  deleteWhere(predicate: (key: string) => boolean): void {
    for (const key of [...this.entries.keys()]) {
      if (predicate(key)) this.entries.delete(key);
    }
  }
}

/** Pure one-running/one-latest coordinator. Enqueue replaces only the pending
 * item; completing an obsolete item cannot disturb a newer active request. */
export class LatestFieldPlaneRequestQueue<Value> {
  private active: Value | null = null;
  private queued: Value | null = null;

  get hasWork(): boolean { return this.active !== null || this.queued !== null; }

  isActive(value: Value): boolean { return this.active === value; }

  enqueue(value: Value): Value | null {
    if (this.active === null) {
      this.active = value;
      return value;
    }
    this.queued = value;
    return null;
  }

  complete(value: Value): Value | null {
    if (this.active !== value) return null;
    const next = this.queued;
    this.active = next;
    this.queued = null;
    return next;
  }

  dropQueued(): void { this.queued = null; }

  clear(): void {
    this.active = null;
    this.queued = null;
  }
}

export function shouldApplyFieldPlaneGeneration(generation: number, lastAppliedGeneration: number): boolean {
  return generation >= lastAppliedGeneration;
}

export function nearestFieldPlaneFrequencyIndex(frequenciesHz: readonly number[], targetHz = TARGET_FREQUENCY_HZ): number {
  if (!frequenciesHz.length) return 0;
  let nearest = 0;
  let distance = Math.abs(frequenciesHz[0] - targetHz);
  for (let index = 1; index < frequenciesHz.length; index += 1) {
    const nextDistance = Math.abs(frequenciesHz[index] - targetHz);
    if (nextDistance < distance) {
      nearest = index;
      distance = nextDistance;
    }
  }
  return nearest;
}

/**
 * The per-driver views a run offers, derived from its stored synthesis.
 *
 * Only crossover combine members qualify: the server weights a
 * `member:<id>` request by the stored combine (filter/gain/delay/polarity),
 * so a run without a combined channel — a single-channel solve above all —
 * has no member views and the selector stays hidden.
 */
export function fieldPlaneMemberResponses(results: ResultData, importOrigin?: unknown): FieldPlaneMemberResponse[] {
  const payload = results as ResultPayload;
  const combinedId = combinedChannelId(payload);
  if (combinedId === null) return [];
  const combine = combineMetadataOf(payload.channels?.[combinedId] as ResultPayload | undefined);
  const members = combine?.members ?? [];
  if (members.length < 2) return [];
  return members.map((id) => ({ id, label: channelLabel(payload, id, importOrigin) }));
}

/**
 * Every view the field plane can show for a run, in selector order.
 *
 * The summed run comes first whenever the server can synthesise it: with a
 * crossover, or when there is only one channel to begin with. A multi-channel
 * run without a crossover has no sum, so its raw drivers lead instead. Raw
 * drivers are offered only when there are two or more of them; their label
 * says "raw" because a closed selector shows no group heading, and a way and
 * its driver otherwise read the same.
 */
export function fieldPlaneResponseOptions(results: ResultData, importOrigin?: unknown): FieldPlaneResponseOption[] {
  const payload = results as ResultPayload;
  const members = fieldPlaneMemberResponses(results, importOrigin);
  const raw = retainedDriveChannels(payload);
  return [
    ...(members.length > 0 || raw.length <= 1
      ? [{ id: 'system', label: 'Combined', group: 'system' } as const]
      : []),
    ...members.map(({ id, label }) => ({ id: `member:${id}` as const, label, group: 'member' as const })),
    ...(raw.length > 1
      ? raw.map(({ id }) => ({
        id: `channel:${id}` as const,
        label: `${channelLabel(payload, id, importOrigin)} (raw)`,
        group: 'channel' as const,
      }))
      : []),
  ];
}

/** The requested view when the run offers it, else the run's default view. */
function validResponseId(
  responseId: FieldPlaneResponseId,
  options: readonly FieldPlaneResponseOption[],
): FieldPlaneResponseId {
  if (options.some(({ id }) => id === responseId)) return responseId;
  return options[0]?.id ?? 'system';
}

/** Whether a cache key holds a raw-channel plane, which no crossover affects. */
function isRawChannelCacheKey(key: string): boolean {
  return key.includes(`|${RAW_CHANNEL_CACHE_REVISION}|channel:`);
}

function cacheRevisionFor(responseId: FieldPlaneResponseId, synthesisRevision: string | null): string | null {
  return responseId.startsWith('channel:') ? RAW_CHANNEL_CACHE_REVISION : synthesisRevision;
}

/** Default H-plane in solver metres. A FrameScene declares the only unit
 * conversion used here; the request itself never contains viewport units. */
export function defaultFieldPlane(scene: FrameScene): FieldPlaneSpec {
  const seed: FieldPlaneSpec = {
    origin_m: [0, 0, 0],
    axis_u: [1, 0, 0],
    axis_v: [0, 0, 1],
    width_m: 0.01,
    height_m: 0.01,
    nx: 192,
    ny: 192,
  };
  return fieldPlanePreset(seed, 'h', {
    min: scene.bounds.min.toArray(),
    max: scene.bounds.max.toArray(),
    unitsPerMetre: scene.unitsPerMetre,
  });
}

export function fieldPlaneErrorMessage(reason: unknown): string {
  if (reason instanceof FieldPlaneHttpError) {
    switch (reason.status) {
      case 404: return 'This run has no field data. Solve the design again to see it.';
      case 409: return 'This run’s field data changed. Select the completed run again.';
      case 410: return 'Solve the design again to see the field plane.';
      case 422: return reason.remedy
        ? `${reason.message} ${reason.remedy}`
        : 'This solve has no field plane. Turn on Keep field plane data, then solve again.';
      case 429: return 'WG is working on a newer field plane. Wait for it to appear.';
      case 503: return 'Waiting for the solve to finish.';
      case 504: return 'The field plane took too long to calculate. Try again.';
      default: return reason.status >= 400 && reason.status < 500
        ? 'WG could not calculate this field plane and has recorded the problem. Select the run again.'
        : 'WG could not calculate this field plane and has recorded the problem. Select the run again.';
    }
  }
  if (reason instanceof Error && reason.name === 'AbortError') return 'field-plane request cancelled';
  return failureWords(reason, 'WG could not calculate this field plane and has recorded the problem. Select the run again.', 'field plane');
}

export function createFieldPlaneStore(
  dependencies: FieldPlaneStoreDependencies = {},
): UseBoundStore<StoreApi<FieldPlaneStore>> {
  const fetchPlane = dependencies.fetchPlane ?? fetchFieldPlane;
  const fetchResults = dependencies.fetchResults ?? fetchJobResults;
  const preferenceStore = dependencies.preferences ?? viewerPreferences;
  const renderingDefaults = preferenceStore.getSnapshot();
  const remembered = new Map<string, RememberedPlane>();
  const cache = new FieldPlaneLruCache<DecodedFieldPlane>(dependencies.cacheCapacity);
  const requestQueue = new LatestFieldPlaneRequestQueue<PendingFieldPlaneRequest>();
  let activationGeneration = 0;
  let requestGeneration = 0;
  let lastAppliedGeneration = 0;
  let requestController: AbortController | null = null;
  let cacheJobId: string | null = null;
  let cacheGeometrySha256: string | null = null;
  let cacheSynthesisRevision: string | null = null;
  let displayedRequest: DisplayedFieldPlaneRequest | null = null;

  return create<FieldPlaneStore>((set, get) => {
    const cancelRequests = (): void => {
      requestGeneration += 1;
      requestQueue.clear();
      requestController?.abort();
      requestController = null;
      const current = get();
      set({
        generation: requestGeneration,
        status: current.field ? 'ready' : current.enabled ? 'idle' : current.status,
        error: null,
        lastErrorCode: null,
        frozenNormalizationDb: null,
      });
    };

    const startRequest = (pending: PendingFieldPlaneRequest): void => {
      const controller = new AbortController();
      requestController = controller;
      set({ status: 'loading', error: null, lastErrorCode: null });
      void fetchPlane(pending.jobId, pending.request, fetch, controller.signal)
        .then((field) => {
          if (controller.signal.aborted) return;
          const current = get();
          if (
            !shouldApplyFieldPlaneGeneration(pending.generation, lastAppliedGeneration)
            || !current.enabled
            || current.jobId !== pending.jobId
            || pending.generation < current.generation
          ) return;
          if (
            field.header.request_id !== pending.request.request_id
            || field.header.job_id !== pending.jobId
            || field.header.frequency_index !== pending.frequencyIndex
            || field.header.response_id !== pending.responseId
            || field.header.nx !== pending.plane.nx
            || field.header.ny !== pending.plane.ny
          ) throw new ProgramFault('response metadata does not match the field-plane request');

          if (cacheGeometrySha256 !== null && cacheGeometrySha256 !== field.header.geometry_sha256) cache.clear();
          cacheGeometrySha256 = field.header.geometry_sha256;
          if (!pending.responseId.startsWith('channel:')) cacheSynthesisRevision = field.header.synthesis_revision;
          cacheJobId = pending.jobId;
          cache.set(fieldPlaneCacheKey({
            jobId: pending.jobId,
            geometrySha256: field.header.geometry_sha256,
            synthesisRevision: cacheRevisionFor(pending.responseId, field.header.synthesis_revision),
            responseId: pending.responseId,
            frequencyIndex: pending.frequencyIndex,
            plane: pending.plane,
          }), field);
          lastAppliedGeneration = pending.generation;
          displayedRequest = {
            jobId: pending.jobId,
            plane: clonePlane(pending.plane),
            frequencyIndex: pending.frequencyIndex,
            responseId: pending.responseId,
            coarsened: pending.coarsened,
          };
          set({
            geometrySha256: field.header.geometry_sha256,
            synthesisRevision: field.header.synthesis_revision,
            lastAppliedGeneration,
            status: 'ready',
            error: null,
            lastErrorCode: null,
            field,
            windows: updateFieldPlaneWindows(current.windows, field, current.rangeLocked),
          });
        })
        .catch((reason: unknown) => {
          if (controller.signal.aborted) return;
          const current = get();
          if (reason instanceof FieldPlaneHttpError && reason.status === 429) {
            set({ lastSupersededBy: reason.replacementRequestId });
            if (!current.enabled || current.jobId !== pending.jobId || pending.generation < current.generation) return;
            set({ status: current.field ? 'ready' : 'idle', error: null, lastErrorCode: null });
            return;
          }
          if (!current.enabled || current.jobId !== pending.jobId || pending.generation < current.generation) return;
          set({
            status: 'error',
            error: fieldPlaneErrorMessage(reason),
            lastErrorCode: reason instanceof FieldPlaneHttpError ? reason.code : null,
          });
        })
        .finally(() => {
          if (requestController === controller) requestController = null;
          const wasActive = requestQueue.isActive(pending);
          const next = requestQueue.complete(pending);
          if (next) {
            startRequest(next);
            return;
          }
          const current = get();
          if (wasActive && !requestQueue.hasWork && current.status === 'loading') {
            set({ status: current.field ? 'ready' : 'idle' });
          }
        });
    };

    const load = (
      jobId: string,
      plane: FieldPlaneSpec,
      frequencyIndex: number,
      responseId: FieldPlaneResponseId = 'system',
      coarsened = false,
    ): void => {
      requestGeneration += 1;
      const generation = requestGeneration;
      set({ generation, status: 'loading', error: null, lastErrorCode: null });

      if (cacheJobId === jobId && cacheGeometrySha256 !== null) {
        const cached = cache.get(fieldPlaneCacheKey({
          jobId,
          geometrySha256: cacheGeometrySha256,
          synthesisRevision: cacheRevisionFor(responseId, cacheSynthesisRevision),
          responseId,
          frequencyIndex,
          plane,
        }));
        if (cached) {
          requestQueue.dropQueued();
          lastAppliedGeneration = generation;
          displayedRequest = {
            jobId,
            plane: clonePlane(plane),
            frequencyIndex,
            responseId,
            coarsened,
          };
          set({
            geometrySha256: cacheGeometrySha256,
            synthesisRevision: cached.header.synthesis_revision,
            lastAppliedGeneration,
            status: 'ready',
            error: null,
            lastErrorCode: null,
            field: cached,
            windows: updateFieldPlaneWindows(get().windows, cached, get().rangeLocked),
          });
          return;
        }
      }

      let request: FieldPlaneRequest;
      try {
        request = buildFieldPlaneRequest({
          requestId: nextRequestId(),
          plane,
          frequencyIndex,
          responseId,
        });
      } catch (reason) {
        set({
          status: 'error',
          error: fieldPlaneErrorMessage(reason),
          lastErrorCode: reason instanceof FieldPlaneHttpError ? reason.code : null,
        });
        return;
      }
      const pending = {
        generation,
        jobId,
        plane: clonePlane(plane),
        frequencyIndex,
        responseId,
        coarsened,
        request,
      };
      const ready = requestQueue.enqueue(pending);
      if (ready) startRequest(ready);
    };

    const responseOptionsFor = (jobId: string, results: ResultData): FieldPlaneResponseOption[] => {
      const origin = jobsSocket.getSnapshot().jobs.find(job => job.id === jobId)?.config_summary.import_origin;
      return fieldPlaneResponseOptions(results, origin);
    };

    const reportActivationFailure = (reason: unknown): void => {
      set({
        status: 'error',
        error: fieldPlaneErrorMessage(reason),
        lastErrorCode: reason instanceof FieldPlaneHttpError ? reason.code : null,
      });
    };

    /** Install a run's frequencies and views, then request the current plane.
     * The caller has already fenced stale activations. */
    const applyActivationResults = (jobId: string, results: ResultData, saved: RememberedPlane | undefined): void => {
      const frequenciesHz = [...results.frequencies];
      if (!frequenciesHz.length || frequenciesHz.some((value) => !Number.isFinite(value) || value <= 0)) {
        throw new ProgramFault('the selected result has no valid solved frequencies');
      }
      const current = get();
      if (!current.enabled || current.jobId !== jobId || !current.plane) return;
      const frequencyIndex = saved?.frequencyIndex === null || saved?.frequencyIndex === undefined
        ? nearestFieldPlaneFrequencyIndex(frequenciesHz)
        : Math.max(0, Math.min(frequenciesHz.length - 1, saved.frequencyIndex));
      const responseOptions = responseOptionsFor(jobId, results);
      const responseId = validResponseId(saved?.responseId ?? responseOptions[0]?.id ?? 'system', responseOptions);
      set({ frequenciesHz, frequencyStatus: results.frequency_status ?? null, frequencyIndex, responseOptions, responseId });
      remember(jobId, current.plane, frequencyIndex, responseId);
      requestCurrentPlane(get(), current.plane);
    };

    const loadActivationResults = (jobId: string, saved = remembered.get(jobId)): void => {
      activationGeneration += 1;
      const generation = activationGeneration;
      set({ status: 'loading', error: null, lastErrorCode: null });
      void fetchResults(jobId)
        .then((results) => {
          if (generation !== activationGeneration) return;
          applyActivationResults(jobId, results, saved);
        })
        .catch((reason: unknown) => {
          const current = get();
          if (generation !== activationGeneration || !current.enabled || current.jobId !== jobId) return;
          reportActivationFailure(reason);
        });
    };

    const requestCurrentPlane = (current: FieldPlaneStore, plane: FieldPlaneSpec): void => {
      if (!current.jobId || current.source === 'fem') return;
      if (!current.frequenciesHz.length) {
        // A plane edit fences the pending results continuation and restarts it
        // before any pressure request can use uninitialised frequency metadata.
        loadActivationResults(current.jobId);
        return;
      }
      const coarsened = current.dragging;
      const requestPlane = coarsened
        ? { ...clonePlane(plane), nx: DRAG_GRID_SIZE, ny: DRAG_GRID_SIZE }
        : clonePlane(plane);
      load(current.jobId, requestPlane, current.frequencyIndex, current.responseId, coarsened);
    };

    const remember = (
      jobId: string,
      plane: FieldPlaneSpec,
      frequencyIndex: number,
      responseId: FieldPlaneResponseId,
    ): void => {
      const saved = remembered.get(jobId);
      const hasFrequencies = get().frequenciesHz.length > 0;
      remembered.set(jobId, {
        plane: clonePlane(plane),
        frequencyIndex: hasFrequencies ? frequencyIndex : saved?.frequencyIndex ?? null,
        responseId: hasFrequencies ? responseId : saved?.responseId ?? responseId,
      });
    };

    const activate = (jobId: string, suppliedDefault: FieldPlaneSpec): void => {
      activationGeneration += 1;
      cancelRequests();
      displayedRequest = null;
      if (cacheJobId !== jobId) {
        cache.clear();
        cacheJobId = jobId;
        cacheGeometrySha256 = null;
        cacheSynthesisRevision = null;
      }
      const saved = remembered.get(jobId);
      const plane = clonePlane(saved?.plane ?? suppliedDefault);
      set({
        enabled: true,
        source: 'exterior',
        displayMode: get().source === 'fem' ? preferenceStore.getSnapshot().fieldPlaneDisplayMode : get().displayMode,
        animating: get().source !== 'fem' && get().animating,
        dragging: false,
        jobId,
        geometrySha256: cacheGeometrySha256,
        synthesisRevision: cacheSynthesisRevision,
        plane,
        frequencyIndex: saved?.frequencyIndex ?? 0,
        frequenciesHz: [],
        frequencyStatus: null,
        responseId: 'system',
        responseOptions: [],
        status: 'loading',
        error: null,
        lastErrorCode: null,
        lastSupersededBy: null,
        field: null,
        frozenNormalizationDb: null,
      });
      loadActivationResults(jobId, saved);
    };

    return {
      enabled: false,
      source: 'exterior',
      dragging: false,
      jobId: null,
      geometrySha256: null,
      synthesisRevision: null,
      plane: null,
      frequencyIndex: 0,
      frequenciesHz: [],
      frequencyStatus: null,
      responseId: 'system',
      responseOptions: [],
      generation: 0,
      lastAppliedGeneration: 0,
      status: 'idle',
      error: null,
      lastErrorCode: null,
      lastSupersededBy: null,
      field: null,
      frozenNormalizationDb: null,
      displayMode: renderingDefaults.fieldPlaneDisplayMode,
      rangeLocked: renderingDefaults.fieldPlaneRangeLocked,
      animationSpeed: renderingDefaults.fieldPlaneAnimationSpeed,
      animating: false,
      isolines: false,
      windows: initialFieldPlaneWindows(),
      enable: activate,
      enableFem: (jobId, defaultPlane) => {
        activationGeneration += 1;
        cancelRequests();
        displayedRequest = null;
        set({
          enabled: true, source: 'fem', dragging: false, jobId,
          plane: clonePlane(defaultPlane), field: null,
          geometrySha256: null, synthesisRevision: null,
          frequenciesHz: [], frequencyStatus: null, frequencyIndex: 0,
          responseId: 'system', responseOptions: [], status: 'ready', error: null,
          lastErrorCode: null, lastSupersededBy: null, animating: false,
        });
      },
      selectJob: (jobId, suppliedDefault) => {
        const current = get();
        if (current.enabled && current.source === 'exterior' && current.jobId === jobId) return;
        activate(jobId, suppliedDefault);
      },
      disable: () => {
        activationGeneration += 1;
        cancelRequests();
        displayedRequest = null;
        set({
          enabled: false,
          source: 'exterior',
          displayMode: get().source === 'fem' ? preferenceStore.getSnapshot().fieldPlaneDisplayMode : get().displayMode,
          dragging: false,
          jobId: null,
          geometrySha256: null,
          synthesisRevision: null,
          plane: null,
          frequencyIndex: 0,
          frequenciesHz: [],
          frequencyStatus: null,
          responseId: 'system',
          responseOptions: [],
          status: 'idle',
          error: null,
          lastErrorCode: null,
          lastSupersededBy: null,
          field: null,
          frozenNormalizationDb: null,
          animating: false,
        });
      },
      setFrequencyIndex: (frequencyIndex) => {
        const current = get();
        if (
          !current.enabled
          || !current.jobId
          || !current.plane
          || !Number.isSafeInteger(frequencyIndex)
          || frequencyIndex < 0
          || frequencyIndex >= current.frequenciesHz.length
          || frequencyIndex === current.frequencyIndex
        ) return;
        remember(current.jobId, current.plane, frequencyIndex, current.responseId);
        set({ frequencyIndex });
        requestCurrentPlane({ ...current, frequencyIndex }, current.plane);
      },
      setResponseId: (responseId) => {
        const current = get();
        if (!current.enabled || !current.jobId || !current.plane) return;
        const next = validResponseId(responseId, current.responseOptions);
        if (next !== responseId || next === current.responseId) return;
        remember(current.jobId, current.plane, current.frequencyIndex, next);
        set({ responseId: next });
        requestCurrentPlane({ ...current, responseId: next }, current.plane);
      },
      setPlane: (plane) => {
        const current = get();
        if (!current.enabled || !current.jobId) return;
        const next = clonePlane(plane);
        remember(current.jobId, next, current.frequencyIndex, current.responseId);
        set({ plane: next, dragging: false, frozenNormalizationDb: null });
        requestCurrentPlane({ ...current, plane: next, dragging: false }, next);
      },
      beginPlaneDrag: () => {
        const current = get();
        if (!current.enabled || current.dragging || !current.jobId || !current.plane) return;
        set({
          dragging: true,
          frozenNormalizationDb: current.field
            ? maxFieldSplDb(current.field.real, current.field.imag)
            : null,
        });
      },
      updatePlaneDrag: (plane) => {
        const current = get();
        if (!current.enabled || !current.dragging || !current.jobId || !current.plane) return;
        const next = { ...clonePlane(plane), nx: current.plane.nx, ny: current.plane.ny };
        remember(current.jobId, next, current.frequencyIndex, current.responseId);
        set({ plane: next });
        requestCurrentPlane(current, next);
      },
      endPlaneDrag: (plane) => {
        const current = get();
        if (!current.enabled || !current.jobId || !current.plane) return;
        const next = clonePlane(plane ?? current.plane);
        remember(current.jobId, next, current.frequencyIndex, current.responseId);
        set({ plane: next, dragging: false, frozenNormalizationDb: null });
        if (
          current.field
          && displayedRequest
          && !requestQueue.hasWork
          && !displayedRequest.coarsened
          && displayedRequest.jobId === current.jobId
          && displayedRequest.frequencyIndex === current.frequencyIndex
          && displayedRequest.responseId === current.field.header.response_id
          && displayedRequest.responseId === current.responseId
          && displayedRequest.plane.nx === next.nx
          && displayedRequest.plane.ny === next.ny
          && current.field.header.nx === next.nx
          && current.field.header.ny === next.ny
          && samePlaneTransform(displayedRequest.plane, next)
        ) return;
        requestCurrentPlane({ ...current, plane: next, dragging: false }, next);
      },
      cancelPending: () => {
        activationGeneration += 1;
        cancelRequests();
        set({ dragging: false, frozenNormalizationDb: null });
      },
      resume: () => {
        const current = get();
        if (!current.enabled || !current.jobId || !current.plane || current.source === 'fem') return;
        if (!current.frequenciesHz.length) {
          activate(current.jobId, current.plane);
          return;
        }
        requestCurrentPlane(current, current.plane);
      },
      reportUnavailable: (reason) => {
        activationGeneration += 1;
        cancelRequests();
        displayedRequest = null;
        set({
          enabled: false,
          source: 'exterior',
          displayMode: get().source === 'fem' ? preferenceStore.getSnapshot().fieldPlaneDisplayMode : get().displayMode,
          dragging: false,
          jobId: null,
          geometrySha256: null,
          synthesisRevision: null,
          plane: null,
          frequenciesHz: [],
          frequencyStatus: null,
          responseId: 'system',
          responseOptions: [],
          status: 'error',
          error: reason,
          lastErrorCode: null,
          lastSupersededBy: null,
          field: null,
          frozenNormalizationDb: null,
          animating: false,
        });
      },
      retry: () => {
        const current = get();
        if (!current.enabled || !current.jobId || !current.plane) return;
        requestCurrentPlane(current, current.plane);
      },
      retryIfBlocked: () => {
        const current = get();
        if (current.status !== 'error' || current.lastErrorCode !== 'solve_running_or_queued') return;
        if (!current.enabled || !current.jobId || !current.plane || !current.frequenciesHz.length) return;
        requestCurrentPlane(current, current.plane);
      },
      applyRecombined: (jobId, results) => {
        // The cache outlives disable, FEM and unavailable states, and a later
        // activation of the same run reuses it, so drop the planes the old
        // crossover shaped whatever is shown. Raw-channel planes stay valid.
        if (cacheJobId === jobId) {
          cache.deleteWhere((key) => !isRawChannelCacheKey(key));
          cacheSynthesisRevision = null;
        }
        const current = get();
        if (!current.enabled || current.source !== 'exterior' || current.jobId !== jobId || !current.plane) return;
        if (!current.frequenciesHz.length) {
          // Activation is still reading results that may predate this
          // recombine: fence that read and use the recombined results.
          activationGeneration += 1;
          try {
            applyActivationResults(jobId, results, remembered.get(jobId));
          } catch (reason) {
            reportActivationFailure(reason);
          }
          return;
        }
        const responseOptions = responseOptionsFor(jobId, results);
        const responseId = validResponseId(current.responseId, responseOptions);
        // A settled raw-channel plane is what it was: no crossover shapes it.
        const unaffected = responseId === current.responseId
          && responseId.startsWith('channel:')
          && current.status === 'ready'
          && current.field?.header.response_id === responseId
          && !requestQueue.hasWork;
        set(unaffected ? { responseOptions, responseId } : { responseOptions, responseId, synthesisRevision: null });
        remember(jobId, current.plane, current.frequencyIndex, responseId);
        if (unaffected) return;
        displayedRequest = null;
        requestCurrentPlane(get(), current.plane);
      },
      setDisplayMode: (displayMode) => {
        const current = get();
        if (displayMode === current.displayMode) return;
        set({ displayMode, animating: displayMode === 'instantaneous' ? current.animating : false });
        if (current.source === 'exterior') {
          preferenceStore.update({ fieldPlaneDisplayMode: displayMode });
        }
      },
      setRangeLocked: (rangeLocked) => {
        const current = get();
        if (rangeLocked === current.rangeLocked) return;
        set({
          rangeLocked,
          windows: !rangeLocked && current.field
            ? updateFieldPlaneWindows(current.windows, current.field, false)
            : current.windows,
        });
        preferenceStore.update({ fieldPlaneRangeLocked: rangeLocked });
      },
      setAnimationSpeed: (animationSpeed) => {
        if (!Number.isFinite(animationSpeed) || animationSpeed < 0.1 || animationSpeed > 4) return;
        if (animationSpeed === get().animationSpeed) return;
        set({ animationSpeed });
        preferenceStore.update({ fieldPlaneAnimationSpeed: animationSpeed });
      },
      setAnimating: (animating) => {
        const current = get();
        if (!current.enabled || (animating === current.animating && (!animating || current.displayMode === 'instantaneous'))) return;
        if (animating) {
          set({ animating: true, displayMode: 'instantaneous' });
          // Playing an interior field must not change the saved exterior mode
          // or schedule a viewer-settings upload for ordinary CAD results.
          if (current.source === 'exterior' && current.displayMode !== 'instantaneous') {
            preferenceStore.update({ fieldPlaneDisplayMode: 'instantaneous' });
          }
          return;
        }
        set({ animating: false });
      },
      setIsolines: (isolines) => {
        if (isolines !== get().isolines) set({ isolines });
      },
      applyRenderingPreferences: (preferences) => {
        const current = get();
        const unlocked = current.rangeLocked && !preferences.fieldPlaneRangeLocked;
        // The saved mode is the exterior plane's. An interior field keeps its own
        // mode and animation, and takes the saved one up when it closes.
        const displayMode = current.source === 'fem' ? current.displayMode : preferences.fieldPlaneDisplayMode;
        set({
          displayMode,
          rangeLocked: preferences.fieldPlaneRangeLocked,
          animationSpeed: preferences.fieldPlaneAnimationSpeed,
          animating: displayMode === 'instantaneous' ? current.animating : false,
          windows: unlocked && current.field
            ? updateFieldPlaneWindows(current.windows, current.field, false)
            : current.windows,
        });
      },
    };
  });
}

export const useFieldPlaneStore = createFieldPlaneStore();
