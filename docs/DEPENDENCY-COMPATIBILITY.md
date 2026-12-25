# Dependency compatibility

The current mesher adds the measured ATH lip/Opus compositions, throat controls,
R-OSSE truncation and sketched woofer/HF diaphragms. It builds FREEFORM walls
to the authored profile within 0.01 mm at every azimuth: corner walls were up
to 0.55 mm off and smooth walls carried a 0.2-4.6 mm off-axis bias. Flared-mouth
FREEFORM walls stay buildable and FREEFORM STEP export keeps its earlier speed.
Outer walls around tight mouth bends (the default R-OSSE rolled lip, its Custom
profile conversion, corner FREEFORM walls) are built as an envelope instead of a
folded normal offset, so such designs no longer carry a fold warning. Their fitted
CAD faces (solve, STEP, WGLink) are certified against Wall thickness and rebuilt
with more clearance when short; a default 5 mm R-OSSE solve build takes about
3 s instead of about 0.9 s. Healthy walls rebuild byte-identically.
FREEFORM mesh and STEP bytes therefore change, and WG's frozen fixtures were
re-frozen where a wall used to fold; other designs and ATH parity stay byte-identical.
Geometry qualification of the change passed 9,708 tests with required ATH
parity at `3559cd1`; `322d4a9` adds only a cache lock, rechecked by its envelope tests.
Non-round (superellipse) OSSE and R-OSSE designs with a throat extension or slot
take their cross-section throat radius from the meridian at the exact prefix end
instead of interpolating between stations, so Surface sampling no longer moves the
mouth; such designs move by at most 0.15 mm per solve-path point, and every saved
and corpus design (WG's 71 designs, the LOOKUP corpus, 271 mesher fixture builds)
keeps its bytes. LOOKUP profiles with a radius at or below 0 mm are refused,
naming the row. Geometry qualification passed 9,720 tests with required ATH parity
at `3941048`; `c4afbb7` changes only that sampling path and its tests. `e0b03d7`
removes only the unused `hornlab_mesher.experimental` package (no geometry or mesh
code changes; WG never imported it). `a04a6cd` builds the outer wall of a curled
R-OSSE lip (truncation `tmax` above 1, whose meridian turns back in radius and z)
as the meridian's constant-distance envelope with its self-crossing loop trimmed,
and fills the rear and source caps on their own plane. The earlier folded offset
crossed itself at the bend and the build was refused; such designs, slotted ones
included, now build with a full wall at the bend. The acoustic surface is
unchanged. Every other design keeps its mesh and STEP bytes (WG's FREEFORM and
LOOKUP corpora, 25 saved-run designs and 27 test-fixture designs; a STEP export that already ran past 180 s was not compared). Geometry qualification
passed 9,727 tests with required ATH parity at `a04a6cd`. `19f90d9` writes WGLink
bundles (format 1.2) without a STEP: Fusion lofts `point-grid.json`, which WG now
samples from the same CAD plan as File > STEP. Before sending, a bundle's solid is
built and sewn once (WG skips this when its mesher child already built the same
design) and an envelope wall is still certified. The other commits since
`a04a6cd` are refactors without output change (shared validators and artifact
publisher, dead aliases removed), docs, and `a66dd33`, which only speeds up STEP
writing. Mesh and STEP bytes are unchanged. `8952c63` writes WGLink bundle format 1.3
(required feature `throat-origin-frame-v1`): the bundle's grid, datums and parameters have
the throat centre at the origin and no `Mesh.VerticalOffset`; an ATH `Slot.Length` throat
moves to z = 0; position parameters carry `position_axis`; `ring_z_mm` is each ring's mean
station. `write_step(..., link_frame=True)` writes the solid in that frame (WG's File > STEP);
the default `write_step` and `derive_datums` keep the mesh's placement, so mesh and default
STEP bytes and ATH parity are unchanged. `write_wglink(..., link_frame=False)` still writes the
1.2 placed bundle (WG's Onshape send). Geometry qualification passed 9,750 tests with required
ATH parity at `8952c63`. A WGLink add-in before `bc13639` refuses 1.3 bundles, so this pin moves
with the WGLink pin below. `624adbf` renames two controls in the shipped control catalog to WG's
new labels ("Vertical offset (ATH config)", "Vertical offset (native STEP/STL)"); geometry is
unchanged (9,751 tests with required ATH parity). The WG consumer suite runs against a clean
non-editable install of this exact pin.

The mesher pin `624adbf7046b62b15cc1cb6ae75999663e401618` declares version 0.2.9. Apart from the FREEFORM
wall correction, the outer-wall envelope (including curled R-OSSE lips) and the cross-section throat reference it retains the released `983f5a39` geometry contracts while
reusing existing sampling and preview owners.
It includes version-gated ATH v3 controls and typed public refusals with
a shipped, checked control-label catalog. Saved v1/v2 retain their prior geometry
(FREEFORM walls now follow their profile, by design also for saved designs).
It retains the ICW mouth endpoint-intersection fix from `4ae1cfa6`
in `general_horn.radii_at_z`.
`mesh_sizing.py` is unchanged, so CAD Link retains its earlier vendoring provenance.
When it cuts a solid to its symmetry domain it keeps periodic (seam-closed) faces
such as a throat cylinder, which the earlier cutter could drop, and it raises
`RuntimeError` ("OCC cut lost retained portions") rather than return a cut that
lost retained geometry; WG then meshes the whole model.

The pin adds validated triangle-surface cutting through the existing OCC
cutter's explicit `triangle_surface_mesh=True` option, with
`TriangleCutRefused` for unsafe triangle cuts. Existing CAD and FEM callers
keep the general cut path. This pin alone does not enable automatic cutting
of imported mesh files. Failed cleanup after a successful cut raises instead
of leaving temporary faces to be meshed.

Welding, unused-vertex compaction and degenerate-triangle filtering share one
owner while preserving their generated/imported caller behavior. The pin's
qualification compared 216 mesh files and 16 identical refusals with its
`0f885553` base. Offset validation keeps the same invalid-cell decisions and
first location, but distinguishes collapsed inner, outer and paired surface
normals from actual folds. WG preserves the existing refusal paths and names
the collapsed surface without attributing it to excessive wall thickness.

It also includes ATH R-OSSE morph import and early singular-coverage checks.
R-OSSE block `Rot` and top-level `arcterm`/`trunc` follow ATH as named,
ignored no-ops. Its v2 interpretation treats a constant `Scale.Z = 1` as a
no-op and refuses nonunit or azimuth-dependent axial scales. The v3 consumer
requires a v3-capable mesher pin: it supports positive constant `Scale.Z`,
top-level R-OSSE `Rot`, authored `Mesh.ThroatExtSegments` and the corrected
R-OSSE station map. A separate axial scale cannot be silently discarded by
native feature conversion. Saved v1/v2 interpretations remain unchanged.
Fresh ATH OSSE text
with `Length = 0` is refused as an unsupported source-only model. Saved and
native geometry retain their existing interpretation.

Enclosures with less than 0.1 mm of physical baffle beside any wall now
continue straight back from the fitted mouth rim as a flush enclosure. Every
previously accepted enclosure retains its original construction, including
zero margins with fractional mouth extents. The new flush path refuses a
configured woofer, sampled rings wider behind the mouth, and fitted rims that
fold across a reduced-domain cut or cross themselves. The existing native
roundover/enclosure refusal remains. Preview, mesh and solve admission share
`resolve_enclosure_bounds()` with the execution domain; measurement-only
callers retain `measure_enclosure_box_bounds()`.

STEP and mesh support the new flush construction. WGLink bundles, Fusion and
Onshape share an explicit flush refusal until fitted-mouth reconstruction is
supported there. This enabling pin ships with that consumer guard. Against
`7c58e751`, qualification retained 70 raw byte-identical artifact pairs across
16 existing saved/configuration and accepted-enclosure cases, including STEP,
mesh, preview and build/manifest metadata (fixed STEP clock only).

New flush builds also select Gmsh's existing older initial boundary recovery
to avoid duplicate throat/source triangles observed on Linux. The existing
meshing owner restores the caller's options on success and failure. Fitted
surfaces, validation, repair and every previously accepted enclosure path
remain unchanged. Qualification against `fc8d7d1c` retained the same 70 raw
identity pairs; the original failing flush case and affected checks passed
with both locked and latest Linux dependencies. Hosted Windows verification
of this correction remains separate from these source checks.

Profile queries collect their warnings within the existing build owner, so
concurrent curve queries do not change process-wide warning filters. Numeric
profile controls reject booleans, inactive endpoint block angles no longer
override an explicit handle, point angle or corner, and curve evaluation shares
the production span/boundary handling. Cubic construction, inversion, shrink
arithmetic and accepted native mesh output are retained. Historical wall
identity checks keep their fixed baselines after a rebase; missing history is
a failure rather than a skipped comparison. The existing near-vertical exact
insertion conditioning limitation remains; no tolerance or geometry fix is
implied. Source/identity and consumer checks remain separate from installed
and platform qualification.

This pin also supplies native source-contour, front-baffle woofer,
shared horn/woofer and passive phase-plug contracts, and the public
`printable_surface_tags()` that STL export uses. Its ATH import contract is
versioned: designs saved with the `ath-2026-08c-v1` stamp build exactly as
before, including bounded near-planar imported rear returns (pointwise
displacement at most the smaller of 0.0001 mm and 0.0001 times the wall
thickness). The pin supplies the `ath-2026-09a-v2` behavior retained by saved
v2 designs. WG now stamps fresh ATH imports `ath-2026-09a-v4`; this consumer
change must land together with its v4-capable mesher pin. Saved v3 designs keep
their geometry. V3 and v4 inherit the v2
ATH V2026-09a behavior: the ATH expression functions with natural `log`, NAC,
current ATH axial sampling, `Mesh.Roundover` lips, `Mesh.RearShape = 3` rears, warped
RearShape 1 rears and the corrected import defaults. STEP export of lip or
RearShape 3 imports is refused by name. Native rear construction is unchanged.
See [Native source contour ingestion](architecture/NATIVE-SOURCE-CONTOURS.md)
and [Source contour and assembly editors](architecture/source-contour-editor.md).

Current v2/v3 ATH imports also retain R-OSSE slot translation, authored throat
extension segments before the complete body map (ten by default; v3 can override
the count with `Mesh.ThroatExtSegments`), and sampled rectangular
no-shrink boundary expansion. Saved v1 and native configurations retain their
preceding construction. Consumers that replace angular, axial or corner density
must first call the native `retain_ath_import_construction()` on the authored
config and carry its transient construction through sampling. The coupled WG
consumer correction shares that handoff across exports, STEP/STL planning,
preview cache identity and symmetry probes; the data never enters saved designs
or geometry stamps. The strong-expansion OCC triangulation failure and existing
R-OSSE axial-table residuals at LengthSegments 12/30 remain separate limitations.

The Metal pin `80a2d5e` supplies a BEAT-compatible worker using the existing
request compiler and event/result decoder. WG uses it only for exterior
transducer networks, which have no native equivalent. Parametric and imported
Metal solves always use the native interface, with the explicit `complex_k`
formulation and 0.005 shift. Measured warm and interleaved, the worker was
3-10% slower on parametric designs and 4-9% slower on imported single-source
meshes. Between the two routes, on-axis SPL, |Z|, DI and radiated power differ
by at most 0.0002 dB, and polars within 20 dB of their peak by at most 0.0004 dB.
Field-plane surface pressure differs by at most 0.0016 dB, about 1.5 times
Metal's own float32 run-to-run spread. The selected engine remains Metal, and
BEAT Metal stays a separate choice. Results record observed source/version/commit
and helper/shader identity; unavailable identity remains unknown.

The BEM++ pin `5d82a93` retains its opt-in prescribed-source exterior-pressure
`solve_compiled` facade and native orders 4/4. Same-backend pressure comparisons
establish input-translation equivalence; they do not establish numerical
equivalence between Metal, BEM++ and BEAT. See
[Installed legacy BEAT input qualification](validation/LEGACY-BEAT-INPUT-QUALIFICATION.md).

Engine defaults and saved engine choices are retained. Source and consumer
checks remain distinct from installed application qualification, Windows
installed qualification, acoustic performance and manufacturing suitability.

The pin adds one native owner for optional surface-deviation sizing and sampled
observations, triangle-shape reports and a pre-build density estimate. Horn
surface deviation defaults to Off; existing CAD sizing retains its rule.
Explicit minimum sizes remain authoritative. Report failures remain unavailable
observations and do not trigger remeshing; sampled values are not hard maximum
guarantees. Full ATH/archive and saved-design identity qualified the final native
production code. A test-only correction explicitly accommodates the new
optional None field in a frozen dataclass snapshot; affected checks passed
without another full run or changes to the captured historical values. The consumer uses this shared
owner and retains its existing memory admission guard. No OCC triangulation
fix or triangle-cut limit increase is included.

The mesher pin scopes partial OCC boolean glue to the two woofer assembly
fragments and restores the caller's option on success and failure. Mac
qualification retained exact point, triangle, physical-tag and complete MSH
bytes on twelve cases, including ATH imports, reduced domains and nearby
woofers. The improvement targets woofer Build time; the ordinary horn path
retains its existing fragment behavior. The WG consumer's new-woofer default
is the ATH contour, and an actual Build with that default is qualified on
the exact installed pin. Hosted platform and installed-candidate evidence
remain separate from these source comparisons.

The plots pin `f062e42` preserves unavailable samples as chart gaps, keeps the signed phase grid and on-axis reference, and supports explicit directivity display ranges. Partial-cap plots state their coverage. These renderer contracts are available to WG export consumers. `f062e42` removes only the `complex_analysis` module, which WG never imported.

The BEM++ pin `5d82a93` serializes overlapping BLAS limit scopes, refuses unsupported baffle combinations, releases streamed traces and retains unavailable directivity samples as unavailable. The existing opt-in compiled facade and native quadrature orders remain.

The Metal pin `80a2d5e` rejects false GMRES success and degenerate geometry and reuses Jacobi factors. Its active tree includes only those solver changes over version 0.2.2. Native process ownership and shader aggregation changes remain excluded; persistent-helper and Metal gap features are not enabled by this pin.

Sampling reuses the existing profile cache and array evaluator, and preview
resolution reuses already prepared geometry. The retained tree excludes the
unqualified session-ownership and STEP fitting changes. No new geometry
construction, meshing tolerance or refusal relaxation is claimed.

The sim pin `6dfc0208` contains `bf50b3b5`, which combines Neumann traces with their pressures and reports
unavailable combined radiated powers as unavailable. LEM-to-BEM path loading
now honors mesh options; zero-drive impedance, zero-series termination and
Hornresp export refusals follow their existing physical owners. These are
intentional numerical/output corrections, qualified by standard-install and
native seam suites. The schema unit test uses a stand-in; its known P2 coverage
limitation remains recorded rather than being treated as real-schema coverage.

The sim pin `6dfc0208` contains `905b41d0`, which adds driver-mass and peak-rating corrections. A driver
given Mmd (not Mms) gets its Cms and Rms from datasheet Fs and Qms with the
free-air mass Mmd plus the air load, so Mmd and the equivalent Mms describe the
same driver; library (Mms) drivers and drivers stating Cms and Rms are unchanged
in WG's coupled solve. The Mms to Mmd rule with its 50% refusal has one owner,
`driver.moving_mass_without_air_load`, which `driver_coupling._effective_mmd`
(WG's mass preflight) now delegates to.

`6dfc0208` keeps only what WG uses: the driver record and its mass rules (now
`hornlab_sim.methods.driver`), `driver_coupling`, `radiation_impedance` and
`lem_to_bem`. The box simulators, transfer-matrix, Helmholtz, port, acoustic-FEM
and Hornresp tools, their console scripts and the `fem` extra are removed; WG
called none of them. `bandpass` remains for one release as a re-export of
`driver`; WG imports `driver` directly (9 Nov), so the alias can go at the next
sim release. No number changes.

## Metal stream ownership and field geometry

Metal-BEM pin `722ed50607b66b06c493e570238f5e29eaa73725` adds stream-owned execution directories, bounded
process-group cleanup after EPERM, complete-image trace replay and immutable
field-geometry reuse. Its source tree equals the qualified aggregation/gaps
prefix `d246bc1d33a0510e273b174a94e3344586a5e9bf`. Persistent-helper work is
excluded after Windows fixture-contract failures. BM multi-source refusal occurs
before setup. Experimental BM ground remains opt-in and defaults off; BEAT
qualification is still required before enabling it.

## Send-to-CAD package pin

WGLink `440a57402cebe6334b653d8e23b4d97f9d69ac88` reads bundle format 1.2 (no STEP), names a too-new model with the update remedy, and keeps sharp corner rays when it thins a grid to Fusion's 64-point ring. Add-in 0.3.4 at `b67b7d2` also reads 1.2 bundles. `b67b7d2` supplied the retry/discovery, Solid-tab dispatch and retained-receipt lifetime fixes. Its shared protocol is vendored from the exact committed bytes. The canonical fixture changes only its intentional pinned-file provenance hash; serializer cases are unchanged. The paired endpoint oracle retains its original WG capture, original add-in capture identity and every fixture digest while qualifying the new package. Open-in-Fusion and CADLink P2 consumer branches remain held.

The vendored shared protocol was later refreshed from WGLink `986f177b8153eb3b15fdc73ea1c9a9b47abff6a4`
(SHA-256 `4849eb302874d67daa989c30f9f103bb8d3feb3d21941d4cf6c979fc68d83857`), so WG's ingress
counts an included body from a stale external link as degraded, as the add-in writer does. The
package pin above is unchanged.

WGLink `450acc9010ca894bea906c857144471734fa3e83` (add-in 0.3.4) then became the package pin. It is
the 23 Nov WG Link round rebased onto `986f177`: the add-in is command-driven only (automatic
coordination and WG-initiated return requests are retired; an old settings file that turns them on
is ignored and logged once), the head-less audit, relink and `set_link_name` calls are retired,
Update shows its identity refusals to the user, Send surveys Fusion once, and the add-in speed fixes
land. WG's side of the round (Pull retired from WG, server and frontend cleanup) lands with this pin.
The vendored shared protocol now names the same commit; its bytes and SHA-256 are unchanged from
`986f177`, as are the shared fixtures. The paired endpoint oracle keeps its WG capture, add-in
capture identity and fixture digests.

WGLink `bc13639afe8c671ed091bdb42a5f9642b2a6b6ba` (add-in 0.3.4) then became the package pin, with mesher `8952c63` (bundle
format 1.3). A new Insert builds the horn with its throat centre at the wrapper component's
origin, uses the component's origin planes and Z axis as the throat plane and horn axis, and
adds only the hidden baffle and back planes (or a freestanding mouth plane). A link inserted
from an earlier bundle keeps its offset, throat station and datums: Update lifts a 1.3 bundle
to them. An earlier add-in refuses a 1.3 bundle with the update-the-add-in remedy. The vendored
shared protocol names the same commit; its bytes and SHA-256 are unchanged from `986f177`, as are
the shared fixtures. The paired endpoint oracle keeps its WG capture, add-in capture identity and
fixture digests.

WGLink `5125f05bf4e96ac3395d4336f926d658caae5728` (add-in 0.3.4) then became the package pin. When
WG's point grid mirrors about x = 0 and/or y = 0, Insert and Update now choose the Fusion ring fit
points in one quadrant (or half) and mirror them, still exactly the link's point count and through
every sharp corner, so the lofted body is as symmetric as the design (stage 5 of the unified
symmetry work). When only one plane can keep the count, x = 0 is kept. An Update of an existing
link keeps its point count; its surfaces move by a few tenths of a millimetre toward the symmetric
fit (accepted by Magnus, 26 Nov). Ring near-repeats are measured against the ring's own spacing. A
grid that does not mirror gets the same fit points as before. The vendored shared protocol names the
same commit; its bytes and SHA-256 are unchanged from `986f177`, as are the shared fixtures. The
paired endpoint oracle keeps its WG capture, add-in capture identity and fixture digests.

WGLink `21adad6eccef2899bc0db3014ec2aabc1fb18739` (add-in 0.3.4) then became the package pin. Insert's throat tag check and
Send's throat-source match judge a face that reads within 15 % of the throat disc by its area at High
accuracy (`Design.areaProperties`) instead of `face.area`, Fusion's low-accuracy reading, whose
error grows with the body. Measured in live Fusion on a 1.2 m R-OSSE horn, the exact 36.79 mm throat
disc read 1046.99 mm^2 from `face.area` against 1063.31 (1.5 % short, past the 1 % gate), so every
Insert of that design was refused; at High accuracy it read 1063.30 and the Send applied. Other faces
keep `face.area`. The vendored shared protocol names the same commit; its bytes and SHA-256 are
unchanged from `986f177`, as are the shared fixtures. The paired endpoint oracle keeps its WG
capture, add-in capture identity and fixture digests.

WGLink `3a672af96faaefff0525ed2cd8720db9252b5e86` (add-in 0.3.4) then became the package pin.
An unsaved Fusion document is now named by `Document.creationId`: Fusion gives every unsaved
document's root component the same token, so unsaved documents shared their unsent solve settings and
request history. Settings and history kept under the old name are no longer matched to a document.
Two open Fusion sessions keep each other's unsent settings, and a damaged settings file is set aside
once. Settings that differ only in number type no longer count as proof that a Solve was sent. An
export that fails while reserving its name frees that name. Send recognizes a rebuilt split throat
only when its visible faces cover the hidden painted face. Seven checks in live Fusion 2705.1.30 on
Windows passed for the unsaved documents; the first save of a new document was not measured there.
The vendored shared protocol names the same commit; its bytes and SHA-256 are unchanged from
`986f177`, as are the shared fixtures. The paired endpoint oracle keeps its WG capture, add-in
capture identity and fixture digests.
