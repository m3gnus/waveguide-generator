const bytes = (values: number[]) => btoa(String.fromCharCode(...values));
const floats = (values: number[]) => bytes([...new Uint8Array(new Float32Array(values).buffer)]);

/** One coupled plane answer over a 2 × 2 grid, all in air, with this pressure everywhere. */
export function femPlaneReply(pressure = 1) {
  return { nx: 2, ny: 2, points_mm: floats(Array<number>(12).fill(0)),
    pressure_real: floats(Array<number>(4).fill(pressure)), pressure_imag: floats(Array<number>(4).fill(0)),
    region_class: bytes([2, 2, 2, 2]), crosses_body: bytes([0]), valid_mask: bytes([1, 1, 1, 1]),
    frequency_hz: 100, channel_id: 'front', scope: 'combined', quantity: 'pressure',
    phasor_convention: 'exp(-i omega t)', unit: 'Pa' };
}
