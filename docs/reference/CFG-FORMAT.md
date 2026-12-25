# Waveguide Generator text configuration format

Status: canonical file-format contract, verified against `server/design/` on
2026-11-01.

The conventional suffix is `.cfg` or `.txt`. Legacy `.mwg` files use the same
ATH-style grammar and remain readable.

## Dialects and lexical grammar

Files are Unicode text with LF or CRLF line endings. Content is classified as the
Waveguide Generator dialect when it contains a case-insensitive `; Parameter config`
or `; MWG config` comment; classification does not depend on the suffix. Canonical
output starts with:

```cfg
; Parameter config
; Waveguide Generator design-format: 2
; Waveguide Generator geometry-interpretation: native-v1
```

The geometry interpretation is persisted independently of the lexical dialect.
Imported omitted `Morph.CornerRadius` uses ATH's 35 mm authored default when a
morph target is supplied. Translation applies the same profile scale as an
explicit corner dimension. Current v2 to v4 imports send authored profile, morph,
and guiding-curve dimensions plus `scale` to the mesher, which scales the
finished geometry. Implicit rectangular morph extents are derived and rounded
before Scale is applied. Native omitted corners retain their native default.
Native authored documents use `native-v1`; external ATH imports without a stamp
use the bounded `ath-2026-09a-v4` interpretation. Saved `ath-2026-08c-v1`,
`ath-2026-09a-v2` and `ath-2026-09a-v3` designs retain their earlier geometry
and defaults.
Rewritten imports retain their stamp even though the canonical writer uses the
Parameter config heading.
Historical Parameter/MWG configs without a stamp retain native behavior.
Unknown interpretation stamps ask the user to update WG; conflicting stamps are
rejected. V3 adds positive constant `Scale.Z` (an absolute axial override of
global `Scale`), top-level R-OSSE `Rot`, authored `Mesh.ThroatExtSegments` and
the corrected R-OSSE station map. A `Mesh` block member overrides the dotted
throat-extension count. R-OSSE block `Rot` stays ignored; only top-level `Rot`
applies. `Scale.Z` has no supported block form. New controls never upgrade a
saved v1/v2 stamp. V4 inherits v3 and builds ATH's rectangle morph on an R-OSSE
whose depth varies slightly around the mouth; where ATH builds none, or a match
has not been shown, the import is refused with the reason. Saved v2/v3 designs
keep WG's own morph. WG's v4 consumer must land with a
v4-capable mesher pin.

The same provenance is retained as the optional `text_import_version` JSON
field and passed to the mesher as `_textImportVersion`. Copying, editing,
saving/reopening, preview, solve mesh, and STEP export must retain it. Native
documents omit the JSON field, so their existing default serialization and
geometry identity stay unchanged. The stamp is metadata, not an editor control.

Current imports also retain `ath_axial_sampling_rule`, `ath_nac_present`, and
optional integer `ath_nac` in JSON. The mesher dictionary receives
`_athAxialSamplingRule` and `_athNacPresent` alongside `_textImportVersion`.
The rule is `ath-v2025-06` for an ATH echo of V2025-06 or older, and
`ath-v2025-12+` otherwise. It selects the axial station map and corner budget.
With the current rule, integer `NAC` presence suppresses the angular corner
addition; its value does not change the point grid. These controls never
upgrade a saved v1 design. Canonical CFGs persist the rule and presence as
`_athAxialSamplingRule` and `_athNacPresent`, and emit `NAC` when its value is
known. WG reads the underscore keys as metadata; the mesher CLI treats them as
disabled items. CLI-portable metadata would require mesher parser support for
these keys (including validation and precedence over echo/NAC), or a coordinated
writer contract using an ATH version echo and integer NAC. An echo cannot
encode arbitrary explicit overrides unless its precedence is also defined.

Fresh v2 imports default to infinite baffle when no simulation type or enclosure
members are stated. Imported polar blocks default to mouth origin for a baffle
and throat origin otherwise; `WG.Solve.ObservationOrigin` overrides this.
Scale changes profile dimensions while wall thickness, throat, mouth, and
rear mesh resolutions, and `Mesh.MaxEdge` remain in millimetres. Placement
(`Mesh.VerticalOffset`) and `Source.Radius` retain their authored values at the
mesher boundary. Native and saved v1 designs keep
their previous scaling and origin defaults. Fresh imports are checked with the
mesher's profile parser and geometry parameter builder; a populated OSSE block
must provide its own length, even when a flat `Length` is present. WG parks its
nongeometry metadata and already validated no-op controls for this check.

V2 supports `Mesh.Roundover = { Radius; Segments }` (Segments default 5),
`Mesh.RearShape = 3`, `Mesh.RearShape.FrontOffset` (default 40 mm; negative
values place the front ahead of the mouth and require no lip), and
`Mesh.RearShape.Step` (default 25 mm). These are import-only controls retained
through preview, solve, and save. Profile/slice CSV exports keep the lip rows
and remove rear-body controls for their bore-only geometry. FREEFORM conversion
removes these controls and reports that change. STEP and CAD Link exports
refuse these imports by name because their patches have no faithful STEP
transport yet.

Lip and Opus compositions support global `Scale`, throat extension length/angle,
top-level `Rot`, `Mesh.VerticalOffset` and `Source.Shape=2`; v3 also supports
constant positive `Scale.Z`. The mesher owns their measured ATH construction
order. Lip radius, wall and Opus rear dimensions remain unscaled. Negative
FrontOffset with a lip and R-OSSE lips remain refused because the measured ATH
constructions cross or fold back.

The bounded import policy uses a tapered OSSE slot at the throat angle, counted
inside `Length`, and derives circular morph radius from the largest raw mouth
radius while ignoring explicit circle width/height. Native cylindrical slots,
explicit circle sizing, and literal no-shrink dimension floors are preserved.
Imported slots with an active guiding curve, and imported rectangular no-shrink
requests with smaller target dimensions, receive named unsupported-construction
diagnostics. Use explicit `Morph.AllowShrinkage=1` for the requested smaller
rectangle or author a native design for the dimension-floor behavior. This is
not a claim of full ATH feature or topology parity.

```text
document       = { blank | comment | assignment | block } ;
assignment     = whitespace, name, whitespace, "=", raw-value,
                 [ inline-comment ], EOL ;
block          = whitespace, name, whitespace, "=", whitespace, "{", EOL,
                 { blank | comment | assignment | raw-row },
                 whitespace, "}", [ inline-comment ], EOL ;
inline-comment = whitespace, ";", text ;
```

An assignment splits on its first `=`. Blocks do not nest. Unknown top-level
assignments and blocks retain their spelling, order, raw rows, and comments. Historical
multiline `function anonymous(` expressions are consumed through their balanced closing
brace so their internal lines cannot become false keys.

## Expressions and families

Every numeric schema value is represented internally as an `Expr` with a finite scalar
`value` when one can be resolved and the original `raw` spelling. Serialization prefers
the raw spelling. Parsing never executes arbitrary code; angular expressions involving
ATH's `p` variable remain raw expressions without an invented scalar value.

ATH-dialect expressions use the mesher's scalar C99 function set, including
`sf`, `exp`, natural `log`, and explicit base-10 `log10`; `frexp` and `modf`
are refused because they return two values. Native WG expressions preserve the
documented base-10 `log` and natural `ln` meanings. Their raw spelling survives
save/reopen; execution uses unambiguous `log10` and `log` names. The native
rewrite applies only to expression fields, never filenames or passthrough text,
and legacy axis migration evaluates expressions in the document's dialect.
Native OSSE feature body expressions default to ATH semantics. Turning the last
feature off preserves that explicit dialect on the shared `L`, `r0`, `a`, `a0`
and `k` expressions; unstamped legacy expressions still use WG's old meanings.

The root design is discriminated as `OSSE`, `R-OSSE`, `ICW`, `FREEFORM`, or a [bounded native family](native-formulas.md). Common
sections cover scale, throat, morphing, mesh/sizing, sampling, enclosure, source,
frequency, and simulation options. `MORPH`, `Mesh`, `Source`, and `Simulation` blocks
are accepted alongside their flat dotted spellings.

## Sweep defaults

New editor designs use `Simulation.F1 = 50`, `Simulation.F2 = 16000`, and
`Simulation.NumFrequencies = 32`. ATH's `ABEC.f1`, `ABEC.f2`, and
`ABEC.NumFrequencies` aliases retain stated values. An omitted F1 uses 50 Hz
in both the editor and headless solve; no migration is applied for this default.
The editor fills omitted end/count fields with 16 kHz/32, while headless
requests retain their 20 kHz/24 fallback. Frequency sweep can override the range,
count, or supply an explicit frequency list.

## Directivity / ATH polar blocks

Portable directivity settings use the same blocks as v1 and ATH:

```cfg
ABEC.Polars:SPL_H = {
MapAngleRange = 0,180,37
NormAngle = 5
Distance = 2
}
ABEC.Polars:SPL_V = {
MapAngleRange = 0,180,37
NormAngle = 5
Distance = 2
Inclination = 90
}
ABEC.Polars:SPL_D = {
MapAngleRange = 0,180,37
NormAngle = 5
Distance = 2
Inclination = 45
}
```

`MapAngleRange` is `startDeg,endDeg,sampleCount`. A block without `Inclination`
is horizontal; inclinations equivalent to 90 degrees are vertical; every other
inclination is diagonal. Enabled planes are represented by which blocks exist.
Downloading a design copy or exporting a run replaces only the managed
`ABEC.Polars:*` blocks while retaining `Report` and unrelated ATH passthrough blocks.

Opening a file applies **only the settings that file actually states**. A config
with no `ABEC.Polars:*` blocks — every ATH file, and every WG design serialized before
these blocks were written — leaves the current directivity settings alone. It
must not be read as a request for the defaults: doing so silently reset
measurement distance, angular step, normalization, planes, and origin, and then
overwrote the stored copy on the way out.

## WG.Solve: settings ATH has no field for

ATH has no portable fields for the rest of what a solve depends on, so those go
in WG's own block rather than as invented ATH keys. ATH ignores blocks it does
not recognise and WG's importer preserves unknown blocks verbatim, so a file
stays readable by both tools:

```cfg
WG.Solve = {
Symmetry = auto
MeshValidation = strict
Verbose = 0
SweepPoints = list
SweepSpacing = log
ObservationOrigin = throat
SphericalSampling = 1
Frequencies = 500, 1000, 2500, 8000
}
```

| Key | Values | Notes |
| --- | --- | --- |
| `Symmetry` | `auto`, `full`, `half_xz`, `half_yz`, `quarter` | The solved full-3D domain. |
| `MeshValidation` | `warn`, `strict`, `off` | |
| `Verbose` | `0`, `1` | |
| `SweepPoints` | `range`, `list` | |
| `SweepSpacing` | `log`, `linear` | Applies to `range` only. |
| `ObservationOrigin` | `mouth`, `throat` | |
| `SphericalSampling` | `0`, `1` | Retains the full balloon grid. |
| `Frequencies` | ascending Hz, comma-separated | Written only in `list` mode, and only when the list parses. |

The same rule applies on read: a key the file omits leaves that setting as it
is, and a value that cannot be read as written is dropped rather than guessed
at. `SweepPoints = list` is honoured only alongside a `Frequencies` list that
parses, so a hand-edited file cannot leave WG in a mode that refuses to solve.

### ATH settings a new import drops or reads differently

A new ATH import names, under `ignoredSettings`, every setting that WG does not
use (ATH's own exports, report, driver model and solver options) and every one
that gives another horn, source, mesh, sweep or polar map than in ATH. The rules
and the ATH behaviour behind them are in `server/design/ath_import_notes.py`. The
notes change nothing in the design, and saved WG files get none. The interface
lists them behind a count when there are more than two explanations.

### Keys WG accepts and discards

Two settings are deliberately not portable, because they describe the machine
rather than the design: which backend runs the solve, and which formulation it
uses. A `.cfg` moves between machines, and `Engine = metal` means nothing on a
host with no Metal device, so honouring a stored name would make one design file
behave differently — or fail — depending on where it was opened.

| Key | Status |
| --- | --- |
| `WG.Solve.Engine` | Accepted for backward compatibility, never honoured, and named in the open report. Removed from any file WG writes. |
| `WG.Solve.SolverMode` | The same. |
| `Simulation.SolverMode` | The legacy top-level spelling, including `circsym`, is accepted and ignored. It is dropped at import and named in the open report. |

**Stating one cannot be mistaken for setting one.** All three report themselves.
`Simulation.SolverMode` is dropped at import and reported as a migration — see
[SYMMETRY-CONTRACT.md](SYMMETRY-CONTRACT.md). The two `WG.Solve` keys are not
migrated, because they are not touched at import at all; they are reported
separately, under `ignoredSettings`, with a sentence naming the key, the value
the file gave, and where to choose the setting instead:

> `WG.Solve.Engine` states `'metal'`. Which backend runs a solve depends on the
> host, so the solve ignores it. Choose the engine in Solve options.

The current parametric panel calls this destination **Simulation → Solver**;
the quoted note retains the server's wording.

That note reaches the interface's open report, `POST /api/design/open`,
`POST /api/design/import-report`, and `wg validate` in both its JSON and text
output. The field is additive and always present, empty when a file states
neither key.

Neither `WG.Solve` key is validated: an unreadable or misspelled name is not a
parse error, because rejecting a value that is about to be discarded would
punish old files while changing nothing about the solve. The value is repeated
back as written, whatever it says.

Opening a file is not editing it, so an untouched open and save returns the
author's own bytes, these keys included — the report is what tells the user, not
a rewrite. They are removed the first time WG rewrites the design.

Exporting a config from a finished run writes that run's own recorded solve
options, never the settings currently on screen.

## Retired table input

Old JSON designs naming `LOOKUP`, including `WG.NativeDesign` payloads in `.mwg`
files, remain readable input. The importer immediately converts them through the
same S4 conversion owner into `FREEFORM` (Custom profile); the retired family is
absent from the runtime schema, editor and catalog.

The table is a sequence of finite `[z_mm, r_mm]` pairs with strictly increasing z.
Collinear intermediate rows merge losslessly; remaining bends keep straight,
pinned corner spans. If 64 anchors or the mesher's 1 mm interior-corner spacing
requires fitting, the import reports the maximum authored-curve error against
the original linear interpolation, including a best-fit explanation when 0.01 mm
cannot be achieved. The separate generated-grid report is sampled, not an OCC
surface-distance certificate.

The conversion explicitly preserves the resolved source-cap shape and freezes
the original snapped morph start and implicit mouth dimensions. Other geometry
rule changes are named in the first-open notice. An axial origin offset is
reported as a placement change. Unrelated design settings survive the import.

File Open, project Open, autosave restore, stored-run editing and server payload
validation share this import path. Opening does not rewrite the file. Saving or
exporting the editable design writes normal `Freeform.*` keys in `.cfg`, including
when the requested old filename ended in `.mwg` or `.json`. Stored run artifacts
and original snapshot bytes are retained; regenerating geometry uses the import.
History listing and WebSocket snapshots preserve the historical design and its
result identity without fitting geometry. Conversion runs only when that design
is opened for editing or rebuilt. Its measured import notice appears in the
app-level design status area, independent of parameter tabs, filters and sections.

Explicit conversion of a generated wall that rolls back in z keeps each meridian
through its maximum z. The report names **Rolled-back lip removed**, with the
removed part's axial length and radial extent in physical mm and its maximum
sampled distance to the converted mouth at the same azimuth. This always yields
**approximate**. The 0.5 mm conversion limit applies to the kept wall, kept mouth
and kept axial extent; the removed lip is measured separately. The fitted mouth
angle uses the kept end slope. Changes to resolved enclosure/baffle placement or
outer/rear construction are reported, including construction that cannot be
generated. Other conversion refusals remain in force.

## FREEFORM: disk representation versus typed model

The text format remains compatible with the physical-axis form:

```cfg
Freeform.Length = 120
Freeform.ThroatRadius = 12.7
Freeform.ThroatAngle = 15.5
Freeform.InflectionPolicy = warn
Freeform.H = {
MouthRadius = 140
MouthAngle = 60
}
Freeform.H.Points = {
40 35
80 80 50
}
Freeform.CrossSections = {
0 ellipse
0.5 superellipse 4
1 rounded_rectangle 10
}
```

`Freeform.V` and `.V.Points` have the same form. Point rows are interior anchors in
`z_mm r_mm [angleDeg]`; throat and mouth endpoints are implicit. Cross-section rows are
`t shape [exponent|cornerRadiusMm]`, where `t` is in `[0,1]` and shape is `circle`, `ellipse`,
`superellipse`, or `rounded_rectangle`. Circle is an alias for the local H/V
ellipse; unequal local radii still produce an ellipse. Circle takes no exponent
or corner radius.

After parsing/migration, the typed API stores both complete meridians as
`{t, r, angle_deg?}` with a shared top-level length. Each profile begins at `t=0`, ends
at `t=1`, and is strictly increasing. The first cross-section is `0 circle` or `0 ellipse`; the last
is at `t=1`. Circle is accepted at any station and retains its spelling.

FREEFORM is a Waveguide Generator extension; ATH does not understand these keys.
Custom profiles additionally accept interior point rows:

```text
z r [a=<deg>] [aout=<deg>] [corner] [hin=<dz>,<dr>] [hout=<dz>,<dr>]
```

The positional `z r angleDeg` spelling is still accepted and is retained by the
canonical writer for smooth points without handles. `z r corner` needs no angle.
`aout` is legal only at an interior corner. Handles are finite numeric millimetre
vectors relative to the anchor, never expressions. `hin` is forbidden at the
throat, `hout` at the mouth. Smooth-handle collinearity and curve feasibility are
validated by the mesher; curve API failures preserve its plane, span and z message.

These WG-only keys are accepted either inside `Freeform.H` / `Freeform.V` or with
fully qualified names (for example `Freeform.H.ThroatJoin`):

| Profile key | Meaning |
| --- | --- |
| `ThroatJoin`, `MouthJoin` | `smooth` (default) or `corner` at the endpoint. The writer emits only `corner`. |
| `ThroatHandle`, `MouthHandle` | `dz,dr`; the throat's outgoing and mouth's incoming handle. |
| `ThroatPointAngle`, `MouthPointAngle` | Optional angle on the endpoint point itself. It overrides the profile's `ThroatAngle` / `MouthAngle`, including at a corner. |
| `ThroatRadius` (V) | Retained V throat radius when shared mode makes V inactive and its throat differs from H. |

`Freeform.Shared = 1|0` selects shared or separate profiles. Absent means separate,
so existing documents keep their geometry. Shared mode retains the complete V
profile but sends H for both mesher profiles. The writer adds
`Freeform.V.Inactive = 1` in shared mode; this marker also implies shared mode when
`Freeform.Shared` is absent. An explicit `Shared = 0` conflicts with that marker.
A stored inactive V may have a different throat radius. Endpoint point angles and
V's optional throat radius keep text saves lossless for these previously
unrepresentable states. No new keys are written for legacy smooth profiles.
The design format version and ATH import/export conventions are unchanged.

### Mesh-free custom profile APIs

All three JSON routes use intrinsic design millimetres, independent of `scale`.
Every response, including an error, echoes the supplied string `content_key`.
Malformed requests without a string key return `content_key: null`.

| POST route | Request | Response fields besides `content_key` |
| --- | --- | --- |
| `/api/design/freeform/curves` | `{design, content_key}` | `H`, `V`, `warnings`, from the mesher's curve query. Anchors include both `z` and `t = z / length`; spans include resolved Bézier controls. |
| `/api/design/freeform/insert` | `{design, plane: "H"\|"V", z_mm, mode: "exact"\|"refit", content_key}` | `design` and `deviation`. Mode defaults to `exact`. Shared profiles always insert into H and keep stored V. |
| `/api/design/freeform/compare` | `{before, after, content_key}` | `H`, `V`, each containing a deviation summary. |

Exact insertion delegates to the mesher with the build's effective default throat
angle (15.5° when absent) and retains the entire resolved cubic curve. Refit adds a
plain smooth anchor at the production evaluator's radius and releases every
explicit handle in the edited plane before resolving the profile. Both refuse
endpoints, existing anchors, and more than 64 points.

Each deviation summary contains separate curve and production-evaluator radial
deviations and their axial locations, extent and overlap metadata, the sampling
method and sample count. The mesher owns the sampled comparison; its estimates
are not certified maxima. Unequal extents are compared over their overlap, which
is labelled explicitly. The returned summary omits the sampling grid. Evaluator
deviation describes the unscaled meridian before morphing, not a comparison of
the complete wall, mouth outline or source cap. None of these routes builds a mesh.
Validation failures return 422 with `detail` containing the mesher's message or
request-validation errors. Retired table inputs are converted before runtime
validation.

The reader accepts retired tangent scales, per-anchor strength and overshoot policy
only long enough to migrate old files. The canonical writer never emits those
removed controls: tangent speed is solved automatically. Circle stations remain valid
and survive canonical writing.

## Ordered migrations

Migrations run before validation and are independently reported:

1. `001_corner_ratio_to_corner_grid` converts legacy fractional FREEFORM corner ratios
   to absolute millimetres using the local H/V radii.
2. `002_inflection_allow_to_warn` renames the retired `allow` alias.
3. `003_js_undefined_lines_dropped` removes `undefined`, `NaN`, and `null` assignments
   only at known numeric-schema paths so ordinary unknown text is preserved.
4. `004_freeform_solved_tangent_contract` removes tangent scales, per-anchor strength,
   and overshoot policy. Circle stations are preserved.
5. `005_freeform_normalized_axis` converts legacy absolute-z anchors to the shared
   normalized `t` axis and moves physical length to the top-level design.

A migration is reported as applied only when its `applies_if` predicate matches, and
those predicates recognise the payloads their transform can rewrite **completely** —
not merely payloads that look legacy. `005_freeform_normalized_axis` is the clearest
case: it applies only when a full normalisation plan can be built, so a file carrying
partial or unresolvable absolute-z anchors is left alone and is not reported as
migrated. A migration note therefore means "this file was rewritten", never "this file
resembled an old one".

The migrations are defined in `server/design/migrate.py` and frozen by
`server/tests/test_migrate.py`, `test_textcfg.py`, and `test_preview_ws_translate.py`.

## Adding keys without a format bump

`design-format` is **2** and adding a schema key does not change it. Unknown top-level
assignments and blocks round-trip unchanged, so a file written by a newer build stays
readable by an older one: the older reader preserves the key it does not understand
rather than dropping or rejecting it. The version is reserved for changes that alter
how existing text is *interpreted* — a renamed key, a changed unit, a new default that
silently shifts geometry — because only those can make an old reader wrong rather than
merely incomplete.

`Morph.Exponent` is the current example. It is a normal schema key
(`server/design/textcfg.py`, read and written like any other), the mesher maps it to
`morphExponent`, and `design-format` stayed at 2.

Not everything the application sends to a solve belongs in this file. The passive
cardioid's fields — rear volume, port length and area, port-area provenance, foam
resistance, coupled-output flag — are **job** fields on the imported-geometry wire
model (`server/solve_request.py`), not design fields. They are absent from the schema and
from this format by design: they describe one solve request against imported CAD, not
the portable parametric design, and a `.cfg` that carried them would imply a
reproducibility it cannot offer.

## CAD identity block

CAD-linked export snapshots may carry exactly this schema-1 block:

```cfg
CadLink = {
DesignId = wgd_<26-character ULID>
LineageId = wgl_<26-character ULID>
EditVersion = 1
SavedAt = 2026-08-13T12:00:00Z
SavedDesignHash = sha256:<16 lowercase hex digits>
Schema = 1
}
```

It is CAD-linked commit identity only. Export history, bundle paths, and per-machine
CAD state belong in the server-side CAD-link registry, not in the portable design
file. The **Export → Design file** action intentionally serializes without this
block and does not create or advance registry state.

## Serialization

Canonical output uses the stable original-writer order, followed by preserved unknown
keys and blocks. Numeric booleans use `1`/`0`; enclosure/resolution lists use comma
separation. A pristine parsed file may be returned byte-for-byte so comments and raw
expressions survive; once edited or normalized into canonical output, parsing the
serialized result must retain the same validated API meaning.

## Cross-section and enclosure geometry controls

WG stores additional geometry controls in a `WG.Geometry` block in stamped
WG design files, including rewritten ATH imports. The block has exactly one
JSON `Payload`, supporting `cross_section`, `depth_margin_mm`, and native-only
`icw` advanced inputs:

Plain OSSE files can also carry `osse_expression_dialects`, a mapping from shared
body field names (`L`, `r0`, `a`, `a0`, `k`) to `ath` or `wg-v1`. WG writes this
when a native feature expression with natural `log` returns to plain OSSE. It
retains the raw formula text while preserving its numerical interpretation.

ATH ignores `WG.Geometry`. Opening a saved WG `.cfg` in ATH therefore uses
the default circular base section and default rear clearance, even when WG
previews a non-default section or clearance.

```cfg
WG.Geometry = {
Payload = {"cross_section":{"exponent":4,"aspect_ratio":1.5},"depth_margin_mm":7}
}
```

The dimensionless exponent and aspect ratio are positive finite scalars,
defaulting to 2 and 1. They shape the base section before morphing in OSSE,
R-OSSE and ICW. Active guiding curves require the defaults. FREEFORM station
outlines own their shape; FREEFORM and native formulas refuse non-default
legacy cross-section controls. The nonnegative enclosure margin is in mm,
defaults to 1, and raises the rounded-rectangle box depth as needed to clear
the horn. Enclosure plan shapes other than the existing rounded rectangle
remain unavailable.

Front/back enclosure resolutions retain their scalar or one-to-four-value
comma-list spelling in `Mesh.Enclosure`. Values run q1 (+x,+y), q2 (-x,+y),
q3 (-x,-y), q4 (+x,-y). Short lists repeat the last entry. Each non-positive
entry uses the mouth resolution, matching the mesher. Every quadrant value
reaches preview, solve and export; unequal reflected sizes disable the
corresponding symmetry reduction.

Older expression-valued resolutions remain loadable and editable. Preview,
solve and export require one to four finite numbers and explain which
unsupported expression must be replaced.


## Advanced ICW inputs

Native WG text saves store the optional ICW keys `r_aperture`, `x_aperture`,
`x_setback`, `kappa0`, `kappa_abs_max`, `dkappa_ds_abs_max`, `theta_max_deg`,
`pin_mouth_radius`, `icw_seed`, `icw_coeffs`, and `icw_S` as a JSON object under
`WG.Geometry.Payload.icw`. This requires an ICW design under any WG stamp,
including an ATH-import stamp that survived a family switch (ATH ignores the whole
`WG.Geometry` block, so there is no conflict); it has no ATH equivalent. JSON
designs carry the keys directly in the ICW model. Absent advanced fields are omitted, preserving existing bytes and
mesher defaults. Nested seeds and coefficient lists round-trip without editors.
See [ICW advanced controls](ICW-ADVANCED-AND-FREEFORM-CIRCLE.md) for units,
bounds, input-mode precedence, and coverage/rollback target interactions.
