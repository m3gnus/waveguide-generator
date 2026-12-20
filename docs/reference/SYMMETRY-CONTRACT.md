# Solve symmetry contract

Automatic symmetry is a solve-time decision. It never edits or rewrites the ATH `Mesh.Quadrants` value in the design document. The submitted design snapshot therefore retains the imported spelling, while job and result metadata record the requested symmetry mode, the resolved mask, both plane decisions, rejection reasons, and the original design value.

## Geometry authority

The resolver passes the validated design through `server.preview.translate.design_to_mesher_config`, then through `hornlab_mesher.config_builder.build_geometry_params` and `build_point_grid`. It forces a full-circle sampling grid with 128 angular samples and 16 axial intervals. This is the same profile, morph, guiding-curve, cross-section, scale, source-boundary, and outer-wall geometry evaluation used before the OCC solve mesh is built; it does not infer symmetry from field names.

Both the inner surface and any freestanding outer surface are checked, by the mesher's one mirror check (`hornlab_mesher.symmetry.evaluate_point_grid_symmetry`, the `exact` tolerance class; imported CAD models go through the same evaluator with the `fitted` class). For each axial ring, every reflected point is matched to its nearest point on the original ring's closed sampled polyline. Array position and row order are not assumed, and a reflected vertex may match the interior of a different azimuth segment. The xz check reflects `y -> -y`; the yz check reflects `x -> -x`.

The accepted distance is `max(1e-7 mm, 2e-4 * D)`, where `D` is the sampled model's bounding-box diagonal in millimetres. The relative term absorbs floating-point evaluation and modest sampling-lattice mismatch while remaining 0.02% of the model size. A miss reports both the measured maximum deviation and the tolerance. Sampling, translation, or non-finite-grid failures reject both planes and select the full domain.

## Inputs audited outside the point grid

The point grid does not contain every terminal surface, so the resolver separately audits:

- `mesh.vertical_offset`: Only a non-finite or non-scalar value rejects xz. A finite non-zero value is a rigid +y placement applied after the cut planes are built at the origin; `_solver_mesher_config` drops that placement in every domain, so the solve mesh is always in the recentred origin frame and the placement cannot destroy the xz reduction. It does not affect yz. The CAD exports (solid STEP and the Fusion CAD-link bundle, format 1.3) put the throat centre at the origin too. Two kinds of link keep the offset baked in: a Fusion link inserted from an earlier bundle (format 1.2), and every Onshape link, which stays in the placed frame its documents were built in. Their returns are moved back by where the throat came back, along y only, when the body's midpoint agrees; one origin rule decides it for every linked return and every replay repeats the same two placement steps (`server/mesh/imported.py`, `resolve_origin_shift`, `replay_solver_placement`).
- Cross-section exponent/aspect ratio participates in the sampled geometry check. An unrotated ellipse retains both mirror planes.
- Active enclosure front/back resolutions are expanded with the mesher's repeat-last and mouth-resolution fallback rules. yz requires q1=q2 and q4=q3; xz requires q1=q4 and q2=q3 for both panels. Unequal sizes reject the affected plane.
- Active enclosure `dim_mm` (ATH `Mesh.Enclosure.Dim`, +X, +Y, -X, -Y), which replaces the margins in the box: yz requires +X = -X and xz requires +Y = -Y, exactly, because the mesher refuses a reduced build whose Dim differs across a cut plane.
- Active enclosure spacing: yz requires `space_l == space_r`; xz requires `space_t == space_b`. Omitted values use the mesher's 25 mm defaults. Non-scalar values reject the affected plane. Enclosure values are ignored when enclosure depth is inactive or infinite-baffle mode takes precedence.
- The enclosure checks are `hornlab_mesher.symmetry.evaluate_enclosure_symmetry`; the quadrant sizes come from `hornlab_mesher.config_builder.enclosure_quadrant_resolutions`. The per-plane surface verdicts travel with the resolution (`plane_verdicts`) into the solve's `domain-decision-v2` record (`points_tested`, `points_off`, `max_residual_mm`, `worst_off_mm`); `POST /api/design/symmetry` returns the same six fields as before.
- Source geometry: the supported flat-disc and rounded-cap sources are axis-centred constructions derived from the sampled throat ring. `source.radius` and `source.curvature` only change the axisymmetric cap profile, so they introduce no additional lateral asymmetry. Unsupported `source.contours` already fails the authoritative translation path; the resolver conservatively rejects both planes with that failure.
- Infinite baffle: the coupled baffle and aperture are constructed from the sampled mouth and centred source rings and expose no independent left/right or top/bottom offsets. Their plane symmetry therefore follows the sampled surface. `mesh.vertical_offset` follows the same finite-scalar rule and rigid-placement treatment in this mode.
- Profile/formula geometry, morph target and dimensions, OSSE guiding curves and rotation, cross-section parameters, global rotation/scale, throat extension, and slot geometry are covered by the sampled surface itself.

## The rigid ground plane subtracts a plane

A ground plane (`SolveOptions.ground_plane`) is an infinite, perfectly rigid
reflecting surface through the origin, and the model is translated to stand
above it. It is named by the single axis it bounds -- `x`, `y`, or `z`, with
the fluid in `axis >= 0` -- never by an axis-pair token, because `xy` already
means legacy bi-symmetry here and x-and-y mirrors in BEAT, and it means the
z = 0 plane in `hornlab-bempp-bem`. WG's frame runs the waveguide axis along z
with y vertical, so `y` is the floor.

Standing the model off the surface is what removes the matching mirror plane: a
reduced mesh is cut *on* its plane and must touch it, while a model above a
ground plane must not reach it, and no mesh can do both. So a ground plane on
`y` subtracts xz, one on `x` subtracts yz, and one on `z` subtracts only the
legacy `xy` bi-symmetry that is never resolved anyway.

The subtraction is applied to the resolved `SymmetryResolution` rather than
inside `resolve_symmetry`, whose result is memoized on the design alone and is
also served to `POST /api/design/symmetry`, which knows nothing about solve
options. `auto` therefore degrades quarter to `half_yz` on a floor, and a
forced conflicting mode fails naming the ground plane among its reasons --
instead of the solver rejecting a reduced mesh that has already been built.

A ground plane and a coupled infinite baffle are two different half-space
boundaries and are refused together.

## Resolution and precedence

`auto` chooses quarter (`1`) when both planes hold, upper half (`12`) for xz only, right half (`14`) for yz only, and full (`1234`) when neither holds. A requested `full`, `half_xz`, `half_yz`, or `quarter` maps directly to those same masks. Explicit reduced modes are honoured only after validation; if a required plane is absent, submission fails with the plane name and all its rejection reasons. Explicit `full` always remains valid.

The resolved mask overrides `design.mesh.quadrants` only in the private request copy passed to mesh construction and the solver. The persisted request and design snapshot keep the original design value.

## Cost

On the development Mac in this batch, warm median time over seven calls with the default family designs was measured as follows (endpoint scheduling and JSON transport excluded):

| Family | Median resolver time |
| --- | ---: |
| R-OSSE | 92 ms |
| OSSE | 80 ms |
| ICW | 74 ms |
| FREEFORM | 747 ms |

FREEFORM is slower because its authoritative continuous cross-section reconstruction is substantially more expensive even at this coarse grid. Callers should debounce live edit requests and discard stale responses by design revision, just as they do for preview work.

## Solver formulation

Axisymmetric solving was removed on 2026-09-28. Historical `circsym` requests
and results remain readable, but new solves using that mode are refused. Full-3D
symmetry reduction still supports AUTO, half and quarter domains.

`Simulation.SolverMode` in legacy design text is accepted and dropped on load
under migration `006_machine_solver_mode_not_portable`.

## CAD returns that arrive already cut

A CAD return may state that the exported bodies **are** the reduced domain. The
statement is `assembly.domain` in `wgreturn.json`, gated by the
`reduced-domain-v1` entry in `required_features` so a reader that does not
understand it refuses the bundle rather than solving a half as a whole model:

```json
"domain": {
  "kind": "half",
  "cut_planes": ["y0"],
  "declared_by": "cad-author",
  "evidence": {"y0": {"min_mm": 0.0, "max_mm": 173.2, "tolerance_mm": 0.05}}
}
```

`kind` is `full`, `half`, or `quarter` and must agree with `cut_planes`, which
may name only `x0` and `y0` — the planes `imported_symmetry_from_cut_planes`
can express. `evidence` records what the writer measured on the bodies it
exported, per declared plane, and must still support the claim: geometry on the
positive side, none beyond tolerance on the negative side. The counterpart
writer and its own validation are `wglink`
`fusion-addins/WGLink/wglink_return.py` and `wglink_send.plan_domain`.

The declaration is not believed on its own. Ingestion keeps two sets of planes
apart: `symmetry.cut_planes` is what *this* preparation removed, and
`symmetry.domain_planes` is what the solver mirrors — declared planes plus cut
ones. Only the first predicts a halved source area, because only the first
halved a face here. The one reduced-mesh check,
`hornlab_mesher.symmetry.verify_reduced_mesh` (through WG's
`verify_imported_reduced_mesh`), then re-reads every domain plane from the
meshed boundary with a detector that knows nothing about what was declared, and
separates the ways a claim fails that name a plane: the boundary spans both
sides of the plane, it lies on the negative side, or the plane is capped (no
open rim, or a face lying in it). A free edge off every cut plane (a leak) and
a component wound against the model it mirrors name no plane. Parametric and
file-mesh reductions go through the same check.

Two readers must never disagree about which planes those are, so
`server/solver/imported.imported_domain_planes` is the single resolver and both
the submit gate (`server/jobs/runtime/`) and the Metal entry
(`server/solver/metal.py`) go through it. A reduced domain also cannot be
combined with a rigid ground plane on the same plane: a mirror plane is touched
and a floor is stood clear of, and an imported mesh cannot be re-cut the way
`restrict_for_ground_plane` re-cuts a parametric one, so the pair is refused as
`imported_symmetry_ground_plane_conflict` with the plane named.

The **auto-cut's mirror test** (`hornlab_mesher.auto_cut_occ_geometry`, stage
4b) measures each mirrored sample against a forward tessellation of the faces.
Only a plane hit is proven there (the perpendicular foot, inside the trim,
with OCC's inside count agreeing); a curved face within tolerance is confirmed
by one OCC projection onto that face; a sample farther than tolerance plus the
*measured* chord error from every face is a miss; everything else takes the
exact OCC scan. The `fitted` tolerance is the one mirror-matching tolerance for
models from CAD: 1 % of the model's bounding diagonal (0.05 % before 29 Nov 2026).
The auto-cut and FEM region models (`fem_regions.verify_region_symmetry`) both
decide through the mesher's one helper, `step_prepare.check_cad_mirror_planes`
(tolerance, span, the small-feature check below, the quiet residual), and a FEM
region mirrored only on the slack raises the same note. The historical file-mesh
cut (`server/mesh/file_cut.py`, reached only by old packages) uses the frozen
pre-v5 rule (`symmetry.CAD_MIRROR_RULE_BEFORE_V5`: 0.05 %, span 0.1 %) and its old
report keys, so those packages reproduce their bytes. A source that does not keep
its predicted share of a WG cut (within 1 %) fails that cut, not the model: WG
gives the cut up and tries fewer planes (`SymmetryCutRefused`). It is geometric slack, so
a tessellated or slightly glitched CAD model still counts as symmetric; it says
nothing about acoustics, because the kept positive side is mirrored exactly. A
model must also reach past it on both sides of a plane before there is a half to
remove. The cut's own band (parentage, coverage, faces lying in a cut plane) stays
at 0.05 % (`step_prepare.AUTO_CUT_BAND_REL`, reported as `cut_band_step_units`),
so a plane accepted before is cut exactly as before. A plane accepted with a
measured residual above 0.05 % of the diagonal (`symmetry.CAD_MIRROR_NOTE_REL`,
each verdict's `quiet_residual_step_units`) raises a non-blocking
`symmetry-approximate` note with the residual (below). At the same tolerance it
also refuses a one-sided feature clearly apart from other edges and faces -- a
boss, pocket or hole whose walls face the wrong way, or whose sharp edges mirror
onto no edge: a mirrored sample must land on a face of its role facing the same
way (within 60 degrees, by OCC's normal), and every sharp edge (faces meeting at
more than 30 degrees, free and non-manifold edges) must mirror onto an edge or
onto a crease inside a face. Seams and splits within one smooth surface are not
sharp. A small one-sided feature lying within the tolerance of another edge or
face of the same orientation (for example a 1.2 mm hole about 1 mm from a bend
on a 970 mm sheet), or a smooth low-slope one, can pass, and its measured
residual then raises the `symmetry-approximate` note. An offset of the outline
between faces of two different roles (a source's or a surface group's) within
the tolerance does not refuse a plane either: on an accepted plane its sampled
offset counts in the residual, and so raises the same note when it is above the
quiet residual. A model of solids is cut as its
solids (`solid_cut`); anything else (an open shell, a solid cut that fails) as
one shell (`shell_cut`: one OCC boolean whose only argument wraps every face, a
periodic face OCC loses converted to B-splines alone), and face by face only where
faces would be glued by OCC other than along shared curves or the shell cut
cannot be proven.
Verdicts are kept per normalised geometry, not per mesh size
(`ingest._symmetry_verdict_key`; sizing-only options are left out), so a
re-mesh at new sizes does not test again; the record is the same either way
(only a plane this build already used reads as reused, and the check counts
stay out of it), and a replay neither reads nor writes the store. Records
carry `symmetry_rules` `shared-check-per-plane-v5` (`imported.SYMMETRY_RULES`; v5 is the one
1 % CAD mirror tolerance). The build has one set of rules and no version branches. Records
built before carry no rules (before the shared check) or `shared-check-per-plane-v1`..`v4`. A CAD replay
package exported under any rules other than this build's (those, or a newer build's) is
checked against the mesh it embeds, never rebuilt under its own rules
(`server/jobs/mesh_replay.py`): this build prepares its originals, and must give exactly the
embedded mesh, the same interpretation, and the same values of the symmetry report's
`mode`, `requested_mode`, `domain_planes`, `cut_planes`, `declared_cut_planes` and
`reflected_planes` (`mesh_replay.SYMMETRY_DECISION_FIELDS`); the package's own solve identity
must be the one its symmetry report gives that record. The rest of the report (candidates,
mirror evidence, the `cut` sub-report, the rules string) is not compared. The reopened
record is this build's: its symmetry report and `solve_model_sha256` are this build's, not
the package's. When this build's rebuild does not match the saved run, the package is refused
with its own message (`CAD_REPLAY_OTHER_RULES`), which names neither symmetry nor a version
(the mesh may also differ by mesher platform), and which comparison failed goes to the
developer diagnostics (`cad-replay-mismatch`), never to the user. A rebuilt record refused
before the comparison (its request, model setup, retained interpretation or preparation
settings) keeps its own message and is recorded there too. A retained record that fails
these checks is only not reused, and records nothing. A package this build's
rules exported is compared whole, as before.

A rejected **auto-cut** gives up WG's own cuts one plane at a time, because
the whole model is in the STEP (`imported.degrade_wg_cut_candidates`): a
failure that names one of WG's planes drops that plane and keeps the other; a
failure that names none tries x0 alone, then y0 alone (BEAT has no y0-only
half), then the full domain. Each attempt re-imports the STEP, and
`symmetry_verification.fallback.attempts` records them. A rejected **declared**
domain is refused, and a declared plane is never dropped: the other half is
not in the file, so meshing what arrived and solving it whole answers a
different question. `symmetryMode: "full"` is refused for the same reason. A
parametric reduced mesh that fails the check is a mesher defect and is refused,
never degraded.

`coordinate_system.export_frame` names which component's own frame
`assembly.step` is written in: `root-component`, or
`selected-occurrence-component` when the return was scoped to one occurrence.
Fusion's STEP export takes a Component and writes it in the component's own
coordinates, so the export scope decides the file's frame, and every coordinate
in the manifest — `assembly.bbox_mm`, each `instances[].assembly_from_link`,
the domain evidence — is in that frame. Absent means `root-component`, which is
what every bundle written before the member exported.

### The automatic domain (M1c-auto)

A writer that leaves the domain to WG requires `domain-automatic-v1` and writes

```json
"domain": {"kind": "automatic"}
```

with nothing else in it. The feature and the automatic kind are paired both
ways; a declared `full`/`half`/`quarter` never carries the feature. WG
advertises the feature as `"automaticDomain": 1` in `wg-capabilities.json`
(`server/cadlink/fusion/fusion_delivery.py`), and a writer uses it only then: a WG
without it refuses the return as an unknown required feature, so a new writer
is refused visibly by an old WG and never read as a declaration. An absent
domain keeps its meaning — a full model that WG may cut on its own validated
mirror test — so an older writer is unchanged. For the frame, `automatic` is
not a declared domain: every axis stays available (`solver_frame.allowed_axes`).

Under the feature, and only under it, the writer may record the cuts the CAD
timeline shows, read during the explicit export and never in the background:

```json
"cut_provenance": [
  {
    "body_object_id": "<a scope.included[].object_id>",
    "feature": {"kind": "split-body" | "extrude-cut" | "other", "name": "Split Body 3"},
    "tool": {"kind": "origin-plane" | "construction-plane", "origin_plane": "YZ" | "XZ" | "XY"},
    "plane": "x0" | "y0" | "z0",
    "kept_side": "positive" | "negative",
    "export_frame": "root-component" | "selected-occurrence-component"
  }
]
```

One entry per recorded cut of one exported body. `plane` is the cut plane in the
exported frame and must be the one `origin_plane` names (YZ is `x0`, XZ `y0`,
XY `z0`); a `construction-plane` tool is recorded only when it is coincident
with that origin plane (an offset of zero). `kept_side` is the side of `plane`
the body kept. `export_frame` must be the frame `assembly.step` is written in.
The reader checks the schema and that the body is an included one; everything
else is WG's revalidation.

WG decides with one detector (`server/cadlink/interpretation/domain_interpretation.py`) that
reads the solve mesh, never the display mesh, and separates observations (per
CAD plane: which side the geometry is on, a free rim on the plane, faces lying
in it, sources meeting or bisected by it, open edges elsewhere) from
conclusions:

| Geometry | With no evidence | With evidence that revalidates |
|---|---|---|
| Whole model across a plane | today's mirror test and auto-cut, unchanged | not applicable there (the evidence is set aside) |
| A cut: a rigid-shell rim spanning its one-sided shell on x0/y0, a source meeting the plane, nothing crossing it, no cap, nothing else open, no side-identified or missing source (every flip condition holds) | **recovered from its geometry**: mirrored as the whole speaker's reduced domain, a negative-side cut reflected at mesh level; the other plane is still cut where it validates | mirrored the same way |
| A cut that fails a flip condition (front/back, capped, crossed, another opening, no source on the plane, a left/right source, self-intersecting) | **refused at solve**, naming the condition | mirrored when the plane is open and uncapped with no other opening and the sources are validated identities; otherwise refused |
| A cut rim off the origin planes (x = c or y = c, c ≠ 0), or on an oblique plane | refused at solve: off-centre and oblique cuts are not mirrored in this version | refused |
| An opening that is not a cut (a port, a standalone sheet, a horn mouth on the solver's z0) | solved as shown | refused where evidence names it a cut |

A cut is never solved as an open shell in free space. The flip conditions
(`server/cadlink/interpretation/cut_recovery.py`) are judged on the observations of the model
as it arrived: the plane contains the radiation axis and the model is solved in
the frame it was modelled in (+Z): a cut square to the confirmed axis is a
front/back cut, and a model confirmed to face another way is refused rather
than mirrored by resetting its frame; the cut is clean (a spanning rim, one side
only, no cap, no other open edge -- an open rim on another coordinate plane
included, unless it is a cut judged too -- and a source the plane meets); nothing
says the halves differ (every declared source found by its own faces, none
named as a left or right one, no self-intersection, and every CAD curve that
ends on the plane meets it square -- a cut through an off-centre driver or an
off-axis port meets it at an angle, `asymmetric-section`); and the plane is an
origin plane. Recovery is all or nothing across the cuts the geometry shows.
Recorded evidence and declarations never override a failed condition: the
frame is judged for them too, and the section check runs on every pre-cut
mirror plane. One source identity owning a mirrored pair of drivers (one kept
clear of the plane) is mirrored; a pair named as one side's drivers is not.

A cut that kept the **negative** side is recovered by reflecting its *mesh*:
the retained geometry is meshed as it arrived, then every vertex is reflected
across each such plane and the triangle winding reversed once per reflection
(two reflections, a negative quadrant, are a rotation and keep it), so each
normal `n` becomes `R n` (`server.mesh.imported.reflect_triangle_mesh`). It
happens before post-processing, so the welding, winding, cut, leak,
reduced-orientation, source-area and integrity checks all read the final
solver mesh, and the mesher must find nothing left to reflect. The OCC
geometry is never reflected (`occ.affineTransform` rewrites planes as
B-splines) and the solver frame stays a proper rotation: the record states the
reflection apart from it (`reflection`, `symmetry.reflected_planes`,
`domain_decision.reflected_axes` / `reflection`). Every source keeps its id,
tag, channel and area. Provenance may now record either kept side; a recorded
side the geometry contradicts is refused.

Evidence, in precedence order: a declaration (the declared path above); the
user's own reading ("Change" on the model card,
`PUT /api/cadlink/domain-interpretation`), remembered per project; this
return's own `cut_provenance`; an earlier provenance-backed reading of the same
project. A previous "solved as shown" is never evidence. Evidence of this very
snapshot (its provenance, a Change made on it) that does not revalidate refuses
the preparation; evidence reused from the project that does not revalidate is
set aside and the model is solved as shown. Before any mirror WG revalidates:
the provenance belongs to an exported body and this frame; each plane is
open over its whole section on one side with no cap and no other
opening; the mesher's declared-domain verification (open section, leaks,
winding) passes; the sources resolved by their own faces; and, at every
submission, the excitation is invariant under the reflection
(`excitation_problem`). A reduced reading is solved along any axis lying in all
of its cut planes (see **Frame** below).

The reading is recorded on the ingestion record (`domain_interpretation`),
enters the mesh cache key whenever it changes what is solved, and is part of a
preparation's identity, so a changed reading is a new preparation and no
approval carries to it. It replaced the blocking `undeclared-reduced-domain`
finding: the non-blocking `domain-solved-as-shown`,
`interpreted-reduced-domain` and `recovered-reduced-domain` findings record
which reading was solved.

### What the model card, the viewport and a run show (S3-3)

Every reader shows the record's one decision (`domain_decision`), never its own
derivation. The model card states the concluded reading in plain words ("Full
model — solved as a half (x = 0)", "Cut in CAD at x = 0 — recovered by
mirroring", "Refused: cut on an oblique plane — send the uncut model"), the
refusal every engine meets and the flip conditions a refused cut failed, and
offers exactly the decision's `offered_changes`. A Change is remembered for the
project; Solve then prepares again and decides afresh, and the reading shown
stops being used.

Whenever the solver's domain is reduced, the viewport shows the **whole**
mirrored model, for display only: the solve mesh is mirrored across every plane
the solver mirrors, and the display tessellation of a model already cut in CAD
(mirrored on evidence or recovered, whichever side it kept) is mirrored across
its CAD cut planes. The piece the solver assembles keeps the solved-region
tint, and the mirror planes are drawn faintly unless "Mark symmetry planes" is
off. A refused or as-shown model mirrors nothing. The solver inputs never
change, and the camera still aims along the solver frame.

A job records the decision's summary; a run's details (Results → summary,
"Domain") state the reading, the fraction and planes mirrored, any reflection,
the frame and the decision's hash.

**Frame.** A model cut in CAD (declared, mirrored on evidence or recovered)
is solved along any axis lying in all of its cut planes: a mirror plane must
contain the radiation axis, and the proper frame rotation turns each such CAD
plane into the solver's x = 0 or y = 0 (`solver_frame.solver_cut_planes`). The
plane's kept side turns with it; when the rotation leaves the mesh on the
solver plane's negative side, the mesh is reflected onto the positive side,
recorded apart from the rotation (which stays proper). The recovery and
evidence checks read the observations in CAD terms, each with its solver plane,
so they judge the same cut in any frame; only a cut square to the radiation
axis is refused (`front-back-cut`; `frame-not-as-modelled` is retired). The
mesher receives the turned planes with `cut_planes_frame: "solver"` and refuses
rotated planes stated in CAD terms. As modelled (+Z) nothing changes: the same
options, mesh cache keys and meshes. A return with FEM regions keeps a reduced
domain as modelled. When nobody chose an axis, WG chooses among the
axes the cuts allow; an inferred axis square to a cut is recorded as a
fallback (`automatic-fallback`), and a cut refused only because the
provisional axis was square to it is prepared again along an axis it contains.
A full model WG cuts itself is unaffected: it is cut in whichever frame it is
solved in.

### One record from every solve path (`domain-decision-v2`)

Every solve path states its domain in the same record
(`server/solver/domain_record.py`): a parametric design, a CAD return linked to
a WG design (`cad-linked`) or authored in CAD (`cad-unlinked`), an imported
mesh file (`file-mesh`) and a compiled design assembly (`design-assembly`). It
holds the solver domain as before, and per mirror plane (`x0`, `y0`) what the
geometry said (`accepted`, `rejected`, `not-tested`, `declared`) with its
evidence (tolerance, residual, points off the model), whether the solve uses
it and, for a plane the geometry allows that the solve does not, what dropped
it (`ground-plane`, `engine`, `fem`, `verification`, `user-mode`, `woofer`,
`native-formula`). `expected` is what the model should give: the design's own
verdict for a parametric design and for a linked return (WG's verdict for the
design config the CAD app echoed back), the geometry's for a model authored in
CAD, the declaration for a mesh file, nothing yet for an assembly.

A CAD return seals it at ingest: the decision keeps every
`cad-domain-decision-v1` field unchanged, so a record from an earlier build is
still read as before and a replay package an earlier build exported is compared
as that build sealed it (`domain_decision.v1_projection`). A job records the
record for every path (`JobItem.domain_decision`, beside the existing
`symmetry` metadata, which stays for replay); for a CAD return that is the
decision's shared fields with its `decision_sha256`, beside the v1 summary the
job already kept.

When the solve mirrors a CAD plane whose measured residual is above the residual
it may pass with quietly (a plane accepted only because of the CAD slack, above),
the record raises a non-blocking `symmetry-approximate` finding naming the plane
and the measured residual (`domain_record.approximate_plane_finding`; the
residual includes a sharp edge mirrored onto another edge). It is shown with the
model's findings and, in a run's summary, calmly in the Domain group (not as a
warning).

When the solve keeps fewer planes than expected, the record raises a
non-blocking `symmetry-plane-lost` finding only for a loss the user can act on
or should know about: a mirror check that failed, WG's own cut failing its mesh
check, a FEM region that does not mirror, a CAD cut WG could not rebuild. A
plane removed by the user's own setting (a forced Symmetry, a ground plane) or
by a limit with no user fix (an engine that solves the whole model, a native
formula, a design assembly) is recorded in `planes` and raises nothing. The
sentence is built from the record's structured evidence, never from raw
reasons, names each plane with its own reason (planes sharing one share it)
and adds the fix where there is one, for example "This design is a quarter
model, but WG solves the returned CAD model as a half: the top/bottom (y = 0)
mirror was lost because the model differs from its mirror image by up to
160 mm (… checked points; WG allows 0.313 mm). If the model was not meant to
change in CAD, update it from its design and send it again to solve it as a
quarter." The model card shows it once with its other notes: it replaces the
FEM fallback note for the planes it names, and a loss only to WG's own failed
cut stays the viewport's mesh-recovery line. A run's Diagnostics show it.

A design WG cannot sample (a native formula, a sampling failure) expects
nothing: its "full" means unknown. A plane's mirror verdict survives a
fallback re-mesh (`symmetry_verification.fallback.plane_verdicts`) and a FEM
refusal, so a dropped plane keeps the evidence that accepted it; a cut the
cutter itself refused records no verdict. A CAD replay compares the decision as
its v1 fields only: what v2 adds describes the decision and never breaks a
package. Nothing in the record changes a mesh, a solve or an export.
