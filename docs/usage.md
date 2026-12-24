# Using reclaim

## What it looks for

| Category | Where | Selected by default | How it comes back |
|---|---|---|---|
| `.terraform`, `.terragrunt-cache` | under `--root` | if unused for `--older-than` days | `terraform init` (+ `workspace select`) |
| `node_modules` | next to a `package.json` | same | `npm` / `yarn` / `pnpm install` |
| python venvs (`.venv`, `venv`) | folders with a `pyvenv.cfg` | same | recreate the venv |
| `target` | next to `Cargo.toml` / `pom.xml` | same | `cargo build` / `mvn package` |
| `.next`, `.nuxt`, `__pycache__` | under `--root` | same | the next build |
| `build`, `dist` | next to a project file (`Makefile`, `go.mod`, …) | never: review | re-run the build |
| big files | under `--root`, at least `--big-file-gb` | never: review | they don't |
| tool caches | Go, npm, yarn, pip, Homebrew, Playwright, VS Code updater | no | downloaded or rebuilt on next use |
| terraform versions | `~/.terraform.versions` (tfswitch) | if unused 90 days | tfswitch downloads them again |
| browser code-sign clones | your temp folder (macOS) | orphaned ones | the running browser keeps its own |
| docker | `docker system df` | no | rebuild or pull again |
| Trash | `~/.Trash` (macOS), one row per entry | no | it doesn't |
| AI models | LM Studio, Hugging Face cache, Ollama | never: review | download again |
| Time Machine local snapshots | `tmutil` (macOS) | no | they don't; your backup disk keeps its copies |

"Unused" is the newest access or change time of any file inside, so a `.terraform` folder that was
initialised months ago but planned yesterday counts as used yesterday.

Browser code-sign clones: Chrome-family browsers copy their own app into your temp folder at launch so a
background update can't break the running browser. They should delete the copy when they quit. A crash,
force-quit or restart with the browser open leaves it behind, about 1.5 GB each.

AI models: LM Studio is looked for in `~/.lmstudio/models` and `~/.cache/lm-studio/models` (a custom
models folder is not detected), Hugging Face in its hub cache (`HF_HUB_CACHE` / `HF_HOME` are honoured).
Ollama models share layers, so they are listed with `ollama list` and removed with `ollama rm`. When the
server isn't running, reclaim doesn't start it and shows one protected row with the total.

## The whole disk

The main screen accounts for every byte in use on the data volume, not only what reclaim can clean:

```
672.0G used on this disk
CAN CLEAN
 [ ] AI models (review)        14    202.0G
 [ ] trash                     35     42.0G
VIEW ONLY
     apps and their data            121.0G   partial: 3 folder(s) need sudo
     code                            57.0G
     other files in home             55.0G
     macOS, system and other users   27.0G   partial: 160 folder(s) need sudo, 25 blocked by macOS privacy
NOT COUNTED ABOVE
     docker                          62.0G   skipped: Docker is not running (size of its disk image)
     not visible                     77.0G   snapshots, folders that couldn't be read
```

- → opens a view-only row and its folders. reclaim never deletes anything from those rows.
- What the categories list is taken out of the view-only rows, so nothing is counted twice.
- **apps and their data** puts each app together with its folders in `~/Library`, matched by bundle id. A
  folder that only shares the app's name is a guess, and the row says `(by name)`.
- **code** is the usual home folders for it (`git`, `go`, `src`, `projects`, `dev`, …).
- **docker** is its disk image. With Docker running, the docker category says what in it can go.
- **not visible** is the rest: what local snapshots hold, folders that couldn't be read, skipped parts.
  Sizes are like `du`, so APFS clones count each time and rows can add up to more than is used.
- **partial** rows have folders that couldn't be read: `sudo` helps for some, the macOS privacy ones need
  Full Disk Access for your terminal.

`reclaim --rocks` only sizes the disk and prints the tree, without the clean-up scan.

`--skip` leaves parts out (comma separated, or repeated):

| Part | Effect |
|---|---|
| `apps` | `/Applications`, `~/Applications`, `~/Library` and the shared Application Support are not sized |
| `system` | everything outside your home and `/Applications` is not sized |
| `docker` | Docker is not asked what can go; its disk image is still sized |
| `sizes` | no sizing at all, the quickest way to clean |

### How it is read

- Sizing walks the whole volume with four threads (about 40 s for 580,000 folders on an Apple silicon
  laptop, three times faster than one). The progress bar's percentage and time left are estimates from the
  last report; on a first run there is neither. Ctrl-C while it runs skips it and carries on.
- Only names, sizes and other file system metadata are read. **The one exception:** each app's
  `Contents/Info.plist`, from which only the bundle id and name are used. A linked or oversized one is left
  alone, and nothing from it is printed or saved.
- `.ssh`, `.aws`, `.gnupg`, `.azure`, `.kube`, `gcloud`, app bundles and media libraries show as one total.
  Their contents are not listed or saved.
- Cloud folders that aren't downloaded are not entered, so nothing gets fetched.
- Entries under 100 MB only count in their parent.

### What grew

Each run saves folder sizes to `~/.local/state/reclaim/reports/` and shows what changed by 500 MB or more
since the newest report from an earlier day (or the previous run, if there is none).

- Reports hold folder names and sizes only, no file names, and only you can read them.
- Kept: the last 7 days that have a report, and per day the first one and the two latest. Older ones are
  removed automatically.
- A run with `--skip apps` or `--skip system` saves no report: the skipped part would look freed.
- Runs with different access (sudo, Full Disk Access) see different folders; reclaim warns when that may
  explain a change.

## Where the space is (macOS)

`df` on your data volume shows only that volume's use, while free space is shared by every volume on the
disk, so used plus free falls short of the disk size. The report starts with the whole disk (the APFS
container that holds your home folder), and `i` in the picker shows the same:

```
where the space is   disk 460.0G
  data        265.0G   your files, apps and local snapshots
  swap         60.0G   55.0G of 59.0G in use, RAM 36.0G, up 66d
  macOS        23.1G   System 12.0G, Preboot 10.0G, Recovery 1.0G, Update 85.0M
  free        111.0G   plus purgeable 55.3G macOS frees on demand (snapshots, caches)
  swap is high: restarting what holds the memory, or a reboot, frees it
  most memory: fseventsd 63.0G (pid 571), com.apple.Virtua 5.9G (pid 4242), …
```

- **data**: the volume with your files. Its size includes what local snapshots hold.
- **swap**: macOS's swap files. They grow under memory pressure and shrink only when that memory is freed.
  When swap passes a quarter of your RAM, the processes holding the most memory are listed. One holding far
  more than it should is probably leaking: restarting it, or a reboot, frees the swap.
- **macOS**: the system, boot, recovery and update volumes. Nothing to clean there.
- **free** is what `df` shows as available. **Purgeable** is macOS's own estimate of what it can free on
  demand: local snapshots, caches apps marked purgeable, and similar. Finder counts it as free, `df` doesn't.
  macOS doesn't tell how much each local snapshot holds (only Disk Utility shows that), so snapshot rows
  have no size.

## Item states

| State | Colour | Meaning |
|---|---|---|
| preselect | green when selected | safe, and unused long enough to be selected by default |
| optional | plain | safe, but recent or costly to get back; off by default |
| review | yellow | may hold real files; off by default, check before selecting |
| protected | red | in use, active, or not yet backed up; cannot be selected |

Examples of protected items: the browser clone a running browser has open, the terraform binary `terraform`
points at, a snapshot newer than your last completed backup or in use by a running backup, Docker volumes.

## Safety rules

- Nothing is deleted without a confirmation that lists what goes and which commands run. The exception is
  reclaim's own old size reports, removed as described above.
- Scans read metadata, not file contents (apart from apps' `Info.plist`), and run no command that prints
  environment variables.
- Deletions are permanent (not to the Trash).
- Right before each deletion the path is checked again: it must still exist, must not be or go through a
  symlink, must sit inside the folder it was found in, must keep its name, and must not be a top-level folder.
- Caches with their own clean command are cleaned with that command (`go clean -cache`, `brew cleanup -s`, …).
- The clean-up walk never enters `.git`, `node_modules`, `site-packages`, app bundles or media libraries,
  other file systems, the Go module cache, or hidden folders and `~/Library` directly under your home folder.

## Permissions

Folders the scan can't read are counted and reported after the scan:

- **permission denied**: run with `sudo` to include them. The picker offers to re-run itself with sudo.
- **blocked by macOS privacy protection**: sudo doesn't help. Give your terminal Full Disk Access in
  System Settings > Privacy & Security.

Under sudo, reclaim still works on your files: it uses your home folder, and runs `go`, `npm`, `brew` and
`docker` as you.

## Options

```
--root DIR        where to look for project leftovers and big files (repeatable; default: home folder)
--older-than N    preselect project leftovers unused for more than N days (default 7)
--big-file-gb N   list files of at least N GB for review (default 1)
--no-big-files    skip the big-file listing
--dry-run         scan and print a report; never deletes
--rocks           only size the disk and show what changed since the last report; never deletes
--skip PARTS      leave parts out: apps, system, docker, sizes
--json            with --dry-run or --rocks: JSON
--limit N         with --dry-run or --rocks: rows per category or folder (0 = all, default 10)
```

## Keys

| Key | Categories screen | Inside a category |
|---|---|---|
| ↑ ↓, j k, PgUp PgDn, g G | move | move |
| space | select the category's safe items | toggle the item and move down |
| a | select all safe items everywhere | select every selectable item, review included |
| → or Enter | open the category or view-only row | open a folder in a view-only row |
| ← or Esc | | back to categories |
| s | | sort by size, age or name |
| c | clean the selection | clean the selection |
| i | where the space is | where the space is |
| q | quit | quit |

## Notes

- Freed space can look stuck when Time Machine local snapshots exist: they hold files deleted since they were
  taken. After cleaning, reclaim says so; delete the snapshots covered by a completed backup, or wait for
  macOS to drop them (24 hours, or sooner when space runs low).
- Docker Desktop may take a while to shrink its disk image after a prune.
