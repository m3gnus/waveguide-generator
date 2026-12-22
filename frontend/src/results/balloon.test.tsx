import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { buildBalloonGeometry } from './Balloon3D';
import { BalloonRenderer, balloonMissingReason, closestFrequencyIndex, ForwardBeamRenderer, hasBalloonData, sampleBalloonGrid } from './balloon';
import type { ResultPayload } from './types';
import { drawnViewIn } from './drawnCharts';

const fiberMocks = vi.hoisted(() => ({ canvas: vi.fn() }));
vi.mock('@react-three/fiber', () => ({
  Canvas: (props: unknown) => { fiberMocks.canvas(props); return <div data-testid="three-canvas"/>; },
  useThree: () => ({ camera: { position: { set: vi.fn() }, up: { set: vi.fn() }, lookAt: vi.fn(), updateProjectionMatrix: vi.fn() } }),
}));
vi.mock('@react-three/drei', () => ({ OrbitControls: () => null }));

function createImageData(width: number, height: number) {
  return { width, height, data: new Uint8ClampedArray(width * height * 4) };
}

describe('spherical result renderers', () => {
  it('hands Copy and Export the balloon grid at the frequency the slider shows', () => {
    const result: ResultPayload = { frequencies: [500, 1_000], balloon: { frequencies: [500, 1_000], theta_deg: [0, 90], phi_deg: [0, 120, 240], spl_norm_db: [[[0, 0, 0], [-10, -12, -14]], [[0, 0, 0], [-20, -22, -24]]] } };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    act(() => root.render(<BalloonRenderer result={result}/>));
    const view = () => drawnViewIn(host)!.spec('3D Balloon');
    // It opens nearest 1 kHz.
    expect(view()).toMatchObject({ kind: 'balloon', title: '3D Balloon', levels_db: [[0, 0, 0], [-20, -22, -24]], range_db: 30 });
    const slider = host.querySelector<HTMLInputElement>('[aria-label="Balloon frequency"]')!;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(slider, '0');
      slider.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(view()).toMatchObject({ levels_db: [[0, 0, 0], [-10, -12, -14]] });
    expect(view()?.subtitle).toContain('500');
    act(() => root.unmount());
    expect(drawnViewIn(host)).toBeNull();
    host.remove();
  });

  it('interpolates the wrapped regular balloon grid', () => {
    const theta = [0, 90];
    const phi = [0, 90, 180, 270];
    const grid = [[0, 0, 0, 0], [-10, -20, -30, -40]];
    expect(sampleBalloonGrid(theta, phi, grid, 45, 45)).toBeCloseTo(-7.5);
    expect(sampleBalloonGrid(theta, phi, grid, 90, 315)).toBeCloseTo(-25);
  });
  it('validates availability, starts nearest 1 kHz, and explains missing backend data', () => {
    const result: ResultPayload = { frequencies: [], metadata: { balloon_sampling: { status: 'backend_unsupported' } } };
    expect(hasBalloonData(result)).toBe(false);
    expect(closestFrequencyIndex([250, 800, 1600])).toBe(1);
    expect(balloonMissingReason(result, '3D Balloon')).toContain('this engine');
  });
  it('builds a closed coloured 3D surface with a repeated azimuth seam', () => {
    const geometry = buildBalloonGeometry([0, 90, 180], [0, 120, 240], [[0, 0, 0], [-6, -12, -18], [-30, -30, -30]]);
    expect(geometry.getAttribute('position').count).toBe(12);
    expect(geometry.getAttribute('normal').count).toBe(12);
    expect(geometry.getAttribute('color').count).toBe(12);
    expect(geometry.getIndex()?.count).toBe(36);
    const positions = geometry.getAttribute('position');
    expect(positions.getX(4)).toBeCloseTo(positions.getX(7));
    expect(positions.getY(4)).toBeCloseTo(positions.getY(7));
    geometry.dispose();
  });
  it('renders independent frequency sliders for Balloon and Forward Beam cards', () => {
    const result: ResultPayload = { frequencies: [500, 1_000], balloon: { frequencies: [500, 1_000], theta_deg: [0, 90], phi_deg: [0, 120, 240], spl_norm_db: [[[0, 0, 0], [-10, -12, -14]], [[0, 0, 0], [-20, -22, -24]]] } };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    const context = { scale: vi.fn(), clearRect: vi.fn(), fillRect: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), fill: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), stroke: vi.fn(), createImageData, putImageData: vi.fn(), drawImage: vi.fn() };
    const getContext = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as unknown as CanvasRenderingContext2D);
    act(() => root.render(<><BalloonRenderer result={result}/><ForwardBeamRenderer result={result}/></>));
    const slider = (name: string) => host.querySelector<HTMLInputElement>(`[aria-label="${name} frequency"]`)!;
    const move = (name: string, value: string) => act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(slider(name), value);
      slider(name).dispatchEvent(new Event('input', { bubbles: true }));
    });
    const positions = () => [slider('Balloon').value, slider('Forward beam').value];
    expect(positions()).toEqual(['1', '1']);
    move('Balloon', '0');
    expect(positions()).toEqual(['0', '1']);
    move('Balloon', '1'); move('Forward beam', '0');
    expect(positions()).toEqual(['1', '0']);
    act(() => root.unmount()); getContext.mockRestore(); host.remove();
  });
  it('paints the Forward Beam Map per pixel on the continuous ramp, not in ten flat bands', () => {
    // Level falls linearly off axis, so a banded map would show at most ten colours.
    const theta = [0, 30, 60, 90];
    const result: ResultPayload = { frequencies: [1_000], balloon: { frequencies: [1_000], theta_deg: theta, phi_deg: [0, 120, 240], spl_norm_db: [theta.map((angle) => [-angle / 3, -angle / 3, -angle / 3])] } };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    const putImageData = vi.fn();
    const context = { scale: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), stroke: vi.fn(), createImageData, putImageData, drawImage: vi.fn() };
    const getContext = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as unknown as CanvasRenderingContext2D);
    act(() => root.render(<ForwardBeamRenderer result={result}/>));
    const image = putImageData.mock.calls[0][0] as ImageData;
    const colours = new Set<string>();
    for (let offset = 0; offset < image.data.length; offset += 4) if (image.data[offset + 3] === 255) colours.add(image.data.slice(offset, offset + 3).join());
    expect(colours.size).toBeGreaterThan(40);
    // The disc is round: its corners stay transparent.
    expect(image.data[3]).toBe(0);
    act(() => root.unmount()); getContext.mockRestore(); host.remove();
  });
});
