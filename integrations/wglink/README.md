# WGLink packaging contract

Waveguide Generator's Windows setup offers WGLink as an explicit Fusion 360
integration task. The release build fetches the exact reviewed Git commit in
[`source.json`](source.json), verifies that Git resolved that commit, and puts
a deterministic source package inside the verified application layer. Setup
installs from that verified package without Git or network access and uses WG's
existing pinned Python, NumPy, SciPy, and hornlab-waveguide-mesher environment.
An interactive install preselects the task only when Fusion's AddIns directory
already exists; a silent install must opt in with `/TASKS="wglink"`.

The package contains the complete `fusion-addins/WGLink` source tree, its
resampler, the upstream AGPL-3.0-or-later `LICENSE`, and `provenance.json` with
the upstream repository, full commit, WGLink version, WG version, and SHA-256
of every member. `scripts/install_wglink.py` rechecks that inventory before any
Fusion registration is changed. Setup preserves an unmanaged copy, a
developer-marked copy or a symlink. The source-checkout installer can explicitly
replace an external copy with `--replace-wglink`.

Packaged WG's healthy-startup check is a separate path:
[`server/cadlink/fusion/addin_update.py`](../../server/cadlink/fusion/addin_update.py) installs
an absent copy where Fusion is installed, updates the copy owned by that WG
installation, and replaces an unmanaged hand-copied add-in. It uses the exact
revision in the verified bundled package, offline. It preserves developer-marked
copies, symlinks and copies owned by another WG installation. Activation waits
until Fusion is closed; WG reports the pending change and can finish it when
Fusion closes while WG is running, or at WG's next start. A displaced managed
copy is retained in WG's data folder for rollback; an unmanaged copy is not.
WG reads Fusion's registration list to report duplicate registrations, another
registered location or a missing Run on Startup setting, but does not edit it.
Windows Setup reports its install outcome and writes it to the setup log.
See the [CAD Link guide](../../docs/CAD-LINK-GUIDE.md) for the user workflow.

WGLink can cold-start a never-opened WG install by falling back from a missing or
invalid capabilities launcher to the managed add-in's `wglink_install.json`
`waveguideGeneratorRoot`. Moved or uninstalled bundles and checkout/developer
installs require starting WG manually when no valid launcher is available. Fusion
must inherit any non-default `WG2_DATA_DIR`; a fresh overridden data folder also
needs a root selected in WG before Send or Solve can use CAD exchange. See
[installed launcher details](../../docs/INSTALL.md) for recovery and platform behavior.

To review and advance the pin:

1. Land and test the compatible change in [`wglink`](https://github.com/m3gnus/wglink).
2. Update the full commit and manifest `addinVersion` in `source.json`. Update
   `server/contracts/wglink_protocol.source.json` to the same repository and commit,
   and verify its SHA-256 against the upstream protocol file. If its bytes changed,
   review compatibility and copy it byte-for-byte to `server/contracts/wglink_protocol.py`.
   Update the endpoint oracle's `PROVENANCE.json` `addin_commit` to the package pin.
   Keep `wg_commit` at the WG baseline that generated those fixtures; regenerate
   with `server/tests/tools/generate_cadlink_endpoint_oracle.py --regenerate` only
   when the endpoint contract changes, updating the packaged-pair baseline assertion
   too. Verify shared fixtures against upstream and re-copy changed files with an
   updated `MANIFEST.sha256`.
3. Build from a checkout at that exact commit:

   ```sh
   python3 scripts/build_wglink_package.py \
     --source-root ../wglink \
     --output /tmp/wglink.zip
   ```

4. Run `server/tests/test_wglink_package.py`, `test_wglink_packaged_pair.py`,
   `test_wglink_shared_protocol.py` and the upstream WGLink tests. The WG pair tests
   accept `WGLINK_SOURCE_GIT="$(pwd)/../wglink"` for an offline Git source and fetch the pinned
   commit into a temporary checkout.
5. Rehearse the platform path with `--wglink-archive /tmp/wglink.zip`.

For WGLink development, keep using the upstream symlink installer. The WG
platform installer detects that registration and leaves it alone; alternatively
pass `--skip-wglink`.

The pinned source includes Fusion event receipt acknowledgement for builds that
return false from `fireCustomEvent` after delivery. Undelivered startup work is
cancelled within the existing startup envelope; the shared protocol is unchanged.

The pinned source follows immutable WG export bundles: Fusion updates resolve the
latest export through its locator and check the handoff's export id. Add-ins without
the `immutableBundles` capability keep automatic Send; WG asks them to update for a
manual Update.

The pinned source picks up explicit Send to CAD requests with coordination off,
reports correlated outcomes, and creates a separate Design for a new Insert.
Unconfirmed solve-setting edits survive refusal/retry until WG reports the saved
setup. The add-in uses its existing atomic writer for that optional pending-edit
record; history written by an add-in before the ae201fe revision is not migrated into pending
edits. Real Fusion acceptance of a pinned revision remains separate from
source/package qualification.

The pinned source shows a WG-inserted horn’s linked throat in the default HF row
of Sources & Mesh, while preserving user-picked sources and linked read-only faces.

WGLink 0.3.4 names affected bodies and their corrective actions in scope
refusals before Send or Solve.

The pinned source reads WGLink bundle format 1.2, which WG writes without
`waveguide.step` (Fusion always lofted `point-grid.json`), names a model from a
newer WG with the update-the-add-in remedy, and keeps sharp corner rays when it
thins a grid to Fusion's 64-point ring (Insert and Update pick the same rays).

The pinned source is command-driven only: WG no longer asks Fusion for a return, and the
add-in ignores (and logs once) an old setting that turned on automatic coordination.

The pinned source reads WGLink bundle format 1.3, whose throat centre is the link origin: a new
Insert has its throat at the component (and, unmoved, the document) origin with only hidden
baffle/back or mouth planes, and a link inserted from an earlier bundle keeps its offset and
throat station on Update.

The pinned source fits a mirror-symmetric grid's rings through mirrored fit points (one quadrant
or half, mirrored; same point count, every corner kept), so the Fusion body keeps the design's
symmetry on Insert and Update.

The pinned source judges the throat disc at High accuracy rather than by Fusion's low-accuracy
`face.area`, so Insert no longer refuses a large horn's correct body for a throat face that reads
a percent or two short.

The pinned source names an unsaved Fusion document by Fusion's creation ID, so unsaved documents no
longer share unsent solve settings and request history, and it keeps the unsent settings of every
open Fusion session. It recognizes a rebuilt split throat only when the visible faces cover the
hidden painted face.

The current pin is the full commit in [`source.json`](source.json); its `note`
says what that revision adds. The vendored shared protocol has its own source
commit and SHA-256 in
[`server/contracts/wglink_protocol.source.json`](../../server/contracts/wglink_protocol.source.json),
which may be later than the package pin when WG needs a protocol fix first.
[`docs/DEPENDENCY-COMPATIBILITY.md`](../../docs/DEPENDENCY-COMPATIBILITY.md)
records each pin move, each protocol refresh and what stayed held.
