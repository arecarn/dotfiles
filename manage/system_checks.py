"""The `system` group of `inv maintain`: report-only health checks for Linux.

Nothing here changes the machine. Each check looks at one thing that needs sudo
(apt, snap, firmware), a restart, or a decision about deleting data (Docker
caches), and returns a Finding with the command the user would run. Keeping
these as reports is what lets `inv maintain` stay free of sudo prompts and safe
for the unattended weekly run.

Every check takes `run` and `which` so tests can feed it recorded output.
"""

import dataclasses
import json
import pathlib
import shutil
import subprocess

# Warn when a filesystem is fuller than this, or Docker could free more than
# this many bytes.
DISK_WARN_PERCENT = 85
DOCKER_RECLAIM_WARN_BYTES = 5 * 10**9

# A network call (fwupd) or a wedged daemon (docker) must not hang the run.
TIMEOUT_SECONDS = 120


@dataclasses.dataclass(frozen=True)
class Finding:
    """Something that needs the user: what was found and the command that fixes it."""

    check: str
    detail: str
    action: str = ""


def _run(argv, run, which):
    """Run argv capturing text output; None when the tool is absent or times out."""
    if which(argv[0]) is None:
        return None
    try:
        return run(argv, check=False, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return None


# --- Parsers: pure, so tests can feed them recorded output ------------------


def parse_apt_upgradable(text):
    """Package names from `apt list --upgradable`, skipping its "Listing..." header."""
    return [line.split("/", 1)[0] for line in text.splitlines() if "/" in line]


def parse_snap_refresh(text):
    """Snap names from `snap refresh --list`; empty when it says all are current."""
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith("Name"):
        return []
    return [line.split()[0] for line in lines[1:] if line.strip()]


def parse_fwupd(text):
    """(device, version) pairs from `fwupdmgr get-updates --json`.

    fwupdmgr prints plain text, not JSON, when there is nothing to update.
    """
    try:
        devices = json.loads(text).get("Devices", [])
    except (json.JSONDecodeError, AttributeError):
        return []
    found = []
    for device in devices:
        releases = device.get("Releases") or [{}]
        found.append((device.get("Name", "?"), releases[0].get("Version", "?")))
    return found


def parse_systemctl_failed(text):
    """Unit names from `systemctl --failed --plain --no-legend`."""
    return [line.split()[0] for line in text.splitlines() if line.strip()]


def parse_docker_size(text):
    """Bytes from a `docker system df` size such as '9.543GB' or '1.4GB (12%)'.

    Docker prints decimal units, so GB is 10**9.
    """
    text = text.strip().split(" ", 1)[0]
    for suffix, factor in (("kB", 10**3), ("MB", 10**6), ("GB", 10**9), ("TB", 10**12), ("B", 1)):
        if text.endswith(suffix):
            try:
                return int(float(text[: -len(suffix)]) * factor)
            except ValueError:
                return 0
    return 0


# --- Checks: each returns a list of Findings, empty when all is well --------


def check_apt(run, which):
    """Upgradable apt packages, from apt's cache (it is not refreshed here)."""
    done = _run(["apt", "list", "--upgradable"], run, which)
    packages = parse_apt_upgradable(done.stdout) if done else []
    if not packages:
        return []
    return [Finding(
        "apt",
        f"{len(packages)} upgradable (as of the last apt update)",
        "sudo apt update && sudo apt full-upgrade && sudo apt autoremove",
    )]


def check_snap(run, which):
    """Snaps with a refresh pending."""
    done = _run(["snap", "refresh", "--list"], run, which)
    snaps = parse_snap_refresh(done.stdout) if done else []
    if not snaps:
        return []
    return [Finding("snap", "refresh pending: " + ", ".join(snaps), "sudo snap refresh")]


def check_firmware(run, which):
    """Firmware updates fwupd already knows of."""
    done = _run(["fwupdmgr", "get-updates", "--json"], run, which)
    updates = parse_fwupd(done.stdout) if done else []
    if not updates:
        return []
    listed = ", ".join(f"{name} {version}" for name, version in updates)
    return [Finding("firmware", listed, "fwupdmgr update")]


def check_reboot(run, which, flag=pathlib.Path("/var/run/reboot-required")):
    """Debian's reboot-required flag, with the packages that set it."""
    del run, which  # reads a file; the signature matches the other checks
    if not flag.exists():
        return []
    pkgs = flag.with_name(flag.name + ".pkgs")
    why = ""
    if pkgs.exists():
        why = ": " + ", ".join(sorted(set(pkgs.read_text(encoding="utf-8").split())))
    return [Finding("reboot", f"required{why}", "reboot when convenient")]


def check_failed_units(run, which):
    """Failed systemd units, system and user scope."""
    failed = []
    for scope, extra in (("system", []), ("user", ["--user"])):
        done = _run(["systemctl", *extra, "--failed", "--plain", "--no-legend"], run, which)
        if done is not None:
            failed += [f"{unit} ({scope})" for unit in parse_systemctl_failed(done.stdout)]
    if not failed:
        return []
    return [Finding(
        "systemd",
        "failed: " + ", ".join(failed),
        "systemctl status <unit>; journalctl -u <unit> -b",
    )]


def check_disk(run, which, mounts=("/", str(pathlib.Path.home())), usage=shutil.disk_usage):
    """Filesystems at or past DISK_WARN_PERCENT full."""
    del run, which
    full = []
    for mount in sorted(set(mounts)):
        used = usage(mount)
        percent = round(100 * used.used / used.total)
        if percent >= DISK_WARN_PERCENT:
            full.append(f"{mount} {percent}%")
    return [Finding("disk", ", ".join(full), "see the docker finding, or `ncdu`")] if full else []


def check_docker(run, which):
    """Docker space past DOCKER_RECLAIM_WARN_BYTES that pruning could free."""
    done = _run(["docker", "system", "df", "--format", "{{.Type}}\t{{.Reclaimable}}"], run, which)
    if done is None or done.returncode != 0:
        return []
    reclaim = {}
    for line in done.stdout.splitlines():
        kind, _, size = line.partition("\t")
        reclaim[kind] = parse_docker_size(size)
    # Volumes are left out: they can hold data, so they are never suggested.
    total = sum(size for kind, size in reclaim.items() if kind != "Local Volumes")
    if total < DOCKER_RECLAIM_WARN_BYTES:
        return []
    return [Finding(
        "docker",
        f"{total / 1e9:.1f} GB reclaimable"
        f" (build cache {reclaim.get('Build Cache', 0) / 1e9:.1f} GB)",
        "docker builder prune && docker image prune",
    )]


def check_checkouts(run, which, home=None, names=("dotfiles", "dotfiles_local")):
    """Uncommitted changes, or commits not on the upstream, in each checkout.

    `pull` reports a checkout it could not fast-forward; this catches the work
    that a successful pull leaves sitting locally.
    """
    home = pathlib.Path(home or pathlib.Path.home())
    found = []
    for name in names:
        repo = home / name
        if not (repo / ".git").exists():
            continue
        status = _run(["git", "-C", str(repo), "status", "--porcelain"], run, which)
        ahead = _run(
            ["git", "-C", str(repo), "rev-list", "--count", "@{upstream}..HEAD"], run, which
        )
        parts = []
        if status and status.stdout.strip():
            parts.append(f"{len(status.stdout.strip().splitlines())} uncommitted")
        if ahead and ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0"):
            parts.append(f"{ahead.stdout.strip()} unpushed commit(s)")
        if parts:
            found.append(Finding(name, ", ".join(parts), f"review, commit and push in {repo}"))
    return found


CHECKS = (
    check_apt,
    check_snap,
    check_firmware,
    check_reboot,
    check_failed_units,
    check_disk,
    check_docker,
    check_checkouts,
)


def run_checks(checks=CHECKS, run=subprocess.run, which=shutil.which, emit=print):
    """Run every check; print each finding with its fix; return (findings, broken).

    A check that raises is listed in `broken` rather than stopping the others.
    """
    findings = []
    broken = []
    for check in checks:
        try:
            findings += check(run, which)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            broken.append(f"{check.__name__}: {exc}")
    for finding in findings:
        emit(f"{finding.check}: {finding.detail}")
        if finding.action:
            emit(f"  -> {finding.action}")
    return findings, broken
