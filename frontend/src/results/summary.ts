import { engineDisplayName } from '../design/backendSupport';
import { samplingProvenance } from './sampling';
import type { JobItem } from '../api/jobsSocket';
import { decisionSummaryRows, domainRecordInfoNotes, domainRecordNotes, readDomainDecision, readDomainRecord, type DomainDecisionSummary } from '../api/domainDecision';
import { quadrantsForCutPlanes } from '../viewport/symmetryScene';
import { runDisplayName } from '../prefs/preferences';
import { channelLabel } from './channelLabel';
import { FILTER_FAMILY_SHORT, isFilterFamily } from './crossoverSpec';
import { combineMetadataOf, type CombineFilterSection, type ResultPayload } from './types';
import { excursionSeries } from './drivePower';
import { formatFrequencyHz, resultCombineWarnings, resultFrequencyValidity } from './validity';

/** One label/value line. `title` becomes the row's hover text when set. */
export interface SummaryRow {
  label: string;
  value: string;
  title?: string;
}

/** A titled block of rows. `tone` marks a block the reader must not skip. */
export interface SummaryGroup {
  title: string;
  tone?: 'warning';
  rows: SummaryRow[];
}

export interface SummaryContext {
  /** The channel-scoped payload the card displays. */
  result: ResultPayload;
  /** The unscoped payload, when the result is a CAD import wrapper. */
  wrapper?: ResultPayload;
  /** The run record from the jobs socket, when the panel knows it. */
  job?: JobItem | null;
  /** The active drive channel, when the wrapper carries channels. */
  channelId?: string | null;
  /** Developer details are on: ids and hashes are shown. */
  developer?: boolean;
}

/** Grouped provenance for the Simulation Summary card. */
export function summaryGroups(_context: SummaryContext): SummaryGroup[] {
  const context = _context;
  const { result, wrapper = result, job } = context;
  const resultMetadata = object(result.metadata) ?? {};
  const wrapperMetadata = object(wrapper.metadata) ?? {};
  const metadata = (key: string): unknown => resultMetadata[key] ?? wrapperMetadata[key];
  const groups: SummaryGroup[] = [];

  const run: SummaryRow[] = [];
  if (job) row(run, 'Name', runDisplayName(job));
  const completed = string(job?.completed_at) ?? string(metadata('timestamp'));
  if (completed) row(run, 'Completed', localDateTime(completed));
  const jobSolveTime = finite(job?.solve_wall_time_seconds);
  const batchSolveTime = finite(object(metadata('performance'))?.total_time_seconds);
  if (jobSolveTime !== undefined) {
    row(run, 'Solve time', duration(jobSolveTime));
  } else if (batchSolveTime !== undefined) {
    const channelCount = channelIds(wrapper).length;
    row(
      run,
      'Solve time',
      duration(batchSolveTime),
      channelCount > 1
        ? `Shared batch time for all ${channelCount} imported drive channels; not an isolated channel solve.`
        : undefined,
    );
  }
  const queueWait = elapsedSeconds(job?.queued_at, job?.started_at);
  if (queueWait !== undefined && queueWait >= 1) row(run, 'Queue wait', duration(queueWait));
  if (job && job.status !== 'complete') row(run, 'Status', job.status);
  group(groups, 'Run', run);

  const sweep: SummaryRow[] = [];
  const frequencies = Array.isArray(result.frequencies) ? result.frequencies.filter(isFiniteNumber) : [];
  if (frequencies.length) row(sweep, 'Range', `${frequency(frequencies[0])} – ${frequency(frequencies.at(-1)!)}`);
  if (Array.isArray(result.frequencies)) row(sweep, 'Points', result.frequencies.length.toLocaleString());
  const frequencySource = string(metadata('frequency_source'));
  const frequencySpacing = string(metadata('frequency_spacing'));
  if (frequencySource === 'explicit_list') row(sweep, 'Spacing', 'explicit list');
  else if (frequencySource === 'generated_grid' && frequencySpacing === 'log') row(sweep, 'Spacing', 'logarithmic');
  else if (frequencySource === 'generated_grid' && frequencySpacing === 'linear') row(sweep, 'Spacing', 'linear');
  const sampling = samplingProvenance({ ...result, metadata: { ...wrapperMetadata, ...resultMetadata } });
  if (sampling) {
    row(sweep, 'Sampling', `${integer(sampling.solved_count)} solved, ${integer(sampling.interpolated_count)} interpolated`);
    row(sweep, 'Adaptive stop reason', sampling.stop_reason ? readableToken(sampling.stop_reason) : undefined);
    if (sampling.estimate_db !== undefined) row(sweep, 'Disagreement estimate', `${sampling.estimate_db} dB`);
    if (sampling.native_solved_count !== undefined) row(sweep, 'Native solves', integer(sampling.native_solved_count), 'Includes additional coverage frequencies beyond the requested rows.');
  }
  group(groups, 'Sweep', sweep);

  const validity = resultFrequencyValidity(result, wrapper);
  if (validity) {
    const validityRows: SummaryRow[] = [];
    row(validityRows, 'Governing ceiling', formatFrequencyHz(validity.governingMaxFrequencyHz));
    validity.sources.forEach(({ sourceId, effectiveMaxFrequencyHz }) => {
      row(validityRows, `Source ${sourceId}`, formatFrequencyHz(effectiveMaxFrequencyHz));
    });
    if (validity.exceedsCeiling && validity.solvedMaxFrequencyHz !== null) {
      row(
        validityRows,
        'Accuracy',
        `Results might not be very accurate above ${formatFrequencyHz(validity.governingMaxFrequencyHz)}.`,
      );
    }
    group(groups, 'Validity', validityRows, validity.exceedsCeiling ? 'warning' : undefined);
  }

  // What a CAD run actually solved: the domain decision its job recorded --
  // the reading, the planes mirrored, any reflection and the frame -- so a
  // result says which model it is the answer for.
  const decision = readDomainDecision<DomainDecisionSummary>(job?.cad_source?.domain_decision);
  // A plane mirrored within the CAD tolerance is information, not a warning
  // (`domain_record.approximate_plane_finding`): it sits with the domain.
  const domainRows = [
    ...(decision ? decisionSummaryRows(decision) : []),
    ...domainRecordInfoNotes(job?.domain_decision).map((value) => ({ label: 'Symmetry', value })),
  ];
  if (domainRows.length) group(groups, 'Domain', domainRows, decision?.refusal ? 'warning' : undefined);

  const solve: SummaryRow[] = [];
  const plan = object(resultMetadata.solver_plan) ?? object(object(resultMetadata.symmetry)?.solver_plan)
    ?? object(wrapperMetadata.solver_plan) ?? object(object(wrapperMetadata.symmetry)?.solver_plan);
  const substitution = object(plan?.engine_substitution);
  const execution = context.channelId ? job?.channel_solve_executions?.[context.channelId] : undefined;
  const engine = firstString(execution?.engine, job?.solve_execution?.engine,
    object(metadata('solve_execution'))?.engine, plan?.engine, metadata('solver_backend'), metadata('engine'), metadata('solver_mode'));
  if (engine) row(solve, 'Engine', engineDisplayName(engine));
  const solverEngine = object(metadata('solver_engine'));
  const provider = string(solverEngine?.provider);
  if (provider) {
    const version = string(solverEngine?.package_version);
    const providerName = provider === 'official' ? 'Official BEAT' : provider === 'hbb' ? 'Legacy HBB' : provider;
    row(solve, 'BEAT engine', `${providerName}${version ? ` · ${version}` : ''}`);
  }
  const metal = object(metadata('metal'));
  const metalInterface = firstString(metal?.interface, solverEngine?.interface);
  if (metalInterface === 'beat-compatible' || metalInterface === 'native') row(solve, 'Solver interface', metalInterface === 'beat-compatible' ? 'BEAT-compatible' : 'Native',
    firstString(metal?.interface_reason, solverEngine?.interface_reason));

  const requested = firstString(plan?.requested, substitution?.requested, job?.solve_options?.engine);
  if (requested && (!engine || engineDisplayName(requested) !== engineDisplayName(engine))) row(solve, 'Requested engine', requested === 'auto' ? 'Automatic' : engineDisplayName(requested));
  row(solve, 'Routing', string(plan?.reason));
  row(solve, 'Fallback reason', firstString(job?.solve_execution?.fallback_reason,
    object(metadata('solve_execution'))?.fallback_reason, plan?.fallback_reason, substitution?.reason));
  row(solve, 'BEAT precision', string(object(metadata('beat'))?.precision));
  const solvePath = string(metadata('solve_path'));
  if (solvePath) row(solve, 'Path', readableSolvePath(solvePath), string(metadata('solve_path_reason')));
  const symmetry = object(metadata('symmetry'));
  // The run's own domain record first; a run saved before it existed states
  // only the quadrants it resolved.
  const record = readDomainRecord(job?.domain_decision);
  const quadrants = record?.producer === 'parametric'
    ? quadrantsForCutPlanes(record.solver_domain.planes)
    : finite(symmetry?.resolved_quadrants);
  if (quadrants !== undefined) {
    const autoResolved = string(symmetry?.requested) === 'auto' && object(symmetry?.auto_resolution) !== undefined;
    row(solve, 'Symmetry', `${quadrantLabel(quadrants)}${autoResolved ? ' (server resolved)' : ''}`);
  }
  const device = string(object(metadata('device_interface'))?.selected);
  if (device) row(solve, 'Device', device);
  if (metadata('infinite_baffle') !== undefined && metadata('infinite_baffle') !== null) {
    row(solve, 'Infinite baffle', 'enabled');
  }
  const metadataMesh = object(metadata('mesh_stats'));
  if (metadata('mesh_cache_hit') === true || metadataMesh?.mesh_cache_hit === true) row(solve, 'Mesh cache', 'reused');
  group(groups, 'Solve', solve);

  const provenance = object(wrapper.provenance) ?? object(result.provenance);
  const fingerprints = Array.isArray(provenance?.solver_fingerprints) ? provenance.solver_fingerprints : [];
  fingerprints.forEach((entry, index) => {
    const fingerprint = object(entry);
    if (!fingerprint) return;
    const source: SummaryRow[] = [];
    row(source, 'Package', string(fingerprint.package) ?? 'Unknown');
    row(source, 'Version', string(fingerprint.version) ?? 'Unknown');
    row(source, 'Backend', string(fingerprint.backend) ?? 'Unknown');
    for (const [key, label] of [
      ['commit', 'Commit'], ['source_sha256', 'Source hash'], ['build_sha256', 'Build hash'],
      ['script_sha256', 'Script hash'], ['interpreter_sha256', 'Interpreter hash'],
    ] as const) {
      const value = string(fingerprint[key]);
      if (value) row(source, label, value.slice(0, 12), value);
      else if (key === 'commit' || key === 'source_sha256' || key === 'build_sha256') row(source, label, 'Unknown');
    }
    const librarySource = string(fingerprint.metal_library_source);
    if (librarySource) row(source, 'Metal shaders', librarySource === 'source' ? 'Compiled at runtime' : 'Precompiled library');
    if (librarySource === 'metallib') {
      const shaderHash = string(fingerprint.metal_library_sha256);
      row(source, 'Shader library hash', shaderHash?.slice(0, 12) ?? 'Unknown', shaderHash);
    }
    group(groups, fingerprints.length > 1 ? `Solver source ${index + 1}` : 'Solver source', source);
  });

  // How the sources moved. An axial drive is a rigid piston along one axis per
  // source, resolved from the mesh; the axis is read-only here.
  const motion: SummaryRow[] = [];
  if (string(metadata('source_motion')) === 'axial') {
    const contract = string(metadata('axial_contract'));
    row(
      motion,
      'Motion',
      contract ? 'Axial piston, one axis per source' : 'Axial piston, observation-frame axis (earlier run)',
      contract ? undefined : 'Solved before per-source axes: the axis was the observation frame\'s, with a sign vote.',
    );
    const axes = metadata('source_axes');
    if (Array.isArray(axes)) {
      axes.forEach((entry) => {
        const item = object(entry);
        const axis = array(item?.axis);
        if (!item || !axis || axis.length !== 3 || !axis.every(isFiniteNumber)) return;
        const raw = array(item.raw_axis);
        const snapped = string(item.snapped_to);
        row(
          motion,
          `Source tag ${String(item.tag)}`,
          `(${axis.map((value) => Number((value as number).toFixed(4))).join(', ')})${snapped ? ` · snapped to ${snapped}` : ''}`,
          raw && raw.length === 3 && raw.every(isFiniteNumber)
            ? `Resolved axis before snapping: (${raw.map((value) => Number((value as number).toFixed(4))).join(', ')})`
            : undefined,
        );
      });
    }
  }
  group(groups, 'Source motion', motion);

  const meshStats = metadataMesh ?? object(job?.mesh_stats);
  const mesh: SummaryRow[] = [];
  const triangleCount = finite(meshStats?.triangle_count);
  if (triangleCount !== undefined) row(mesh, 'Triangles', integer(triangleCount));
  const multiplier = finite(meshStats?.domain_multiplier);
  const fullDomainCount = finite(meshStats?.full_domain_triangle_count);
  if (multiplier !== undefined && multiplier > 1 && fullDomainCount !== undefined) {
    row(mesh, 'Full domain', integer(fullDomainCount), 'Symmetry-expanded equivalent of the solved mesh.');
  }
  const vertexCount = finite(meshStats?.vertex_count);
  if (vertexCount !== undefined) row(mesh, 'Vertices', integer(vertexCount));
  const maxEdgeMm = finite(meshStats?.max_edge_mm);
  if (maxEdgeMm !== undefined) row(mesh, 'Max edge', length(maxEdgeMm / 1_000));
  const dimensions = object(meshStats?.dimensions_m);
  const width = finite(dimensions?.width);
  const height = finite(dimensions?.height);
  const depth = finite(dimensions?.depth);
  if (width !== undefined && height !== undefined && depth !== undefined) {
    row(mesh, 'Size', `${length(width)} × ${length(height)} × ${length(depth)}`);
  }
  group(groups, 'Mesh', mesh);

  const measurement: SummaryRow[] = [];
  const directivityMetadata = object(metadata('directivity'));
  const observation = object(metadata('observation'));
  const effectiveDistance = firstFinite(directivityMetadata?.effective_distance_m, observation?.effective_distance_m);
  const requestedDistance = firstFinite(directivityMetadata?.requested_distance_m, observation?.requested_distance_m);
  if (effectiveDistance !== undefined) {
    const origin = firstString(directivityMetadata?.observation_origin, observation?.observation_origin);
    const requested = requestedDistance !== undefined && Math.abs(requestedDistance - effectiveDistance) > 1e-9
      ? ` (requested ${length(requestedDistance)})`
      : '';
    row(measurement, 'Distance', `${length(effectiveDistance)}${origin ? ` from ${origin}` : ''}${requested}`);
  }
  const angleRange = finitePair(directivityMetadata?.angle_range_degrees);
  if (angleRange) row(measurement, 'Polar sweep', `${angle(angleRange[0])} – ${angle(angleRange[1])}`);
  const resolvedStep = finite(directivityMetadata?.angular_step_degrees);
  const requestedStep = finite(directivityMetadata?.requested_angular_step_degrees);
  const sampleCount = finite(directivityMetadata?.sample_count);
  if (resolvedStep !== undefined && sampleCount !== undefined) {
    const differs = requestedStep !== undefined
      && Math.abs(requestedStep - resolvedStep) > Math.max(1e-9, Math.abs(requestedStep) * 1e-7);
    const step = differs
      ? `${angle(resolvedStep)} resolved (requested ${angle(requestedStep)})`
      : `${angle(resolvedStep)} step`;
    row(measurement, 'Sampling', `${step}, ${integer(sampleCount)} samples`);
  }
  const planes = sampledPlanes(result.directivity);
  if (planes.length) row(measurement, 'Planes', planes.join(' · '));
  const normalization = finite(directivityMetadata?.normalization_angle_degrees);
  if (normalization !== undefined) row(measurement, 'Normalization', angle(normalization));
  const diagonal = finite(directivityMetadata?.diagonal_angle_degrees);
  if (diagonal !== undefined && planes.includes('diagonal')) row(measurement, 'Diagonal plane', angle(diagonal));
  const balloon = object(result.balloon);
  const balloonFrequencies = array(balloon?.frequencies);
  const theta = array(balloon?.theta_deg);
  const phi = array(balloon?.phi_deg);
  if (balloon && balloonFrequencies && theta && phi) {
    const extent = balloon.hemisphere === true ? 'hemisphere' : balloon.hemisphere === false ? 'full sphere' : null;
    const grid = `${theta.length.toLocaleString()} × ${phi.length.toLocaleString()} × ${balloonFrequencies.length.toLocaleString()} freq`;
    row(measurement, 'Balloon', `${grid}${extent ? ` · ${extent}` : ''}`);
  } else {
    const balloonStatus = balloonStatusText(object(metadata('balloon_sampling')));
    if (balloonStatus) row(measurement, 'Balloon', balloonStatus);
  }
  group(groups, 'Measurement', measurement);

  // The drive is the only thing on this card the user chose rather than
  // observed, and until now nothing displayed it: a run's voltage, its source
  // resistance and how close the cone came to Xmax were all recorded and never
  // shown, including the Xmax warning that fires inside the solver.
  const drive: SummaryRow[] = [];
  const driveMetadata = object(metadata('drive'));
  const driveVoltage = finite(driveMetadata?.voltage_v)
    ?? finite(object(metadata('passive_cardioid'))?.drive_voltage_v);
  if (driveVoltage !== undefined) {
    const rg = finite(driveMetadata?.rg_ohm) ?? finite(object(metadata('passive_cardioid'))?.rg_ohm);
    row(drive, 'Voltage', `${Number(driveVoltage.toPrecision(4))} V rms${rg ? ` · Rg ${Number(rg.toPrecision(3))} Ω` : ''}`);
  }
  // An assembly radiator without a driver moves at a fixed velocity, and its
  // levels are per that velocity, not per volt.
  const driveVelocity = finite(driveMetadata?.velocity_rms_m_per_s);
  if (driveVoltage === undefined && driveVelocity !== undefined) {
    row(drive, 'Velocity', `${Number(driveVelocity.toPrecision(4))} m/s rms`,
      'Fixed diaphragm velocity with no driver model: levels are per this velocity, and there is no voltage, power or excursion.');
  }
  // `DriverSpec` now carries an optional `label`, and the solver copies it to
  // `metadata.driver.label` beside the spec (`server/solver/driver_lem.py`).
  // Only a driver picked from the library or explicitly named has one, so the
  // row appears exactly when there is a name to show.
  const driverMetadata = object(metadata('driver'));
  const driverLabel = string(driverMetadata?.label) ?? string(object(driverMetadata?.spec)?.label);
  // A coupled exterior driver is labelled with its drive channel's id, which
  // names the channel, not the driver: an assembly woofer's is an opaque UUID.
  if (driverLabel && driverLabel !== string(metadata('drive_channel_id'))) {
    row(drive, 'Driver', driverLabel, 'The driver this channel was solved with, as named in the drive-channel rail.');
  }
  const excursion = excursionSeries(result);
  if (excursion?.peakMm !== undefined && excursion?.peakMm !== null) {
    const xmax = excursion.xmaxMm;
    const headroom = xmax !== null && xmax > 0
      ? ` · ${(100 * excursion.peakMm / xmax).toFixed(0)}% of Xmax ${Number(xmax.toPrecision(3))} mm`
      : '';
    row(
      drive,
      'Peak excursion',
      `${excursion.peakMm.toFixed(2)} mm${headroom}`,
      'One-way peak displacement from the RMS swept-sine drive. Small-signal linear model; no thermal or suspension compression.',
    );
  }
  group(groups, 'Drive', drive);

  const conventions: SummaryRow[] = [];
  const impedanceUnitsTag = string(metadata('impedance_units'));
  const impedanceQuantity = string(metadata('impedance_quantity'));
  if (result.impedance && impedanceUnitsTag) {
    row(conventions, 'Impedance', impedanceQuantity
      ? `${impedanceUnitsTag} · ${readableToken(impedanceQuantity)}`
      : impedanceUnitsTag);
  }
  const phaseConvention = string(metadata('phase_time_convention'));
  if (phaseConvention) row(conventions, 'Phase', phaseConvention);
  if (result.beam_shape) {
    const diDomain = string(result.beam_shape.di_domain);
    if (diDomain) row(conventions, 'DI domain', diDomain);
  }
  group(groups, 'Conventions', conventions);

  const importRows: SummaryRow[] = [];
  const importOrigin = job?.config_summary.import_origin ?? wrapperMetadata.import_origin;
  if (string(wrapperMetadata.geometry_type) === 'imported') {
    row(importRows, 'Geometry', 'imported');
    const channels = channelIds(wrapper);
    if (channels.length > 1 && context.channelId) {
      // The band, with the authored id beside it when the two differ: the card
      // is where a curve is traced back to a physical driver, so the name the
      // user gave it in CAD cannot be dropped in favour of a label.
      const label = channelLabel(wrapper, context.channelId, importOrigin);
      const named = importOrigin === 'mesh-file' || label === context.channelId || !context.developer ? label : `${label} (${context.channelId})`;
      row(importRows, 'Channel', `${named} · ${channels.length.toLocaleString()} channels`);
    }
    if (context.developer) {
      const ingestId = string(wrapperMetadata.ingest_id);
      if (ingestId) row(importRows, 'Ingest', ingestId);
      const manifest = string(wrapperMetadata.manifest_sha256);
      if (manifest) row(importRows, 'Manifest', manifest.slice(0, 12), manifest);
    }
  }
  group(groups, 'Import', importRows);

  // What the combined view is actually showing. Without these two rows the sum
  // is an unlabelled curve: the crossovers and the time alignment are the whole
  // content of an LR4 sum, and both are already in the payload that produced it.
  const combine = combineMetadataOf(result);
  if (combine) {
    const combineRows: SummaryRow[] = [];
    const memberName = (index: number): string =>
      importOrigin === 'mesh-file'
        ? channelLabel(wrapper, combine.members[index], 'mesh-file')
        : string(combine.member_roles?.[index]) ?? channelLabel(wrapper, combine.members[index]);
    const channelOf = (member: string) => combine.channels?.[member];
    const sectionText = (section: CombineFilterSection | null | undefined): string | undefined => {
      if (!section || !isFilterFamily(section.family) || !isFiniteNumber(section.fc_hz)) return undefined;
      return `${frequency(section.fc_hz)} ${FILTER_FAMILY_SHORT[section.family]}${section.order}`;
    };
    // One row per pair rather than one joined line: a pair whose two sections
    // disagree has to be spelled out, and that does not fit inside a list.
    const pairs = combine.members.slice(0, -1).map((member, index) => {
      const name = `${memberName(index)} → ${memberName(index + 1)}`;
      const lower = sectionText(channelOf(member)?.lp);
      const upper = sectionText(channelOf(combine.members[index + 1])?.hp);
      const hz = finite(combine.crossovers_hz[index]);
      if (lower && upper && lower === upper) return `${name} ${lower}`;
      if (lower || upper) return `${name} LP ${lower ?? 'off'} / HP ${upper ?? 'off'}`;
      // A payload solved before the per-channel form only ever meant LR4.
      return hz === undefined ? `${name} unlinked` : `${name} ${frequency(hz)} LR4`;
    });
    row(combineRows, 'Crossover', pairs.join(', '));
    const stated = combine.members.flatMap((member, index) => {
      const channel = channelOf(member);
      const delay = finite(channel?.delay_ms) ?? finite(combine.delays_ms?.[member]);
      if (member === combine.reference) return [`${memberName(index)} ref`];
      if (delay === undefined) return [];
      const mode = channel?.delay_mode === 'manual' ? ' (manual)' : '';
      return [`${memberName(index)} ${delay.toFixed(2)} ms${mode}`];
    });
    if (combine.align !== false || combine.channels) row(combineRows, 'Delays', stated.join(' · '));
    const gains = combine.members.flatMap((member, index) => {
      const channel = channelOf(member);
      const gain = finite(channel?.gain_db) ?? finite(combine.gains_db?.[member]);
      if (gain === undefined) return [];
      const mode = channel?.gain_mode === 'manual' ? ' (manual)' : '';
      return [`${memberName(index)} ${gain >= 0 ? '+' : '−'}${Math.abs(gain).toFixed(2)} dB${mode}`];
    });
    row(combineRows, 'Gains', gains.join(' · '));
    // What the alignment actually achieved, per pair. Without these three
    // numbers a summed curve is a claim; with them it is evidence.
    combine.members.slice(0, -1).forEach((member, index) => {
      const upper = combine.members[index + 1];
      const pair = combine.pairs?.[`${member}-${upper}`];
      if (!pair) return;
      const parts = [
        finite(pair.phase_error_at_fc_deg) === undefined ? undefined : `${pair.phase_error_at_fc_deg!.toFixed(0)}°`,
        finite(pair.reverse_null_db) === undefined ? undefined : `null ${pair.reverse_null_db! < 0 ? '−' : ''}${Math.abs(pair.reverse_null_db!).toFixed(0)} dB`,
        finite(pair.fit_residual_deg) === undefined ? undefined : `fit ±${pair.fit_residual_deg!.toFixed(0)}°`,
      ].filter((part): part is string => part !== undefined);
      const at = finite(pair.eval_hz);
      row(
        combineRows,
        'Alignment',
        `${memberName(index)}/${memberName(index + 1)}${at === undefined ? '' : ` @ ${frequency(at)}`}: ${parts.join(' · ')}`,
        'Residual phase difference at the crossover, the depth of the reverse null, '
        + 'and the confidence of the delay fit.',
      );
    });
    group(groups, 'Combine', combineRows);
  }

  const persistenceWarnings = [...new Set([...strings(job?.persistence_warnings), ...strings(resultMetadata.persistence_warnings), ...strings(wrapperMetadata.persistence_warnings)])];
  if (persistenceWarnings.length) group(groups, 'Storage warnings', persistenceWarnings.map((value, index) => ({ label: persistenceWarnings.length > 1 ? `Warning ${index + 1}` : 'Warning', value })), 'warning');

  const runWarnings = strings(metadata('warnings'));
  const combineWarnings = resultCombineWarnings(result);
  const failures = failureTexts(metadata('failures'));
  const failureCount = finite(metadata('failure_count')) ?? failures.length;
  const partial = metadata('partial_success') === true;
  const meshWarnings = strings(meshStats?.warnings);
  const integrity = object(meshStats?.integrity);
  const meshValidation = object(metadata('mesh_validation'));
  const validationWarnings = array(meshValidation?.warnings);
  // The mesh builder's warnings are the ones that actually fire in practice
  // ("Large solve mesh: …"), and the solver does not copy them into
  // metadata.warnings. Showing only the run warnings therefore left the
  // Diagnostics group announcing a warned mesh while withholding the sentence
  // that says what is wrong — the exact gap this card exists to close.
  // Combine warnings describe a curve that was produced successfully, which is
  // exactly why they cannot be inferred from warning_count or partial_success.
  // Merge all three stores explicitly and de-duplicate without changing their
  // server order, so a crossover-validity warning is never silently discarded.
  // A mirror plane the run was expected to keep and lost
  // (`domain_record.lost_plane_finding`): the server's own sentence. The
  // record's informational notes go with the Domain group above.
  const domainNotes = domainRecordNotes(job?.domain_decision);
  const warningTexts = [...new Set([...runWarnings, ...combineWarnings, ...meshWarnings, ...domainNotes])];
  const warningCount = finite(metadata('warning_count')) ?? warningTexts.length;
  const explicitValidationState = firstString(meshValidation?.state, meshValidation?.status);
  const validationFailed = integrity?.valid === false || meshValidation?.valid === false
    || explicitValidationState === 'failed' || explicitValidationState === 'invalid';
  const validationWarned = meshWarnings.length > 0
    || Boolean(validationWarnings?.length)
    || (finite(meshValidation?.warning_count) ?? 0) > 0
    || explicitValidationState === 'warning' || explicitValidationState === 'warnings';
  if (validationFailed || validationWarned || warningTexts.length > 0 || warningCount > 0 || failureCount > 0 || partial) {
    const diagnostics: SummaryRow[] = [];
    const validationMode = string(meshValidation?.mode);
    const validationState = validationFailed ? 'failed' : validationWarned ? 'warnings' : integrity?.valid === true ? 'passed' : null;
    if (validationState) row(diagnostics, context.developer ? 'Mesh validation' : 'Mesh checks',
      `${validationState}${context.developer && validationMode ? ` · ${validationMode} mode` : ''}`);
    if (partial) row(diagnostics, 'Solve status', 'partial');
    cappedRows(diagnostics, 'Warning', warningTexts);
    cappedRows(diagnostics, 'Failed', failures);
    if (warningCount > 0 && !warningTexts.length) row(diagnostics, 'Warning', `${integer(warningCount)} reported`);
    if (failureCount > 0 && !failures.length) row(diagnostics, 'Failed', `${integer(failureCount)} reported`);
    group(groups, 'Diagnostics', diagnostics, 'warning');
  }

  return groups;
}

/** The same content as plain text, for the clipboard. */
export function summaryText(groups: SummaryGroup[]): string {
  if (!groups.length) return '';
  return `${groups.map(({ title, rows }) => [title.toUpperCase(), ...rows.map(({ label, value }) => `  ${label}: ${value}`)].join('\n')).join('\n\n')}\n`;
}

function object(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function array(value: unknown): unknown[] | undefined {
  return Array.isArray(value) ? value : undefined;
}

function string(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const text = value.trim();
  return text && !['—', 'undefined', 'unknown'].includes(text.toLowerCase()) ? text : undefined;
}

function firstString(...values: unknown[]): string | undefined {
  return values.map(string).find((value) => value !== undefined);
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function finite(value: unknown): number | undefined {
  return isFiniteNumber(value) ? value : undefined;
}

function firstFinite(...values: unknown[]): number | undefined {
  return values.map(finite).find((value) => value !== undefined);
}

function finitePair(value: unknown): [number, number] | undefined {
  return Array.isArray(value) && value.length >= 2 && isFiniteNumber(value[0]) && isFiniteNumber(value[1])
    ? [value[0], value[1]]
    : undefined;
}

function row(rows: SummaryRow[], label: string, value: string | undefined, title?: string): void {
  if (!value?.trim()) return;
  rows.push(title ? { label, value, title } : { label, value });
}

function group(groups: SummaryGroup[], title: string, rows: SummaryRow[], tone?: 'warning'): void {
  if (!rows.length) return;
  groups.push(tone ? { title, tone, rows } : { title, rows });
}

function integer(value: number): string {
  return Math.round(value).toLocaleString();
}

function frequency(value: number): string {
  if (!Number.isFinite(value)) return '';
  return Math.abs(value) >= 1_000
    ? `${(value / 1_000).toFixed(Math.abs(value) >= 10_000 ? 1 : 2)} kHz`
    : `${Math.round(value)} Hz`;
}

function angle(value: number): string {
  const rounded = Math.round(value);
  return `${Math.abs(value - rounded) <= 1e-9 ? rounded : value.toFixed(1)}°`;
}

function length(valueM: number): string {
  const magnitude = Math.abs(valueM);
  if (magnitude >= 1) return `${valueM.toFixed(magnitude >= 10 ? 1 : 2)} m`;
  const valueMm = valueM * 1_000;
  const magnitudeMm = Math.abs(valueMm);
  return `${valueMm.toFixed(magnitudeMm >= 100 ? 0 : magnitudeMm >= 10 ? 1 : 2)} mm`;
}

function duration(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const rounded = Math.round(seconds);
  return `${Math.floor(rounded / 60)}m ${String(rounded % 60).padStart(2, '0')}s`;
}

function elapsedSeconds(start: unknown, end: unknown): number | undefined {
  const startText = string(start);
  const endText = string(end);
  if (!startText || !endText) return undefined;
  const elapsed = (Date.parse(endText) - Date.parse(startText)) / 1_000;
  return Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : undefined;
}

function localDateTime(value: string): string | undefined {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return undefined;
  const pad = (part: number): string => String(part).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function readableToken(value: string): string {
  return value.replaceAll('_', ' ');
}

function readableSolvePath(value: string): string {
  if (value === 'full-3d' || value === 'full_3d') return 'full 3D';
  if (value === 'axisymmetric-meridian' || value === 'circsym') return 'Axisymmetric (removed)';
  return readableToken(value).replaceAll('-', ' ');
}

function quadrantLabel(value: number): string {
  if (value === 1) return 'quadrant 1 · quarter domain';
  if (value === 12 || value === 14) return `quadrants ${value} · half domain`;
  if (value === 1234) return 'quadrants 1234 · full domain';
  return `quadrants ${integer(value)}`;
}

function sampledPlanes(value: unknown): string[] {
  const directivity = object(value);
  if (!directivity) return [];
  const available = Object.entries(directivity)
    .filter(([, samples]) => Array.isArray(samples) && samples.length > 0)
    .map(([plane]) => plane);
  return ['horizontal', 'vertical', ...available.filter((plane) => plane !== 'horizontal' && plane !== 'vertical')]
    .filter((plane, index, planes) => available.includes(plane) && planes.indexOf(plane) === index);
}

function balloonStatusText(sampling: Record<string, unknown> | undefined): string | undefined {
  const status = string(sampling?.status);
  if (status === 'disabled') return 'not requested';
  if (status === 'backend_unsupported') return 'backend unsupported';
  if (status === 'missing_result') return 'requested, none returned';
  if (status && status !== 'available') return readableToken(status);
  if (sampling?.requested === false) return 'not requested';
  if (sampling?.requested === true && sampling.available === false) {
    return sampling.configured === false ? 'backend unsupported' : 'requested, none returned';
  }
  return undefined;
}

function channelIds(result: ResultPayload): string[] {
  const channels = object(result.channels);
  return channels ? Object.keys(channels) : [];
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.map(string).filter((item): item is string => item !== undefined) : [];
}

function failureTexts(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry) => {
    const failure = object(entry);
    if (!failure) return [];
    const frequencyHz = finite(failure.frequency_hz);
    const stage = string(failure.stage);
    const code = string(failure.code);
    const detail = string(failure.detail);
    if (frequencyHz === undefined || !stage || !code || !detail) return [];
    return [`${frequency(frequencyHz)} · ${stage} · ${code}: ${detail}`];
  });
}

function cappedRows(rows: SummaryRow[], label: string, values: string[]): void {
  values.slice(0, 4).forEach((value) => row(rows, label, value));
  if (values.length > 4) row(rows, label, `+${values.length - 4} more`);
}
