# Portable mesh replay v1

`.wgreplay` is a UTF-8 JSON input package for a completed standalone file-mesh
run. Runs offers **Solve setup** under Export; permanent file-run archives also
include it. **File → Open solve setup…** prepares the model in another workspace.
The user presses Solve explicitly. Opening creates no job and does not restore
an old completed job or results into the new database.

The package contains:

- `schema_version: 1`, `kind: "wg-file-mesh-replay"`, the numerical contract
  `imported-free-space-v1` and the source-motion contract;
- original Gmsh text with filename, units, forward/up axes and driven groups;
- exact canonical solver mesh text and SHA-256 digests of both meshes;
- the complete backend-persisted resolved solve request, including channel
  assignments, resolved driver numbers, frequencies, polar settings, accuracy
  and explicit engine;
- historical result provenance, where retained, and a content checksum over
  the canonical JSON of every field except `content_sha256`.

Digests use the `sha256:` prefix. Canonical JSON uses
`server.contracts.canonical.canonical_utf8_strict_json`. Checksums detect changed
content; they are not signatures or evidence that a package is trusted.
Numerical outputs depend on the installed solver stack. Historical dependency
provenance is informational and does not install or authorize dependencies.

## Validation and ownership

`GET /api/jobs/{id}/mesh-replay` reads one retention-consistent job snapshot.
The admitted import ID and hashes must match its immutable file record. A
present job mesh is cross-checked; if retention removed that copy, the verified
retained import remains sufficient. Original bytes must still exist, match
their digest and reconstruct exactly the solver mesh. Historical axial results
must positively establish the current per-source motion contract.

`POST /api/mesh-replay` validates the schema, versions, content/mesh checksums,
mesh topology, units, axes, source assignments and saved physics. It reconstructs
the solver mesh from original bytes and passes ordinary file registration.
Setup validation precedes publication. The ingestion row atomically records
the package digest, so repeated opens and lost-response retries reuse that
import. No second job ledger or package registry is introduced.

Local ingestion IDs and hashes are rebound server-side; old parent-job and
submission IDs are cleared. Paths, producer records, CAD identities and frame
approvals are not package fields. Solve uses existing admission and a new
durable submission ID. An unavailable explicit engine is refused by that path.

The UI preserves the exact request through Save, restart and unanswered-request
recovery. Automatic settings hydration cannot replace it. Actual setup edits
end exact replay, and the recorded-setup summary goes; until then the panel shows
both the recorded setup and controls for a new ordinary mesh setup.

## CAD runs

A run of a model sent from CAD exports `kind: "wg-cad-mesh-replay"`: the CAD
manifest and originals, the preparation settings, the interpretation the solve
used (frame, symmetry, domain decision, sources, tags, polar grid), the solver
mesh, the run's solve identity and its request. Opening it prepares the
originals again through ordinary CAD ingestion and compares the result with the
package. The manifest and artifact hashes, preparation, normalisation, symmetry,
domain reading and decision, sources, source tags, tag map, identity, anchor,
polar grid, roles and source areas must match, and the package's solve identity
must be the one its own contents give. A package exported under other symmetry
rules is compared on its symmetry decision, not on the evidence those rules
gathered.

### When only the mesh differs

Another gmsh version or platform can divide the same surface into slightly
different triangles. The run then opens on **the mesh saved in the file**:

- The new import record holds the saved mesh. Its mesh digest, triangle counts,
  integrity and symmetry checks, frequency limits, size estimate, domain
  decision and solve identity are computed from that mesh, by the code that
  describes every prepared CAD mesh. How far the mesh lies from the CAD surface
  and what was repaired can only be known while meshing, so the record leaves
  them out. The
  viewport, Solve, a new export and later opens read this record.
- The file is stored under its own key in `imports/meshes`. No lookup index
  names it and no preparation computes that key, and the record carries no
  `mesh_lookup_key`. A CAD delivery of the same model gets the rebuilt mesh.
- Counts taken on a mesh (vertices on each side of a plane, rim edges and so
  on) are compared only as present or absent. What was concluded from them is
  compared exactly, and the package's own domain decision must be intact and
  about its own mesh. For a cut that WG read from the geometry or from CAD
  history, those counts come from an intermediate mesh the package does not
  hold; the record then keeps this build's counts, and its solve identity
  differs from the package's.

The saved mesh is accepted only when it is another triangulation of the surface
this build just meshed. It must have:

- the same surface group names and tags, and no unused corners;
- between a quarter and 1.1 times the rebuilt mesh's triangles (older builds
  meshed some fillets with far fewer, none with many more);
- the same outer dimensions within the deviation: the rebuilt mesh's own measured
  distance from the CAD surface, or what was asked for if that is larger or the
  measurement is one no triangle of that size can have;
- for each connected piece of each tagged surface, the same Euler
  characteristic (a hole changes it), and the same area, area vector, first
  moment and enclosed-volume integral within 1 % of its area, scaled by the
  model's size for the last two (they change with place, facing and winding);
- every corner of either mesh within 0.27 times the longest edge of the other's
  nearest triangle (a flat triangle across a quarter turn is 0.207 of its edge
  from the arc), and every saved corner also within 2.5 times the deviation (the
  measurement samples some triangles only, and can read low);
- a valid result from the topology check, the reduced-mesh check and the size
  limits that every prepared CAD mesh must pass.

Meshes prepared before the move to gmsh 5 gave some fillets the size of the flat
walls beside them. Over 12 real CAD models and 37 test bodies they had down to 46 %
of today's triangles, areas up to 0.6 % different, outer dimensions up to 0.11 mm
different, and saved corners up to 2.2 times the measured deviation away. All 49
are accepted. Between macOS arm64 and Linux x86-64 the largest area change was
0.051 %.

The comparison cannot see a change smaller than these tolerances: a wall or the
whole horn moved by up to 2.5 times the deviation (about 1 mm on most models, 2.5 mm
on the coarsest measured), or a detail the saved mesh lacks that is shallower than
0.27 times the edges around it (about 2 mm on a cabinet front beside a horn, 5 mm
between the largest triangles).

Everything else the interpretation states is compared exactly. A file from
another operating system is therefore refused if a figure in its symmetry
evidence differs in the last digits.

Anything else is refused with what to do. The developer diagnostic
`cad-replay-mismatch` names the comparisons that failed and, in
`saved_mesh_problem`, why the saved mesh was not used. When the rebuilt mesh has
the same bytes as the saved one, nothing is adopted and every field is compared
exactly.

## Limits and existing archives

The request/package limit is 64 MiB; original meshes retain the ordinary
16 MiB import limit. V1 file packages support full-domain standalone ASCII Gmsh 2.2 linear
surface meshes without a mesh ladder. CAD packages carry no FEM volumes, linked
WG designs, native source identities, approvals or overrides. Existing CAD
reruns, preparation, native downloads and archives remain available.

Missing or changed replay inputs produce an explicit reason. Permanent result
archives can still be written and record `artifacts.meshReplay.filename: null`
with that reason in `run.json`; transport/server failures retry archiving.
Existing `run.json`, charts or an isolated `.msh` are not portable replay
packages. No existing user folder is moved or rewritten automatically.
