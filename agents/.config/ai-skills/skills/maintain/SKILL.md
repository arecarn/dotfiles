---
name: maintain
description: Use when asked to update, upgrade, or refresh the agent tooling or dotfiles -- Claude Code, pi, Paseo, their plugins, pi model catalogs, the Rust toolchain, uv tools, a dotfiles pull, or a restow -- or for a routine maintenance pass or health check over this machine.
---

# Maintain

One command does the routine pass; this skill is how to run it and what to do
with the result.

```bash
cd ~/dotfiles && uv run inv maintain            # everything
cd ~/dotfiles && uv run inv maintain --only pull,stow
cd ~/dotfiles && uv run inv maintain --skip cli
```

Run it from the **main checkout**, not a linked worktree. The `stow` group
refuses a worktree, because the home-directory symlinks would point into it
and dangle once it is removed. It works on Linux and Windows. On Windows,
stowing needs an elevated shell or Developer Mode, and without one the `stow`
group shows `FAILED` rather than being quietly skipped.

## Groups, in run order

| Group | Does |
|---|---|
| `pull` | `git pull --ff-only` in `~/dotfiles` and `~/dotfiles_local`. Never stashes. A dirty tree is pulled when git allows it and skipped, with git's reason, when an incoming change overlaps a local edit or history diverged. Shows `partial` with the reason when a repo was skipped. |
| `cli` | Upgrades the npm globals in `npm_global_packages` (Claude Code, Paseo), pi (`pi update --self`), the Rust toolchain (`rustup update`), uv (`uv self update`, Linux and only when uv came from Astral's installer) and every uv tool (`uv tool upgrade --all`, hand-installed ones included). User-level commands only, taking packages and the npm prefix from `ansible/group_vars/all.yml`, so it never prompts for sudo. A tool that is not installed is skipped with a note; one that fails is tried after the rest and fails the group. |
| `plugins` | Claude plugin updates, pi package updates, `pi update --models`. Paseo plugins are **report-only**: `paseo plugin update --all --check` lists the ones with an update as `attention`, with `paseo plugin update --all` as the fix, because each update is new unsandboxed code running inside the daemon. A daemon it cannot reach makes the group `partial`. |
| `stow` | Stows every package and the shared skills. Skipped when `~/dotfiles` was not pulled. |
| `system` | Linux only (skipped on Windows), the same checks on Debian/Ubuntu and RHEL/Fedora. **Report-only**: pending package updates (apt or dnf), snap refreshes, firmware updates (fwupd), a pending reboot (Debian's flag file, or `dnf needs-restarting -r`), failed systemd units, disks past 85%, more than 5 GB of reclaimable Docker or Podman space, and uncommitted or unpushed work in `~/dotfiles` and `~/dotfiles_local`. Each finding prints the command that fixes it, and shows `attention`, which never fails the run. A check that could not look (its tool missing) is listed as `not checked` and makes the group `partial`, never `ok`; `inv provision` installs what they need. A check that breaks shows `FAILED`. |
| `local` | Runs `~/dotfiles_local/scripts/maintain-local.py` if present: private checks that live outside this repo. |
| `deps` | **Opt-in**: runs only with `--only deps`, never by default. Reports, without changing anything, what `uv lock --upgrade --dry-run` and `pnpm outdated` say could be bumped. Applying the bumps is a separate reviewed change on a branch, resolved against public PyPI (`UV_INDEX_URL=https://pypi.org/simple`) so the lock gets no internal URLs. |

Nothing here runs sudo, restarts a service or deletes data. Those stay as `system` findings for the user, and installing new packages stays with `inv provision`.

## After the run

1. **Revert the lock rewrite.** `uv run` rewrites `uv.lock` to an internal
   registry. Run `git checkout -- uv.lock` in `~/dotfiles`; never `git add -A` there.
2. **Report** the summary the task prints: each group's outcome, and the
   before/after versions of `claude`, `pi`, `paseo`, `uv` and `rustc`. Name any repo `pull` skipped and
   git's reason.
3. **Summarize what changed in `claude` and `pi`**, for each tool whose
   version moved. Fetch its changelog for exactly the before-to-after range:
   Claude Code from `anthropics/claude-code` `CHANGELOG.md`, pi from
   `earendil-works/pi` `packages/coding-agent/CHANGELOG.md`. Give new features
   and visible behavior changes only, not the fix list. Then add a **Needs
   action on your end** line, or say none. Decide that by checking the
   user's own config and extensions against the breaking or behavior-changing
   entries (for pi, the extensions under `pi/.pi/agent/extensions/`, grepping
   for the API a change names), not by paraphrasing the changelog. An
   unattended run reports this too and changes nothing.
4. **Read out what `plugins`, `system` and `local` printed**, each finding with its fix
   command. Leave the decision to the user: do not run sudo, prune Docker or
   edit config on the strength of a check unasked.
5. **Offer to commit** uncommitted changes in `~/dotfiles_local`; push only if asked.
6. A running Claude session keeps its old version. Say a restart is needed to use the new one.
   When `paseo` moved, the Paseo daemon also keeps the old version until restarted;
   say so, and do not restart it yourself, since agents (possibly this one) run inside it.

A `FAILED` group does not stop the others, and any `FAILED` makes the run exit
1. Report it and its message; do not retry blindly.
