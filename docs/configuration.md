# Configuration

Everything project-specific lives in `.slicer/config.json`. Nothing is compiled into the
tool, which is what lets slicer work on a repository with no review protocol at all.

`slicer init` writes the defaults below. Set a key with `slicer config KEY VALUE`; see
[Setting a value](#setting-a-value). Like `index.json` and the slice files, the config
changes through the CLI, and its keys are read back the same way.

## The default file

```json
{
  "version": 5,
  "note_kinds": [],
  "handoff_requires_note_kind": "",
  "id": { "prefix": "S", "width": 2 },
  "statuses": { "open": "—", "done": "done", "parked": "parked", "later": "later" },
  "open_status": "open",
  "done_status": "done",
  "retired_status": "retired",
  "parked_status": "parked",
  "started_status": "started",
  "review_status": "review",
  "reviewing_status": "reviewing",
  "sections": ["Why", "Files", "Failing tests", "Implement", "Check", "Git"],
  "required_sections": ["Implement", "Check"],
  "boundary": "**Not in this slice:**",
  "done_dir": "done",
  "retired_dir": "retired",
  "exclude_flags": [],
  "hold_flags": ["needs-owner"],
  "files_section": "",
  "overlap_ignore": [],
  "pointers": {
    "next_format": "**{{id}}** {{title}}",
    "next_empty": "nothing unmarked",
    "later": {
      "group_sep": "; ",
      "item_sep": "/",
      "groups": [
        { "status": "open",   "skip_first": true,  "prefix": "" },
        { "status": "parked", "skip_first": false, "prefix": "parked " },
        { "status": "later",  "skip_first": false, "prefix": "later " }
      ],
      "suffix": ""
    }
  },
  "sync": { "targets": [] },
  "git_check": true,
  "render_driver_check": true,
  "claim_owner": "",
  "implement_finish": "done",
  "issues_repo": "",
  "check_command": "",
  "tui": { "columns": ["claim", "size", "score"] },
  "changelog_path": "",
  "changelog_entries_dir": "landed-changed",
  "changelog_unreleased_heading": "## [Unreleased]",
  "changelog_categories": [],
  "changelog_require_entry": false
}
```

Config schema 2 introduced `note_kinds`, schema 3 protects `handoff_requires_note_kind`
from older readers, schema 4 does the same for `satisfies_dependencies`, and schema 5 for
`issues_repo`. `relay_contract` needed no bump: an older reader keeps the key and ignores it, and every writer either patches the raw file (`config KEY VALUE`) or writes a fresh config (`init`, `migrate`), so no slicer drops an existing key. `check_command` and the five `changelog_*` keys needed no bump either, for the same reason. Older configs still load without writes, with no report requirement, the
historical dependency default and no issues repo; a config save writes version 5.

## Every key

Read any value without opening the file: `slicer config KEY` prints it, and
`slicer config` prints them all.

### Setting a value

`slicer config KEY VALUE` writes one key; `slicer config KEY --unset` removes it, so the
default applies again. `KEY` is a top-level key, or a dotted path one level into `id`,
`pointers`, `sync` or `tui` (`id.width`, `pointers.next_format`, `sync.targets`,
`tui.columns`).

- **The value is read as the key's type.** A string is taken literally. `id.width` takes
  a whole number, `git_check` and `render_driver_check` take `true` or `false`, and a
  list or an object takes JSON: `slicer config sections '["Why","Implement","Check"]'`,
  `slicer config statuses '{"open":"—","done":"done"}'`. `sync.targets` is a JSON list of
  target objects. `pointers.later` and `statuses` are set whole, not key by key.
- **Only that key changes.** The file is patched, so keys you never wrote are not filled
  in, and the others keep their order. A new key goes at the end. It is written in the
  fixed format every slicer JSON file uses, which re-indents a file laid out differently.
- **A write that would not load is refused**, and the file is left as it was. A value
  that does not fit the key's type, and a result `Config.validate` rejects (`done_status`
  naming a status that is not in `statuses`, `implement_finish` set to `handoff` with an
  empty `review_status`), both exit 2 with code `bad_config_value`; the message is the
  one validation gives. An unknown key is `usage` and names the top-level keys.
- **`id.prefix` and `version` are not set here.** Change the case of the prefix with
  `slicer id-prefix`, which also updates the index. `version` is the schema number
  slicer writes.
- **`--unset`** takes no value. Unsetting a key that is not in the file changes nothing,
  and unsetting the last key of an object removes the object.
- **A write is a mutation**: it takes the project lock, is refused during a merge, and
  logs one `config` history entry named `config.KEY` with the old and new value. A write
  that leaves the file as it was logs nothing. A key that changes the render (a status
  label, `boundary`) needs `--render`, as other mutations do; `--strict` rolls the write
  back if the render fails. Without `--render`, `slicer check` reports the drift until
  `slicer render`.
- `--json` returns `{key, value, previous}`: the effective value now and before. A key
  that was never written has its default as `previous`.
- **`id.width` is settable only until the first item exists.** Once the index has items,
  any write that changes the effective width, `id.width` or the whole `id` object, is
  refused with code `state` (exit 2) and nothing is written, as `init --force` refuses a
  scheme change on a queue that is not empty. A write that leaves the width as it is
  still goes through. The same goes for the prefix: any write that would change it,
  `id` included, is `usage` and names `slicer id-prefix`.

| Key | Default | What it affects | Safe to change later? |
|---|---|---|---|
| `note_kinds` | `[]` | Optional whitelist of nonempty strings for explicit `note --kind` values. Missing or empty permits any nonempty kind. Omitting `--kind` always creates an untyped note. `decide` writes its built-in `decision` kind even when the whitelist excludes it | **Yes** |
| `handoff_requires_note_kind` | `""` | Nonempty requires an item note of this exact kind, with nonempty text, the current attempt and no retraction (`note-retract`), before started work can be handed off. Must belong to `note_kinds` when that whitelist is nonempty. Missing or empty keeps existing handoff behavior. Does not change `done` | **Yes**, changes handoff eligibility |
| `id.prefix` | `"S"` | The id scheme | **Until the first item exists**, with `slicer init --force --id-prefix`; after that, only its case, with `slicer id-prefix`. `slicer config` does not set it. See below |
| `id.width` | `2` → `S01` | As above | **Until the first item exists**, with `slicer config id.width`; after that `slicer config` refuses it |
| `statuses` | see above | Maps status *key* → rendered *label*. Labels appear in the roadmap Status column, in `list`, and are what `migrate` parses back | Label: **yes**, re-render. Key: **no** |
| `open_status` | `"open"` | Which items `next` considers, what `unpark` returns to, the sync pointers | Only with migration |
| `done_status` | `"done"` | The `done` target, **which folder a slice lives in**, dependency satisfaction | **No — breaking** |
| `retired_status` | `"retired"` | The `remove --reason` target and the `retired/` folder | Yes if nothing is retired yet |
| `sections` | `Why, Files, Failing tests, Implement, Check, Git` | The headings `promote` seeds. Nothing validates existing slices against it | **Yes** |
| `required_sections` | `Implement, Check` | Headings `next` skips a slice for when the body is empty. A missing key means that pair. An empty list skips no empty section. Each name must be in `sections`. Independently of this key, a Failing tests section with text and no backticked test name also skips the slice, and an empty one does not | **Yes** |
| `boundary` | `"**Not in this slice:**"` | Seeds the separate boundary field; identifies inline boundaries in older input; `check` warns when the field is empty | Yes, but noisy |
| `done_dir` | `"done"` | `.slicer/slices/done/`, and the subdirectory `migrate` reads finished slices from | **No — breaking** |
| `retired_dir` | `"retired"` | `.slicer/slices/retired/` | **No — breaking** |
| `hold_flags` | `["needs-owner"]` | Items carrying any of these exact flags stay out of `next`, including batches and review/custom queues. `[]` disables holding. `status` reports held candidates and `list --held` filters items by these flags. `decide` records an answer and clears every matching flag. Missing uses the default; values must be a list of nonempty strings. This is independent of sync pointer exclusions | **Yes** |
| `files_section` | `""` | The heading of the slice section whose backticked project paths `next --batch K --disjoint` and `deps --overlap` compare. A path is a backticked token with a slash plus a file extension, a trailing directory slash, or a slash and a first component matching an entry in the project root (the directory holding `.slicer/`). A token without a slash needs both a file extension and a matching project root entry, such as `CHANGELOG.md`; bare names such as `tests`, `src` and `LICENSE` do not count. Dotted identifiers such as `os.path` do not count unless they match a project root entry; prose such as `and/or` does not count unless its first component matches one. A `:LINE`, `:A-B`, `:~LINE` or `:~A-B` suffix and leading `./` are dropped; nested paths need not exist. A span with any other anchor, such as a comma list of ranges or `:LINE:COL`, names no path, and `check` warns about it. A span that starts with `./` is a path whatever its extension or root match, so a root file that does not exist yet, or was deleted, is written `./NEWS.md`; a bare `NEWS.md` still needs the root match. A space inside a span disqualifies it; surrounding spaces are trimmed. Both commands warn on stderr when no item has the configured heading; JSON stdout stays unchanged. Empty turns both off: either command is `usage`. The name is your project's own, for example `Files` | **Yes** |
| `overlap_ignore` | `[]` | Paths that never count as overlap, exact and repo-relative, for example `["CHANGELOG.md"]` for a file every slice touches. Missing is `[]`; values must be a list of nonempty strings | **Yes** |
| `exclude_flags` | `[]` | Flags that drop an item from the **sync pointers only**. Does not affect `next`, `list` or render. To hold an item out of `next` without changing its status, use `hold_flags`; a custom status also works (see [Statuses](#statuses)) | **Yes**, re-run `sync` |
| `pointers.next_format` | `"**{{id}}** {{title}}"` | The `{{next}}` substitution. `{{id}}` and `{{title}}` only | **Yes**, re-run `sync` |
| `pointers.next_empty` | `"nothing unmarked"` | `{{next}}` when nothing qualifies | **Yes** |
| `pointers.later` | see above | The `{{later}}` string | **Yes**, re-run `sync` |
| `sync.targets` | `[]` | Derived lines in documents slicer does not own | **Yes** |
| `parked_status` | `"parked"` | Which status `park` sets, and what an item returns *from*. **Empty string = the project has no park state, and `park` refuses cleanly** | Yes if nothing is parked |
| `review_status` | `"review"` | Which status `handoff` sets: a started slice whose implementation is ready for someone else to review, merge, or clean up. `next` does not offer it (find it with `list --status review`), dependents stay blocked until `done` (or a status in `satisfies_dependencies`), and the slice file stays in `slices/`. **Empty string disables `handoff`** | Yes if nothing is in review |
| `reviewing_status` | `"reviewing"` | Which status `start` sets on a review item: a reviewer has claimed it. Like review, `next` does not offer it, so an implementer never resumes a review in progress; `list` ranks it with started work, and `done` finishes it. `handoff` refuses it. **Empty string makes `start` on a review item set started, as before** | Yes if nothing is being reviewed |
| `started_status` | `"started"` | Which status `start` sets. `next` returns a started item ahead of every open one. It gets no folder — the slice file stays in `slices/`. **Empty string = the project has no start state, and `start` refuses cleanly** | Yes if nothing is started |
| `satisfies_dependencies` | absent (`done_status` alone) | A nonempty list of status keys that let a dependent start. Absent, it is just `done_status`, whatever that key is named. When listed it is **authoritative**: slicer does not add `done_status` for you, so a list without it makes `done` stop unblocking dependents. It governs `next`, `next --batch`, `deps`, `list` ordering and the TUI blocked marker. It does not change what `done` means, which statuses `next` offers, where a slice file lives, `list --in-work`, or `verify`'s commit-subject check, which stays on `done`. Listing `retired_status` also lets an item depend on a retired one, in `add` and `set` and in `check`/`verify`; otherwise that edge stays an error. Self-dependencies and cycles are errors either way. Unknown keys, non-strings, a non-list and an empty list are config errors; duplicates are ignored. While absent, `slicer config satisfies_dependencies` reads `(unset)`. Written only when set | Yes |
| `git_check` | `true` | Whether `slicer verify` cross-checks item status against `git log`. Turn it **off** for a repo split from another, where items were finished before its history began and the check can never be satisfied | **Yes** |
| `render_driver_check` | `true` | Whether `slicer verify` reminds you to configure the `slicer-generated` render, `slicer-index`, `slicer-slice` and (in a project with a relay role matrix) `slicer-relay-roles` merge drivers (via `slicer setup-git`). Only fires when this checkout has other worktrees, so a single-worktree clone is already quiet; set **off** to silence it entirely. There is no way to force it on for a single worktree | **Yes** |
| `claim_owner` | `""` | Who `start` writes onto a claim. Empty uses the git user name, then the worktree directory name. A per-call `--owner` or the `SLICER_CLAIM_OWNER` environment variable overrides it | **Yes** |
| `implement_finish` | `"done"` | How `slicer ai instructions` and `slicer ai skill` finish the implement loop. `done` keeps step 4 as `done` and mentions the handoff alternative. The done-mode skill says step 4 is the finish, and the handoff-mode skill keeps the review-and-merge sentence. `handoff` makes step 4 handoff only, and that skill text does not contain the done command. A missing key means `done`. `handoff` is a config error when `review_status` is empty. The commands do not switch to handoff just because a review status is set | **Yes** |
| `issues_repo` | `""` | Where `slicer feedback-report` files issues and `slicer issues-pull` reads open ones, as `OWNER/REPO`; each part is letters, digits, `.`, `_` or `-`, and `..` is refused. A per-call `--repo` overrides it. **Empty means no default**: the command then needs `--repo`, and slicer never falls back to a git remote or to its own repository. Any other value is a config error | **Yes** |
| `check_command` | `""` | The shell command a scripted orchestrator runs before review, such as `make test`. slicer stores it and refuses a non-string as a config error that names the key, but **slicer never runs it**. `slicer config check_command` reads and sets it, and `ai relay --json` and `ai relay-brief --json` carry it as `check_command`. Empty means the project names no check command | **Yes** |
| `relay_contract` | absent (nothing pinned) | The relay contract version this project's toolchain agreed on, a whole number from 1 to 9999 (`slicer config relay_contract 9`). With a pin, `slicer ai relay`, `ai relay-orchestrator` and `ai relay-brief` serve the contract only when it equals the version this slicer prints on `Contract: relay vN`; otherwise they exit 2 with `contract_mismatch` and print nothing, and `slicer check` warns and still passes. slicer never serves an older contract's text: install a slicer that serves the pinned version, or set the pin to the running one once the tools that consume the contract follow it. Any whole number from 1 to 9999 is accepted when set (`0`, a negative number, a number above 9999 and anything but digits are `bad_config_value`); a mismatch is reported at use, not refused when set. While nothing is pinned, `slicer config relay_contract` reads `(unset)` (`--json`: `{"key": "relay_contract", "value": null}`). `ai relay --json` and `ai relay-orchestrator --json` carry it as `pinned` (`null` while unset). `ai relay --init-roles` is a write and is not refused. A value outside 1 to 9999, or not a whole number, is a config error, and slicer does not read that as no pin: `ai relay`, `ai relay-orchestrator` and `ai relay-brief` refuse with `contract_mismatch` (the pin could not be read) until you fix `config.json` by hand, since `config relay_contract --unset` cannot load it either. The pin covers the relay contract only. Each tool keeps its own pin, and slicer knows nothing about those tools. Written only when set, so an unpinned `config.json` is unchanged; `--unset` removes it | **Yes** |
| `changelog_path` | `""` | The changelog `slicer changelog assemble` and `import` write to, relative to the project root (no `..`, not absolute). **Empty turns per-slice changelog entries off**: every `slicer changelog` subcommand then exits 2 with `changelog_off` and names this key, and `check` reads no entry files. A slice writes its entry with `slicer changelog add` instead of editing this file, so parallel branches never touch it; see [`changelog` in commands.md](commands.md). While it is set, `check` and `promote` warn about a live spec that edits this file directly (a line that starts with it), names a changelog directory other than `changelog_entries_dir` in its `files_section`, or quotes its own `changelog add` text in a way the shell breaks (double quotes, or an apostrophe inside single quotes). A non-string is a config error | **Yes** |
| `changelog_entries_dir` | `"landed-changed"` | The folder of per-slice entry files, relative to the project root, one `ID.md` per item (`entry-NNN.md` when `import` could not name an item). `assemble` deletes the files it writes into the changelog. May not be empty, absolute or contain `..` | **Yes** while the folder holds no entries |
| `changelog_unreleased_heading` | `"## [Unreleased]"` | The heading line of the Unreleased section, matched as a whole line. The section runs to the next heading of the same or a higher level, or the end of the file. Must be one Markdown heading line (`#` to `######`, a space, text) | **Yes** |
| `changelog_categories` | `[]` | The categories an entry may have and the order `assemble` writes the `### NAME` subsections in, for example `["Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"]` (Keep a Changelog). A JSON list of nonempty, unique, one-line strings with no leading or trailing space. **Empty means no category line in an entry file and a flat bullet list with no subsections**; with categories, `changelog add` needs `--category` and refuses one not listed | **Yes**; an entry file already written with a category you remove is a `check` problem |
| `changelog_require_entry` | `false` | `true` makes `handoff` and `land` print a stderr warning, naming the file, for an item with no entry file in `changelog_entries_dir`. It warns only, never refuses, changes no exit status or JSON, and does nothing while `changelog_path` is empty. `check` does not report a missing entry: once `assemble` has deleted the files it cannot tell a released item from an unreleased one | **Yes** |
| `tui.columns` | `["claim", "size", "score"]` | Which cells the TUI queue row shows after the status, and in what order, from `claim`, `size` and `score`. A JSON list of strings: `slicer config tui.columns '["score"]'` drops the claim and size cells. The default is the layout the queue always had. An empty list shows none, so a row is its number, id, status and title. A name that is not one of the three, or a repeated name, is a config error. The number, id, status and title cannot be moved or hidden. Below a 50-cell queue pane the claim and size cells are still dropped whatever the list says. Affects the TUI only; `slicer list` keeps its own columns. A missing `tui` or `tui.columns` means the default | **Yes** |

## The ones that will surprise you

**`id.prefix` and `id.width` freeze once an id has been handed out.** Change them any
time before the first item exists and the next id uses the new scheme. Choose them
at initialization with `slicer init --id-prefix TASK- --id-width 3`; the first `add`
gets `TASK-001`. The defaults are prefix `S` and width `2`. Width is a positive
minimum digit count, and the prefix must produce IDs usable as filenames.

`--id TASK-021` sets the starting counter and must match the selected scheme;
it does not infer a prefix or width. To change an initialized empty queue, use
`slicer init --force --id-prefix TASK- --id-width 3`. Omitted scheme flags retain
the existing prefix or width, and the counter stays unchanged unless `--id` is
supplied. `--force` still resets the other config settings and templates.
Once items exist, `init --force` retains the scheme and refuses changes to it
or a starting ID. Setting `id.width` with `slicer config` before the first item also remains supported.

After that the index owns the scheme, because ids are never reused and renumbering would
break every commit message and review that cites one. `slicer config` refuses a write
that changes the width, and `init --force` refuses a scheme change. A config that
disagrees with the index anyway is reported by `slicer verify` and `slicer check`, naming
both schemes, rather than passing quietly. Restore the config, or start a new project.

The one change slicer supports later is the case of the prefix: `slicer id-prefix s`
switches new ids from `S160` to `s160`, updating the index and config together. Existing
ids keep their case and no file is renamed. Because the prefix is compared without case,
old and new ids stay one scheme and are never reused.

**`done_status`, `done_dir` and `retired_dir` strand existing files.** The folder a slice
lives in is derived from its status, so changing either side of that mapping leaves
finished slices sitting in a directory slicer no longer looks at. They become invisible
to `store.load`, and `verify` starts reporting `slice file is in the wrong folder for
status`. If you must, move the directory yourself with `git mv` in the same change.

**Two statuses may not share a label**, and `retired_dir` may not equal `done_dir`. Both
are rejected at load with a `ConfigError` naming the conflict.

**`parked_status` defaults only when the status exists.** If the key is absent, it
becomes `"parked"` when `parked` is in `statuses`, else empty — and `parked` is never
injected into `statuses`, so a project that dropped it keeps no park state rather than
having it resurrected. Set `parked_status: ""` to opt out explicitly; `park` then refuses
with a clear message.

**A missing `retired_status` is back-filled.** A project initialised before `remove`
existed has no retired status; exactly that one key is added on load, so a project that
deliberately dropped some *other* status does not get it back.

**A missing `started_status` is back-filled the same way,** for a project initialised
before `start` existed. Rename it and your name is kept; set it to `""` and the project
stays without one. Note that a started item is absent from the `{{later}}` pointer unless
you add a group for it to `pointers.later.groups` — the default groups list `open`,
`parked` and `later` only.

**A missing `review_status` is back-filled the same way,** for a project initialised before
`handoff` existed, with one exception: if another status already renders as `review`, no
review status is added (labels must stay unique) and `handoff` refuses until you set
`review_status` yourself. The review status must differ from the open, done, retired,
parked and started statuses.

**A missing `reviewing_status` is back-filled by the same rule as `review_status`,** and is
left empty when the project has no review status. It must differ from every other role,
review included.

**A missing `implement_finish` stays `done`.** The only other value is `handoff`. That
value needs a review status, because handoff has nowhere to put the item when
`review_status` is empty. Setting a review status does not by itself change the loop.

## Statuses

The key is what you type; the label is what renders.

```json
"statuses": { "open": "todo", "done": "shipped", "blocked": "blocked" },
"open_status": "open",
"done_status": "done"
```

`open_status`, `done_status`, `retired_status`, `started_status`, `review_status` and
`reviewing_status` must each name a key that exists in `statuses` (the last four may
instead be `""`, switching the feature off). Delete `parked` and `later` if you do not want them — but remove them from
`pointers.later.groups` too, or the pointer silently skips a group that can never match.

Plain `next` offers only `open_status` and resumes `started_status`. Every other
status — parked, review, reviewing, and any key you add, such as `draft` or
`blocked` — stays out of that queue. A reviewer picks review work up with
`next --status review`. To hold an item out of `next` without changing its status,
use `hold_flags`; a custom status also works. `exclude_flags` affects sync pointers
only. `next --status draft` draws from such a queue, and `--start` claims in place
or, with `--start-to KEY`, moves the claimed item.

### Dependencies and integration

A dependent starts when every dependency is in a satisfying status: `done_status` alone
unless `satisfies_dependencies` lists others. This lets a project that commits passing
work on a run branch unblock later work before the owner integrates it. Add a status for
it, list it beside `done`, and finish with it instead of `done`:

```json
"statuses": { "open": "—", "landed": "landed", "done": "done" },
"satisfies_dependencies": ["done", "landed"]
```

`landed` here is only a name; slicer creates no such status. `done` keeps its meaning and
still moves the slice to `done/`, and a custom status gets no folder and no `next`
offer. `handoff` is unchanged: a `review` item still blocks its dependents unless
`review_status` is listed. The list is authoritative, so omitting `done` means finished
work stops unblocking anything.

## Sections

`sections` is only the list `promote` seeds into a new slice, in order. `required_sections` is the subset `next` treats as unspecified while a body is empty. Leave the key out and that check stays Implement and Check. Set it to `[]` and an empty section no longer holds a slice out of `next`. A Failing tests section that has text but names no backticked test is unspecified whatever this key says; it is the line `check` warns on, and it is not configurable. A name that is not in `sections` is a config error. The boundary
is a separate slice field seeded from `boundary`. Existing slices are never touched, never validated, and
may carry headings that appear nowhere here — both `import` and `migrate` count those as "off-schema" and
keeps them exactly where they were.

Set `boundary` to `""` to turn off the "scope is unbounded" warning entirely.

## Sync targets

A project often repeats its queue in prose — a `Status:` line in a plan, a "Next:"
pointer in a README. Those are projections of the index, and `slicer sync` regenerates
them:

```json
"sync": {
  "targets": [
    {
      "name": "plan",
      "path": "docs/implementation-plan.md",
      "match": "^Status:.*$",
      "count": 1,
      "template": "Status: {{count}} items, {{done}} done. Next: {{next}}. Later: {{later}}."
    }
  ]
}
```

- `path` is relative to the project root.
- `match` is a regex applied with `re.M`.
- `count` is how many lines it **must** match. A mismatch is a hard `ConfigError` from
  both `sync` and `check` — not a warning. That is deliberate: a pattern that has
  silently stopped matching is worse than a loud failure.
- `template` may use `{{next}}`, `{{later}}`, `{{count}}`, `{{open}}` and `{{done}}`.

A target whose file does not exist is reported stale, not an error. `slicer sync --check`
reports drift without writing; `slicer check` includes it.

## Not configurable

The tracking directory name (`.slicer`) and the render output paths
(`render/ROADMAP.md`, `render/ROADMAP.html`, `render/slices/<ID>.md`) are fixed.

The escape hatch is `.slicer/templates/*.md` — `slice.md`, `roadmap.md`, `row.md` and `relay-brief.md`,
copied into your project by `init` and changed with `slicer template`: `list` says which
differ from the built-in text, `show NAME` prints one (`--default` prints the built-in
one), `set NAME --file FILE` or `--stdin` replaces it, and `reset NAME` restores the
built-in text, recreating a deleted file. They are plain `{{key}}` substitution with no
loops, no conditionals and no eval; an unknown placeholder raises rather than rendering
empty, and `set` refuses text that names one (`bad_template`) before it writes anything.
Anything that repeats is flattened before it reaches a template.

The prompts `ai getting-started` and `ai build-roadmap` have a separate escape hatch:
`.slicer/prompts/NAME.md`. Inspect the effective text with `slicer ai show NAME`
(`--default` shows the built-in), replace it with `slicer ai set NAME --file FILE`
or `--stdin`, and remove the override with `slicer ai reset NAME`. Setting the built-in
text also removes the file, so upgrades supply the current built-in instead of pinning
an old copy. Blank text is refused (`bad_prompt`); there are no placeholders or expansion.
Only those two prompts support overrides, not instructions, skills or relay texts.
Overrides are committed and merge as plain Markdown: `check` warns on unknown files
(dotfiles are ignored) or conflict markers without failing. They are never rendered. `init`, `init --force`
and `migrate` create no prompt files and leave existing overrides alone; `setup-git`
and `.gitattributes` need no change.

`relay-brief.md` controls `ai relay-brief`. Its placeholders are `{{id}}`,
`{{title}}`, `{{size}}`, `{{effort}}`, `{{worktree}}`, `{{branch}}`, `{{run}}`,
`{{step}}`, `{{roles}}`, `{{finish_override}}`, `{{commit_title}}`, `{{parallel}}`
and `{{contract}}`. The built-in ENVIRONMENT block is empty: add your interpreter,
test temporary-directory rules and command helpers with
`slicer template set relay-brief.md --stdin`. Existing projects without this file
use the built-in text until they set or reset it; no `init --force` is needed.
The brief does not use the render templates and is not written into `render/`.

Row templates can use `{{discovered_from}}` for the raw source ID (empty when
absent). `{{findings}}` includes the optional `discovered from ID` annotation,
so existing default row templates show provenance without template changes.
The browser roadmap shows the same annotation.

Row templates can also use `{{parent}}` for a sliver's raw parent ID (empty when absent).
`{{findings}}` includes `sliver of ID` in the same way.

## Concurrency

A mutating command holds an advisory lock on `.slicer/lock` for the length of its run, so
concurrent `slicer` processes — a team, or an agent fan-out — serialise instead of racing
into a duplicated id or a half-applied outline. A second writer waits, then fails cleanly
after a timeout (default 5s; set the `SLICER_LOCK_TIMEOUT` environment variable, in
seconds, to change it). Read-only commands never lock. Where `flock` is unavailable the
lock degrades to a no-op. The lock file is not tracked: `init` lists `lock` in
`.slicer/.gitignore`, and every command that takes the lock adds that line if it is missing,
so a project made before this change gets it on its next write. In a linked git worktree the
line goes into the repo's `info/exclude` (as `**/.slicer/lock`) instead, because `.slicer/.gitignore`
is tracked and an edit there would land in the slice's commit; the same holds for the
feedback log and its sidecar. `slicer check` warns while the tracked file
lacks a line, and `slicer setup-git --attributes` on main adds them. A project below the
worktree root keeps the tracked-file behaviour. It is safe to delete when no slicer
is running.
