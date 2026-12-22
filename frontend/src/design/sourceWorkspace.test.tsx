import { act, type ComponentProps } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { sourceEditorApi, type SourceDocument } from '../api/sourceEditor';
import { Editor } from './SourceContourEditor';
import { INITIAL_SOURCE } from './sourceContourEditing';
import { expandedPreset } from '../sketch/adapters/presetTestSupport';
import { seed } from '../sketch/adapters/sourceContour';
import { serializeSourceAuthoring } from '../sketch/adapters/sourceAuthoring';
import { wooferAssemblyContext } from '../sketch/adapters/sourceContext';
import { realSessionReady } from '../sketch/testSupport';
import type { EditRecord } from '../stores/designEdit';
import { sketchViewKey } from '../sketch/viewPreferences';

vi.mock('../api/sourceEditor', () => ({ sourceEditorApi: { validate: vi.fn(), presets: vi.fn() } }));

let host: HTMLDivElement, root: Root;
type Publish = EditRecord<SourceDocument>;
let publishes: Publish[];
beforeAll(realSessionReady);
beforeEach(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.removeItem(sketchViewKey);
  vi.mocked(sourceEditorApi.presets).mockResolvedValue([]);
  vi.mocked(sourceEditorApi.validate).mockImplementation(async document => ({
    document, geometry_sha256: 'geometry', excitation_sha256: 'excitation', meridian: {},
  }));
  publishes = [];
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.restoreAllMocks();
});
const svg = () => host.querySelector<SVGSVGElement>('svg[aria-label="Sketch drawing"]')!;
const button = (label: string) => {
  const found = [...host.querySelectorAll('button')].find(b => (b.getAttribute('aria-label') ?? b.textContent) === label);
  if (!found) throw new Error(`Missing button: ${label}`);
  return found;
};
const settle = async () => act(async () => { await vi.advanceTimersByTimeAsync(200); });
async function mount(document: SourceDocument = INITIAL_SOURCE, props: Partial<ComponentProps<typeof Editor>> = {}) {
  await act(async () => root.render(<Editor initialDocument={document} onClose={() => {}}
    host={{ commit: record => publishes.push(structuredClone(record)) }}
    {...props}/>));
  await settle();
  expect(button('Line (L)').disabled).toBe(false);
  vi.spyOn(svg(), 'getBoundingClientRect').mockReturnValue({ left: 0, top: 0, width: 640, height: 360 } as DOMRect);
}
const click = async (label: string) => act(async () => button(label).click());
const key = async (key: string) => act(async () => svg().dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true })));
const pointer = async (target: Element, type: string, x: number, y: number) => act(async () => {
  target.dispatchEvent(new MouseEvent(type, { bubbles: true, clientX: x, clientY: y, buttons: type === 'pointerup' ? 0 : 1 }));
});
function point(id: string) {
  const element = host.querySelector<SVGCircleElement>(`circle.sketch-point[data-id="${id}"]`)!;
  return { element, x: Number(element.getAttribute('cx')), y: Number(element.getAttribute('cy')) };
}
async function enter(label: string, value: string) {
  const field = host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
}
const drawn = (selector: string) => [...svg().querySelectorAll<SVGElement>(selector)];
/** Screen numbers to a tenth of a pixel. */
const px = (value: string | null) => (value ?? '').replace(/-?\d+(?:\.\d+)?/g, number => String(Math.round(Number(number) * 10) / 10));
const at = (element: Element, x: string, y: string) => px(`${element.getAttribute(x)},${element.getAttribute(y)}`);
/** What an element's classes say about it, without the names that only style it. */
const state = (element: Element) => [...element.classList].filter(word => !word.startsWith('sketch-') && !word.startsWith('role-')).join(' ');
/** Everything the canvas shows: what it is, its state, and where it is drawn. */
function drawing() {
  expect([svg().getAttribute('role'), svg().getAttribute('tabindex')]).toEqual(['application', '0']);
  drawn('.sketch-entity, .sketch-point, .sketch-glyph').forEach(item => expect(item.getAttribute('role')).toBe('button'));
  // Each thing that can be picked has a wider target over the same place.
  drawn('.sketch-entity').forEach(curve => expect(curve.previousElementSibling?.getAttribute('d')).toBe(curve.getAttribute('d')));
  drawn('.sketch-point').forEach(point => expect(at(point.previousElementSibling!, 'cx', 'cy')).toBe(at(point, 'cx', 'cy')));
  drawn('.sketch-glyph').forEach(mark => expect(mark.previousElementSibling?.getAttribute('data-id')).toBe(mark.getAttribute('data-id')));
  return {
    context: drawn('[data-context-id]').map(item => [item.querySelector('title')!.textContent,
      [state(item), item.style.pointerEvents === 'none' ? 'not selectable' : '', item.querySelector(':scope > text')?.lastChild?.textContent ?? ''].filter(Boolean).join('; '),
      px(item.querySelector('path:last-of-type')!.getAttribute('d'))]),
    curves: drawn('.sketch-entity').map(curve => [curve.getAttribute('aria-label'), state(curve), px(curve.getAttribute('d'))]),
    points: drawn('.sketch-point').map(point => [point.getAttribute('aria-label'), point.querySelector('title')!.textContent, state(point), at(point, 'cx', 'cy')]),
    marks: drawn('.sketch-glyph').map(mark => [mark.getAttribute('aria-label'), mark.lastChild!.textContent, state(mark), at(mark, 'x', 'y')]),
    dimensionLines: drawn('.sketch-extension-lines').map(line => px(line.getAttribute('d'))),
  };
}
/** The grid is even, and one line of it runs through the origin. */
function expectGridThroughOrigin(origin: { x: number; y: number }) {
  for (const [axis, across] of [['x', 'y2'], ['y', 'x2']] as const) {
    const lines = drawn('.sketch-grid line').filter(line => line.getAttribute(`${axis}1`) === line.getAttribute(`${axis}2`) && line.getAttribute(across) !== '0')
      .map(line => Number(line.getAttribute(`${axis}1`))).sort((a, b) => a - b);
    expect(lines.length).toBeGreaterThan(10);
    const step = lines[1] - lines[0];
    lines.slice(1).forEach((value, index) => expect(value - lines[index]).toBeCloseTo(step, 6));
    expect(Math.min(...lines.map(value => Math.abs(value - origin[axis])))).toBeCloseTo(0, 4);
  }
}
/** The toolbar's groups and buttons in order; `*` marks what is switched on. */
const toolbar = () => [...host.querySelectorAll('.sketch-toolbar [role="group"], .sketch-toolbar button')].map(item => {
  expect((item as HTMLButtonElement).disabled ?? false).toBe(false);
  const name = item.getAttribute('aria-label') ?? item.textContent;
  return item.tagName === 'BUTTON' ? `${name}${item.getAttribute('aria-pressed') === 'true' ? ' *' : ''}` : `[${name}]`;
});

const TOOLBAR = [
  '[Navigate]', 'Select (Esc)', 'Pan (hold Space)',
  '[Sketch]', 'Line (L)', '3-point arc (A)', 'Arc options', 'Dimension (D)', 'Split (S)',
  '[Modify]', 'Fillet (G)', 'Trim (T)', 'Extend (E)',
  '[Constraints]', 'Horizontal', 'Vertical', 'Coincident', 'Tangent', 'Fix', 'Equal', 'Parallel', 'Perpendicular', 'Midpoint', 'Point on', 'Undo', 'Redo',
  '[View]', 'Zoom out', 'Zoom in', 'Fit (F)', 'Fit all (Shift+F)', 'Dimensions *', 'Names', 'Constraints *', 'Line styles',
];
/** What the toolbar's buttons show on hover, with the shortcut of those that have one. */
const TOOLTIPS = [
  'Select (Esc)', 'Pan (hold Space)', 'Line (L)', '3-point arc (A)', 'Dimension (D)', 'Split (S)', 'Fillet (G)', 'Trim (T)', 'Extend (E)',
  'Horizontal (H)', 'Vertical (V)', 'Coincident', 'Tangent', 'Fix', 'Equal', 'Parallel (P)', 'Perpendicular (N)', 'Midpoint (M)', 'Point on',
  'Zoom out (−)', 'Zoom in (+)', 'Fit (F)', 'Fit all (Shift+F)', 'Line styles',
];
const toolbarWith = (tool: string) => TOOLBAR.map(name => name === tool ? `${name} *` : name);

function snapshotPublishes() {
  expect(publishes).toHaveLength(1);
  const [record] = publishes;
  expect(record.status).toBe('valid');
  expect(record.draftKey).toBe(JSON.stringify(record.authoring));
  // Retain W0's exact document and sidecar payload snapshots, projected from the
  // single atomic host call. Request-body baselines remain unchanged.
  expect([
    { callback: 'onDraftChange', payload: record.document },
    { callback: 'onAuthoringChange', payload: { ...(record.authoring as object), document: record.document } },
  ]).toMatchSnapshot();
}

describe('source workspace drawing', () => {
  it('HF contour', async () => {
    const document = expandedPreset('dome');
    await mount(document, { limit: { kind: 'throat', radius: 11, hard: true } });
    expect(host.querySelector('.sketch-limit > title')?.textContent).toContain('Throat');
    expect(svg().querySelector('[data-id="dome"]')).not.toBeNull();
    expect(drawing()).toEqual({
      context: [
        ['Throat r 11.00 🔒 · Set by the horn design', 'not selectable; Throat r 11.00 🔒', 'M608,254.5 l4,4 -4,4 -4,-4 Z'],
        ['Axis (r = 0.00)', '', 'M32,360 L32,0'],
        ['Rim plane (z = 0.00)', '', 'M0,258.5 L640,258.5'],
      ],
      curves: [
        ['Select arc Dome', 'moving under', 'M32,101.5 A637.1,637.1 0 0 1 450.9,258.5'],
        ['Select arc Surround', 'moving under', 'M450.9,258.5 A65.5,65.5 0 0 1 555.6,258.5'],
        ['Select line Land', 'rigid under', 'M555.6,258.5 L608,258.5'],
      ],
      points: [
        ['Select point Pole', 'pole: 0, 3 mm', 'under', '32,101.5'],
        ['Select point Dome edge', 'dome.rim: 8, 0 mm', 'under', '450.9,258.5'],
        ['Select point Surround edge', 'surround.rim: 10, 0 mm', 'under', '555.6,258.5'],
        ['Select point Rim', 'rim: 11, 0 mm', 'determined', '608,258.5'],
      ],
      marks: [
        ['Constraint pointOnLine c7', '⊙', 'ok', '40,89.5'],
        ['Constraint pointOnLine c8', '⊙', 'ok', '616,232.5'],
        ['Constraint pointOnLine c12', '⊙', 'ok', '616,218.5'],
      ],
      dimensionLines: [],
    });
    expectGridThroughOrigin({ x: 32, y: 258.545454 });
    expect([...host.querySelectorAll('.sketch-toolbar button[title]')].map(button => button.getAttribute('title'))).toEqual(TOOLTIPS);
    expect(toolbar()).toEqual(toolbarWith('Select (Esc)'));
  });
  it('woofer with aperture context', async () => {
    const document = expandedPreset('cone');
    const context = wooferAssemblyContext({ width_mm: 200, height_mm: 300, depth_mm: 80, front_z_mm: 0,
      woofer_xy_mm: [0, 0], horn_xy_mm: [0, 60], horn_length_mm: 40, mouth_radius_mm: 30, aperture_radius_mm: 14 }, 13);
    await mount(document, { context, limit: { kind: 'aperture', radius: 14 } });
    expect(svg().textContent).toContain('Aperture');
    expect(svg().textContent).toContain('Enclosure back');
    const hatch = svg().querySelector('.role-keepout path')!.getAttribute('fill')!.match(/^url\(#(.+)\)$/)![1];
    expect(svg().querySelector(`pattern[id="${hatch}"] line`)).not.toBeNull();
    expect(drawing()).toEqual({
      context: [
        ['Aperture r 14.00 · Double-click to edit limit', 'Aperture r 14.00', 'M608,114.3 l4,4 -4,4 -4,-4 Z'],
        ['Front baffle (z = 0.00)', '', 'M32,118.3 L566.9,118.3'],
        ['Front baffle (z = 0.00)', '', 'M608,118.3 L4146.3,118.3'],
        ['Enclosure back', '', 'M32,3409.7 L6203.4,3409.7'],
        ['Enclosure side (nearest, +x) 100.00 mm', 'near', 'M4146.3,3409.7 L4146.3,118.3'],
        ['Enclosure side (farthest, −y) 150.00 mm', 'far; not selectable', 'M6203.4,3409.7 L6203.4,118.3'],
        ['Minimum clearance 0.10 mm', 'not selectable', 'M32,3409.7 L6203.4,3409.7 L6203.4,3405.6 L32,3405.6 L32,3409.7'],
        ['Mounting collar', 'not selectable', 'M566.9,118.3 L608,118.3'],
        ['Axis (r = 0.00)', '', 'M32,360 L32,0'],
      ],
      curves: [
        ['Select arc Dust cap', 'moving under', 'M32,200.6 A133.7,133.7 0 0 1 155.4,282.9'],
        ['Select line Cone', 'moving under', 'M155.4,282.9 L443.4,118.3'],
        ['Select arc Surround', 'moving under', 'M443.4,118.3 A46.6,46.6 0 0 1 525.7,118.3'],
        ['Select line Land', 'rigid under', 'M525.7,118.3 L566.9,118.3'],
      ],
      points: [
        ['Select point Pole', 'pole: 0, -2 mm', 'under', '32,200.6'],
        ['Select point Dust-cap edge', 'cap.rim: 3, -4 mm', 'under', '155.4,282.9'],
        ['Select point Cone edge', 'cone.rim: 10, 0 mm', 'under', '443.4,118.3'],
        ['Select point Surround edge', 'surround.rim: 12, 0 mm', 'under', '525.7,118.3'],
        ['Select point Rim', 'rim: 13, 0 mm', 'under', '566.9,118.3'],
      ],
      marks: [
        ['Constraint pointOnLine c7', '⊙', 'ok', '40,188.6'],
        ['Constraint pointOnLine c8', '⊙', 'ok', '574.9,92.3'],
      ],
      dimensionLines: [],
    });
    expectGridThroughOrigin({ x: 32, y: 118.285714 });
    expect(toolbar()).toEqual(toolbarWith('Select (Esc)'));
  });
  it('conflict state', async () => {
    const state = seed(INITIAL_SOURCE);
    state.sketch.constraints.push({ id: 'radius', kind: 'distanceX', a: 'pole', b: 'rim', value: 8, driving: true, label: 'Typed radius' });
    const props = { initialAuthoring: serializeSourceAuthoring(state), limit: { kind: 'throat' as const, radius: 8, hard: true } };
    await mount(INITIAL_SOURCE, props);
    await act(async () => root.render(<Editor initialDocument={INITIAL_SOURCE} onClose={() => {}} {...props}
      limit={{ kind: 'throat', radius: 10, hard: true }}/>));
    await settle();
    expect(host.querySelector('.sketch-conflict-banner')?.textContent).toContain('The new throat conflicts with:');
    expect(host.querySelector('.sketch-conflict-banner')?.textContent).toContain('Typed radius');
    expect(drawing()).toEqual({
      context: [
        ['Throat r 8.00 🔒 · Set by the horn design', 'selected; not selectable; Throat r 8.00 🔒', 'M486,189.4 l4,4 -4,4 -4,-4 Z'],
        ['Axis (r = 0.00)', 'selected; Axis (r = 0.00)', 'M80,360 L80,0'],
        ['Rim plane (z = 0.00)', '', 'M0,193.4 L640,193.4'],
      ],
      curves: [
        ['Select line Piston', 'moving conflicting selected', 'M80,193.4 L486,193.4'],
      ],
      points: [
        ['Select point Pole', 'pole: 0, 0 mm', 'conflicting selected', '80,193.4'],
        ['Select point Rim', 'rim: 8, 0 mm', 'conflicting selected', '486,193.4'],
      ],
      marks: [
        ['Constraint pointOnLine c5 implied', '⊙', 'redundant conflicting problem', '88,181.4'],
        ['Constraint pointOnLine c6', '⊙', 'ok', '494,167.4'],
        ['Dimension distanceX radius Typed radius 8.00 mm implied', '8.00 mm', 'redundant conflicting problem', '283,213.4'],
        ['Constraint pointOnLine c10 implied', '⊙', 'redundant conflicting problem', '494,181.4'],
      ],
      dimensionLines: [
        'M80,193.4 L80,225.4 M486,193.4 L486,225.4 M80,219.4 L486,219.4',
      ],
    });
    expectGridThroughOrigin({ x: 80, y: 193.375 });
    expect(toolbar()).toEqual(toolbarWith('Select (Esc)'));
  });
  it('dimension editing with the value box open', async () => {
    await mount();
    await placeDimension();
    expect(host.querySelector<HTMLInputElement>('[aria-label="Dimension value"]')?.value).toBe('8');
    expect(host.querySelector('[aria-label="Edit dimension"]')).not.toBeNull();
    expect(drawing()).toEqual({
      context: [
        ['Aperture r 14.00 · Double-click to edit limit', 'Aperture r 14.00', 'M608,196.6 l4,4 -4,4 -4,-4 Z'],
        ['Front baffle (z = 0.00)', '', 'M32,200.6 L361.1,200.6'],
        ['Front baffle (z = 0.00)', '', 'M608,200.6 L937.1,200.6'],
        ['Enclosure back', '', 'M32,694.3 L1142.9,694.3'],
        ['Enclosure side (nearest, +x) 22.00 mm', 'near', 'M937.1,694.3 L937.1,200.6'],
        ['Enclosure side (farthest, −y) 27.00 mm', 'far; not selectable', 'M1142.9,694.3 L1142.9,200.6'],
        ['Minimum clearance 0.10 mm', 'not selectable', 'M32,694.3 L1142.9,694.3 L1142.9,690.2 L32,690.2 L32,694.3'],
        ['Mounting collar', 'not selectable', 'M361.1,200.6 L608,200.6'],
        ['Axis (r = 0.00)', '', 'M32,360 L32,0'],
      ],
      curves: [
        ['Select line Piston', 'moving under', 'M32,200.6 L361.1,200.6'],
      ],
      points: [
        ['Select point Pole', 'pole: 0, 0 mm', 'under', '32,200.6'],
        ['Select point Rim', 'rim: 8, 0 mm', 'determined', '361.1,200.6'],
      ],
      marks: [
        ['Constraint pointOnLine c5', '⊙', 'ok', '40,188.6'],
        ['Constraint pointOnLine c6', '⊙', 'ok', '369.1,174.6'],
        ['Dimension distanceX c10 Horizontal distance 8.00 mm', '8.00 mm', 'ok', '196.6,144.6'],
      ],
      dimensionLines: [
        'M32,200.6 L32,144.6 M361.1,200.6 L361.1,144.6 M32,150.6 L361.1,150.6',
      ],
    });
    expectGridThroughOrigin({ x: 32, y: 200.571428 });
    expect(toolbar()).toEqual(toolbarWith('Dimension (D)'));
  });
});

async function placeDimension() {
  await key('d');
  const a = point('pole'), b = point('rim');
  const x = (a.x + b.x) / 2, y = a.y;
  await pointer(svg(), 'pointermove', x, y);
  await pointer(svg(), 'pointerdown', x, y);
  await pointer(svg(), 'pointerup', x, y);
  await pointer(svg(), 'pointermove', x, y - 50);
  expect(host.querySelector('.sketch-dimension-preview')).not.toBeNull();
  await pointer(svg(), 'pointerdown', x, y - 50);
  await pointer(svg(), 'pointerup', x, y - 50);
  await settle();
  expect(host.querySelector('[aria-label="Edit dimension"]')).not.toBeNull();
}

describe('W0 nested editor host publishes at 77c641c8', () => {
  it('command publishes document then authoring with the complete payloads', async () => {
    await mount(); expect(publishes).toEqual([]);
    await key('s');
    const a = point('pole'), b = point('rim');
    await pointer(host.querySelector('.sketch-entity[data-id="piston"]')!, 'pointerdown', (a.x + b.x) / 2, (a.y + b.y) / 2);
    await settle();
    snapshotPublishes();
    expect((publishes[0].document!).contour.segments).toHaveLength(2);
  });
  it('multi-frame drag publishes only at release, document then authoring', async () => {
    await mount(); expect(publishes).toEqual([]);
    const rim = point('rim');
    await pointer(rim.element, 'pointerdown', rim.x, rim.y);
    for (const dx of [5, 10, 15]) {
      await pointer(svg(), 'pointermove', rim.x + dx, rim.y); await settle();
      expect(publishes).toEqual([]);
    }
    await pointer(svg(), 'pointerup', rim.x + 15, rim.y); await settle();
    snapshotPublishes();
    expect((publishes[0].document!).contour.points[1].r_mm).toBeGreaterThan(8);
  });
  it('placed dimension and its first value each publish a pair but merge into one undo step', async () => {
    await mount(); expect(publishes).toEqual([]);
    await placeDimension();
    snapshotPublishes();
    const placement = publishes.splice(0);
    await enter('Dimension value', '10');
    expect(publishes).toEqual([]); // Typing has no host side effects.
    await click('Apply dimension value'); await settle();
    snapshotPublishes();
    expect((placement[0].document!).contour.points[1].r_mm).toBe(8);
    expect((publishes[0].document!).contour.points[1].r_mm).toBeCloseTo(10, 8);
    publishes = [];
    await click('Undo'); await settle();
    expect((publishes[0].document!).contour.points[1].r_mm).toBe(8);
    const envelope = publishes[0].authoring as ReturnType<typeof serializeSourceAuthoring>;
    expect(envelope.sketch.constraints.filter(c => 'value' in c)).toEqual([]);
  });
});
