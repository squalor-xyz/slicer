# Human checks to do

Checks that a person runs by hand. They never block a landing: a slice that passes its gates and checks lands, and its human checks are added here (owner decision 2026-11-11, adj 281). The owner usually tests after a release, and anything found becomes a fix slice.

Tick a box when the check is done, or delete the line. Write `-> SNNN` after a check that found a problem, naming the fix slice.

## s455 (run ork-20261111-213808-1149, 2026-11-11)

- [ ] The handoff note gives before and after timings for `--version` and `list --json --lean`, measured best of five as in Why; `--version` is under 20 ms or the note says what is left and why.

## s453 (run ork-20261111-213809-376f, 2026-11-12)

- [ ] The new brief paragraph does not invite a role to change code, file items or run `slicer feedback` because of a suggestion.

## s451 (run ork-20261111-213809-6e14, 2026-11-12)

- [ ] [AFTER LAND] In a scratch clone with the driver configured, edit different sections of one slice on two branches with `slicer edit`, merge, and see no conflict and `slicer check` pass.

## s518 (run ork-20261203-172910-2cd6a582, 2026-12-03)

- [ ] Run `PYTHONPATH=src python3 -m slicer relay-run stats --json` on this repo's

## s500 (run ork-20261204-125455-9ae195b3, 2026-12-04)

- [ ] Run slicer show s500 with --render --strict --json: it exits 2 with a usage error envelope whose message names slicer start and slicer edit.

## s521 (run ork-20261204-181131-2c0d7f01, 2026-12-04)

- [ ] In the slice worktree with a map, run the affected script with --run after a one-line change under src: stdout has one selected line, then unittest's output; adding --list prints the ids first.

## s507 (run ork-20261204-223345-43833175, 2026-12-04)

- [ ] In a throwaway git project, retire a promoted item: stderr names the move and the git add command, and running it makes git status show one rename.
