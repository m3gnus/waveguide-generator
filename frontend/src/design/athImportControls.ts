import { usesCurrentAthImport } from './athImportVersion';
import type { DesignDocument } from '../stores/design';

export const isCurrentAthImport = (design: DesignDocument): boolean => usesCurrentAthImport(design.text_import_version);
/** V3 controls, inherited by every later import version. */
export const isAthV3Import = (design: DesignDocument): boolean => isCurrentAthImport(design) && design.text_import_version !== 'ath-2026-09a-v2';

const NEGATIVE_LIP_OFFSET = 'Turn off the mouth lip or enter a front offset of 0 or more. The measured ATH rear crosses the lip with a negative offset.';

export function athControlError(path: string | undefined, value: number, design?: DesignDocument): string | undefined {
  if (path === 'ath_axial_scale' && (!Number.isFinite(value) || value <= 0)) return 'Enter a finite scale greater than 0.';
  if (path === 'mesh.ath_throat_ext_segments' && (!Number.isInteger(value) || value < 1 || value > 4096)) return 'Enter a whole number from 1 to 4096.';
  if (path === 'mesh.ath_roundover.radius' && (!Number.isFinite(value) || value <= 0)) return 'Enter a radius greater than 0.';
  if (path === 'mesh.ath_roundover.segments' && (!Number.isFinite(value) || value < 1 || !Number.isInteger(value))) return 'Enter a whole number of at least 1.';
  if (path === 'mesh.ath_rear_front_offset') {
    if (!Number.isFinite(value)) return 'Enter a number.';
    if (value < 0 && design?.mesh.ath_roundover) return NEGATIVE_LIP_OFFSET;
  }
  if (path === 'mesh.ath_rear_step' && (!Number.isFinite(value) || value <= 0)) return 'Enter a step greater than 0.';
  return undefined;
}

/**
 * The server refuses a lip or Opus rear whenever the design carries an
 * enclosure block, even at depth 0, so the UI tests presence, not depth.
 */
function enclosurePresent(design: DesignDocument): boolean {
  return !design._absent?.includes('enclosure');
}

const ENCLOSURE_PRESENT = 'This design came with an ATH enclosure, and ATH builds no mouth lip or Opus rear with one. Re-import the file without the enclosure to use them.';
const AXIAL_SCALE_CONFLICT = 'Scale.Z cannot be combined with an ATH mouth lip or Opus rear. Clear ATH axial scale in Imported ATH values, or turn off the mouth lip and select a full rear.';

/** The mesher refuses even a uniform Scale.Z override with these features. */
export function axialScaleUnavailableReason(design: DesignDocument): string | undefined {
  return design.mesh.ath_roundover || design.mesh.ath_rear_shape === 3 ? AXIAL_SCALE_CONFLICT : undefined;
}

export function opusMountingReason(design: DesignDocument): string | undefined {
  if (design.ath_axial_scale != null) return AXIAL_SCALE_CONFLICT;
  if (design.enclosure.depth <= 0 && enclosurePresent(design) && design.simulation.sim_type !== 'infinite-baffle' && design.mesh.wall_thickness > 0) return ENCLOSURE_PRESENT;
  if (design.simulation.sim_type === 'infinite-baffle' || design.enclosure.depth > 0 || design.mesh.wall_thickness <= 0) {
    return 'The Opus rear needs a free-standing wall. Change Mounting to Thickened waveguide (freestanding) to use it.';
  }
  return undefined;
}

export function opusClampNote(design: DesignDocument): string | undefined {
  if (design.mesh.ath_rear_shape !== 3 || opusMountingReason(design)) return undefined;
  const wall = design.mesh.wall_thickness;
  const clamped = Math.min(1000, Math.max(.1, wall));
  return clamped !== wall
    ? `Mesh.RearShape = 3 clamps Mesh.WallThickness to ${clamped} mm for geometry (requested ${wall} mm). The saved value stays ${wall} mm.`
    : undefined;
}

/**
 * Why the mouth lip cannot be switched on for this design (mesher and server
 * refusals), as a sentence the panel shows on its own under the control.
 */
export function lipUnavailableReason(design: DesignDocument): string | undefined {
  if (design.formula !== 'OSSE') return 'ATH builds the mouth lip on OSSE horns only.';
  if (design.ath_axial_scale != null) return AXIAL_SCALE_CONFLICT;
  if ((design.mesh.ath_rear_front_offset ?? 40) < 0) return NEGATIVE_LIP_OFFSET;
  if (design.simulation.sim_type === 'infinite-baffle' || design.enclosure.depth > 0) {
    return 'The mouth lip needs a free-standing or bare horn. Change Mounting to Thickened waveguide (freestanding) or Bare shell to use it.';
  }
  if (enclosurePresent(design)) return ENCLOSURE_PRESENT;
  if (design.mesh.length_segments < 3) return 'The mouth lip needs at least 3 length segments.';
  return undefined;
}

/** R-OSSE terms that change a meridian's depth when they vary with p. */
const ROSSE_DEPTH_TERMS = ['R', 'a', 'a0', 'r0', 'k', 'r', 'b', 'm', 'tmax', 'rotation'];

/**
 * Where an imported R-OSSE morph is not ATH's: ATH V2026-09a morphs a
 * Rectangle only while the depth, rounded to a whole millimetre, is the same
 * around the mouth, and has no Superellipse morph on R-OSSE. Imports before v4
 * use WG's own R-OSSE morph for both. From v4 the mesher refuses a Rectangle
 * it cannot match, so only the Superellipse still differs.
 */
export function rosseMorphNote(design: DesignDocument): string | undefined {
  if (!isCurrentAthImport(design) || design.formula !== 'R-OSSE') return undefined;
  if (design.morph.target_shape === 3) return 'ATH builds no Superellipse morph on R-OSSE; Waveguide Generator uses its own R-OSSE morph.';
  if (design.morph.target_shape !== 1 || !['ath-2026-09a-v2', 'ath-2026-09a-v3'].includes(design.text_import_version ?? '')) return undefined;
  const varies = ROSSE_DEPTH_TERMS.some((path) => /\bp\b/.test(design._expressions?.[path]?.raw ?? ''));
  return varies ? 'ATH builds no morph on this horn because its depth changes around the mouth; Waveguide Generator uses its own R-OSSE morph.' : undefined;
}

/**
 * Mesher rule: a lip over a full (RearShape 1) free-standing wall needs
 * Radius > WallThickness. Pass the candidate radius and/or wall to test an edit.
 */
export function lipRadiusWallError(design: DesignDocument, candidate: { radius?: number; wall?: number } = {}): string | undefined {
  const lip = design.mesh.ath_roundover;
  if (!isCurrentAthImport(design) || !lip || design.mesh.ath_rear_shape === 3) return undefined;
  if (design.simulation.sim_type === 'infinite-baffle' || design.enclosure.depth > 0) return undefined;
  const wall = candidate.wall ?? design.mesh.wall_thickness;
  const radius = candidate.radius ?? lip.radius;
  if (wall > 0 && wall >= radius) return 'Make the radius larger than the wall thickness, or the outer lip folds over itself.';
  return undefined;
}
