# Core and overlay: local changes vs. upstream updates

Every install drifts from this repo: you configure it, you tweak the persona, and the bot edits its own
code. `upstream.py` brings new upstream commits in without flattening any of that. It works the same whether
your copy is a git clone, a clone you've edited heavily, or a plain folder of files.

## The split

| layer | what's in it | touched by an upstream merge |
| --- | --- | --- |
| **core** | the files this repo tracks (`bot.py`, the helper scripts, docs) | yes, three-way merged |
| **overlay: config** | `config.json`, `token.txt`, environment variables | never |
| **overlay: state** | everything in the data dir: logs, `*.json(l)` state, `context.db`, `runs/`, `versions/`, `CHANGELOG.md` | never |
| **overlay: your files** | `local/` and any file upstream doesn't ship (your own scripts, notes, tools) | never |
| **overlay: taken-over core** | core files listed in `upstream_skip` (globs) | never |

Install-specific values belong in config, not in code: if you find yourself hardcoding an id or a name into
`bot.py`, add a config key instead (and that key is a good candidate to send upstream).

## How a merge works

`upstream.py` keeps a clone of upstream in `<data dir>/upstream/repo` and remembers the **base**: the upstream
commit your install last took (on the first run, the commit you're in sync with: the merge base if your
folder is itself a clone, else upstream's current head).

When `upstream.py check` sees new commits it builds a **proposal** in `<data dir>/upstream/proposals/<commit>/`
without changing anything. For each file changed between the base and the new head:

| situation | result |
| --- | --- |
| your file is still identical to the base | **clean**: take upstream's version |
| you changed it too, in different places | **clean (merged with local edits)**: `git merge-file` result |
| you both changed the same lines | **conflict**: left alone; port it by hand from `upstream.diff` |
| new upstream, and you have no file by that name | **new**: added |
| new upstream, but you already have a file by that name | **collision**: left alone |
| deleted upstream, or deleted by you | left as it is |
| matches `upstream_skip` or is under `local/` | **skipped** |

`upstream.py apply` takes the proposal: it snapshots the code (`selfupdate.py snapshot`), copies the merged
files in, runs `selfupdate.py check` (and puts everything back if that fails), logs the merge to the
changelog and queues a restart. The supervisor rolls the merge back if the new code dies within 10 minutes.
With conflicts present, `apply` refuses unless you pass `--clean-only`; the conflicting files stay listed
until a later proposal covers them. `upstream.py skip` marks the current head as handled without taking it.

### When it applies without you

- **Right away, if it's very simple**: only docs/pictures, comment/whitespace/docstring-only code (compared by
  AST), or credit/license text. Small diffs with no logic, permission, persona/prompt, safety, config, timing or
  model words get a second opinion from the fast model, which has to call it credit, license or cosmetic.
  Anything else is not simple. `"upstream_auto_simple": false` turns this off.
- **After a timeout**, for everything else that merges clean: the DM says when (`upstream_auto_hours`, default
  36; `0` = only when you say so). `upstream.py hold` stops the timer (for this and later proposals, until
  `apply`, `skip` or `unhold`).
- **Never**: conflicts or collisions, a held proposal, or a base that isn't an ancestor of upstream's head
  (rewritten history, or an install tracking a side branch, where the diff could undo things).

Either way it snapshots first, keeps the exact files it replaced, and DMs you one line afterwards.
`upstream.py rollback` puts those files back and leaves the proposal pending, on hold.

Plain git users can also just `git pull`: the overlay is git-ignored, so a pull only ever touches core
files. `upstream.py` is for installs whose core files carry local edits (self-updates included), where a pull
would stop on a dirty tree.

## Moving an existing customized install onto this layout

1. Copy `config.py`, `upstream.py`, `contribute.py` and `leakcheck.py` into the install, and write a
   `config.json` with its settings (the token can stay in `token.txt`).
2. Move hardcoded install-specific values into config keys where the code allows; whatever stays hardcoded is
   simply a local edit, which the merge preserves.
3. List the core files you've rewritten beyond recognition in `upstream_skip`, along with docs you don't
   want copied in (`README.md`, `docs/*`, `assets/*`, ...).
4. `python3 upstream.py check` once: it records the current upstream head as the base. From then on every
   upstream change arrives as a proposal (see above for which ones apply on their own).
