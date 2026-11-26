import { resolveEngineLabel } from './engineLabel';
import type { CadSolveSetup } from '../api/cadOperations';
import { effectiveImportedSetup, importedModelBlocker, useImportedModelStore } from '../stores/importedModel';
import { exteriorTransducerError } from '../stores/exteriorTransducer';
import type { ImportedSolvePlan, ImportedSolveSubmission, ModelSolvePress } from './actions';
import { bindImportedSetup, type ImportedSetup, type PreparedMeshIdentity } from './importedSetup';
import { wiringDriverIds } from '../stores/assembly';
import {
  blockingFindingWire,
  cadPassiveCardioidTopology,
  channelAcceptsDriver,
  channelDriverPresent,
  channelDriverWire,
  combineEnabledEffective,
  combineSpecEffective,
  combineWire,
  hasPassiveCardioidSurface,
  incompleteDriverChannels,
  passiveCardioidBlocker,
  passiveCardioidWire,
  useCadReturnStore,
} from '../stores/cadReturn';
import type { SimulationData, CadDriveChannel, PassiveCardioidTopology, RoleSource } from '../stores/cadReturn';
import { parseFrequencyList, polarValidationError, useImportedSolveOptionsStore } from '../stores/solveOptions';
import { frequencyText } from '../results/crossoverSpec';

/** One captured ready mesh and its effective physics, shared by plan and press. */
export interface PreparedSubmission {
  modelId: string;
  prepared: PreparedMeshIdentity;
  setup: ImportedSetup;
  replay: { setup_revision_id: string } | { setup: CadSolveSetup } | null;
  design?: ModelSolvePress['design'];
  runName: string;
  pressPrefix: 'mesh' | 'assembly';
  notice: string | null;
}

export function planSubmission(snapshot: PreparedSubmission): ImportedSolveSubmission {
  return bindImportedSetup(snapshot.prepared, snapshot.setup);
}

export function modelSolvePress(snapshot: PreparedSubmission, label: string, requestId: string): ModelSolvePress {
  return structuredClone({
    prepared_id: snapshot.prepared.ingest_id,
    ...(snapshot.design === undefined ? {} : { design: snapshot.design }),
    client_request_id: `${snapshot.pressPrefix}-${requestId}`,
    label,
    ...(snapshot.replay ?? { setup: { schema_version: 1, ...snapshot.setup } as unknown as CadSolveSetup }),
  });
}

/** Read the server projection without changing the user's retained setup. */
export function importedPolarFromPlan(plan: ImportedSolvePlan | null | undefined) {
  // Pydantic serializes defaults in responses; the generated shared input
  // schema marks those fields optional because requests may omit them.
  return plan?.effective_polar_config
    ? structuredClone(plan.effective_polar_config) as Required<NonNullable<ImportedSolvePlan['effective_polar_config']>>
    : null;
}

export type CadReturnSnapshot = ReturnType<typeof useCadReturnStore.getState>;
export type SolveOptionsSnapshot = ReturnType<typeof useImportedSolveOptionsStore.getState>;

/** Validate the generated range owned by the current imported input. */
export function importedSweepRangeInvalid(
  state: Pick<SimulationData, 'frequencyStartHz' | 'frequencyEndHz' | 'frequencyCount'>,
  minimumCount = 1,
): boolean {
  return !(state.frequencyStartHz > 0) || !(state.frequencyEndHz > state.frequencyStartHz)
    || !Number.isInteger(state.frequencyCount) || state.frequencyCount < minimumCount || state.frequencyCount > 401;
}

/**
 * Whether this return can carry a cardioid campaign at all.
 *
 * The form persists in the solve profile, and a profile is reused across
 * models. So an enabled campaign can outlive the geometry it was configured
 * for: the rail hides the section when the port aperture is gone, and this is
 * the matching half -- the form contributes neither a refusal the user cannot
 * act on nor, worse, wire keys for an aperture the mesh does not contain.
 */
function cardioidSurfacePresent(state: CadReturnSnapshot): boolean {
  return hasPassiveCardioidSurface(state.selectedBundle?.sources ?? []);
}

/** One readiness rule shared by the CAD-panel button and the global Solve
 * command. Keeping it here prevents the two entry points from drifting back
 * into submitting different geometry or accepting different evidence. */
export function importedSubmissionBlocker(
  state: CadReturnSnapshot = useCadReturnStore.getState(),
  solveStore: SolveOptionsSnapshot = useImportedSolveOptionsStore.getState(),
): string | null {
  const opening = importedModelBlocker('cad');
  if (opening) return opening;
  const rangeInvalid = solveStore.frequencyMode === 'range' && importedSweepRangeInvalid(state);
  const listInvalid = solveStore.frequencyMode === 'list'
    && parseFrequencyList(solveStore.frequencyListText).frequencies === null;
  const femVolumes = state.ingestRecord?.evidence?.fem_air_volumes ?? [];
  const femRegions = state.ingestRecord?.evidence?.fem_regions ?? [];
  const requiredFem = femVolumes.some((volume) => (
    !volume
    || typeof volume !== 'object'
    || (volume as Record<string, unknown>).required !== false
  ));
  const directivityError = polarValidationError(solveStore.polar);
  if (directivityError) return directivityError;
  if (state.setupLoading) return 'Wait for the model settings to finish loading.';
  if (!state.ingestRecord) return 'Prepare this model before solving.';
  if (state.ingestRecord.evidence_unverified) return 'WG cannot verify its saved copy of this model; prepare it again before solving.';
  if (state.needsIngest) return state.ingestStaleReason ?? 'Sizing or source selection changed. Prepare the model again before solving.';
  if (requiredFem && femRegions.length === 0 && !state.exteriorOnly) {
    const declared = 'required FEM air volumes';
    return `This return includes ${declared}. Declare these volumes as FEM regions with the Waveguide Generator add-in in Fusion and send again, or choose exterior-only to solve without the FEM air.`;
  }
  if (rangeInvalid || listInvalid) return 'Enter a valid explicit frequency sweep.';
  if (!state.driveChannels.length) return 'At least one drive channel is required.';
  const nativeError = exteriorModeBlocker(state, solveStore);
  if (nativeError) return nativeError;
  const nativeChannels = state.ingestRecord.native_source?.channels;
  if (nativeChannels && (state.driveChannels.length !== nativeChannels.length
      || state.driveChannels.some((channel, i) => {
        const expected = nativeChannels[i];
        const weights = channel.patch_weights ?? {};
        const expectedWeights = expected.patch_weights ?? {};
        return channel.id !== expected.id || channel.motion !== expected.motion
          || channel.physical_source_id !== expected.physical_source_id
          || channel.source_ids.length !== expected.source_ids.length
          || channel.source_ids.some((id, j) => id !== expected.source_ids[j])
          || Object.keys(weights).length !== Object.keys(expectedWeights).length
          || Object.entries(expectedWeights).some(([id, weight]) => weights[id] !== weight);
      }))) {
    return 'Source assignment or motion changed. Edit the source assembly and prepare it again.';
  }
  const crossoverError = crossoverBandBlocker(state, solveStore);
  if (crossoverError) return crossoverError;
  // Same rule as the cardioid form below, for the same reason: a driver the
  // user asked for and did not finish is refused here rather than dropped on
  // the way to the wire. Dropping it solved the channel unit-driven under a
  // rail that named a driver, and the run's missing power, current and
  // excursion were the first sign of it.
  const driverError = incompleteDriverBlocker(state);
  if (driverError) return driverError;
  // A half-filled cardioid form is refused here rather than dropped silently.
  // Dropping it would submit the pre-campaign solve under a rail that says a
  // campaign is configured, which is the one failure mode this feature cannot
  // afford: the curve would look plausible and be the wrong physics.
  // Only while this model actually has the port aperture: a stale enabled form
  // on a model without one is dropped, not turned into a blocker for a section
  // the rail no longer shows.
  if (cardioidSurfacePresent(state)) {
    const cardioid = passiveCardioidBlocker(state, cadPassiveCardioidTopology(state));
    if (cardioid) return cardioid;
  }
  return null;
}

/** The same solved-band check for CAD and file crossover settings. */
export function crossoverBandBlocker(state: Parameters<typeof combineWire>[0], solveStore: SolveOptionsSnapshot): string | null {
  // Match SolveRequest.validate_combine_band for the exact spec sent on the
  // wire, including independently edited HP and LP corners.
  const combine = combineWire(state);
  if (combine) {
    const frequencies = solveStore.frequencyMode === 'list'
      ? parseFrequencyList(solveStore.frequencyListText).frequencies
      : null;
    const start = frequencies?.[0] ?? state.frequencyStartHz;
    const end = frequencies?.[frequencies.length - 1] ?? state.frequencyEndHz;
    for (const channel of Object.values(combine.channels)) {
      for (const corner of [channel.hp?.fc_hz, channel.lp?.fc_hz]) {
        if (corner === undefined || corner === null) continue;
        if (corner < start) {
          return `The ${frequencyText(corner)} crossover is below the ${frequencyText(start)} sweep start. `
            + (solveStore.frequencyMode === 'list'
              ? `Add ${frequencyText(corner)} or a lower frequency at the start of the frequency list, or raise the crossover.`
              : `In Sweep, set Sweep start to ${frequencyText(corner)} or lower, or raise the crossover.`);
        }
        if (corner > end) {
          return `The ${frequencyText(corner)} crossover is above the ${frequencyText(end)} sweep end. `
            + (solveStore.frequencyMode === 'list'
              ? `Add ${frequencyText(corner)} or a higher frequency at the end of the frequency list, or lower the crossover.`
              : `In Sweep, set Sweep end to ${frequencyText(corner)} or higher, or lower the crossover.`);
        }
      }
    }
  }
  return null;
}

export function exteriorModeBlocker(state: Parameters<typeof combineWire>[0] & Pick<CadReturnSnapshot, 'ingestRecord' | 'exteriorOnly' | 'passiveCardioid' | 'maxDriveVoltageV'>, solveStore: SolveOptionsSnapshot,
  label: (id: string) => string = id => id): string | null {
  if (!state.driveChannels.some(channel => channel.exterior_transducer)) return null;
  const fem = !state.exteriorOnly && (state.ingestRecord?.evidence?.fem_regions?.length ?? 0) > 0;
  const policy = resolveExteriorDriverPolicy(state.driveChannels, solveStore, 'cad', fem);
  if (policy.blocker) return policy.blocker;
  if (!policy.coupled) return null;
  if (!fem && state.driveChannels.some(channel => !channel.source_ids.length)) {
    return 'Assign source faces to every exterior channel, or include the FEM regions for FEM-only sources.';
  }
  for (const channel of state.driveChannels) {
    if (!channel.exterior_transducer) continue;
    const error = exteriorTransducerError(channel.exterior_transducer);
    if (error) return `${label(channel.id)}: ${error}`;
    if (channel.motion !== 'axial') return `${label(channel.id)}: coupled exterior drivers require axial motion.`;
  }
  if (Object.values(combineWire(state)?.channels ?? {}).some(channel => channel.gain?.mode === 'max')) {
    return 'Choose automatic or manual crossover gain for coupled exterior drivers; maximum-output gain is unavailable.';
  }
  if (state.passiveCardioid.enabled || state.maxDriveVoltageV !== null || solveStore.adaptiveFrequencySampling || solveStore.groundPlane.enabled) {
    return 'Coupled exterior drivers require cardioid, voltage ceiling, adaptive sampling, mesh ladder and ground plane off.';
  }
  return null;
}

/**
 * Channels this solve will run without a driver model.
 *
 * A channel with no driver is solved at fixed RMS velocity -- no voltage, no
 * ohms or cone model. It is only worth saying because the
 * consequences are invisible until afterwards: that channel has no power,
 * current or excursion to show, and in a combined output its level was matched
 * rather than derived from a driver.
 *
 * A channel whose driver is present but incomplete is deliberately NOT here:
 * it is refused by `importedSubmissionBlocker`, not solved unit-driven, and
 * listing it both ways put "drive-hf solves unit-driven" on screen right
 * beside the blocker refusing drive-hf.
 */
export function undrivenChannels(
  state: Pick<CadReturnSnapshot, 'driveChannels' | 'channelDrivers'>,
): string[] {
  return state.driveChannels
    .filter((channel) => !channel.exterior_transducer && !(channelAcceptsDriver(channel) && channelDriverPresent(state.channelDrivers[channel.id])))
    .map((channel) => channel.id);
}

function list(items: string[]): string {
  return items.length > 1
    ? `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`
    : items[0] ?? '';
}

/**
 * What this submission will do that the user cannot see from the rail.
 *
 * Advisory, not refusals: everything here is a solve worth running, said out
 * loud before it runs rather than discovered in a chart that has nothing to
 * draw. `importedSubmissionBlocker` remains the only thing that stops a solve.
 */
export function importedSubmissionNotices(
  state: Parameters<typeof combineSpecEffective>[0] & Pick<CadReturnSnapshot, 'combineEnabled'> = useCadReturnStore.getState(),
  label: (id: string) => string = id => id,
): string[] {
  const undriven = undrivenChannels(state);
  // Counted from the submittable wire, not as "everything else": a channel
  // whose present driver is still incomplete is in neither list — it is
  // refused, and a refusal must not tip these notices into existing.
  const driven = state.driveChannels.filter((channel) =>
    channelAcceptsDriver(channel) && channelDriverWire(state.channelDrivers[channel.id]) !== undefined).length;
  const combining = combineEnabledEffective(state);
  const members = new Set(combineSpecEffective(state)?.members ?? []);
  // Only the mixture is worth a word. A solve with no drivers at all is the
  // ordinary prescribed-source solve; saying "no power or current" about every channel would be
  // noise on the majority of runs, and noise is what gets a notice ignored on
  // the run where it matters.
  // hornlab-sim assumes Qms = 5 for a driver with neither Qms nor Rms. The
  // solve is still worth running, but its damping is invented, so say so.
  // One notice per driver, naming its channels once: the same library driver
  // on three channels is one missing datasheet value, not three.
  const undamped = new Map<string, string[]>();
  state.driveChannels.forEach((channel) => {
    const wire = channelAcceptsDriver(channel) ? channelDriverWire(state.channelDrivers[channel.id]) : undefined;
    if (!wire || wire.qms !== undefined || wire.rms_kg_per_s !== undefined) return;
    const key = typeof wire.label === 'string' ? wire.label : '';
    const channels = undamped.get(key) ?? [];
    if (!channels.includes(label(channel.id))) channels.push(label(channel.id));
    undamped.set(key, channels);
  });
  const notices: string[] = [...undamped].map(([driver, channels]) => {
    const subject = driver
      ? `${driver} (${channels.join(', ')}) gives`
      : `The ${channels.length === 1 ? 'driver' : 'drivers'} on ${list(channels)} ${channels.length === 1 ? 'gives' : 'give'}`;
    return `${subject} no Qms or Rms; Qms = 5 was assumed. Add Qms from the datasheet for accurate damping.`;
  });
  if (!undriven.length || !driven) return notices;
  const undrivenLabels = [...new Set(undriven.map(label))];
  notices.push(
    `${list(undrivenLabels)} ${undrivenLabels.length === 1 ? 'solves' : 'solve'} unit-driven: `
    + `no driver model, so ${undrivenLabels.length === 1 ? 'it has' : 'they have'} no power, current or excursion to report.`,
  );
  // The mixed case is the one worth spelling out. A driven channel's field is
  // scaled to the cone motion its voltage produces; an undriven one is
  // left at fixed RMS velocity. The two are not in the same units, and it is
  // level matching -- not physics -- that puts them on one chart.
  if (combining) {
    const mixedMembers = undriven.filter((id) => members.has(id)
      || state.driverGroups?.some(group => members.has(group.id) && group.channelIds.includes(id)));
    if (mixedMembers.length) {
      const mixedLabels = [...new Set(mixedMembers.map(label))];
      notices.push(
        `The combined output mixes driver-coupled and unit-driven channels. `
        + `${list(mixedLabels)} ${mixedLabels.length === 1 ? 'is' : 'are'} level-matched into the sum, `
        + 'so the combined shape is meaningful but its absolute SPL is not the voltage-referenced level '
        + 'the driven channels report on their own.',
      );
    }
  }
  return notices;
}

/**
 * The driver spec to submit for a channel, or undefined for none.
 *
 * Eligibility is re-checked here rather than trusted from the form. The store
 * drops forms their channel can no longer carry, but this builder is the last
 * thing between the panel and a submission the server would reject outright
 * (`DriveChannel.validate_driver_applicability`), and a driver attached to the
 * wrong kind of channel is exactly the mistake worth refusing twice.
 */
function submittedDriver(
  state: Pick<CadReturnSnapshot, 'channelDrivers'>,
  channel: CadDriveChannel,
): Record<string, number | string> | undefined {
  return channelAcceptsDriver(channel) ? channelDriverWire(state.channelDrivers[channel.id]) : undefined;
}

/** Incomplete drivers must never silently become unit-driven submissions. */
export function incompleteDriverBlocker(state: Pick<SimulationData, 'driveChannels' | 'channelDrivers'>,
  label: (id: string) => string = id => id): string | null {
  const incomplete = incompleteDriverChannels(state);
  return incomplete.length
    ? `${[...new Set(incomplete.map(({ channelId, missing }) => `${label(channelId)} still needs ${missing}`))].join('; ')}. Complete the driver, or clear it to solve that channel unit-driven.`
    : null;
}

/** Channel physics has one wire owner for CAD and file inputs. */
export function simulationDriverGeometry(state: Pick<SimulationData, 'driveChannels' | 'channelDrivers' | 'driveVoltageV' | 'maxDriveVoltageV'>, retained?: Pick<ImportedSetup['geometry'], 'excitation_normalization' | 'drive_voltage_v'>): Pick<ImportedSetup['geometry'], 'drive_channels' | 'drive_voltage_v' | 'max_drive_voltage_v' | 'excitation_normalization'> {
  return {
      // Preserve retained conventions, including an omitted legacy field.
      ...(!retained ? { excitation_normalization: 'rms_velocity' as const }
        : retained.excitation_normalization === undefined ? {}
        : { excitation_normalization: retained.excitation_normalization }),
      drive_channels: state.driveChannels.map((channel) => {
        const driver = submittedDriver(state, channel);
        return { ...channel, source_ids: [...channel.source_ids], ...(driver ? { driver } : {}) };
      }),
      ...(state.driveChannels.some((channel) => channel.exterior_transducer || submittedDriver(state, channel)) || retained?.drive_voltage_v !== undefined
        ? {
          drive_voltage_v: state.driveVoltageV,
          // Only ever a ceiling for the maximum-output pass, so it rides
          // along with the voltage it is a ceiling on and is omitted when
          // there is no amplifier to state.
          ...(state.maxDriveVoltageV ? { max_drive_voltage_v: state.maxDriveVoltageV } : {}),
        }
        : {}),
  };
}

export function simulationDriverReferences(state: Pick<SimulationData, 'driveChannels' | 'channelDrivers'>): NonNullable<ImportedSetup['driver_references']> {
  return Object.fromEntries(state.driveChannels.flatMap(channel => {
    const preset = state.channelDrivers[channel.id]?.preset;
    return submittedDriver(state, channel) && preset
      ? [[channel.id, { driver_id: preset.id, source: preset.source }]] : [];
  }));
}

/** Build imported simulation physics once for CAD, files and future inputs. */
export function simulationGeometry(
  state: Parameters<typeof combineWire>[0] & Pick<SimulationData, 'passiveCardioid' | 'driveVoltageV' | 'maxDriveVoltageV'>,
  sources: readonly RoleSource[],
  topology: PassiveCardioidTopology | null,
  retained?: Pick<ImportedSetup['geometry'], 'excitation_normalization' | 'drive_voltage_v'>,
): { drivers: ReturnType<typeof simulationDriverGeometry>; effects: Partial<ImportedSetup['geometry']> } {
  const present = hasPassiveCardioidSurface(sources);
  const blocker = present ? passiveCardioidBlocker(state, topology) : null;
  if (blocker) throw new Error(blocker);
  const combine = combineWire(state);
  const cardioid = present ? passiveCardioidWire(state.passiveCardioid) : null;
  if (state.input === 'file' && cardioid?.passive_cardioid_coupled && combine) {
    const members = new Set(combine.members.flatMap(id => state.driverGroups?.find(group => group.id === id)?.channelIds ?? [id]));
    const byRole = sources.filter(source => source.role.toUpperCase() === 'MF');
    const midSources = new Set((byRole.length ? byRole : sources.filter(source => source.id.toUpperCase() === 'MF')).map(source => source.id));
    if (state.driveChannels.some(channel => members.has(channel.id) && channel.source_ids.some(id => midSources.has(id)))) {
      throw new Error('Turn off Crossover while using coupled passive cardioid.');
    }
  }
  return { drivers: simulationDriverGeometry(state, retained),
    effects: { ...(combine ? { combine } : {}), ...(cardioid ?? {}) } };
}

export function resolveCadImportedSetup(
  state: CadReturnSnapshot = useCadReturnStore.getState(),
  solveStore: SolveOptionsSnapshot = useImportedSolveOptionsStore.getState(),
): ImportedSetup {
  const nativeError = exteriorModeBlocker(state, solveStore);
  if (nativeError) throw new Error(nativeError);
  const fem = !state.exteriorOnly && (state.ingestRecord?.evidence?.fem_regions?.length ?? 0) > 0;
  const policy = resolveExteriorDriverPolicy(state.driveChannels, solveStore, 'cad', fem);
  const model = useImportedModelStore.getState();
  const retained = model.input === 'cad' && model.prepared?.ingest_id === state.ingestRecord?.ingest_id
    ? model.setup ?? model.setupEditBase?.retained : null;
  // CAD's effective setup preserves retained voltage fields separately; the
  // controls inherit only the saved excitation convention here.
  const { drivers, effects } = simulationGeometry({ ...state, driveChannels: policy.channels }, state.selectedBundle?.sources ?? [], cadPassiveCardioidTopology(state),
    retained ? { excitation_normalization: retained.geometry.excitation_normalization } : undefined);
  const options = solveStore.options() as ImportedSolveSubmission['options'];
  if (solveStore.frequencyMode === 'range') {
    options.frequency_range = [state.frequencyStartHz, state.frequencyEndHz];
    options.num_frequencies = state.frequencyCount;
  }
  // The engine stays the user's choice, as for a parametric design. Imported
  // geometry solves in full 3-D only, whatever the parametric solver path is,
  // and the domain is the one the ingestion record describes.
  options.solver_mode = 'full_3d';
  options.symmetry = 'auto';
  return {
    geometry: {
      ...drivers,
      mesh: {
        rigid_size_mm: state.meshSizes.rigid_size_mm,
        transition_mm: state.meshSizes.transition_mm,
        source_size_mm: Object.fromEntries(
          Object.entries(state.meshSizes.source_size_mm).filter(([id]) => !state.skippedSourceIds.includes(id)),
        ),
        ...(state.meshSizes.surface_groups != null ? { surface_groups: state.meshSizes.surface_groups } : {}),
      },
      skipped_source_ids: [...state.skippedSourceIds],
      exterior_only: state.exteriorOnly,
      ...effects,
    },
    options,
  };
}

/** CAD is an adapter: preparation contributes identity, the setup contributes physics. */
export function buildImportedSubmission(
  state: CadReturnSnapshot = useCadReturnStore.getState(),
): ImportedSolveSubmission {
  const record = state.ingestRecord;
  const opening = importedModelBlocker('cad');
  if (opening) throw new Error(opening);
  if (!record) throw new Error('Prepare this model before solving.');
  if (record.evidence_unverified) throw new Error('WG cannot verify its saved copy of this model; prepare it again before solving.');
  const setup = effectiveImportedSetup('cad', record.ingest_id, () => resolveCadImportedSetup(state));
  if (record.native_source) setup.geometry.required_features = [...record.native_source.required_features];
  // Plans and model solves carry authored intent. The server projects coverage
  // without changing the setup that persistence and its digest describe.
  return bindImportedSetup(record, setup, blockingFindingWire(record));
}

type AssemblyDriverOptions = Pick<ImportedSolveSubmission['options'], 'engine' | 'adaptive_frequency_sampling' | 'ground_plane'>;

/** Engines that couple exterior drivers (Metal-BEM with Burton–Miller, or BEAT). */
const EXTERIOR_DRIVER_ENGINES = ['auto', 'beat-cpu', 'beat-metal', 'metal'];
/** FEM drivers need BEAT; wired FEM drivers need its CPU or Metal backend. */
const FEM_DRIVER_ENGINES = ['auto', 'beat-cpu', 'beat-metal', 'beat-cuda', 'beat-rocm'];
const FEM_WIRED_DRIVER_ENGINES = ['auto', 'beat-cpu', 'beat-metal'];

/** One capability/policy owner for every geometry origin. */
export function resolveExteriorDriverPolicy(channels: CadDriveChannel[], options: Pick<AssemblyDriverOptions, 'engine'>,
  origin: 'cad' | 'assembly' = 'cad', fem = false, wiring = false): {
    coupled: boolean; channels: CadDriveChannel[]; blocker: string | null; notice: string | null;
  } {
  const engine = String(options.engine ?? 'auto');
  const coupled = (fem ? (wiring ? FEM_WIRED_DRIVER_ENGINES : FEM_DRIVER_ENGINES) : EXTERIOR_DRIVER_ENGINES).includes(engine);
  const unsupported = channels.some(channel => channel.exterior_transducer) && !coupled;
  const engineName = resolveEngineLabel(engine);
  return {
    coupled,
    channels,
    blocker: wiring && !coupled
      ? (fem ? 'Wired FEM drivers need BEAT CPU or BEAT Metal; choose Automatic or one of them in Advanced, or remove the wiring.'
        : 'Wired woofers need BEAT CPU, BEAT Metal or Metal-BEM; choose Automatic or a coupled engine in Advanced, or remove the wiring.')
      : unsupported ? (origin === 'assembly'
      ? `${engineName} cannot solve the woofer drivers. Choose BEAT CPU, BEAT Metal or Metal-BEM under Solver, or set the woofers' Drive to Fixed velocity.`
      : fem ? 'Choose Auto or BEAT CPU, BEAT Metal, BEAT CUDA or BEAT ROCm for FEM drivers.'
      : 'Choose BEAT CPU, BEAT Metal or Metal-BEM for coupled exterior drivers.') : null,
    notice: null,
  };
}

/** Shared actionable refusal shown beside assembly driver controls. */
export function assemblyDriverNotice(state: Pick<SimulationData, 'driveChannels'>, options: Pick<AssemblyDriverOptions, 'engine'>,
  wiring = false): string | null {
  return resolveExteriorDriverPolicy(state.driveChannels, options, 'assembly', false, wiring).blocker;
}

/**
 * Why a design assembly with woofer drivers cannot be solved as set up, with the
 * fix: the same driver check as CAD and file inputs, said at design time. An
 * engine that cannot couple drivers refuses the requested solve.
 */
export function assemblyDriverBlocker(state: Pick<SimulationData, 'driveChannels'>, options: AssemblyDriverOptions,
  label: (id: string) => string = id => id): string | null {
  const driven = state.driveChannels.filter(channel => channel.exterior_transducer);
  const policy = resolveExteriorDriverPolicy(state.driveChannels, options, 'assembly');
  if (policy.blocker) return policy.blocker;
  if (!driven.length || !policy.coupled) return null;
  for (const channel of driven) {
    const error = exteriorTransducerError(channel.exterior_transducer!);
    if (error) return `${label(channel.id)} needs its driver: ${error} Pick one from the library or enter its values under Drivers in Simulation, or set the woofer to Fixed velocity.`;
  }
  if (options.adaptive_frequency_sampling || options.ground_plane?.enabled) {
    return 'Woofer drivers solve without adaptive sampling and the ground plane. Turn both off, or set the woofers to Fixed velocity.';
  }
  return null;
}

export interface AssemblySetupResolution {
  setup: ImportedSetup;
  /** Optional solve information; unsupported drivers are refused before submission. */
  notice: string | null;
}

/**
 * The setup a design assembly's Solve sends, from the same wire owner as CAD
 * and file inputs. Channels are the record's radiators; signal groups carry
 * their members' processing; the sweep is the design's. Unsupported engines
 * refuse drivers through the same policy as CAD and file inputs.
 */
export function resolveAssemblySetup(
  state: Parameters<typeof combineWire>[0] & Pick<SimulationData, 'passiveCardioid' | 'driveVoltageV' | 'maxDriveVoltageV'> & { sources: readonly RoleSource[] },
  assembly: { signal_groups?: Array<{ id: string; members: Array<{ radiator_id: string; weight?: number; delay_ms?: number; invert?: boolean }> }>;
    wiring_groups?: import('../stores/assembly').AssemblyWiringGroup[] },
  options: ImportedSolveSubmission['options'],
  sweep: { f1: number; f2: number; num_frequencies: number },
  label?: (id: string) => string,
): AssemblySetupResolution {
  const wiring = assembly.wiring_groups ?? [];
  const policy = resolveExteriorDriverPolicy(state.driveChannels, options, 'assembly', false, wiring.length > 0);
  if (policy.blocker) throw new Error(policy.blocker);
  if (wiring.length) {
    const active = new Set(state.driveChannels.map(channel => channel.id));
    if (wiring.some(group => wiringDriverIds(group.network).some(id => !active.has(id)))) {
      throw new Error('A wired woofer is disabled or rigid. Enable every woofer in the network, or remove the wiring.');
    }
  }
  const blocker = assemblyDriverBlocker(state, options, label);
  if (blocker) throw new Error(blocker);
  const physics = { ...state, driveChannels: policy.channels };
  const { drivers, effects } = simulationGeometry(physics, state.sources, null);
  const processing = new Map((assembly.signal_groups ?? []).flatMap(group => group.members.map(member => [member.radiator_id, {
    weight: member.weight ?? 1, delay_ms: member.delay_ms ?? 0, invert: member.invert ?? false,
  }] as const)));
  const groups = (state.driverGroups ?? []).map(group => ({
    id: group.id, channel_ids: [...group.channelIds], ...(group.label ? { label: group.label } : {}),
    member_processing: Object.fromEntries(group.channelIds.map(id => [id, processing.get(id) ?? { weight: 1, delay_ms: 0, invert: false }])),
  }));
  const resolvedOptions = { ...structuredClone(options), solver_mode: 'full_3d' as const, symmetry: 'auto' as const };
  if (!resolvedOptions.frequencies_hz) {
    resolvedOptions.frequency_range = [sweep.f1, sweep.f2];
    resolvedOptions.num_frequencies = sweep.num_frequencies;
  }
  return {
    setup: {
      geometry: {
        ...drivers, required_features: ['wg-design-assembly-v1'],
        excitation_normalization: 'rms_velocity',
        ...(wiring.length ? { wiring_groups: structuredClone(wiring) } : {}),
        driver_groups: groups, skipped_source_ids: [], exterior_only: false, ...effects,
      },
      options: resolvedOptions,
    },
    notice: policy.notice,
  };
}
