# Metal-BEM exterior driver network qualification

Metal-BEM (engine `metal`) solves coupled exterior drivers: voltage-driven
electrodynamic transducers whose radiation load, back-EMF and mutual coupling
enter the driver equations, beside prescribed ideal sources, with wiring
networks over the retained voltage bases. It is a normal engine choice for
these drivers. Automatic stays on BEAT, so saved Automatic voltage jobs keep
their provider. FEM (coupled interior) drivers stay BEAT-only.

## What runs

The route reuses `DriveChannel.exterior_transducer`, the shared request builder
(`exterior_transducer_imported.compile_request`), mixed assembly excitation
planning, the typed network decoder and the shared result packager. Metal-BEM
receives the same float32 compiled-system v3 request as BEAT Metal.

- **Formulation.** Burton–Miller at real k (`formulation.py`,
  `bem_formulation(coupled_drivers=True)`), the formulation BEAT solves these
  drivers with. Every motion-basis column (each driver and each ideal source)
  shares one Burton–Miller operator and one factorisation per frequency. The
  radiation load enters the driver equations directly, so the damping that
  `complex_k` adds to real cavity and horn resonances would reach motion,
  current and input impedance; Burton–Miller has no fictitious frequencies and
  no such damping.
- **Network.** Undriven coils are shorted; voltage bases use the requested RMS
  reference voltage and ideal bases 1 m/s RMS. The host solves the lumped
  network in float64 (`hornlab_metal_bem.compiled._network`, the same system as
  BEAT's `solve_exterior_lumped_network`), with semi-inductance and lumped
  sealed rear chambers.
- **Symmetry.** Full, x0 half, y0 half (rotated onto x by the shared
  translator; BEAT has no y-only half), and x0+y0 quarter, with cut drivers
  (surface completion) and mirrored drivers (orbit counts).
- **Gate.** `metal_worker.transducer_worker_available()` offers the route only
  when the installed Metal-BEM declares the complete exterior network contract
  including multi-source Burton–Miller (`compiled_capabilities()["formulations"]`)
  and the beat-engine contract package is installed. There is no other switch.
- **Identity.** Explicit Metal-BEM driver jobs carry their formulation in the
  submission identity (`effective_bem_formulation`), like the coupled infinite
  baffle; every other request hashes as before.
- **Remedies.** When an explicitly chosen BEAT Metal is not ready, a driver job
  offers BEAT CPU (same solver) and then Metal-BEM (a different solver whose
  results will differ). Automatic on a y0-only half model, which no BEAT
  backend can mirror, refuses with that reason and offers Metal-BEM. FEM
  driver jobs never offer Metal-BEM.

## Known differences from BEAT

- **Final-only delivery.** Metal-BEM computes the whole sweep before it emits
  results. Progress is reported per frequency ("Solved i of n frequencies;
  results appear when the sweep finishes"), which also keeps the stall
  watchdog fresh. There is no live curve, and Stop discards the computed
  frequencies; solve again, or choose BEAT to keep partial results.
- **Speed.** Burton–Miller's float64 near-field quadrature runs on the CPU.
  With the Taylor-moment cache and exact inner integrals, Metal-BEM takes
  0.8–1.1× BEAT Metal's wall time on most cases here and about 7× on the
  recess-and-cone box (B2), whose time goes to the GPU far field (see the
  timings below).
- **Near-field quadrature.** Metal-BEM integrates separated near pairs
  adaptively in float64 (exact inner integrals in real-wavenumber bands);
  touching pairs (shared edge or vertex) use fixed Duffy orders chosen by
  closeness. BEAT uses fixed rules for separated near pairs. Metal-BEM has no
  fold test yet: on synthetic fold contacts its fixed orders miss by up to
  order 1 per pair block (hornlab-metal-bem `docs/near-field-moments.md`,
  §3). Its advantage is therefore on close parallel walls, not on sharp folds
  or fins.

## Qualification (26–28 Nov 2026)

**Validated base: hornlab-metal-bem `bc00031`** (multi-source Burton–Miller,
Taylor-moment cache, exact inner integrals), beat-engine at its WG pin
`0a8afd0`, on Apple Silicon (M1 Max). The full case set below first ran on
26 Nov at the multi-source Burton–Miller commit `956d7f7`. On 28 Nov the
sphere, A, B1, B2, M2 and M3 ran again with Metal-BEM's solver code at
`bc00031` (from a later commit that changes only tests and documentation): no
gate outcome changed, and Metal-BEM's results moved by at most 1e-3 (M3 Re Zii)
and 2e-4 elsewhere. The other cases were not rerun. A pin whose Metal-BEM
solver code differs from `bc00031` (for example a fold test) needs this
qualification run again and this record updated in the same pin round.

Every engine solved the identical request
from WG's own builder: BEAT CPU the float64 wire, BEAT Metal and Metal-BEM the
identical float32 wire. Gates were frozen before any run:

| Gate | Quantities | Tolerance (relative complex) |
|---|---|---|
| Reference pair, BEAT Metal vs BEAT CPU | all | 2e-3 |
| Metal-BEM vs BEAT, self | driven velocity, current, input impedance, Zii, pressure over each plane's maximum (polars and the DI sphere) | 5e-3 |
| Metal-BEM vs BEAT, small terms | Re Zii; Im Zii (where it is at least 5 % of Zii, otherwise over Zii); Zij where it is at least 1 % of √(Zii Zjj); shorted-driver velocity and current in every column, ideal ports included; wired-group input impedance | 2e-2 |
| Reduced vs explicit full model (y0 half, orbit 2, cut + copy) | velocity, current, pressure | 5e-3 |
| Translating sphere vs analytic | velocity, current, input impedance | 1e-2 |
| Passivity | Re Zii > 0; smallest Hermitian eigenvalue ≥ −1e-5 · max abs Z | — |

Cases:

- **Spheres:** a translating sphere driven as a transducer (full, x half,
  y half, quarter), and the same at its interior Dirichlet frequency (ka ≈ 4.49).
- **Symmetry twins:** a y0-only half model with a rigid body pair, a driver
  mirrored off the x plane (orbit 2), and a cut driver with a mirrored copy
  (completion 2, orbit 2).
- **Assembly box:** a horn with a front-baffle woofer (A); a sealed rear
  chamber (C), plus semi-inductance (C-semi); two different drivers on one face
  (B1); a recessed piston beside an ATH cone on a 15° tilted axis (B2); B1
  wired (series R and L into the parallel pair) (W); a compression-driver model
  at the horn throat (M1); and a 150 mm deep woofer recess (M2).
- **Real horn:** a chamber-loaded folded horn subwoofer (M3, a local design
  mesh, not in the repository).

Each assembly sweep also probed the interior Dirichlet frequencies measured on
the actual mesh (the minima of the standard formulation's condition number), so
fictitious-frequency behaviour is tested, not excluded.

Worst Metal-BEM Burton–Miller deviation from BEAT CPU and BEAT Metal, per
case (relative complex error, with the largest |dB| and degrees). Every gate
passed on every case except the real folded horn (see below). BEAT Metal
matched BEAT CPU to 2e-3 throughout.

| Case | Triangles | Motion, current, input impedance | Radiation load (worst of Zii, Re Zii, Im Zii, Zij; the largest is always Re Zii, gate 2e-2; Zii itself stays below 4.6e-4) | Shorted drivers | Pressure (polars, sphere) |
|---|---|---|---|---|---|
| Sphere, full | 1080 | 1.7e-6 | 7.5e-3 | — | 5.0e-5 |
| Sphere, x half | 540 | 1.8e-6 | 7.2e-3 | — | 4.8e-5 |
| Sphere, y half | 540 | 1.8e-6 | 7.1e-3 | — | 4.7e-5 |
| Sphere, quarter | 270 | 1.9e-6 | 7.1e-3 | — | 4.8e-5 |
| Sphere at ka 4.49 | 2208 | 3.5e-7 | 7.1e-5 | — | 6.9e-5 |
| y0 half with bodies | 1068 | 1.9e-6 | 6.9e-3 | — | 5.1e-5 |
| Orbit 2 | 832 | 1.1e-6 | 2.5e-3 | — | 3.0e-5 |
| Cut + copy | 416 | 1.2e-6 | 2.3e-3 | — | 3.0e-5 |
| A: box woofer + horn | 3566 | 4.5e-6 | 1.9e-3 | 2.0e-4 | 3.7e-5 |
| C: sealed chamber | 3566 | 7.1e-6 | 1.9e-3 | 2.0e-4 | 3.7e-5 |
| C: + semi-inductance | 3566 | 7.1e-6 | 1.9e-3 | 2.0e-4 | 3.8e-5 |
| B1: two drivers, one face | 3952 | 4.7e-6 | 2.2e-3 | 4.4e-4 | 3.5e-5 |
| B2: recess + tilted cone | 5042 | 1.0e-5 | 3.2e-3 | 4.1e-4 | 1.2e-4 (0.014 dB, 0.09°) |
| W: wired pair | 3952 | 5.8e-6 (wired Zin 5.8e-6) | 2.2e-3 | 4.4e-4 | 3.5e-5 |
| M1: throat driver | 3112 | 1.7e-6 | 4.1e-4 | — | 3.8e-5 |
| M2: 150 mm recess | 3828 | 3.6e-4 | 2.6e-3 | 3.1e-4 | 4.5e-4 (0.016 dB, 0.10°) |

The reduced models (y0 half, orbit 2, cut + copy) matched their explicit full
models within 1e-4, and the sphere matched the analytic solution within 4e-4.
Coupling was real where it was tested: |Z12|/√(|Z11||Z22|) up to 0.25 and a
shorted driver moving at 1.4–2.4 % of the driven one (B1, B2, W). The recess
(M2) loads its driver heavily near its resonance (|Z_rad|/|Z_m| up to 1.19);
the throat driver (M1) does not (0.08): a throat-sized diaphragm with a real
moving mass stays mass-controlled, so M1 is a parity case, not a loaded one.

**Real chamber-loaded folded horn (M3).** On a folded horn subwoofer with
19 mm walls (|Z_rad|/|Z_m| median 2, peak 69), Metal-BEM and BEAT differ by
up to 17 % (0.95 dB, 8°) in motion, current and input impedance and 7 %
(0.6 dB, 3°) in pressure, near the horn's resonances, and their radiation
resistance (Re Zii) differs by factors of 2–6. An energy balance settles which
is right: the power delivered to the air must equal the power through a far
sphere. The balance is the ratio of the far-sphere power,
∫|p|²/(ρc) dS over a 10 m sphere sampled at 84 points (7 polar angles,
trapezoid rule, × 12 azimuths), to the input power Re(uᴴ Z u) of the driven
column, at every frequency. At `bc00031` Metal-BEM balances to 0.911–0.996;
BEAT CPU and BEAT Metal are off by factors of 0.281 to 6.33. (The 26 Nov
figures, 1.01–1.08 and 0.16–3.5, came from an earlier computation of the
balance and are superseded.) In the 26 Nov run, raising BEAT's singular-pair
order from 4 to 12 moved its low-frequency balance toward 1 and at 83–90 Hz
gave a negative radiation resistance. BEAT's exterior Burton–Miller integrates
separated near pairs with its fixed 6-point rule, which close parallel walls
defeat; Metal-BEM integrates them adaptively. M3 therefore records a BEAT
near-field limitation on close parallel walls, not a Metal-BEM defect. It
does not show that Metal-BEM is more accurate at sharp folds, where its
touching pairs use fixed orders (see Known differences).

`complex_k` (shift 0.005) is not fit for coupled drivers. On the same
requests it differs from BEAT by up to 1.7 dB and 12° on the box (A–W), 3.6 dB
and 21° near the recess resonance (M2), and by tens of dB on the folded horn
(M3), where Burton–Miller balances energy.

Repeat runs of the same request differ only by float32 GPU summation order
(at most 2.7e-7). Doubling the drive voltage doubles motion, current and pressure
and leaves the load unchanged to 2.4e-7; an exp(+iωt) request returns the
complex conjugate to 2.1e-7; the packaged input impedance is inductive
(positive imaginary part) at the top of the band, so the engineering convention
holds end to end.

End to end through the job runtime (a horn with two woofer drivers and a
crossover):

- **Engine choice.** An explicit Metal-BEM job plans on Metal-BEM. Automatic
  never chooses it for drivers. With BEAT CPU unprepared, Automatic reports
  "BEAT CPU needs preparing", says it keeps coupled drivers on BEAT, and
  offers to prepare BEAT CPU, use BEAT Metal, or use Metal-BEM (different
  solver).
- **Progress.** "Solved 1 of 12 frequencies" through "Solved 12 of 12".
- **Stop.** Mid-sweep it ends cancelled, with no partial results.
- **Repeat runs.** Two complete runs agree to 2e-6 dB in on-axis level and
  6e-9 in input impedance.
- **Recombining.** A stored run recombined at a new crossover frequency
  matches a fresh solve of that crossover to 1.6e-6 dB.
- **Provenance.** Results record `formulation: burton_miller` and a shift of 0.

### Timings

Wall time per case (seconds) on an M1 Max through WG's job runtime, including
each engine's start-up (BEAT starts its Julia worker per case; the first BEAT
CPU run includes compilation). The BEAT columns are from the 26 Nov run.
"—": not rerun at `bc00031`.

| Case | Triangles | Frequencies | BEAT CPU | BEAT Metal | Metal-BEM at `bc00031` | Metal-BEM at `956d7f7` |
|---|---|---|---|---|---|---|
| Sphere, full | 1080 | 16 | 62 | 7 | 6.7 | 32 |
| Sphere at ka 4.49 | 2208 | 7 | 7 | 5 | — | 47 |
| A: box woofer + horn | 3566 | 29 | 50 | 15 | 11.8 | 86 |
| B1: two drivers | 3952 | 29 | 84 | 14 | 15.7 | 128 |
| B2: recess + cone | 5042 | 29 | 136 | 12 | 85.1 | 148 |
| W: wired pair | 3952 | 29 | 65 | 12 | — | 120 |
| M1: throat driver | 3112 | 37 | 49 | 10 | — | 63 |
| M2: 150 mm recess | 3828 | 29 | 69 | 15 | 14.6 | 118 |
| M3: folded horn | 4090 | 24 | 55 | 12.8 | 13.1 | 1321 |

At `bc00031` Metal-BEM takes 0.8–1.1× BEAT Metal's time on the sphere, A, B1,
M2 and the folded horn M3, and about 7× on B2, whose time goes to the GPU far
field. It is offered as an explicit choice for close-walled geometry such as
M3 and for y0-only half models, which BEAT cannot mirror; Automatic stays on
BEAT.

The single-driver, one-way LEM comparison earlier planned for this route is
superseded by the coupled comparison against BEAT v3 above, which covers the
same quantities with the full network.
