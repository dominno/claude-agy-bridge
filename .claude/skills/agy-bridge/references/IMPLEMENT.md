# Implement code with AGY

`implement` gives Antigravity an explicit snapshot of project files. AGY can edit the private copy, and the bridge
calculates a Git patch from the resulting files. The AGY session permits file edits and blocks shell tools. An optional
check runs offline on a separate copy of the exact candidate bytes. Failed checks can trigger two more AGY turns in
the same conversation.

## Set up the worker

Both platforms need Git, an AGY CLI native binary at version 1.5.16 or later in major version 1, and the root of a Git
checkout whose Git directory is inside the checkout. The worker runs `agy --version` inside the sandbox before sending
a task. [Recorded compatibility and evidence](COMPAT.md).

- **Linux:** Bubblewrap 0.8.0 or later (the sandbox passes `--disable-userns`; Ubuntu 22.04 ships 0.6.x, and Debian 11
  and RHEL 9 also ship older versions; Debian 12+/Ubuntu 24.04+ qualify) in `/usr/bin` or `/bin` and working
  unprivileged user namespaces. Use a Linux host or VM with working user namespaces if your container disables them.
  In Docker, Bubblewrap needs `--security-opt seccomp=unconfined --security-opt apparmor=unconfined --security-opt
  systempaths=unconfined` (the default profile blocks namespaces and masks `/proc`); a VM avoids that.
  AGY sees the tree at `/workspace` and the profile at `/home/agy`.
- **macOS:** `/usr/bin/sandbox-exec` (part of macOS; measured on macOS 13 with AGY 1.5.17). AGY runs under a
  generated default-deny Seatbelt policy with its real paths: `HOME` is the dedicated profile, the working directory
  is the private job tree, and `TMPDIR` is `<profile>/tmp` (created with mode 0700). It may read the operating system
  libraries and its own binary (the resolved path, e.g. the target of `~/.local/bin/agy`), read and write only the
  job tree and the profile, execute only that binary (no fork, no shell, no `/usr/bin/security`), and use the
  network. Everything else in your home folder, including the source repository, `~/.ssh`, `~/.gemini`,
  `~/.config`, `~/Library/Keychains` and the login Keychain, is unreadable. Details and the differences from
  Bubblewrap: [threat model](THREAT_MODEL.md#macos-sandbox-exec-backend).

Other systems are refused (`implement requires Linux with Bubblewrap or macOS with sandbox-exec`).

### Authenticate the dedicated profile

Create a dedicated profile outside the project, your home's tool folders and the bridge's job directory, then sign it
in once with the Google account (subscription) you want jobs to use. AGY keeps that sign-in as files inside the
profile, which is what the sandbox exposes:

```sh
mkdir -m 700 "$HOME/agy-implementation-profile"
HOME="$HOME/agy-implementation-profile" agy    # sign in once in the browser, then quit
```

Measured with AGY 1.5.17 on macOS: the sign-in is stored in `<profile>/.gemini/antigravity-cli/antigravity-oauth-token`
(plus `<profile>/Library/Application Support/antigravity/credential-user-scope`). AGY first tries the OS credential
manager (on macOS it runs `/usr/bin/security`); inside the sandbox that is denied, and AGY falls back to the
file-based token. The sandbox never grants Keychain access, and your normal AGY login in the login Keychain is not
used. On first use AGY also writes `.gemini/config` with its defaults (an empty MCP file, the built-in `swarm`
plugin switch, a migration marker and the default CLI project); the profile check accepts exactly those defaults and
refuses any other content there.

For API-key authentication instead, set `GEMINI_API_KEY` in the invoking environment and pass `--gemini-api-key`.
The bridge forwards only that variable into the sandbox (never on the command line) and selects the Gemini model
provider in that session. [AGY authentication](https://antigravity.google/docs/install?tab=cli).

Install `agy-bridge` with `python3 -m pip install /path/to/claude-agy-bridge` in your virtual environment, or use
the skill's `scripts/agy-bridge` in place of `agy-bridge` below. From your
Git project, check the isolated worker startup. This probe only runs `agy --version` inside the sandbox
(Bubblewrap or `sandbox-exec`). It does not submit a job or check the profile's authentication.

```sh
agy-bridge doctor --implementation --repo "$PWD" --profile "$HOME/agy-implementation-profile"
```

## Preview and submit

```sh
agy-bridge jobs start --dry-run \
  --glob 'src/**/*.py' --glob 'tests/**/*.py' --file pyproject.toml \
  --write-dir src --write-dir tests \
  --check '["python3", "-m", "unittest", "discover", "-s", "tests"]' \
  -- 'Fix the parser bug and cover it with a regression test.'
```

Review the manifest and `files_not_sent`. The snapshot uses the current bytes of the selected files, including dirty
or untracked inputs that match your selection, and records the current Git `HEAD`. Include the source, test, and
configuration files needed by the check. Submission can send the task and selected files to Google for processing.

Submit the same command without `--dry-run` and include the profile. This example uses API-key authentication and
assumes `GEMINI_API_KEY` is already set in your environment; omit `--gemini-api-key` for a signed-in profile:

```sh
job_id=$(agy-bridge jobs start \
  --profile "$HOME/agy-implementation-profile" --gemini-api-key \
  --glob 'src/**/*.py' --glob 'tests/**/*.py' --file pyproject.toml \
  --write-dir src --write-dir tests \
  --check '["python3", "-m", "unittest", "discover", "-s", "tests"]' \
  -- 'Fix the parser bug and cover it with a regression test.' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["job_id"])')
```

A job accepts up to 500 regular text files, 1 MiB per file, and 8 MiB total. The snapshot preserves executable bits.
Automatic AGY customizations, secret-shaped input, links, and special files are filtered or refused. With no
`--write-dir`, the bridge exports changes to existing staged files only. Each `--write-dir` authorizes the subtree,
including new files. Use `--write-dir .` for the full isolated tree. The bridge validates the authorization against
the actual change inventory.

Some paths are never part of an implementation workspace, never exported as changes and refused again at apply time,
because an edit there would steer the next coding agent or run code on checkout, commit or open: the AGY
customization roots `.agents/`, `.agent/`, `_agents/` and `_agent/`, `AGENTS.md`, `AGENTS.override.md`, `GEMINI.md`,
`CLAUDE.md`, `CLAUDE.local.md`, `.claude/`, `.cursorrules`, `.cursor/`, `.windsurfrules`, `.windsurf/`, `.clinerules`,
`.roo/`, `.kiro/`, `.github/copilot-instructions.md`, `.github/instructions/`, `.github/prompts/`, `.mcp.json`,
`.agy-bridge.json`, `.gitmodules`, `.envrc`, `.direnv/`, `.vscode/`, `.idea/`, `.githooks/`, `.husky/`,
`.pre-commit-config.yaml` and `.devcontainer/`. Names match at any depth (a `sub/CLAUDE.md` or
`sub/_agents/rules/a.md` is refused too); the `.github/...` entries match from the repository root. CI files such as
`.github/workflows/` stay editable, so review them in the patch like any other change. Repository deny rules in
`.agy-bridge.json` add to this list.

Added or modified files may not gain terminal control or invisible characters:

- C0 controls other than tab and newline, a carriage return not followed by a newline, DEL and C1 controls;
- the bidirectional overrides and isolates U+202A-U+202E and U+2066-U+2069;
- invisible Unicode (`core.text.is_invisible`): every format (Unicode category Cf), line and paragraph separator (Zl/Zp,
  including U+2028 and U+2029), private use (Co) and surrogate (Cs) code point, which covers among others U+00AD,
  U+061C, U+0600-U+0605, U+180E, the zero-width and format characters U+200B-U+200F, U+2060-U+2064 and
  U+206A-U+206F, U+FFF9-U+FFFB and U+FEFF (allowed only at offset 0 of a file as a byte order mark); plus U+034F,
  the Hangul fillers U+115F, U+1160, U+3164 and U+FFA0, U+17B4/U+17B5, U+1D173-U+1D17A, variation selectors
  U+FE00-U+FE0F and U+E0100-U+E01EF, and tag characters U+E0000-U+E007F.

A line holding such characters is tolerated only when an identical line already exists in the
original file (each original line covers one copy); any other such line, including an existing escape swapped for a
different one on the same line, refuses the export (and the apply) and the refusal names the file, line and first
code point (for example `U+E0041`), never the raw character. When `jobs patch` writes to a terminal, any remaining
non-printable character is shown as an escape such as `\x1b` and invisible characters as `\u{200b}`; written to a
pipe or file it still shows the invisible class as `\u{XXXX}` markers and keeps every other byte. Pass `--raw` for
the exact bytes whose SHA-256 `jobs apply --sha256` expects.

Answers from AGY (delegate output, queue result files and the check-output tail of implement jobs) have the same
invisible characters removed; when any were removed a final line says `note: N invisible Unicode characters
removed` (in `--cite` mode the note is a diagnostic on stderr, so it never counts as an unverified line).

## Inspect and resume

List jobs to find the ID if you closed the submitting session. Add `--active` for currently running work and `--json`
for a versioned machine-readable result. With no `--repo`, the listing covers implementation jobs for your user.

```sh
agy-bridge ps
agy-bridge jobs list -C "$PWD" --json
agy-bridge jobs show "$job_id"
agy-bridge jobs patch "$job_id"
agy-bridge jobs cancel "$job_id"
agy-bridge jobs resume "$job_id"
```

Submission starts a detached local worker and returns a job ID. Use `--foreground` for a synchronous exit code.
The host and worker must keep running. The defaults are 25 minutes per AGY turn and two hours per invocation.
Set `--turn-timeout` or `--job-timeout` at submission. The bridge can finish processing a patch after stopping AGY.
A resume starts a fresh invocation and continues the same working copy and saved AGY conversation when available.
Cancellation, timeout, quota exhaustion, and worker interruption retain the copy. A partial patch is available once
the worker has validated and saved it. `worker_active` and `cancel_requested` in `jobs show` distinguish a
running job from an interrupted worker or a pending cancellation. For API-key jobs, supply `GEMINI_API_KEY` in the
resume environment as well. If subprocess cleanup could not be confirmed, verify that the old process has stopped
and start a new job.

`verified` means the configured check passed against the captured patch. `ready` means the job produced a patch without
a configured check. `checks_failed` includes the last nonzero check result. The check uses the supplied JSON argv, a
system or workspace-relative executable, and a separate offline sandbox (Bubblewrap on Linux; on macOS the
`sandbox-exec` profile used for grading, which denies networking, process creation and other executables, so a check
that starts subprocesses fails there). Review changes to any files that
define the check along with the rest of the patch. A `verified` job records `check_inputs_changed`: the changed
paths that are an argv path of `--check` (argv[0] included, normalised) or lie under one (`pytest tests` covers
`tests/test_x.py`; a bare `.` does not count), a file named `conftest.py`, `pytest.ini`,
`tox.ini`, `setup.cfg`, `pyproject.toml`, `noxfile.py`, `setup.py`, `package.json`, `Makefile`, `GNUmakefile`,
`makefile`, `justfile`, `sitecustomize.py` or `usercustomize.py`, a `*.pth` file, or a file under
`.github/workflows/`. When the list is not empty, `jobs show` (JSON `warning` field and stderr) and `jobs list` print
`WARN check inputs changed by the agent: <paths>; review them before trusting verified`: the agent may have made
the check pass by changing the check itself, so review those files first. The phase stays `verified`. Put required tools on the host
software image and include the project inputs explicitly. CPU, memory, and disk limits depend on the host. The AGY
sandbox allows provider network access and the isolated writable profile. On Linux it uses bwrap `--share-net`, the
host network namespace; on macOS the Seatbelt policy allows `network*` the same way. The agent can reach host loopback services, the local network, cloud instance metadata
(`169.254.169.254`) and local Unix sockets (on Linux abstract-namespace sockets such as X11 and some D-Bus buses).
Only AGY's session policy, which denies
its command, URL and MCP tools, keeps it from using them. Run implementation jobs in a VM or container without
sensitive loopback services, and on cloud VMs enforce IMDSv2 with hop limit 1
([network exposure](THREAT_MODEL.md#network-exposure-of-the-agy-agent)). The private job directory under
`~/.agy-bridge/implement/` keeps the files, patch, and state. A failed check's status may include a filtered excerpt of
its output. Remove completed job directories when you no longer need their artifacts: `agy-bridge jobs remove
"$job_id"` for one job, or `agy-bridge jobs prune --older-than 7d --dry-run` to list old finished jobs before pruning.
An unapplied `ready`/`verified` job or an unfinished one needs `--force`; a running worker is never removed.
[Full command and status reference](CLI.md#implementation-jobs).

## Apply after review

```sh
patch_path=$(mktemp)
agy-bridge jobs patch "$job_id" --raw > "$patch_path"
cat "$patch_path"
```

For a `ready` or `verified` job, apply only after reviewing the displayed diff. Compare the SHA-256 of the reviewed
file with `patch_sha256` from `jobs show`:

```sh
reviewed_patch_sha256=$(sha256sum "$patch_path" | cut -d ' ' -f 1)
# macOS has no sha256sum by default: reviewed_patch_sha256=$(shasum -a 256 "$patch_path" | cut -d ' ' -f 1)
agy-bridge jobs apply "$job_id" --sha256 "$reviewed_patch_sha256"
git diff
```

The apply command checks the base commit and original content and mode of each affected file. It rejects existing
paths where the patch adds files and prepares exact result bytes before publishing them. If application is interrupted,
repeat the same explicit `jobs apply` with the reviewed hash. Recovery checks the recorded original and resulting
files and refuses a path that has diverged from both. Finish concurrent local editing before applying. Use Git to
inspect, stage, and commit the resulting working-tree changes.

## Shell mode: work in a git worktree with commands (macOS)

The snapshot mode above stays the default. Shell mode is for tasks that need a shell (run the tests, render and
look at an output, follow a large import tree) and is a deliberate trust change: AGY gets its command tool and runs
programs on the host, inside a Seatbelt policy, with network access for its provider.

```sh
git worktree add ../project-task -b task          # a clean linked worktree; never the main checkout
agy-bridge jobs start --dry-run --worktree "$PWD/../project-task" --shell -- 'Fix the parser bug and run its tests.'
agy-bridge jobs start --worktree "$PWD/../project-task" --shell \
  --profile "$HOME/agy-implementation-profile" -- 'Fix the parser bug and run its tests.'
```

- **Where it works.** AGY's working directory is the worktree itself (no copy, no file or size limits). The
  worktree must be a clean linked worktree (`git worktree add`): no staged, unstaged or untracked changes, so the
  job's diff holds only the agent's work. The main checkout is refused. The shell can read the repository's Git
  configuration, so it is checked against an allow-list. Accepted sections: `core`, `remote`, `branch`, `user`,
  `extensions`, `gc`, `pull`, `push`, `fetch`, `init`, `worktree`, `pack`, `index`, `feature`, `color`, `advice`,
  `rebase`, `merge`, `diff`, `status`, `log`, `commit`, `tag`, `rerere`, `alias`, `i18n`, `help`, `apply`, `blame`,
  `column`, `url`, `http`, `lfs`, `safe`. Any other section is refused (`filter`, `include`, `includeIf`,
  `credential`, `protocol`, `submodule`, `sendemail`, `gpg`, `difftool`, `mergetool`, `uploadpack`, a tool's own
  section). Inside the accepted sections, refused: any key whose last part names a command, program, proxy, helper,
  driver, hook, password, token, secret, `uploadpack`, `receivepack`, `vcs`, `textconv`, `external`, a cookie
  file, an extra header or a client key or certificate; `core.worktree`, `core.gitProxy`, `core.alternateRefsCommand`,
  `core.sshCommand`, `core.askPass`, `remote.*.promisor`, `remote.*.partialCloneFilter`, `extensions.partialClone`,
  `merge.*.driver`, `diff.*.command`/`textconv`, `core.pager`, `core.editor`, `lfs.customtransfer.*` and
  `lfs.standaloneTransferAgent`. Settings that would hide a change from the reviewed diff are accepted only with
  their harmless value: `core.sparseCheckout`, `core.sparseCheckoutCone` and `index.sparse` must be false,
  `core.fileMode` true and `core.autocrlf` false. Also refused: user information in a URL (an SSH user name alone
  such as `ssh://git@host` is fine), any URL with a query string and the `ext::`/`fd::` remote helpers. As a second
  line, the scan treats a path tracked at the base commit as covered by the diff only while its type and mode are
  unchanged; any other change Git did not export is scanned like an ignored file. The check runs when the job is created, again
  when each turn starts, before each export and at `jobs apply`; a refused key is named without its credential.
  Repositories with submodules (a gitlink or `.gitmodules` at the base commit) are refused: Git would run a second
  Git inside each submodule with that repository's own configuration. Every Git command the bridge runs on the host
  has hooks, fsmonitor, every transport (so no lazy fetch and no remote helper) and submodule recursion switched off
  (`-c core.hooksPath=/dev/null -c core.fsmonitor=false -c protocol.allow=never -c submodule.recurse=false`,
  `GIT_NO_LAZY_FETCH=1`, status with `--ignore-submodules=all`), and diffs never run external diff or textconv
  programs.
- **What AGY may do.** Edit files and run commands. Its session settings allow the `command` tool and still deny
  URL tools, MCP and `unsandboxed`. `--file`, `--glob`, `--check` and `--gemini-api-key` are refused in shell mode
  (commands would see an API key; use a signed-in profile). `--write-dir` still limits where changes may be; the
  default is the whole worktree.
- **The result.** After the turn the bridge records the worktree's diff against the base commit (tracked and new
  files, `.gitignore` respected, binary-safe) through a private temporary index, so the worktree's index, branch and
  files are never touched by the bridge. The diff is checked like a snapshot patch (agent customization paths,
  symbolic links, nested repositories, terminal controls and invisible Unicode, key-shaped strings) and saved as
  `patch-<sha256>.diff`. `jobs patch` shows it. The changed files are already in the worktree: `jobs apply <id>
  --sha256 <hash>` only confirms that the worktree still holds exactly the reviewed diff and marks the job
  `applied`. It does not make the agent's worktree safe to work in.
- **Verify and commit on a fresh checkout of the reviewed diff, never in the agent's worktree.** The agent could
  leave programs in ignored folders (`node_modules/.bin`, `.venv/bin`, `dist/`, `__pycache__`) or hooks that a
  check, a build or a `git commit` run there would execute outside any sandbox. Make a new worktree at the base
  commit, `git apply` the reviewed `jobs patch <id> --raw` there, run the checks, commit there, run
  `jobs apply <id> --sha256 <hash>` to record the review, and then remove the agent's worktree:

  ```sh
  git worktree add -b task-reviewed ../check-task <base_commit>
  agy-bridge jobs patch <id> --raw > /tmp/task.diff && git -C ../check-task apply --index /tmp/task.diff
  (cd ../check-task && <the task's checks>) && git -C ../check-task commit -m '<message>'
  agy-bridge jobs apply <id> --sha256 <hash>
  git worktree remove --force <agent worktree>
  ```
- **Ignored paths.** The bridge inventories the whole worktree, ignored paths included, before the turn and compares
  it after the turn. Outside the reviewed diff, any new or changed `.git` entry, agent customization path (also one
  built elsewhere and moved in), symbolic link, executable or set-ID file fails the job (`worktree_refused` in
  `jobs show`). New Python bytecode (`.pyc`) is refused too: the shell runs with `PYTHONDONTWRITEBYTECODE=1`,
  so a bytecode file was written on purpose. Nested repositories (a `.git` moved in from elsewhere) are refused
  before the bridge runs any Git command on the worktree, and a worktree that holds a nested repository before the
  first turn is refused. Every other changed file in an ignored path that is not plainly inert data (`.txt`,
  `.log`, `.md`, `.csv`, images, audio, video, `.map`; but `CMakeLists.txt` and `requirements*.txt` count as
  loadable) is always listed in `ignored_changes`, because something
  could load or run it (scripts, libraries, `.json`, `.toml`, `.cfg`, a `Makefile`, an extensionless file a shell
  could source); more than 500 of those fail the job. Inert files, new folders and removed entries are listed up to
  20, and everything is counted in `ignored_changes_total`. None of it is in the patch. The scan runs even when the
  export fails, and a scan that cannot finish (a folder it cannot list, too many entries) refuses the job. The inventory is taken once, before the
  first turn, and kept in the job folder: every later turn (`jobs resume`) is compared with it, so a second turn
  cannot launder what the first one left. A job with `worktree_refused` or `worktree_untrusted` cannot be resumed
  or applied; discard that worktree. A refusal also wins when the turn itself failed or timed out.
- **Processes.** During the turn the bridge records the process tree it started (its children and their children,
  by parent, user and start time). After the turn it stops the recorded processes that still run and fails the job
  when one cannot be stopped. It never signals a process it has not recorded. A process that left the tree before
  it was recorded (fork, `setsid`, fork) is found by the turn's own sandbox policy and is not signalled: the job
  fails closed (`failure_kind: survivor_untrusted`, `worktree_untrusted: true`). Discard that worktree and start
  again in a fresh one. A recorded process counts as a parent only while it still runs with its recorded start
  time, so a reused PID never makes an unrelated process look like the job's. The detection takes several passes
  over the process table, so a process that keeps forking new PIDs is caught. `jobs apply` repeats the check, and the export, just before it marks the job `applied`.
- **Platform.** macOS with `/usr/bin/sandbox-exec` only; Linux refuses shell mode for now. Do not pass AGY's own
  `--sandbox` flag: a nested `sandbox-exec` is denied by the policy.

### The shell sandbox

The policy is default-deny, like the snapshot agent policy ([threat model](THREAT_MODEL.md#shell-mode---worktree---shell)):

- **Writes** only inside the worktree, the dedicated profile (its `tmp/` is `TMPDIR`) and `/dev/null` and terminals.
  Even there, writes to any `.git` entry and to the agent customization paths listed above are denied (and the
  ignored-path inventory catches the same names moved in from elsewhere).
- **Reads** of the worktree, the profile, the worktree's Git directories (read-only, so `git status`, `git diff` and
  `git log` work and `git add`, `commit` or `stash` fail), the operating system libraries, the toolchain and the
  configured read-only paths. Nothing else in your home folder is readable.
- **Programs**: the operating system tools (`/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`, `/usr/libexec`), the system Git
  (Command Line Tools or Xcode) and the configured toolchain. Read-only paths are read, never run, and their
  libraries are never loaded as code. A program in the worktree or the profile does not run by default (a program
  the agent writes, or a copy of a system binary), and no file there is mapped as code (a native module in the
  worktree, such as a `.node` addon or a `.so` extension, does not load); scripts there still run through their
  interpreter (`bash script.sh`, `node script.js`, `python3 -m pytest`). The owner can allow both with
  `worktree_exec` (below). Denied even there: `security`, `ssh`, `scp`, `sftp`, `ssh-add`, `ssh-agent`, `osascript`,
  `open`, `sudo`, `su`, `launchctl`, `sandbox-exec`, every `git-credential-*` helper and `git-remote-http(s)`.
- **Always denied** (after every allowance): `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.gemini`, `~/.config`, `~/.claude`,
  `~/.codex`, `~/.docker`, `~/.kube`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.gitconfig`, `~/.git-credentials`,
  shell histories, `~/.agy-bridge`, `~/Library/Keychains`, cookies, mail, messages and app containers; anywhere,
  files named `.env*` or `*.env`, `npmrc`, `id_rsa*`/`id_ed25519*`-style keys, and under `/Users`, temp folders and
  volumes `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.p8` and keychains; anywhere, `credentials*.json`, `*.tfvars`,
  `*.tfstate*`, `.dev.vars`, `.vault-token` and `.secret`/`.secrets` folders.
- **Unix sockets**: none by default (ssh-agent and other launchd sockets, databases, editor helpers, Docker). The
  shell may bind and connect only to sockets inside the worktree and the profile, and connect to name resolution
  (`/private/var/run/mDNSResponder`). TCP and UDP are not limited (see the threat model).
- **Environment**: `HOME` is the profile; `PATH` is the configured toolchains' `bin` folders, then the system
  tools; Git runs with no system or global configuration, no prompts and no optional locks.

### Configure the toolchain

By default the shell can run only the operating system tools and the system Git. Everything else, such as a
language runtime or a project's virtual environment, is configuration held by the owner in
`~/.agy-bridge/shell.json` (mode 0600, outside every repository), never in the repository: a repository is
untrusted input to a shell-mode agent, so a file inside it must not widen the sandbox. The repository's
`.agy-bridge.json` can still only add deny rules.

```json
{
  "toolchain": ["/opt/runtimes/node-22"],
  "read_only": [],
  "repositories": {
    "/Users/me/src/example-project": {
      "toolchain": ["/Users/me/src/example-project/.venv"],
      "read_only": ["/Users/me/src/example-project/node_modules"],
      "worktree_exec": false
    }
  }
}
```

- `toolchain` entries are folders whose programs the shell may read and run. A program path names its folder.
  Outside the home folders a `bin` folder names the installation above it (so `/opt/runtimes/node-22/bin/node`
  allows `/opt/runtimes/node-22`, including its `lib/`); inside a home nothing widens, so name the installation
  folder itself (`/Users/me/.nvm/versions/node/v22.11.0`, not its `bin/node`, when its `lib/` is needed). The
  entry's `bin` comes first on `PATH`. A virtual environment also allows the interpreter installation its
  `bin/python` resolves to.
- `read_only` entries are extra paths the shell may only read, for example dependencies a linked worktree reaches
  through a symbolic link into the main checkout. Their programs do not run and their native libraries do not
  load; put a folder whose programs or native modules are needed in `toolchain` instead.
- `repositories` keys are main checkouts; their entries apply to every linked worktree of that repository.
- `worktree_exec` (default `false`, top level or per repository) lets the shell run programs from the worktree
  itself. Keep it off unless a task needs it: on macOS 13 a copied system binary started from a writable folder
  under `sandbox-exec` can hang in the kernel (state `UE`) and cannot be stopped, and a program the agent wrote
  runs directly.
- `--toolchain PATH` and `--read-only PATH` add entries for one job.
- Refused entries: `/`; shared system roots and folders above them (`/Library`, `/System` and everything under
  `/System/Volumes`, `/Users`, `/Volumes`, `/usr`, `/usr/local`, `/opt`, `/private`, `/private/var`, `/tmp`, ...);
  the per-user temporary and cache folders under `/private/var/folders` (only a folder inside your temporary folder
  may be named); a home folder or any folder above it; any folder directly in a home (`~/Documents`, `~/src`,
  `~/.local`); `~/Library` and everything in it; `~/.cache`, `~/.local/share`, `~/.local/lib` and
  `~/.local/state`; the profile or a folder above it; the bridge's own `~/.agy-bridge`; anything inside a private
  home folder listed above; and any path with a `.env*` component. A toolchain or read-only entry that resolves
  into the worktree is refused.

`jobs start --dry-run --worktree ... --shell` prints the plan (`toolchain`, `read_only` and the validated
`sandbox_toolchain`/`sandbox_read_only` lists) without starting anything.

## Remote execution options

Run `agy-bridge` from a Linux or macOS host you can reach via SSH if you need a job to continue after disconnecting your
laptop. Keep the checkout and the dedicated AGY profile on that host. Use `jobs show` and `jobs patch` there to
inspect the result. Applying with `jobs apply` changes the checkout on that host.

Google's [Remote Control](https://antigravity.google/docs/remote-control/?tab=cli) exposes an interactive AGY
session on a running host through a browser. [Remote Agents](https://antigravity.google/docs/remote-agents?tab=cli)
runs in the cloud, using the sources attached to a remote project. An unavailable project identifier can cause
the CLI to open the default project. Check the selected project before entering a task. Remote Agents does not
support `--print`. Both modes require Google Account sign-in. `implement` uses the local worker (Linux or macOS).

For **read-only** tasks the bridge can use Remote Agents: `delegate --remote-agent [--remote-project NAME]` (also on
`dry-run`) inlines the checked files into the prompt, drives agy's terminal UI on a pseudo-terminal from an empty
folder and reads the framed reply off the screen. It refuses to paste when agy reports the requested project as not
found. Editing on a remote agent is not supported: the remote environment runs tools without asking, and there is no
patch channel back that the bridge could check. See [CLI.md](CLI.md#remote-agent) and the remote-agent section of
[THREAT_MODEL.md](THREAT_MODEL.md). [AGY sign-in change](https://github.com/google-antigravity/antigravity-cli/releases/tag/1.5.12).
