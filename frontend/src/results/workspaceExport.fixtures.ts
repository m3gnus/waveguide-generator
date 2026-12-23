import { expect } from 'vitest';
import type { ExportFormat } from '../prefs/preferences';
import { runWorkspaceExportBundle } from './exporters';

/** What one `/api/workspace/write-export` request carries. */
export function workspacePayload(init?: RequestInit) {
  expect(init?.body).toBeInstanceOf(FormData);
  const form = init?.body as FormData;
  const paths = form.getAll('relative_path').map(String);
  const files = form.getAll('file');
  // Without member_source every member is an upload; with it, one source per path.
  const sources = form.has('member_source') ? form.getAll('member_source').map(String) : paths.map(() => 'upload');
  let upload = 0;
  return {
    subdirectory: String(form.get('subdirectory')),
    existing: String(form.get('existing')),
    destination: form.get('destination'),
    jobId: form.get('job_id'),
    members: paths.map((relative_path, index) => sources[index] === 'upload'
      ? { relative_path, blob: files[upload++] as Blob, server: undefined }
      : { relative_path, blob: undefined as unknown as Blob, server: JSON.parse(sources[index]) as { hold?: string; member: string } }),
  };
}

/**
 * Run the export every result menu uses, with the server's write answered here.
 * `members` are the files it would have written, by their relative names; any
 * other request goes to the context's own fetcher.
 */
export async function exportToWorkspace(
  context: Parameters<typeof runWorkspaceExportBundle>[0],
  formats: ExportFormat[],
) {
  const writes: ReturnType<typeof workspacePayload>[] = [];
  const fetcher: typeof fetch = async (input, init) => {
    if (String(input) !== '/api/workspace/write-export') {
      if (!context.fetcher) throw new Error(`Unexpected request: ${String(input)}`);
      return context.fetcher(input, init);
    }
    const payload = workspacePayload(init);
    writes.push(payload);
    return Response.json({ directory: '/out', files: payload.members.map(({ relative_path }) => relative_path) });
  };
  const { files, failures } = await runWorkspaceExportBundle({ ...context, fetcher }, formats);
  const members = writes.flatMap((write) => write.members);
  return { files, failures, writes, names: members.map(({ relative_path }) => relative_path),
    text: (name: string) => members.find(({ relative_path }) => relative_path === name)!.blob.text() };
}
