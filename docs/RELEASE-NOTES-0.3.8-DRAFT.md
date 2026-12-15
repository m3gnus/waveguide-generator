# 0.3.8 — unreleased draft

Draft notes for the changes in 0.3.8.
This is not a release announcement or a statement of platform qualification.

## Added

- Edit a Custom profile on a canvas: **Edit profile on canvas…** in the
  **Profile** section opens a dialog that draws the authored curve over the
  generated profile. Drag anchors with a deviation preview; each drag is one
  Undo step. The canvas replaces the read-only profile chart.
- Choosing Custom profile offers **Start blank** or **Convert current design**.
  Conversion works from any family and previews the change to the wall, mouth
  outline and source surface before you accept it, as one Undo step. Profiles
  that fold back are refused; a rolled-back lip is converted up to the fold and
  the notice says how much was removed.
- **Edit source contour…** under **Source surface** is available again. It keeps
  its **Experimental** badge. The sketch tools now include fillet, trim and
  extend, arc bending, window and crossing selection, a constraint inspector,
  dimension expressions and diameters, and a **Parameters** table of named
  values. **Fit contour to throat…** on a sketch with formulas asks whether to
  **Scale exactly** or **Resize inputs, keep formulas**.
- In **Sources and baffle…** (still **Experimental**), wire driver woofers
  together under **Wiring**, in series or parallel, with resistors, inductors
  and capacitors. Give a woofer a **Sketched profile** diaphragm, besides
  **Flat piston** and **ATH cone**, and the HF source a **Sketched** one
  instead of **Classic**.
- Choose **Metal-BEM** to solve coupled drivers on exterior models, for CAD
  imports, mesh files and Sources and baffle, on Macs where Metal-BEM is
  available. The per-channel toggle reads **Solve coupled driver**.
- The field-plane **Response** selector lists each crossover way as heard and,
  for runs with two or more drive channels, each driver unfiltered, marked
  **(raw)**. Planes refresh after a crossover change.
- Runs solved from a Fusion return can export the exact STEP they were solved
  from, as **STEP solid** in the run's export menu. If it is no longer kept,
  the menu says why and how to get it.
- ATH import now reads axial source motion (`Source.Velocity = 2`), repeated
  profile blocks, throat controls, R-OSSE truncation, and lip and Opus
  combinations the mesher can build. Ignored circular-arc keys are reported.
  Imported `Scale.Z`, `Mesh.ThroatExtSegments` and R-OSSE `Rot` can be edited
  under **Imported ATH values**, and the command palette finds those editors.
- Native OSSE features accept angle-dependent expressions.
- R-OSSE designs with a curled lip (the profile turning back) now build. Their
  outer wall follows the lip at the wall thickness.
- The driver library has about 1,300 more driver windings, from manufacturer
  catalogues, product pages and datasheets.
- **Report a problem** has a **What happened** field, and the saved report
  includes what you write there.

## Changed

- LOOKUP is no longer a family. Saved LOOKUP designs open as Custom profiles,
  with a notice giving the deviation, and save as Custom profiles. Stored run
  results are unchanged.
- WG no longer cuts imported mesh files. Choose **Full model**, or export a half
  or quarter from the meshing tool and choose **Already half** or **Already
  quarter**. Mirroring and closed-face removal remain. Earlier preparations and
  saved runs keep their meshes.
- **File → STEP** and **Send to CAD** put the throat centre at the CAD origin and
  share one geometry. The vertical offset controls are renamed **Vertical
  offset (ATH config)** and **Vertical offset (native STEP/STL)** to say what
  they still move. Fusion links made earlier keep their offset.
- **Pull from WG** is retired. Bring Fusion's model into WG with **Send to WG**
  in Fusion. The Fusion add-in no longer coordinates automatically. **Send to
  CAD** updates an outdated WGLink add-in before it starts or raises Fusion, and
  names one remedy when the add-in cannot take the send.
- Send to CAD writes only the point grid Fusion lofts, so sends are smaller and
  faster. The Fusion body keeps the design's mirror symmetry.
- CAD returns are cut by symmetry more reliably. Solid models are cut as solids,
  open shells as one shell, and a failed cut gives up one plane at a time
  rather than the whole reduction. When a plane is lost for a reason you did not
  choose, the model card and the run summary say which plane and why. A plane
  that passes only within the 1 % CAD tolerance raises a non-blocking note.
- New CAD and mesh-file runs solve undriven channels at a fixed 1 m/s RMS
  velocity, as Sources and baffle does. An engine that cannot solve the
  requested drivers is refused, naming engines that can, rather than solving
  without them.
- Smoothing averages levels as power, and **Psychoacoustic** smoothing uses
  the cubic mean of power. FRD files and VituixCAD project FRDs are always
  written unsmoothed; CSV, summary and chart images keep the chosen smoothing.
- Phase in charts, PNGs and FRD files uses the engineering convention of the
  ZMA and VituixCAD exports, after the common time of flight is removed.
- Channels with several sources or weighted patches show a modal impedance
  instead of no curve. The Impedance card and exports label it **modal**.
- Chart **Copy** and **Export PNG**, the 3D balloon, the beam map and the HTML
  report charts are drawn like the cards, in the classic HornLab look by
  default. The report is a light page. Long chart text is shortened rather
  than refused.
- A driver with no Qms or Rms gets a notice that it is solved with Qms = 5.
- The parameter rail has one search, the one above the viewport. Section
  descriptions are hover tips, and **OSSE features** has its own section. The
  Jobs panel starts with the design name, the next run name and an editable
  next run number.
- Parametric solve meshes are kept on disk, so the first solve after a restart
  reuses an unchanged design's mesh. On machines with at least 16 GB of memory,
  exports and triangle estimates no longer wait behind solve meshing. Slow
  previews, run-result loads and solver mesh builds show in the status bar.
- Custom profile walls follow the authored profile more closely, and outer
  walls around tight mouth bends, including the default R-OSSE rolled lip, are
  built without folds. Designs whose outer wall used to fold change geometry;
  other walls build as before.
- BEAT CPU and BEAT Metal solve electrically large elements more accurately at
  high frequencies. Frequencies without such elements give the same results.

## Fixed

- Report radiated watts on the same RMS basis as SPL; they were half.
- Derive a driver given only Mmd from its free-air Fs and Qms with the air load
  added, in both the solve and the driver sheet.
- Show sources behind other sources with the right sign of phase in FRD files.
- Keep coupled Passive cardioid on imported models solving over the whole
  sweep; the coupled channel had stopped near 1.2 kHz.
- Solve an offset CAD return as its quarter again, with the throat as the
  observation origin; such returns had come back as a half.
- Insert designs with a large throat disc in Fusion; the throat check had
  refused some large horns.
- Stop File → STEP and Send to CAD from refining far too finely on some R-OSSE
  designs, which took minutes per export or send.
- Refuse an enclosure whose depth differs across a mirror plane before
  Automatic symmetry picks a quarter the mesher cannot build.
- Show a Fusion solve that arrives while WG reopens the last CAD model, or offer
  it as **Fusion solve ready · Show** if you have chosen another model.
- Start Automatic's BEAT CPU setup when you choose Automatic, and not when you
  open a run that used another engine.
- Ask you to press **Solve** again, instead of failing, when WG cannot yet save a
  CAD solve.
- Keep a saved draft that cannot be restored, set aside in settings, instead of
  deleting it.
- Read comma- and semicolon-separated driver CSV files and decimal commas
  correctly. A number WG would have to guess is refused with its row and
  column; a note in a cell no longer loses the whole driver.
- Pick the typed driver when Enter is pressed straight after typing.
- Show export failures as readable messages, and save the chart that was chosen
  when the save dialog opened.

## Known limitations

- The Windows updater resume rework is not in this release. Windows updates
  behave as in 0.3.7.
- The BEAT large-element accuracy defect is reduced, not removed. On a coarse
  600 mm R-OSSE horn, the 0–60° polar error against BEMPP at 16 kHz falls from
  about 18 dB to 6.5 dB. The correction does not apply on BEAT CUDA or ROCm,
  in the BEM part of coupled FEM solves, or when near corrections are on.
- Automatic keeps coupled drivers on BEAT; Metal-BEM must be chosen. On models
  with close parallel walls, such as folded horns, Metal-BEM and BEAT differ by
  up to 17 % in driver motion near resonances, and neither is qualified there.
- Coupled Passive cardioid requires an MF driver and port topology, and cannot
  be combined with Crossover.
- Flush enclosure construction has geometry guards; zero margin does not make
  every horn shape supported.
- Sources and baffle and the source contour editor remain Experimental and are
  not acoustically qualified. BEMPP cannot solve compiled assembly meshes.
  Woofer drivers require adaptive sampling and the ground plane to be off.
- STEP solid and Send to CAD carry the horn and enclosure; STL exports the horn
  bore. These exports omit the woofers and their baffle cutouts.
- A CAD replay package saved by an earlier version opens only if this version
  rebuilds exactly the mesh it contains. Otherwise WG says so; open it in that
  version or send the model again from CAD.
- This release has not been checked as an installed app on macOS, Windows or
  Linux, or end to end in Fusion. That includes the new throat-origin Insert,
  updating the add-in on Send and **Send to CAD → Stop**.

## Pending and excluded from these notes

Speed-ups to export sizing, preview frames and geometry handoffs were withdrawn
before release and are not included. Onshape remains hidden. Assembly geometry
export, boxes and arrays remain later work.
