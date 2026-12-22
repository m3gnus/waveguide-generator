// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { JobItem } from '../api/jobsSocket';
import { archiveFolderForJob, exportSubdirectoryForJob } from './exportNaming';
import { runOrigin } from './runIdentity';
import { buildRunRecord, needsArchiving } from './runArchive';

function jobItem(overrides: Partial<JobItem> = {}): JobItem {
  return {
    archive_folder: 'Big_Horn', archive_run: '3_Big_Horn',
    id: 'abcdef123456', run_number: 3, parent_job_id: null, status: 'complete', progress: 1,
    stage: null, stage_message: null, created_at: '2026-08-19T10:00:00Z',
    queued_at: '2026-08-19T10:00:00Z', started_at: '2026-08-19T10:00:01Z',
    completed_at: '2026-08-19T10:02:00Z', config_summary: {}, solve_options: {} as JobItem['solve_options'],
    has_results: true, has_mesh_artifact: false, label: 'Big Horn', error_message: null,
    cancellation_requested: false, mesh_stats: null, script_snapshot: null, design_revision: 4,
    polar_grid: {}, rating: null, exported_files: [], auto_export_completed_at: null,
    auto_export_formats: {}, archived_at: null, raw_results_file: null, mesh_artifact_file: null,
    log_tail: [], ...overrides,
  };
}

afterEach(() => { vi.useRealTimers(); });

describe('run archive layout', () => {
  it('archives the file mesh transform, physical tag mapping and resolved drive setup', () => {
    const setup = { type: 'imported' as const, drive_channels: [{ id: 'group_2', source_ids: ['group_2'], motion: 'axial' as const }] };
    const spec = { source_tags: { group_2: 2 }, source_file: { transform: { units: 'mm', forward: '+x', up: '+z' } } };
    const record = JSON.parse(buildRunRecord(jobItem({ config_summary: { geometry_type: 'imported', import_origin: 'mesh-file', mesh_import: spec }, cad_setup: setup })).text);
    expect(record.source).toBe('mesh-file');
    expect(record.importedMesh).toEqual({ ...spec, setup });
  });
  it('records an assembly origin with its retained design provenance', () => {
    const config_summary = { geometry_type: 'imported', import_origin: 'design-assembly',
      design_assembly: { design: { design_uid: 'wgu_captured' } } };
    const record = JSON.parse(buildRunRecord(jobItem({ config_summary })).text);
    expect(record.source).toBe('assembly');
    expect(record.configSummary).toEqual(config_summary);
  });
  it('does not archive an unnumbered preparation as a run', () => {
    const unnumbered = jobItem({ run_number: null });
    expect(needsArchiving(unnumbered)).toBe(false);
    expect(() => buildRunRecord(unnumbered)).toThrow('A run number is required');
  });

  it('keeps a renamed CAD design writing to the folder its bundle already owns', () => {
    const renamed = jobItem({
      label: 'Big Horn Mk2',
      archive_folder: 'Big_Horn-2', archive_run: '3_Big_Horn',
      config_summary: { geometry_type: 'imported' },
      cad_source: {
        ingest_id: 'i1', design_id: 'd1', lineage_id: 'l1', archive_stem: 'Big_Horn',
        manifest_sha256: 'sha256:aa', document_name: 'Big Horn.f3d', return_state_hash: 'sha256:bb',
      },
    });

    expect(archiveFolderForJob(renamed)).toBe('Big_Horn-2');
    expect(exportSubdirectoryForJob(renamed)).toBe('Big_Horn-2/3_Big_Horn');
    expect(runOrigin(renamed)).toBe('cadlink');
  });

  it('records provenance in the run rather than in the folder', () => {
    const parametric = JSON.parse(buildRunRecord(jobItem()).text);
    expect(parametric.source).toBe('parametric');
    expect(parametric.cad).toBeNull();
    expect(parametric.run).toMatchObject({ number: 3, jobId: 'abcdef123456' });
    expect(parametric.timing.completedAt).toBe('2026-08-19T10:02:00Z');
  });

  it('archives the same run to identical bytes so a repeat write is a no-op', () => {
    vi.useFakeTimers({ toFake: ['Date'], now: Date.parse('2026-08-20T09:00:00Z') });
    const members = ['3_Big_Horn.frd', '3_Big_Horn.zma', '3_Big_Horn.csv'];
    const first = buildRunRecord(jobItem(), undefined, members).text;
    expect(JSON.parse(first).artifacts.files).toHaveLength(3);
    vi.setSystemTime(Date.parse('2026-08-21T11:30:00Z'));
    expect(buildRunRecord(structuredClone(jobItem()), undefined, [...members].reverse()).text).toBe(first);
  });

  it('records the separately retained radiation artifacts and their convention', () => {
    const record = JSON.parse(buildRunRecord(jobItem({
      has_radiation_impedance_artifact: true,
      radiation_impedance_artifact_bytes: 4096,
    })).text);
    expect(record.artifacts.radiationImpedance).toEqual({
      matrix: '3_Big_Horn_radiation_impedance.npz',
      curves: '3_Big_Horn_radiation_impedance.csv',
      bytes: 4096,
      units: 'Pa*s/m^3',
      phaseTimeConvention: 'engineering_exp_plus_jwt',
    });
    expect(JSON.parse(buildRunRecord(jobItem()).text).artifacts.radiationImpedance).toBeNull();
  });

  it('records the exact retained solve mesh when the archive owns one', () => {
    expect(JSON.parse(buildRunRecord(jobItem({ has_mesh_artifact: true })).text).artifacts.mesh)
      .toBe('3_Big_Horn.msh');
    expect(JSON.parse(buildRunRecord(jobItem()).text).artifacts.mesh).toBeNull();
  });

  it('names each archive member where it landed', () => {
    const moved = (filename: string) => (filename.endsWith('.json') ? `archive/${filename}` : filename);
    const record = JSON.parse(buildRunRecord(jobItem(), moved, ['9_OSSE.json', '9_OSSE.csv']).text);
    expect(record.artifacts.files).toEqual(['9_OSSE.csv', 'archive/9_OSSE.json']);
    expect(JSON.parse(buildRunRecord(jobItem()).text).artifacts).not.toHaveProperty('files');
  });

  it('names the CAD document and return state a run was solved from', () => {
    const record = JSON.parse(buildRunRecord(jobItem({
      config_summary: { geometry_type: 'imported' },
      cad_source: {
        ingest_id: 'i1', design_id: 'd1', lineage_id: 'l1', archive_stem: 'Big_Horn',
        manifest_sha256: 'sha256:aa', document_name: 'Big Horn v7', return_state_hash: 'sha256:bb',
      },
    }), undefined, [], undefined, 'cad/Big_Horn_260820-0900_bb.f3d').text);

    expect(record.cad).toEqual({
      ingestId: 'i1',
      manifestSha256: 'sha256:aa',
      documentName: 'Big Horn v7',
      returnStateHash: 'sha256:bb',
      modelFile: 'cad/Big_Horn_260820-0900_bb.f3d',
    });
  });

  it('retains the exact versioned CAD placement graph in run.json', () => {
    const identity = {
      schema_version: 1 as const,
      ingest_id: 'wgi_01J5A8QK3M9T2XVBH0RD7NWE6C',
      selected_instance_id: 'instance-b',
      solver_anchor_instance_id: 'instance-b',
      instances: [{
        instance_id: 'instance-b', design_id: 'd1', body_object_ids: ['body-native-7'],
        assembly_from_link: [[1, 0, 0, 25], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
        source_ids: ['source-b'], default_drive_channel_ids: ['drive-b'],
      }],
      drive_channels: [{ drive_channel_id: 'drive-b', source_ids: ['source-b'], instance_ids: ['instance-b'] }],
    };
    const record = JSON.parse(buildRunRecord(jobItem({
      config_summary: { geometry_type: 'imported' },
      cad_source: {
        ingest_id: identity.ingest_id, design_id: 'd1', lineage_id: 'l1', archive_stem: 'Big_Horn',
        manifest_sha256: 'sha256:aa', document_name: 'Big Horn v7', return_state_hash: 'sha256:bb',
        identity,
      },
    })).text);

    expect(record.cad.identity).toEqual(identity);
  });

  it('archives a completed run once', () => {
    expect(needsArchiving(jobItem())).toBe(true);
    expect(needsArchiving(jobItem({ archived_at: '2026-08-19T10:03:00Z' }))).toBe(false);
    expect(needsArchiving(jobItem({ status: 'error', has_results: false }))).toBe(false);
  });
});

it('keeps pre-identity run record bytes and adds the uid only to new submissions', () => {
  const legacy = jobItem({ design_name: 'Original', design_uid: 'wgu_example', label: 'Original7' });
  const oldRecord = JSON.parse(buildRunRecord(legacy).text);
  expect(oldRecord.design.name).toBe('Original7');
  expect(oldRecord.design).not.toHaveProperty('uid');
  const current = JSON.parse(buildRunRecord({ ...legacy, archive_key: 'design:wgu_example' }).text);
  expect(current.design).toMatchObject({ name: 'Original', uid: 'wgu_example' });
});
