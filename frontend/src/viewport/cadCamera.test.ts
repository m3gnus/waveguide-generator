// @vitest-environment node
import { describe, expect, it } from 'vitest';
import fixture from './solverFrame.v2.fixture.json';
import { cadCameraAxes } from './cadCamera';

const option = (matrix: number[][]) => ({ previewFromRecord: matrix });
describe('CAD camera in the displayed record frame', () => {
  it('aims at each chosen frame, and leaves an earlier answer alone', () => {
    const plusZ = cadCameraAxes(option(fixture.axes['+z']));
    const minusY = cadCameraAxes(option(fixture.axes['-y']));
    // An already -y prepared record is faced along its solver +z and +y.
    expect(plusZ).toEqual({ direction: [0, 0, 1], up: [0, 1, 0] });
    // A +z record is faced from -y with CAD +z up.
    expect(minusY).toEqual({ direction: [0, -1, 0], up: [0, 0, 1] });
  });
});
