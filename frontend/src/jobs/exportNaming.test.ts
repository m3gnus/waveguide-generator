// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { autoExportSubdirectoryForJob, exportStemForJob, exportSubdirectoryForJob, exportTitleSlug } from './exportNaming';

describe('job export naming', () => {

  it('leads with the run number and the current title, so a rename changes future export stems', () => {
    const job = { run_number: 123, label: 'asro68', config_summary: {} };
    expect(exportStemForJob(job)).toBe('123_asro68');
    job.label = 'winner';
    expect(exportStemForJob(job)).toBe('123_winner');
    expect(exportStemForJob({ ...job, run_number: null })).toBe('pending_winner');
  });

  it('slugifies Unicode titles only at the filesystem boundary', () => {
    const title = 'Ásró horn / prototype';
    expect(exportTitleSlug(title)).toBe('Asro_horn_prototype');
    const job = { run_number: 123, label: title, config_summary: {} };
    expect(exportStemForJob(job)).toBe('123_Asro_horn_prototype');
    expect(job.label).toBe(title);
  });

  it('uses the design family, without a UUID, for historical jobs with no title', () => {
    expect(exportStemForJob({ run_number: 9, label: null, config_summary: { formula_type: 'OSSE' } })).toBe('9_OSSE');
  });

  it('keeps the server location through a label change', () => {
    const job = { archive_folder: 'Foo-2', archive_run: '9_original', label: 'renamed' };
    expect(exportSubdirectoryForJob(job)).toBe('Foo-2/9_original');
  });

  it('gives automatic export a folder of its own inside the run folder the archive owns', () => {
    const job = { archive_folder: 'OSSE', archive_run: '9_OSSE' };
    expect(exportSubdirectoryForJob(job)).toBe('OSSE/9_OSSE');
    expect(autoExportSubdirectoryForJob(job)).toBe('OSSE/9_OSSE/exports');
  });
});
