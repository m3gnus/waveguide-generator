import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { designForFamily, type DesignDocument } from '../stores/design';
import type { SolveOptions } from '../stores/solveOptions';
import { SOLVE_PLAN_DEBOUNCE_MS, SOLVE_PLAN_RECOVERY_MS, useSolvePlan } from './useSolvePlan';

const PLAN = {
  engine: 'bempp',
  formulation: 'full-3d',
  reason: "explicit solver_mode='full_3d'",
  eligibility_reasons: [],
};

const OPTIONS: SolveOptions = {
  engine: 'auto', solver_mode: 'full_3d', symmetry: 'auto', mesh_validation_mode: 'warn',
  verbose: false, frequency_spacing: 'log',
  polar_config: {
    angle_range: [0, 180, 37], angle_step: 5, distance: 2, norm_angle: 5, inclination: 45,
    enabled_axes: ['horizontal'], observation_origin: 'mouth', spherical_sampling: false,
    field_plane: true,
  },
};

const ok = () => new Response(JSON.stringify(PLAN), {
  status: 200, headers: { 'Content-Type': 'application/json' },
});

const flushReact = () => act(async () => {
  await Promise.resolve();
  await vi.advanceTimersByTimeAsync(0);
  await Promise.resolve();
});

function Subject({ design, onSolve = () => undefined }: {
  design: DesignDocument;
  onSolve?: (plan: ReturnType<typeof useSolvePlan>['plan']) => void;
}) {
  const [engine, setEngine] = useState('auto');
  const { plan, error, isPending } = useSolvePlan(design, { ...OPTIONS, engine });
  return <>
    <select value={engine} onChange={(event) => setEngine(event.target.value)}>
      <option value="auto">AUTO</option><option value="metal">Metal</option>
    </select>
    <button onClick={() => onSolve(plan)}>Solve</button>
    <div data-tag="subject">{plan ? 'ready' : error ?? (isPending ? 'pending' : 'idle')}</div>
  </>;
}

describe('useSolvePlan', () => {
  let host: HTMLDivElement;
  let root: Root;
  let client: QueryClient;
  let fetchMock: ReturnType<typeof vi.fn>;
  let design: DesignDocument;

  beforeEach(() => {
    vi.useFakeTimers();
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    fetchMock = vi.fn(async () => ok());
    vi.stubGlobal('fetch', fetchMock);
    client = new QueryClient();
    design = designForFamily('OSSE');
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    client.clear();
    vi.unstubAllGlobals();
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  const mount = async () => {
    await act(async () => {
      root.render(<QueryClientProvider client={client}><Subject design={design}/></QueryClientProvider>);
    });
    // The hook debounces the request body before the query is allowed to run.
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_DEBOUNCE_MS); });
    await flushReact();
  };

  const text = () => host.querySelector('[data-tag="subject"]')?.textContent ?? '';

  it('retains a refused parametric plan blocker for the shared readiness UI', async () => {
    const readiness = { code: 'engine_unavailable', engine: 'beat-metal', message: 'BEAT Metal needs preparing.',
      remedies: [{ kind: 'prepare', engine: 'beat-metal', disabled_reason: null }] };
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ ...PLAN, readiness })));
    let snapshot: ReturnType<typeof useSolvePlan> | undefined;
    function Readiness() { snapshot = useSolvePlan(design, OPTIONS); return null; }
    await act(async () => root.render(<QueryClientProvider client={client}><Readiness/></QueryClientProvider>));
    await flushReact();
    expect(snapshot?.readiness).toEqual(readiness);
    expect(snapshot?.error).toBe(readiness.message);
    expect(snapshot?.plan).toBeNull();
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('hides the previous plan on a select change followed immediately by Solve', async () => {
    const onSolve = vi.fn();
    await act(async () => {
      root.render(<QueryClientProvider client={client}><Subject design={design} onSolve={onSolve}/></QueryClientProvider>);
    });
    await flushReact();
    expect(text()).toBe('ready');
    const select = host.querySelector('select')!;
    act(() => {
      select.value = 'metal';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    act(() => host.querySelector('button')!.click());
    expect(onSolve).toHaveBeenLastCalledWith(null);
    expect(text()).toBe('pending');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    let resolve!: (response: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise<Response>((done) => { resolve = done; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_DEBOUNCE_MS); });
    expect(text()).toBe('pending');
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).options.engine).toBe('metal');
    await act(async () => { resolve(ok()); });
    await flushReact();
    act(() => host.querySelector('button')!.click());
    expect(onSolve).toHaveBeenLastCalledWith(PLAN);
  });

  it('retries a fault once, without the design changing', async () => {
    fetchMock.mockImplementationOnce(async () => { throw new TypeError('WG is not responding'); });
    await mount();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // The default retry delay, as useCapabilities relies on it too.
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    await flushReact();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(text()).toBe('ready');
  });

  it('keeps asking while the backend is unreachable, and recovers when it answers', async () => {
    // The reported failure: the window stays open, the socket never reconnects
    // to trigger `useCapabilityRefreshOnReconnect`, and Solve used to stay grey
    // for the rest of the session because nothing here ever asked again.
    fetchMock.mockImplementation(async () => { throw new TypeError('WG is not responding'); });
    await mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    await flushReact();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(text()).toContain('WG is not responding');

    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_RECOVERY_MS); });
    await flushReact();
    expect(fetchMock.mock.calls.length).toBeGreaterThan(2);

    fetchMock.mockImplementation(async () => ok());
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_RECOVERY_MS); });
    await flushReact();
    expect(text()).toBe('ready');
  });

  it('stops polling once the plan arrives', async () => {
    await mount();
    expect(text()).toBe('ready');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_RECOVERY_MS * 4); });
    await flushReact();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('plans a native design under its own formula and shows the refusal before submission', async () => {
    design = designForFamily('OSSE-ADAPTER-CONTROLS');
    const message = 'BEMPP requires a closed body, but OSSE-ADAPTER-CONTROLS only supports a bare horn with zero wall thickness.';
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: message }), {
      status: 422, headers: { 'Content-Type': 'application/json' },
    }));
    await mount();
    expect(text()).toContain(message);
    expect(text()).not.toContain('ready');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).design.formula).toBe('OSSE-ADAPTER-CONTROLS');
  });

  it.each([500, 503, 408, 429])('recovers from HTTP %s without a design edit', async (status) => {
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: 'temporarily unavailable' }), { status }));
    await mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    await flushReact();
    expect(text()).toContain('temporarily unavailable');
    fetchMock.mockImplementation(async () => ok());
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_RECOVERY_MS); });
    await flushReact();
    expect(text()).toBe('ready');
  });

  it.each([
    'symmetry plane intersects the mouth',
    'The enclosure leaves 0.00 mm of baffle beside the mouth on the right; set the right margin to at least 0.1 mm.',
  ])('takes a refusal as the answer: no retry, no polling, message shown (%s)', async (message) => {
    // 422 is the server considering the submission and declining it. Asking
    // again cannot change it, and polling would replace the reason the user
    // needs with a pending state.
    fetchMock.mockImplementation(async () => new Response(
      JSON.stringify({ detail: message }),
      { status: 422, headers: { 'Content-Type': 'application/json' } },
    ));
    await mount();
    expect(text()).toContain(message);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(SOLVE_PLAN_RECOVERY_MS * 4); });
    await flushReact();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
