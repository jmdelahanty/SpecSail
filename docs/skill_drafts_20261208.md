# Skill drafts from the SpecSail session (2026-12-08 / 12-11)

Drafts for Jeremy to review. They are not merged into `~/.claude/skills/`; pancake-batter merges what
Jeremy accepts. Each section names the skill and the place it would go.

---

## Draft A: `rig` skill: new subsection under "Projector (BenQ, RS-232)"

### Projector state reads (hours, mode, power, model)

- Use the committed reader `~/SpecSail-pm-analysis/projector_read.py` (fixed allowlist, builds only
  `*<item>=?#`, locks the port, unit-tested). Run it with `~/miniforge3/bin/python3` (has pyserial):
  `~/miniforge3/bin/python3 ~/SpecSail-pm-analysis/projector_read.py pow ltim lampm modelname --out <file>`.
- The same gates as any projector read: Orange's OK (no read during a recording or capture), one
  reader at a time.
- What the replies mean (confirmed on omnifin0's X3100i, 2026-12-09):

  | Query | Example reply | Meaning |
  |---|---|---|
  | `*pow=?#` | `*POW=ON#` | power state |
  | `*ltim=?#` | `*LTIM=4845#` | light-source hours as reported over RS-232 |
  | `*lampm=?#` | `*LAMPM=LNOR#` | light-source mode (LNOR = Normal; must match rig.yml `light_source_mode`) |
  | `*modelname=?#` | `*MODELNAME=X3100i#` | model |

- **What LTIM counts is not known yet.** 11-10 15:19Z read 3879; 12-09 00:33Z read 4845: +966 over
  681 h of wall time, faster than the clock. The 10-27 menu showed usage 2386 h and "equivalent light
  hours" 3580 (ratio 1.50). A hypothesis: LTIM is equivalent (weighted) hours. Check it against the menu
  next time someone is at the projector.
- **There is no "last turned on" query.** Derive it from the POW changes: whoever turns the projector on
  or off logs the UTC (pancake-batter's log, or an events.yml entry if it becomes a rig event).
- Readings are records: keep the reader's `--out` transcript with the run or commissioning that took it.

---

## Draft B: `rig-commissioning` skill: new section "SpecSail photometry", after step 8 and before finalize

### SpecSail photometry (power-meter maps)

When: after the step 8 scale (the crosshairs need it) and before finalize, dry and then wet. Owned by
SpecSail, which drives its own Citrus scenes under its own hold. Jeremy places the sensor and starts the
acquirer at the rig.

1. **Projector state, before and after.** SpecSail (or pancake-batter, with Orange's OK) runs
   `projector_read.py pow ltim lampm modelname` and the picture items (`bri con appmod gamma ct`), and
   saves the transcript next to the run. A run with the wrong mode or picture settings is not a
   commissioning map.
2. **Plan, from committed tools only.** `pm_map_plan.py` (four-arena map; `--canvas`, `--codes`,
   `--primary-codes`, `--end-refs` for a short map). The plan file's sha256 goes in the RUN_LOG and a
   copy goes into the repo's `examples/` folder.
3. **Pre-run status.** Citrus `status()` saved as a JSON file: commit, rig_claim, selected canvas,
   render rate, compatible scale, calibration scene inactive. Identify the running Citrus fresh; never
   reuse a PID.
4. **Acquire.** `power_session.py <plan> --out ~/SpecSail/runs` (Jeremy runs it at the rig).
5. **Summarize.** `pm_map_summary.py <run> --json …` (per placement: drift, noise, flags; per arena:
   mean, lift-and-replace spread, max/min). A wet map with a cover on the sensor:
   `pm_material_ratio.py` on a bracketed WITHOUT/WITH session, then
   `pm_map_summary.py <wet> --compare <dry> --factor <ratio>`.
6. **Stray light** (diffusing screens): `pm_scatter_matrix.py`, one arena lit per transaction.
7. **Check before passing it on.**
   - No flagged placement is in the arena means.
   - Arena max/min is within the spec's limit.
   - The code fractions (128, 60, 20) match the last map on this projector and rate.
   - Write the numbers to the RUN_LOG and to Orange and citrus-agent.
8. **After a recommission without a projector change** (camera refocus, a new homography or scale), the
   maps stay valid. Log the new release beside them. A projector change (focus, zoom, lens shift,
   picture settings, mode) or a new dish part needs new maps.

What the 12-08 frosted maps found, for scale: dry 736–780 µW per arena (max/min 1.059), wet 664–711 µW
(1.071), Parafilm 0.833. The commissioning targets come from the experiment spec, not from these numbers.
