# Frosted canvas power-meter plans, 2026-12-08

The three plans run on omnifin0 on 2026-12-08 (canvas frosted, rig.yml rev 19, Citrus 2541084), kept verbatim
so each session's recorded plan_sha256 can be checked against a committed file:

| Plan | sha256 | Session |
|---|---|---|
| omnifin0_pm_4arena_frosted_dry_map_20261208.json | f9c3ec8f… | ..._20261208T180424Z |
| omnifin0_pm_4arena_frosted_wet_map_20261208.json | 4587e52b… | ..._20261208T181645Z |
| omnifin0_pm_arena1_frosted_wet_parafilm_ratio_20261208.json | b9aa40e8… | ..._20261208T183407Z |

They were hand-built (a copy of the 2026-11-19 dry range-check plan with new codes, positions and notes),
not written by a committed generator. From now on, write short maps with
`pm_map_plan.py --canvas --codes --primary-codes --end-refs --note`, and summarize with `pm_map_summary.py`
and `pm_material_ratio.py`.
