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
  closeness. BEAT, at its default settings, uses fixed rules for separated
  near pairs. Since `fb721ba` Metal-BEM applies BEAT's fold test: touching
  pairs whose faces fold onto each other take exact static inner integrals
  instead of a fixed Duffy order (hornlab-metal-bem
  `docs/near-field-moments.md`, §3). Of its golden test pairs, five
  non-folding contacts of closeness 0.15–0.2 still miss 1e-4 per pair block
  on Duffy order 10.

## Qualification (26 Nov – 9 Dec 2026)

**Validated base: hornlab-metal-bem `bc00031`** (multi-source Burton–Miller,
Taylor-moment cache, exact inner integrals), beat-engine at its WG pin
`0a8afd0`, on Apple Silicon (M1 Max). The full case set below first ran on
26 Nov at the multi-source Burton–Miller commit `956d7f7`. On 28 Nov the
sphere, A, B1, B2, M2 and M3 ran again with Metal-BEM's solver code at
`bc00031` (from a later commit that changes only tests and documentation): no
gate outcome changed, and Metal-BEM's results moved by at most 1e-3 (M3 Re Zii)
and 2e-4 elsewhere. The other cases were not rerun.

**M3 rerun at `bdac407` (9 Dec 2026).** Metal-BEM's solver code at `bdac407`
is identical to `fb721ba`; the only solver change since `bc00031` is the fold
test above, which on M3 moves 26 touching pairs to exact statics. WG pins
`54a9ec9`, an ancestor of `bdac407` with the same solver code (the two later
commits add tests only). Against the earlier Metal-BEM run of M3 at `d55f6ec`
(the Taylor-moment cache commit before `bc00031`), Re Zii moved by at most
2.9e-3 (median 3.8e-4) and motion, current, input impedance, Zii and pressure
by at most 1.1e-4; no gate outcome changed. The other cases have not been
rerun on this solver code. A pin whose Metal-BEM solver code differs from
`bdac407` needs this qualification run again and this record updated in the
same pin round.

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
resistance (Re Zii) differs by factors of 2–6.

The energy balance checks each solver on its own: the power delivered to the
air, Re(uᴴ Z u) of the driven column, must equal the power through a far
sphere, ∫|p|²/(ρc) dS. The far sphere has 4,608 points at 120 m from the
centre of the model's bounding box: 48 Gauss–Legendre nodes in cos θ times
96 equally spaced azimuths, exact for |p|² of angular degree below 96. On M3
and on a quarter sphere this measure agrees to 4 digits with a 480 m sphere,
a 72 × 144 grid and an exact intensity flux through a sphere just outside the
model. The measure this record used before (a 10 m sphere sampled at 84
points: 7 polar angles by the trapezoid rule, × 12 azimuths) reads about
2.3 % low below 100 Hz (1.7 % at 200 Hz); its figures (Metal-BEM 0.911–0.996
at `bc00031`, BEAT 0.281–6.33, and the 26 Nov 1.01–1.08 and 0.16–3.5) are
superseded by these:

| Solver (M3, energy balance on the 120 m sphere) | 20 Hz | 33 Hz | 40 Hz | 45 Hz | 99 Hz | 200 Hz |
|---|---|---|---|---|---|---|
| Metal-BEM at `bdac407` (production, float32) | 0.930 | 0.958 | 0.978 | 0.987 | 0.968 | 1.012 |
| Metal-BEM, float64 assembly and solve (study build) | 0.893 | 0.947 | 0.973 | 0.984 | 0.969 | 1.012 |
| BEAT CPU, default settings (singular order 4, no near correction; BEAT Metal within 3e-4) | 0.288 | 0.386 | 0.430 | 0.462 | 4.26 | 1.16 |
| BEAT CPU float64, singular order 12 and 16-term near correction (study configuration) | 1.013 | 1.010 | 1.007 | 1.005 | 0.998 | 1.013 |

Over the 24 swept frequencies (at `bdac407` stored only on the 84-point
sphere) Metal-BEM's lowest and highest balance fall at 20 and 200 Hz, so it
spans 0.930–1.012; BEAT CPU at default settings spans 0.288–6.48 (largest at
90 Hz).

Measured:

- Below about 45 Hz the balance tests Re Zii, not the far field. At 20 Hz
  Re Zii is about 2e-3 of |Zii|, so a tiny relative error in Z is a large
  error in Re Zii. At 20 Hz Metal-BEM in float32 and in float64 and BEAT at
  default settings radiate the same far-field power within 0.6 %, while their
  Re Zii differ by 4 % (Metal-BEM float32 against float64) and by a factor of
  3.2 (BEAT default against Metal-BEM).
- Metal-BEM's shortfall on M3 below 45 Hz is not float32: assembling and
  solving in float64 makes the 20 Hz balance worse (0.893 against 0.930).
  BEAT's singular-order-12, near-corrected matrix balances in float64 and
  still does when rounded once to float32 (1.013 at 20 Hz).
- BEAT at default settings is far off on M3: it integrates separated near
  pairs with its fixed 6-point rule, which close parallel walls defeat.
  Raising only its singular-pair order to 12 (26 Nov run) moved the
  low-frequency balance toward 1 but gave a negative radiation resistance at
  83–90 Hz.
- On smooth sphere meshes (a pulsating sphere, whole, x half and quarter,
  20–704 Hz) Metal-BEM falls short by a size-dependent amount at 20 Hz:
  0.984 whole, 0.992 half, 0.996 quarter. This is float32 precision:
  assembling and solving in float64 brings every sphere and frequency within
  4e-4 of 1.

Inferred, not yet confirmed: Metal-BEM's M3 shortfall below 45 Hz most likely
comes from its near and singular-pair integration on the folded thin walls,
since only BEAT with high-order singular integration and the near correction
balances there. No mesh-converged reference exists for M3 yet, so a balance
near 1 does not prove that solution accurate either. M3 therefore records
that BEAT's default settings are unfit for close parallel walls and that
production Metal-BEM is 1.3–7 % short of energy balance on this horn below
45 Hz; it settles neither solver's motion, current or pressure there, and
its gate failures stand.

`complex_k` (shift 0.005) is not fit for coupled drivers. On the same
requests it differs from BEAT by up to 1.7 dB and 12° on the box (A–W), 3.6 dB
and 21° near the recess resonance (M2), and by tens of dB on the folded horn
(M3).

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
