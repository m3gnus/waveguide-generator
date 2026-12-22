// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { findingName, findingSentence } from './cadFindingWords';

describe('finding words', () => {
  it('leaves what a symmetry fallback solves to the server’s own sentence', () => {
    const detail = 'WG will solve the half model as cut in CAD; it could not use any further symmetry for this one.';
    const finding = { id: 'f', kind: 'symmetry-cut-unverified', blocking: false, solved_domain: 'half', detail } as never;
    expect(findingSentence(finding)).toBe(detail);
    expect(findingName(finding)).not.toContain('whole');
  });
  it('names a lost mirror plane and keeps the server’s sentence for which and why', () => {
    const detail = 'This design is a quarter model, but WG solves the returned CAD model as a half: the top/bottom (y = 0) mirror was lost because the model differs from its mirror image by up to 160 mm.';
    const finding = { id: 'f', kind: 'symmetry-plane-lost', blocking: false, lost_planes: ['y0'], detail } as never;
    expect(findingName(finding)).toBe('WG solves this model with less symmetry than expected');
    expect(findingSentence(finding)).toBe(detail);
  });
  it('names a plane mirrored within the CAD tolerance and keeps the server’s sentence with its residual', () => {
    const detail = 'The model mirrors left/right (x = 0) to within 0.4 mm, not exactly (WG allows up to 1.65 mm for a model from CAD). WG keeps its positive side and mirrors that exactly.';
    const finding = { id: 'f', kind: 'symmetry-approximate', blocking: false, approximate_planes: ['x0'], detail } as never;
    expect(findingName(finding)).toBe('This model is mirrored within the CAD tolerance');
    expect(findingSentence(finding)).toBe(detail);
  });
  it('keeps the server’s reason for a model WG cannot judge', () => {
    const finding = { id: 'f', kind: 'stale-detection-unavailable', blocking: false, reason: 'no_document_signature' } as never;
    expect(findingName(finding)).toBe('WG cannot tell whether this model is out of date');
    expect(findingSentence(finding)).toBe('no document signature');
  });
});
