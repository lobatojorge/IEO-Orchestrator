# Quality control for CTD profiles, explained simply

*(Written in plain English on request. The code comments stay in Spanish, like the rest of the
repository. Source of the design: `IF_new_methodology.txt`.)*

## The problem we had

The old system took every numeric column in a profile — temperature, salinity, depth, and any
extra sensor the CTD happened to record — and handed them straight to an Isolation Forest, which
is an algorithm that looks for points that are easy to separate from the rest.

That sounds reasonable until you remember what an ocean profile looks like. Temperature does not
change smoothly with depth: there is a layer, the thermocline, where it drops several degrees in
a few metres. That drop is real physics. But to an algorithm that has only been shown raw
temperature and depth, those are precisely the points that stand out, so it marked them as
suspicious. We were throwing away the most interesting part of the profile.

On top of that, the system was told in advance that **5 % of every group of rows was bad**. Not
"up to 5 %" — exactly 5 %. A perfect profile still had 5 % of its rows condemned, and a terrible
one still only had 5 %.

And the two halves of the system did not talk to each other. There was a set of physical checks
(is this temperature even possible?) running alongside the algorithm, but its answers were only
used for reporting. A row could be physically impossible and still end up in the "clean" file.

## What we built instead

Five steps, each feeding the next. Think of it as a sieve followed by a judge followed by a
human.

### Step 1 — Physics (`src/ieo/validation/physical_gates.py`)

Three questions that need no statistics at all, asked of every single row:

1. **Is the value possible?** Temperature must sit between −2.5 and 40 °C, salinity between
   2 and 42 PSU. Anything outside that is not ocean, it is a broken reading. (These are the wider
   thermodynamic bounds from the methodology; we previously used a narrower −2 to 32 °C.)
2. **Did the sensor freeze?** If the probe keeps descending but the number stops changing for
   five levels in a row, the sensor is stuck, not the ocean.
3. **Is the water stable?** Using TEOS-10, the international standard for seawater properties,
   we convert temperature and salinity into density. Heavy water cannot rest on top of light
   water — it would immediately sink. Where we see that, something is wrong with the data.
   How much inversion we tolerate depends on depth: in the wind-mixed surface layer
   (≤ 100 dbar) small inversions are genuinely physical, so we allow 0.08 kg/m³; below that the
   water is stratified and stable, so we only allow 0.03.

4. **Does the value jump impossibly from the level above?** Measured per row with the same
   depth-step bands the contract already used. A huge jump (23 °C over 2.5–5 m) is a critical
   failure; a merely large one (8 °C over the same step) is *suspect* rather than bad, and gets
   flag 3. A real thermocline does not reach either threshold.

A row that fails any of the critical checks is bad, full stop. No algorithm gets a vote — and,
just as importantly, **it does not get to vote either**: rows that fail here are removed from the
data the Isolation Forest is trained on. An impossible value is not merely wrong, it drags the
algorithm's random split points around and corrupts the scores of every other row in its group.

A fifth check is not about quality at all: rows carrying no measurement (no temperature *and* no
salinity, or no depth) get flag 9, because there is nothing to judge. Missing salinity alone does
not void a row — the temperature is still a usable measurement.

### Step 2 — Measuring surprise instead of measuring values (`src/ieo/transform/qc_features.py`)

This is the heart of the change. Instead of showing the algorithm *what the value is*, we show it
*how surprising the value is*, in three different ways, for both temperature and salinity:

- **Distance from normal.** We keep a table of what is normal at each depth, in each month, at
  each station, built from our own history (`src/ieo/transform/climatology.py`). The feature is
  how far this reading sits from that norm, measured in "normal amounts of variation". A value
  at 50 m is compared with other values at 50 m, so the thermocline stops looking like an
  anomaly — we are no longer comparing surface water with deep water.
- **Rate of change per metre.** How fast the value changes as the probe descends.
- **Spikiness.** How far the point sits from the straight line joining the point above and the
  point below.

That last one is what finally separates a real thermocline from a broken sensor. A steep but
*smooth* ramp has almost zero spikiness, because each point lies on the line between its
neighbours. A single level that jumps and comes straight back has high spikiness. In testing, a
real thermocline scored 0.6 and an injected one-level glitch scored 6.0 — ten times higher.

### Step 3 — The algorithm (`src/ieo/observability/anomaly.py`)

Now the Isolation Forest sees exactly six numbers per row: the three measures above, for
temperature and for salinity. Three further changes:

- The fixed 5 % is gone. The model estimates for itself how unusual each row is.
- The score is flipped so that **a bigger number always means more suspicious**. It used to be
  the other way round, which made the numbers hard to read.
- Rows the model could not properly assess are now labelled **"not evaluated"** instead of being
  quietly called clean. We no longer claim to have checked something we did not check.

The model is trained separately per radial and per depth band, because what counts as unusual at
5 m in Vigo is not what counts as unusual at 500 m in Santander. But a band that does not reach
ten rows is not abandoned: it is scored with a model trained on that radial's whole profile
instead. This matters more than it sounds. With readings every 5 m, the top band (0–20 m) holds
only three levels, so the wind-mixed surface layer — the noisiest part of the water column — used
to go unchecked every single time. In the demo run that was 9 of 120 levels; it is now zero.

### Step 4 — Asking an expert (`src/ieo/observability/hitl.py`)

The algorithm produces a score, not a verdict. Turning a score into a verdict needs a line drawn
somewhere, and no amount of statistics can tell you where: only an oceanographer knows whether
an odd-looking level is a faulty probe or a real intrusion of different water.

So the pipeline writes out the 50 highest-scoring levels as a CSV
(`outputs/reports/qc_candidates_<run_id>.csv`) with an empty column, `etiqueta_experto`. Someone
fills it in once — 1 for a sensor fault, 0 for genuine oceanography — and then:

```bash
python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv
```

That computes the threshold which best separates the two and stores it in
`data/qc_calibration/threshold.json` for every future run. Changing the threshold invalidates the
step-02 cache, so the next run recomputes the flags instead of reusing ones decided by the old
boundary.

**Until that file exists, the algorithm cannot condemn anything on its own.** Only the physics
checks produce failures. Starting cold with no invented threshold is better than starting with a
made-up one — but it does mean that until someone labels real candidates, the only detection
actually in force is the physics. The step-02 report says which situation you are in, under
`threshold_source`: `uncalibrated` or `expert_labels`.

### Step 5 — Labelling the data (`src/ieo/observability/qc_flags.py`)

Every row gets a standard IOC/UNESCO quality flag:

The scale is the **IODE primary level** scheme (IOC Manuals and Guides 54, Vol. 3), which has
exactly five codes. There is **no code 0** — the `0 = no quality control` belongs to SeaDataNet's
separate L20 vocabulary, and an earlier version of this system used it by mistake.

| Flag | Official definition | When we assign it |
|------|---------------------|-------------------|
| **1** | Good | Passed everything and scored below the threshold |
| **2** | Not evaluated, not available or unknown | Its group was too small to assess, even after falling back to the whole radial |
| **3** | Questionable/suspect — *failed non-critical or subjective test(s)* | A moderate vertical jump between adjacent levels |
| **4** | Bad — *failed critical documented QC test(s)* | Failed a critical physics rule, **or** scored at or above the calibrated threshold |
| **9** | Missing data | The row carries no measurement at all, or no depth |

Precedence is **9 > 4 > 3 > 2 > 1**. Missing data wins outright — there is nothing to judge, not
even to condemn it. A critical failure beats a warning. And a warning beats "not evaluated",
because a row that failed a test *was* examined, which tells you more than "I did not look".

The physics is checked **before** the algorithm's opinion. After the training change that is not
just a preference but a requirement: rows failing Layer 1 are excluded from training, so they
reach Layer 5 unscored, and under the other ordering they would come out as flag 2 instead of
flag 4.

The old `ctd_clean` and `ctd_anomalies` files still exist so the viewer keeps working, but they
are now just two views of the flag column, and the flag travels with the data. Rows flagged 2 and
3 stay in `ctd_clean` — they are not condemned — but they carry their flag, and the health
summary, the step report, the logbook and the viewer all now read it, so nobody mistakes a flag 2
for verified data. The smoke test fails outright if `ctd_clean` ever contains a flag 4 or a
flag 9.

## What changed in practice

| | Before | Now |
|---|---|---|
| What the algorithm sees | every numeric column, raw | six surprise measures |
| Bad-data rate | fixed at exactly 5 % per group | whatever the data actually shows |
| Score direction | lower = worse | higher = worse |
| Physics checks | reported, then ignored | can condemn a row by themselves |
| Groups too small to assess | silently called clean | scored with the radial's model, or labelled "not evaluated" |
| Rows that failed the physics | still trained the model | removed from training |
| Density inversion tolerance | — | 0.08 kg/m³ at the surface, 0.03 below 100 dbar |
| Decision boundary | a percentile of the fixed 5 % | calibrated once against expert labels |
| Output | a yes/no column | IOC/UNESCO flags 0 / 1 / 4 with a reason |

## Appendix — the formulas

A profile is levels `i = 1..n` ordered by acquisition, with depth `z_i` (m, positive downward),
temperature `T_i` (°C) and salinity `S_i` (PSU). Everything below is computed **within one
monotonic depth segment**, so nothing is ever calculated across two casts that happen to sit in
the same file (`monotonic_depth_segment_bounds` in `src/ieo/validation/radial_contract.py`).

### Layer 1 — physics

Gross range:

```
fail_range(i) = [ T_i ∉ [-2.5, 40] ]  or  [ S_i ∉ [2, 42] ]
```

Stuck sensor, over a run of `k = 5` consecutive levels, with `eps = 1e-4` and `dz_min = 0.1 m`:

```
fail_stuck(i) = AND over j = i-k+1 .. i  of  ( |v_j - v_{j-1}| < eps  and  z_j - z_{j-1} > dz_min )
```

Density inversion, via TEOS-10 (`gsw`), with a depth-dependent tolerance `DT`:

```
SA_i     = SA_from_SP(S_i, p_i, lon, lat)
CT_i     = CT_from_t(SA_i, T_i, p_i)
sigma0_i = sigma0(SA_i, CT_i)

stability condition:  sigma0_{i-1} + DT <= sigma0_i   <=>   delta sigma0 >= -DT

fail_dens(i) = [ sigma0_i - sigma0_{i-1} < -DT(p_i) ]      (kg·m⁻³)

DT = 0.08   for p_i <= 100 dbar     (wind-mixed layer: small inversions are real)
DT = 0.03   for p_i >  100 dbar     (stratified, stable water)
```

The test is on the density **difference**, not on the per-metre derivative, which is the form
`Contract_new_methodology.txt` specifies and the usual one in oceanographic QC (GTSPP, Argo). The
tolerance is chosen by the pressure of the lower level of the pair, which is the one flagged.

Pressure `p_i` in dbar comes from depth via `gsw.p_from_z`; lat/lon is the radial centroid, which
is all the salinity conversion needs. Where salinity is missing, the check reports *not
evaluated* rather than *failed*.

### Layer 2 — features

Vertical gradients (absolute value: what matters is the size of the change per metre, not its
direction):

```
g_T(i) = | (T_i - T_{i-1}) / (z_i - z_{i-1}) |        for z_i - z_{i-1} > 0.1 m
g_S(i) = | (S_i - S_{i-1}) / (z_i - z_{i-1}) |
```

Spike score (QARTOD / Tukey 53H, simple form):

```
spike_T(i) = | T_i - (T_{i-1} + T_{i+1}) / 2 |
spike_S(i) = | S_i - (S_{i-1} + S_{i+1}) / 2 |
```

Climatological residuals, where `b` is the depth bin, `m` the month and `e` the station:

```
T_res(i) = | T_i - median_clim(b, m, e) | / max( spread_clim(b, m, e), 0.01 )
S_res(i) = | S_i - median_clim(b, m, e) | / max( spread_clim(b, m, e), 0.01 )
```

`median_clim` is the historical median and `spread_clim` is `1.4826 × MAD`, the robust
equivalent of a standard deviation. Median and MAD are used rather than mean and sigma because
the historical series still contains the very errors we are trying to find, and a handful of
absurd values moves a mean but not a median.

Depth bins are 5 m up to 50 m, 10 m from 50 to 200 m, then 25 m. A cell with fewer than ten
historical samples falls back in order to `(station, bin, any month)`, then
`(radial, bin, month)`, then the robust median/MAD of that depth band within the profile itself.
Which level was used is recorded per row in the audit, as `climatology_scope`.

Levels with no neighbour on one side (the ends of a segment) take the segment median rather than
zero: a level with no derivative is not a calm level.

### Layer 3 — matrix and score

```
X ∈ R^(N × 6)
X_i = [ T_res(i), S_res(i), g_T(i), g_S(i), spike_T(i), spike_S(i) ]

S(x) = - decision_function(X)
```

Model: `IsolationForest(n_estimators=150, contamination='auto', random_state=42)`, fitted only on
rows that passed Layer 1.

Strata are `radial × depth band`. A stratum with fewer than 10 eligible rows is scored with a
model fitted on all of that radial's eligible rows (label `<radial>|merged`); only if that still
falls short do its rows end up "not evaluated". One caveat worth stating: scores from different
strata come from different models, so they are not strictly comparable, while the Layer 4
threshold is a single number for all of them.

No column is rescaled. An Isolation Forest splits on one feature at a time, so it does not care
about the relative scale of the columns. All six are non-negative, which means "bigger" always
reads as "stranger".

### Layer 4 — threshold

Over the expert-labelled candidates, every observed score is tried as a boundary and the one
maximising Youden's J is kept:

```
J = TPR - FPR         TPR = true positives / all faults
                      FPR = false positives / all legitimate rows
```

J weighs the two mistakes equally: discarding a good measurement, and letting a bad one through.
If the labels contain only one of the two classes there is nothing to separate and no threshold
is produced.

### Layer 5 — flags

```
flag(i) = 9   if the row carries no measurement, or no depth
flag(i) = 4   else if fail_range or fail_stuck or fail_dens or fail_jump_error or S(x_i) >= S_threshold
flag(i) = 3   else if fail_jump_warning(i)
flag(i) = 2   else if row i was never scored by any model
flag(i) = 1   otherwise
```

Vertical jump, evaluated per row with the contract's own Δz bands, only for
`2.5 m <= z_i - z_{i-1} <= 15 m`:

```
jump(i) = | v_i - v_{i-1} |

band B (Δz 2.5–5 m):   warn at 8 °C / 3 PSU     error at 23 °C / 8 PSU
band C (Δz 5–15 m):    warn at 10 °C / 4 PSU    error at 24 °C / 10 PSU
```

The physics is evaluated before the model's state, which after the training change is not just a
preference but a requirement: rows that fail Layer 1 are excluded from training, so they reach
Layer 5 unscored. Under the other ordering they would come out as flag 2 instead of flag 4.
