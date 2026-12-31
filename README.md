# git-py

**English** · [Русский](README.ru.md)

By [Aleks-Che](https://github.com/Aleks-Che) · [GitHub repository](https://github.com/Aleks-Che/git-py)

git-py is a desktop Git client for local repositories and working trees on SSH servers.
Explore commit history, review diffs, stage individual lines, and resolve conflicts
without switching applications. Each repository tab keeps its own selection,
commit draft, and undo history.

[Installation](#installation) · [Features](#features) · [Requirements](#requirements) · [Settings](#settings) · [Development checks](#development-checks)

## Installation

Install Python 3.10 or later and make sure Git is on your `PATH`.
Clone the project and run the commands for your platform from the project directory.

```bash
git clone https://github.com/Aleks-Che/git-py.git
cd git-py
```

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m src.main
```

If `python -m src.main` already works, you can also double-click
[run_windows.cmd](run_windows.cmd) or run `.\run_windows.cmd`. The script switches
to the project directory and uses `python` from your current environment's `PATH`.
If startup fails, the window stays open so you can read the error.

**Linux and macOS**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m src.main
```

To skip the development tools, use `-m pip install -e .` in the install step.
The entry point is `src.main`. There is no separate `git-py` command yet.

### First steps

Choose **File → Add Repository…** or click **+** next to the repository tabs.
Both open the same dialog. Choose **Open local…** (`Ctrl+O`) for a local folder,
**Open remote…** for an SSH connection, or **Clone…** to clone a repository.
Click the **×** on a tab to close it.

To create a repository, choose **File → Init New Repository…**.
In **File → Settings…**, set the author's name and email, select SSH keys, or use
your global Git settings. In a local tab, the **Repository** menu groups commands
for history, patches, and remotes. In an SSH tab, use **Remotes…** to manage remote
URLs. Press `Ctrl+K` to find a command by name.

To create a tag, right-click a commit or branch in the graph, choose
**Create tag here…**, and enter a name. The local tag points to the selected commit
or branch tip, including the tip of a remote-tracking branch. You can undo and redo
tag creation.

## Features

### Commits and changes

- **Commit graph.** Branches and tags appear to the left of the graph. In a narrow
  panel they move below the commit message. A diamond marks a merge. Click a
  branch label in a local repository to highlight its ancestors, press `Esc` to
  clear the highlight, or click `+N` to see the other branches at that commit.
- **History navigation.** Use `↑` and `↓` to select a row. The footer shows the
  selected commit and lets you jump to a parent or `HEAD`. Its arrows page
  through history. The range excludes WIP and stashes. Press `Ctrl+F` to search
  history or `Ctrl+K` to open the command palette.
- **Preparing a commit.** Select the WIP row to open `Changes`. The two lists
  show added and removed lines separately for staged and unstaged changes.
  Click a file to see its diff. Use `+` to stage it or `−` to unstage it.
  Enter a summary and press `Ctrl+Enter` in the commit form to commit.
- **Reviewing a commit.** Select a commit in the graph to see its message,
  author, and changed files. Click the short SHA to copy the full hash.
  The `+` and `−` columns count lines relative to the first parent.
  Dashes indicate binary files or unavailable counts. Click a file to view
  its diff, then click it again to return to the graph.
- **Working tree.** Stage or unstage files and individual diff lines, review changes,
  create commits, ignore files, and discard edits. `Discard All Tracked` leaves
  untracked files intact. Select an untracked file explicitly to discard it.
  The group shares one Undo entry and one backup size limit (1 MiB by default).
  The app rejects operations that exceed the limit.
- **Amending the last commit.** Enable `Amend last commit` in the WIP panel, choose
  `Repository → Amend Last Commit…`, or use `Ctrl+K`. With a clean index, you can
  edit just the message. `Review amend` shows the target SHA, author, new message,
  and all staged paths. A warning appears if a remote-tracking ref can reach the
  commit. Amending does not push changes. It preserves the author and parents
  and takes the committer identity from your settings. Turning off amend mode or
  completing the amend restores your regular draft. Both SHA-1 and SHA-256 are
  supported. Amending and acting on a selection require Git on your `PATH`.
- **Git hooks for commits and amends.** Click `Hooks off` next to Amend to open the
  [trust settings](#git-hooks). When hooks are enabled, the `Git hooks` tab shows
  progress, script output, and a cancel button.
- **Stashes.** Save, apply, pop or drop stashes and work with selected files.

### Search, diffs, and file history

- **Search and presets.** Enter a SHA, part of a message, a name, or an email
  in the toolbar search field. Click `Filters` to narrow results by author, date,
  repository-relative path, branch, or tag. `Save` stores the query. By default,
  search scans 10,000 commits at a time. Click `More` to continue even if a page
  has no matches. `Enter` and `Shift+Enter` navigate results, loading more history
  as needed. `Esc` clears the query and filters.
- **Comparing commits.** Choose `Select for comparison` from the first node’s menu,
  then hold `Ctrl` and click the second node. A separate window lets you swap sides,
  filter paths, and inspect the patch without switching branches. Use
  `Compare with parent` to pick a merge parent. You can compare the first commit
  against an empty tree.
- **Branches and series.** In `Repository → Compare Branches…`, compare the tips
  of A and B or review changes on B since their common ancestor. In the graph,
  hold `Shift` to select commits and open the context menu. `Compare series result`
  shows the net change across consecutive commits. `All touched paths` includes
  every affected path, even files added and later deleted.
- **Text diffs.** `Unified` shows a single stream. `Split` shows synchronized
  before and after columns. Both modes offer `Changes only`, `Full document`,
  character-level highlights, and arrows to jump between changes.
  `Ignore spaces` temporarily hides whitespace differences. Turn it off before
  using Stage, Unstage, or Discard. Click beside a line number to act on that line.
- **Lines and hunks.** In Unstaged, select changed lines with the mouse and click
  `Stage selection`. In Staged, use `Unstage selection` to reverse the operation.
  To act on a whole hunk, place the cursor inside it without selecting text and
  click `Stage hunk` or `Unstage hunk`. In Split, a selection in one column affects
  only that side. To include both sides of a replacement, select both lines in
  Unified or apply the whole hunk.
  `Discard selection…` and `Discard hunk…` discard only the chosen unstaged changes
  after confirmation. Each action creates one Undo entry. Discard requires a backup
  of the whole file within the configured size limit. These actions support changes
  to tracked UTF-8 text files in SHA-1 repositories. Handle new files, renames,
  submodules, and binary files as whole files.
- **Comparing images.** Open a changed image and choose `Two up` for a side-by-side
  view, `Swipe` for a movable divider, or `Onion skin` for an overlay with adjustable
  opacity. Both sides share zoom and pan. Unstaged compares the index with the
  working tree. Staged compares HEAD with the index. In the history, the comparison
  uses the parent and the selected commit. Pick another merge parent with
  `Compare with parent`. For a deletion, the old image stays visible on the left.
  Each side allows up to 16 MiB of input, 16,777,216 pixels, and 64 MiB of decoded
  image data.
- **File history and blame.** Right-click a file and select `File History / Blame`,
  or click `History / Blame` in the diff. History follows renames. Inspect a diff
  or the file at a specific revision, or jump from a blame line to its commit
  in the graph. Blame shows committed text. Select an earlier revision for a deleted
  file. Binary files have no text blame.

### Branches, worktrees, and recovery

- **Branches and history.** Create, rename, delete, or check out branches. Merge or
  rebase using menus or drag and drop. Cherry-pick, revert, edit messages, drop,
  and squash commits. `Create branch here` in a commit’s menu creates a branch at
  that point and keeps the current branch active.
- **Git worktrees.** Expand `Worktrees` on the left and select `Manage worktrees…`,
  or find `Worktrees…` in the command palette. Selecting a worktree highlights its
  WIP or commit. `View changes…` opens a read-only preview of staged and unstaged
  changes. Switch to the worktree’s tab to edit files.
  From the branch or commit menu, add a worktree on a local branch that is free
  to check out, or use detached HEAD. `Create branch…` creates the branch immediately.
  It survives even if you cancel adding the worktree.
  Use `Lock…` to prevent removal. You can only remove a clean, linked worktree
  after closing its tab and leaving the built-in shell with `exit`. Removing the
  worktree keeps the branch. Each open tab keeps its regular commit message draft
  in memory until you close the tab or quit the app.
- **Git submodules.** Expand `Submodules` on the left and choose `Manage submodules…`,
  or find `Submodules…` in the command palette. Double-click a submodule path to
  open it. `Parent HEAD` shows the submodule commit recorded in the parent project’s
  latest commit. `Parent index` shows the staged revision and `Child HEAD` shows
  the revision checked out in the submodule. `Open in tab` opens a separate tab
  or switches to the existing one. Access nested submodules from their parent’s tab.

  `Init` registers the URL in the local configuration. `Update` then fetches missing
  data and checks out the **exact commit recorded in the index** in detached HEAD
  mode. It does not advance to the remote branch tip or update nested submodules.
  Both commands require confirmation and cannot be undone. Use HTTPS or SSH with
  non-interactive authentication. Local changes, ignored files, a URL change, or a
  conflict block updates. Click `Refresh` after making changes outside the app.

  Select two locally available revisions and click `Compare…`. When comparing
  commits in the parent project, select a changed submodule path and click
  `Compare submodule…`. The comparison shows commits unique to each side and the
  file diff. For a submodule pointer conflict, inspect Base, Ours, and Theirs,
  then use Git to resolve it.
- **Conflicts.** Review conflicting files in the panel, resolve them in the dialog,
  and continue or abort a merge or rebase. The app also detects conflicts resolved
  with external Git commands.
- **Commit recovery.** After a reset or rebase outside the app, click `Reflog`
  next to the History tab at the bottom, or find it with `Ctrl+K`. Select a
  worktree’s HEAD or a branch. Filter loaded entries by SHA, the person who made
  the change, or message. Click `More` for older entries. For a reset, the previous
  commit (`Before`) is already selected. Verify it with `Show in graph`, then choose
  `Recover as branch…` in the same reflog and enter a new name. The current branch,
  index, and files stay unchanged. Recovery requires Git on your `PATH`.
  The reflog persists across restarts as long as Git keeps the entries and objects.
  For a remote branch, it shows only changes to the local remote-tracking ref.
  The reflog cannot recover uncommitted changes lost in a reset.
- **Interactive rebase.** Commit or stash local changes first. Open
  `Repository → Interactive Rebase…` or choose `Interactive rebase from here…`
  from the first commit’s menu in the graph. The range ends at the current branch’s
  HEAD and can include up to 500 commits, excluding root and merge commits.
  The plan lists the oldest commits first. Drag to reorder, or press `Alt+↑`
  and `Alt+↓`. Use `Pick` to keep a commit, `Reword` to edit its message, and
  `Drop` to omit its changes. `Squash` combines it with the previous commit and
  keeps both messages. `Fixup` adds only its changes to the previous commit.
  Check the `Result` tab and click `Review plan…`. The rebase rewrites local
  history and assigns new SHAs to rewritten commits. Hooks and commit signing
  are disabled during the operation.
  If Git stops at a conflict, you can resume after restarting the app. Saving
  the last resolution continues the rebase. After running `git add` externally,
  click `Continue`. Choose `Abort` to restore the original history. Once the rebase
  finishes, one Undo reverses it and Redo restores the exact result, including
  manual resolutions. You need a standard Python interpreter and a Git version
  that supports `--no-update-refs`.
- **Finding a regression.** Open `Repository → Bisect…` or choose `Bisect from here…`
  for one commit or `Bisect between commits…` for two in the graph. Set Good to a
  working revision and Bad to one that exhibits the bug. Good must be an ancestor
  of Bad. `Check range` shows the validated endpoints. If you have local changes,
  use `Open Worktrees…` to open a separate clean worktree.

  Once you confirm `Start bisect…`, Git checks out revisions in your worktree.
  Test each revision manually. Click `Good` if it works, `Bad` if you can reproduce
  the bug, or `Skip` if you cannot test it. The right panel shows the first bad
  commit or a list of candidates if you skipped revisions. Use `Show in graph`
  to jump to the commit or `Copy SHA` to copy its hash.

  `Close` hides the panel. Reopen it with `Resume Bisect…` in the status bar.
  Reopening the same worktree restores your progress and answers. Save the SHA
  before choosing `Reset bisect…`. This ends the search, clears the log, and
  restores the original branch or detached HEAD. If you have new files or changes,
  save them outside the worktree and return it to a clean state first. Undo and
  Redo become available again after the reset.

### Patches and commit series

- **Exporting a patch.** In `Repository → Export Patch…`, choose staged changes
  (`Staged`), unstaged changes to tracked files (`Unstaged`), a commit, or a revision
  comparison. Stage new files to include them. In the graph, you can export from
  a commit or WIP. In the comparison window, `Export patch…` saves the entire
  result, including files hidden by filters. A commit patch uses the first parent
  as its base. Plain patches omit authorship. Export a series to transfer commits.
- **Applying a patch.** Open `Repository → Apply Patch…` and choose a file.
  `Working tree` changes only the files on disk. `Index` changes only the staged
  versions, so a path can appear in both Staged and Unstaged. After validation,
  review the file list and confirm the destination. Undo and Redo work even if
  you delete the original patch.
- **Commit series.** Select consecutive commits in the graph and choose
  `Export patch series…`, or specify both endpoints in `Commit series (mbox)`.
  To import, open `Repository → Import Patch Series…` on a clean local branch with
  an existing HEAD. A series can contain up to 500 non-merge commits. Git preserves
  authors and messages. Signing and hooks are disabled during import. If a conflict
  interrupts the import, you can restart the app and resume at the same step.
  Save the resolution in the editor, or stage it with an external Git command and
  click `Continue`. If nothing differs from HEAD, revise the resolution or choose
  `Abort`. A single Undo reverses the entire series.

  Patches are processed locally using Git on your `PATH`. The file size limit
  is 32 MiB. Previews may truncate long text, but saving and applying use the full
  file. A plain diff can include binary changes for use with external Git tools.
  Built-in patch application and series support text patches without copies,
  symbolic links, or submodules. On Windows, use the index to change the executable bit.

### Remotes and publishing

- **Remotes.** In a local tab, open `Repository → Manage Remotes…` to add or remove a
  remote. The toolbar provides `Fetch`, `Pull` and `Push`. Tooltips show where Git
  pulls from and pushes to. You can see how far tracking branches are ahead or behind,
  enable automatic fetches and configure SSH keys. Before deleting a remote branch,
  git-py checks the URL, branch mapping and last known tip. It blocks deletion if the
  fetch and push URLs differ. Undo restores the local branch and its settings. To
  restore the remote branch, publish it again.
- **Publish a branch.** If the current branch has commits and no upstream, click
  `Publish…` on the toolbar or press `Ctrl+Shift+U`. Choose a remote and a new branch
  name. The push stops if that name is taken. To track the remote branch, select the
  upstream checkbox. It is unchecked by default. Publishing requires system Git, a shared
  URL for fetch and push, and an unambiguous tracking rule.

### Working over SSH

- **Clone on a server.** Open `+ → Clone… → Remote`. Choose a server from
  `~/.ssh/config` or clear the checkbox and enter the host, user and port. Enter the
  source HTTPS or SSH URL without passwords or tokens. In `Remote folder`, enter the
  destination path, such as `~/projects/orchard`. Relative paths start at your home
  directory on the server. Once cloning succeeds, the repository opens in a tab with
  a globe icon. To clone on your computer, use the `Local` tab.
- **Browse over SSH.** Choose `+ → Open remote…` and enter the server and root
  directory of an existing repository. The app loads the graph, branches, tags,
  stashes, merge or rebase status and working tree changes. Select a commit or ref,
  then a file on the right. Use the `Staged` and `Unstaged` lists to inspect both
  versions of a file. Click `View file` to read its contents, `Graph` to return to
  the history or `Refresh` to reload the data. See the
  [remote session specification](docs/specs/remote-repositories.md).
- **Connection loss.** A crossed-out gray globe means `Offline`. The last loaded data
  and your commit draft stay on screen. Click `Reconnect` or press `F5`. The tab's
  context menu lets you reconnect in the background or copy the address with
  `Copy SSH path`. If the connection drops during a write, check the result on the
  server before retrying.
- **Connection settings.** Set the command timeout (30 seconds by default) and transfer
  timeout (300 seconds) in `File → Settings… → General / SSH`. On POSIX systems, you
  can toggle connection reuse through ControlMaster. `Reconnect automatically when offline`
  is off by default. When enabled, the app retries reads after 5, 10, 20 and 40 seconds,
  then once a minute. It never retries writes automatically.
- **Search and navigation over SSH.** Press `Ctrl+F` to search the loaded history by
  SHA, commit message, author name or email. Use `Enter` and `Shift+Enter` to move
  between matches and `More` to load the next page. Right-click a commit or branch
  label to see available actions. Each tab has its own `Log` and `History` at the
  bottom. The terminal is available in local tabs. See the
  [feature and limitation matrix](docs/specs/remote-repositories.md#что-доступно-в-каждой-вкладке).
- **Make changes over SSH.** Select a file in a tab with a globe icon. `Stage file`
  and `Unstage file` update the index on the server. Hover over the diff gutter to
  stage or unstage a single line in a modified file. Enter a message on the right and
  click `Commit`. Only staged changes go into the commit. The author defaults to the
  server's Git settings. Hooks, external filters and commit signing are disabled for
  these operations. Use the branch menu to switch, rename or delete branches. Click
  `New branch…` to create one. To check out a commit or reset to it, select the
  commit and open `Commit actions`.
- **Files on the server.** `Edit working file…` opens the full working tree version.
  Right-click a file to add a rule to `.gitignore`, stop tracking an ignored file,
  refresh index metadata, discard changes or delete an untracked file. After
  confirmation, `Discard…` restores tracked files to HEAD. Undo and Redo are
  available in the same tab.
- **History over SSH.** Right-click a branch and choose `Merge` to merge it into the
  current branch with a separate merge commit, or `Rebase` to rebase the current
  branch onto it. `Commit actions` offers `Cherry-pick`, `Revert` and `Drop commit`.
  To revert a merge commit, choose a parent. For `Squash`, select the first commit
  in a contiguous range in the graph, then hold `Shift` and click the last one.
- **Conflicts on the server.** Click a file on the right, compare the versions and
  save the result. The operation resumes automatically after the last file. If you
  already staged the resolution with `git add` on the server, click `Continue`.
  `Abort` cancels the operation after confirmation. If the file changed outside the
  app, copy any draft text you want to keep, click `Refresh`, then choose
  `Reload file from server…`.
- **Stashes in an SSH tab.** Click `Stash` on the tab's toolbar. Choose
  `Stash all changes…` to include new files or `Stash staged changes…` to save only
  the index. To stash one file, right-click it and choose `Stash this file…`. Select
  a stash in the tree or graph to inspect it. Under `Stash actions`, `Apply` keeps the
  stash, `Pop` removes it after a successful apply and `Drop` deletes it without
  applying the changes.
- **Restore stashed files.** Use `Ctrl` or `Shift` to select one or more files, then
  click `Apply stashed file…` or `Apply … stashed files…`. The client restores the
  selected versions in both the working tree and the index as a single undoable
  action. The stash stays intact. If Apply or Pop causes a conflict, resolve it in
  the current tab's editor. The app stages the result without committing it. If you
  already ran `git add` on the server, click `Refresh`.
- **Upstream operations over SSH.** In a tab with a globe icon, Git on the server
  runs `Fetch`, `Pull` and `Push`. To reach another SSH host, the server needs its
  own keys and a `known_hosts` entry. Your local key path stays on your computer.
  `Remotes…` shows URLs and fetch refspecs. Relative paths in this dialog start at
  the repository on the server.
- **Fetch, pull and push.** Click `Fetch` to update refs or right-click an entry in
  the `Remotes` list on the left to choose a specific remote. Save changes to tracked
  files before using `Pull`. Check the branches and choose `Fast-forward only`,
  `Merge` or `Rebase`. Canceling the dialog leaves the fetched refs on the server.
  For the first push, click `Publish…`, enter a new branch name and optionally set
  it as the upstream. Use `Push` after that. If the connection drops during a push,
  reconnect and verify the result before retrying.

### Tabs and undo history

- **Independent tabs.** While waiting for the server, you can switch to a local
  repository and commit. Each tab has its own busy indicator and keeps its selection,
  draft and Undo/Redo history when you switch away. You can close a tab during a read.
  Wait for writes to finish before closing it. The app remembers the tab order and
  active tab. On restart, only the active tab connects immediately. Other tabs connect
  when you first select them or choose `Reconnect` from their context menu. Closing a
  tab clears its drafts and command history.
- **Interface.** Repository tabs, a built-in terminal, action history, Undo/Redo for
  supported commands, light and dark themes, and a saved window layout.
  Choose **View → Log** to hide just the log. Click **↓** beside the bottom tabs
  to hide the whole panel and **↑** in the status bar to restore it. You can also
  toggle it with **View → Bottom Panel**.

Undo cannot reverse a push or fetch. After a reset to a remote branch, Undo
restores local branch positions and upstream settings. It cannot recover
uncommitted changes you explicitly discarded. If you edit tracked files during
Fetch or after Undo, the reset stops. Review your changes before trying again.

## Requirements

| Component | Purpose |
| --- | --- |
| Python 3.10+ | Run the application |
| PySide6 ≥ 6.5 | Qt interface |
| 1.12 ≤ pygit2 < 1.20 | Git access through libgit2 |
| Git in `PATH` | Commit and amend hooks, rebase, submodules, SSH transport and other Git operations |
| OpenSSH (`ssh`, `ssh-keygen`) | SSH connections and optional key generation |
| POSIX shell and Git ≥ 2.11 on the server | Cloning with `Clone → Remote` |

For `Remote`, set up SSH login without password prompts and verify the server's host
key in `known_hosts`. When you select an alias, OpenSSH reads your configuration,
including `Include` directives. The dialog lists only names defined explicitly in the
main file. Manual mode uses the SSH agent and default keys. Git accesses the source
**from the server**, so configure access there first. The app does not forward your
local SSH agent. Browsing a repository on the server requires Git, a POSIX `sh` shell
and the `tr` and `dd` utilities. A Git hosting account without shell access cannot
provide access to the server's working tree. After a timeout, check the destination
directory on the server before retrying.

[pyproject.toml](pyproject.toml) lists the Python dependencies. The design documents
mention GitPython as a possible fallback. The current build does not require it.
[CI](.github/workflows/ci.yml) tests the project on Ubuntu with Python 3.10, 3.11 and
3.12.

### SSH tab startup performance

When a tab opens, the app requests the working tree status and refs, then loads
the history and commit count. A repository with 5,000 commits, 50 merges, two
branches, a tag, a stash and both staged and unstaged changes took two SSH calls.
With 112 branches, counting the history required a third call.

| Commits loaded out of 5,000 | SSH calls | Time until Qt received the data | Graph layout time included in total |
| ---: | ---: | ---: | ---: |
| 500 | 2 | 370.7 ms | 2.2 ms |
| 5,000 | 2 | 458.5 ms | 20.4 ms |

These figures are medians of three runs per limit on Windows with Python 3.12.7,
Qt 6.11.1 and Git 2.39.1. The test uses `SshTransport` and runs server commands in a
local Git for Windows shell. The measurements include data retrieval and parsing,
graph layout and delivery to Qt. They exclude repository creation, network latency,
authentication and window rendering.

To repeat the two-branch benchmark, run
`python -m pytest -q -s tests/viewmodels/test_remote_performance.py`.

### SHA-256 repositories

Open the working directory with **+ → Open local…** or `Ctrl+O`. If the installed
build of pygit2 lacks support for `extensions.objectFormat=sha256`, the app uses Git
from `PATH`. Run `git rev-parse --show-object-format` in the working directory to
check the format.

SHA-256 repositories support the graph, branches and tags, stash browsing, file
history, blame, diffs, staging and unstaging whole files, generating commit messages
from staged changes, commits, Amend, local branch operations, Worktrees, Reflog,
interactive rebase, local patches and patch series, step-by-step bisect, submodules,
fetch and push. Use the built-in terminal for merges, regular rebases onto another
branch, pulls, stash changes and line-by-line staging.

## Settings

In **File → Settings → Appearance**, choose a theme and adjust the font size for
the graph separately from the diff and conflict editor. You can also choose how
to compare text and images. Preview the changes, then click **OK** to apply them
to open windows and keep them for the next launch.

Under **Repository tabs**, choose **One line** to show the branch beside the
repository name or **Two lines** to show it underneath. The second line gives
long branch names more room. Hover over the tab to see the full branch name
and repository path.

Under **Local branches**, choose **By folder** (the default) to group names
at each `/`, or **Flat list** to show full names such as `feature/checkout`.
Click **+** in **Branches** to create a branch from HEAD. Click the star or
press **Space** on a selected branch to mark it as a favorite for this working
directory. The arrows show how many commits are ahead of or behind the upstream.

To change branch colors, click a palette swatch. The first two control
`develop`/`dev` and `main`/`master`, respectively. Other branches share the
remaining colors based on their names. Your palette applies to both themes.
**Reset palette** restores the theme colors.

On the **Shortcuts** tab, select a field and press the new key combination.
The app flags a conflict if another command uses that combination or a longer
sequence starts with it. **Restore defaults** resets the bindings.

**Export interface…** saves the current appearance, comparison, and shortcut
settings to a separate JSON file. It excludes author details, AI keys, SSH paths,
and the repository list. To transfer these settings, select **Import interface…**,
compare the values, and click **Use settings**. Review the proposed changes and
click **OK** to apply them. **Cancel** in the settings window discards the changes.

The app stores per-user settings in a JSON file.
[`default_config_path()`](src/utils/config.py) uses Qt's `QStandardPaths` to locate
it. Typical paths are `%APPDATA%\git-py\config.json` on Windows and
`~/.config/git-py/config.json` on Linux.

The app remembers window and panel sizes, graph column widths, repository tabs,
shortcuts, and author details. Automatic fetch is off by default, with a default
interval of 60 seconds. The graph initially loads up to 500 commits. See the
[configuration reference](docs/specs/configuration.md) for keys and defaults.

In a local tab, drag the divider between **Unstaged** and **Staged** or the
one above the commit editor. When viewing a commit, drag the divider above
**Changed files**. The app remembers each position separately.

### SSH push timeout

For large pushes over SSH, increase **General / SSH → Push timeout (SSH)**.
The default is **1,800 seconds (30 minutes)**. The allowed
range is 1 to 86,400 seconds (24 hours). Click **OK** to save `push_timeout_seconds`.
The new value takes effect on the next push without restarting the app. It covers the
entire operation, including packing and transferring data. This timeout does not
apply to HTTPS or other pygit2 transports.

### AI commit messages

To generate commit messages, enter the URL, API key, provider, and model on the
**AI** tab. Click **Model** to load the list of models, then **Test connection**
to check the selected model's response. Use **Edit prompts…** to choose a language,
apply a preset, or edit the prompt. After saving your settings, stage your files
and click the sparkle icon on the right of **Commit summary**. The app fills in
the summary and description. See [AI commit messages](docs/specs/ai-commit-messages.md)
for details and limitations.

### Saving changes from the Discard dialog

Choose **Discard** in the WIP menu or a file list. **Cancel** is selected by
default. **Discard** applies to the listed paths. **Stash All** saves the
**entire working tree**, even if you selected only one file. It includes staged,
unstaged, and untracked files. Ignored files stay on disk. The app runs no
separate discard operation after stashing.

If Git creates the stash but cannot finish cleaning up, the app shows the stash
SHA and the remaining changes. Check Stash and WIP before retrying. **Undo**
requires a clean working tree, the original branch, and the same stash at the top
of the stack. The app restores the index and working files separately, verifies
the result, and only then drops the stash.

### Choosing a pull strategy

Click **Pull** on the toolbar, press `Ctrl+Shift+P`, or open the current branch's
menu. The branch must have an upstream. git-py fetches the upstream tip and
shows both branches, their SHAs, and how many commits exist only locally (ahead)
or only upstream (behind). **Cancel** keeps the fetch result and leaves the
local branch in place.

| Strategy | Result |
| --- | --- |
| Fast-forward only | Advances the branch without a new commit. Unavailable if the branches have diverged. |
| Merge | On divergence, creates a two-parent merge commit and preserves the original commits. |
| Rebase | Replays local commits on top of the fetched tip. Their SHAs change. |

When a fast-forward is possible, all three choices produce the same result.
If the branches have diverged, choose a strategy explicitly. git-py checks known
remote refs and blocks Rebase for published commits and nonlinear local history.
Use the conflict resolution panel if conflicts arise. Commit or stash changes to
tracked files first. The app does not stash them automatically.

Stashing from the Discard dialog and choosing a pull strategy both require a
local SHA-1 working tree.

### Git hooks

By default, git-py skips hooks for ordinary commits and Amend. To enable project
checks, go to **File → Settings → Git hooks** or click **Hooks off** next to Amend.
Verify the path, mark it as trusted, and click **OK**. Each linked worktree needs
separate approval. The shared timeout for trusted worktrees defaults to 120 seconds
and can range from 1 to 3,600 seconds. These settings stay local and are excluded
from interface exports.

Review the scripts before trusting a path. Git runs hooks with your account's
permissions, including scripts in `core.hooksPath`. Trust also covers new or
modified scripts at the same path. Hooks can change files, stage them, and edit
the commit message.

If a hook rejects a commit, check the output on the **Git hooks** tab. Your draft
is preserved. Review Staged Files before retrying because the hook may have changed
the index. **Cancel** stops the running command. If Git has already created the
commit, the app shows its SHA and you can skip retrying. Undo and Redo operate on
saved commits. They do not automatically reverse changes made by hook scripts.

## Development checks

After installing `.[dev]`, run the checks from the project root.

**Windows (PowerShell)**

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check src/ tests/
Remove-Item Env:QT_QPA_PLATFORM
```

**Linux and macOS**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest
.venv/bin/python -m ruff check src/ tests/
```

Use `offscreen` for tests without a display. Unset the variable before starting
the app normally. Tests use temporary repositories by default. Shared scenarios run
both locally and through `LocalTransport`. To run each backend separately, use
`python -m pytest --repo-backend=local` and `python -m pytest --repo-backend=remote`.
Both commands still run the other tests.

To test read access over a live SSH connection, set `GIT_PY_SSH_TEST_TARGET` to
an existing repository. You can use a `~/.ssh/config` alias (`devbox:~/orchard`
or `devbox:/srv/orchard`) or a URL such as `ssh://alex@dev.example.org:2222/srv/orchard`.
Encode spaces in URLs as `%20`. You need a verified host key and a login that
requires no password prompt. The test reads HEAD, status, and history. In PowerShell,
run the following commands.

```powershell
$env:GIT_PY_SSH_TEST_TARGET = "devbox:~/orchard"
python -m pytest -m ssh_live -rs tests/core/test_remote_live.py
Remove-Item Env:GIT_PY_SSH_TEST_TARGET
```

If the variable is set, the regular test run includes this test. Otherwise, pytest
skips it. To exclude it explicitly, use `-m "not ssh_live"`. See the
[project guide](docs/PROJECT_GUIDE.md) for targeted checks and test fixtures.

## Project structure

The app uses Python, PySide6, pygit2, and the Git CLI. The user interface follows
MVVM, and Git operations use the Command pattern.

```text
src/
├── main.py         # Application entry point
├── core/           # Git, models, diffs, and graph layout, independent of Qt
├── viewmodels/     # State, signals, commands, and Undo/Redo
├── ui/             # Main window, widgets, and dialogs
└── utils/          # Configuration, themes, background tasks, and diagnostics
tests/              # core/, viewmodels/, ui/, utils/
tools/              # Graph diagnostics
docs/               # Project guide, design documents, and change history
.github/workflows/  # CI
```

## Documentation for developers and AI agents

Most of the project documentation is in Russian.
Start with [AGENTS.md](AGENTS.md) and the [project guide](docs/PROJECT_GUIDE.md).
The guide maps the source files, explains how layers interact, and covers background
operations, test commands, and what to check when starting a development session.

The [documentation index](docs/README.md) links each feature to its specification and tests.

- [Architecture](docs/architecture/ARCHITECTURE.md) and [development rules](docs/architecture/DEVELOPMENT_RULES.md)
- [Graph behavior](docs/specs/graph.md), [worktrees](docs/specs/worktrees.md) and [Undo/Redo](docs/specs/undo-redo.md)
- [Implementation plan](docs/planning/IMPLEMENTATION_PLAN.md) and [test plan](docs/testing/TEST_PLAN.md)
- [Historical plans, reviews and reports](docs/archive/README.md)

## Development status

`pyproject.toml` lists version **0.13.0**. Stages 0–10, features F01–F15 and
SSH stages R0–R9 are complete. See the [roadmap](docs/planning/ROADMAP.md)
for priorities and the [SSH scenarios](docs/testing/scenarios/remote-repositories.md)
for checks of Git behavior and graph startup time.

Licensed under the [Apache License 2.0](LICENSE).
