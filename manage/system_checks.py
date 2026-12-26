"""The `system` group of `inv maintain`: report-only health checks for Linux.

Nothing here changes the machine. Each check looks at one thing that needs sudo
(package and firmware updates), a restart, or a decision about deleting data
(container caches), and returns a Finding with the command the user would run.
Keeping these as reports is what lets `inv maintain` stay free of sudo prompts
and safe for the unattended weekly run.

Debian and RedHat get the same checks: where the tool differs (apt or dnf, the
reboot-required flag or `dnf needs-restarting`), the check picks it from
/etc/os-release, the same two families ansible/group_vars/all.yml splits on.

A check returns a list of Findings (empty when all is well), or None when it
could not look on this machine, for example because the tool it reads is not
installed. None is reported as "not checked", never as clean. Ansible
provisions every tool a check needs, so None on a provisioned machine means
provisioning is incomplete. Every check takes `run` and `which` so tests can
feed it recorded output.
"""

import dataclasses
import json
import pathlib
import shutil
import subprocess

# Warn when a filesystem is fuller than this, or a container engine could free
# more than this many bytes.
DISK_WARN_PERCENT = 85
CONTAINER_RECLAIM_WARN_BYTES = 5 * 10**9

# A network call (fwupd, dnf metadata) or a wedged daemon must not hang the run.
TIMEOUT_SECONDS = 300

OS_RELEASE = pathlib.Path("/etc/os-release")

# `dnf check-update` exits 100 when updates are available, 0 when none are.
DNF_UPDATES_AVAILABLE = 100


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


def os_family(os_release=OS_RELEASE):
    """"Debian", "RedHat", or None, from os-release's ID and ID_LIKE."""
    try:
        text = os_release.read_text(encoding="utf-8")
    except OSError:
        return None
    ids = set()
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in ("ID", "ID_LIKE"):
            ids.update(value.strip().strip('"').split())
    if ids & {"debian", "ubuntu"}:
        return "Debian"
    if ids & {"rhel", "fedora", "centos"}:
        return "RedHat"
    return None


# --- Parsers: pure, so tests can feed them recorded output ------------------


def parse_apt_upgradable(text):
    """Package names from `apt list --upgradable`, skipping its "Listing..." header."""
    return [line.split("/", 1)[0] for line in text.splitlines() if "/" in line]


def parse_dnf_check_update(text):
    """Package names from `dnf check-update -q`, stopping at "Obsoleting Packages".

    Each update is a `name.arch  version  repo` line; a long name can push the
    rest onto the next line, which then has no `.arch` first field.
    """
    names = []
    for line in text.splitlines():
        if line.startswith("Obsoleting"):
            break
        fields = line.split()
        if fields and "." in fields[0] and not line.startswith(" "):
            names.append(fields[0].rsplit(".", 1)[0])
    return names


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


def parse_size(text):
    """Bytes from a `docker`/`podman system df` size such as '9.543GB' or '1.4GB (12%)'.

    Both print decimal units, so GB is 10**9.
    """
    text = text.strip().split(" ", 1)[0]
    for suffix, factor in (("kB", 10**3), ("KB", 10**3), ("MB", 10**6), ("GB", 10**9),
                           ("TB", 10**12), ("B", 1)):
        if text.endswith(suffix):
            try:
                return int(float(text[: -len(suffix)]) * factor)
            except ValueError:
                return 0
    return 0


# --- Checks: a list of Findings, or None when this machine cannot be checked


def check_packages(run, which, family=None):
    """Pending distro package updates: apt on Debian, dnf on RedHat.

    apt reads its cache as of the last `apt update`; dnf refreshes its own
    metadata, which needs no sudo but needs the network.
    """
    family = family or os_family()
    if family == "Debian":
        done = _run(["apt", "list", "--upgradable"], run, which)
        if done is None:
            return None
        packages = parse_apt_upgradable(done.stdout)
        action = "sudo apt update && sudo apt full-upgrade && sudo apt autoremove"
        detail = f"{len(packages)} apt upgradable (as of the last apt update)"
    elif family == "RedHat":
        done = _run(["dnf", "check-update", "-q"], run, which)
        if done is None or done.returncode not in (0, DNF_UPDATES_AVAILABLE):
            return None
        packages = parse_dnf_check_update(done.stdout)
        action = "sudo dnf upgrade"
        detail = f"{len(packages)} dnf upgradable"
    else:
        return None
    return [Finding("packages", detail, action)] if packages else []


def check_snap(run, which):
    """Snaps with a refresh pending. No snap here means no snaps to refresh."""
    done = _run(["snap", "refresh", "--list"], run, which)
    snaps = parse_snap_refresh(done.stdout) if done else []
    if not snaps:
        return []
    return [Finding("snap", "refresh pending: " + ", ".join(snaps), "sudo snap refresh")]


def check_firmware(run, which):
    """Firmware updates fwupd knows of. ansible installs fwupd on both families."""
    done = _run(["fwupdmgr", "get-updates", "--json"], run, which)
    if done is None:
        return None
    updates = parse_fwupd(done.stdout)
    if not updates:
        return []
    listed = ", ".join(f"{name} {version}" for name, version in updates)
    return [Finding("firmware", listed, "fwupdmgr update")]


def check_reboot(run, which, family=None, flag=pathlib.Path("/var/run/reboot-required")):
    """Whether updates are waiting on a reboot.

    Debian: the reboot-required flag, with the packages that set it. RedHat:
    `dnf needs-restarting -r`, from dnf-plugins-core, which ansible installs.
    """
    family = family or os_family()
    if family == "Debian":
        if not flag.exists():
            return []
        pkgs = flag.with_name(flag.name + ".pkgs")
        why = ""
        if pkgs.exists():
            why = ": " + ", ".join(sorted(set(pkgs.read_text(encoding="utf-8").split())))
        return [Finding("reboot", f"required{why}", "reboot when convenient")]
    if family == "RedHat":
        done = _run(["dnf", "needs-restarting", "-r"], run, which)
        # Exit 1 means a reboot is needed, but a missing plugin also exits 1,
        # so read the message instead.
        text = (done.stdout + done.stderr) if done else ""
        if "Reboot is required" in text:
            return [Finding("reboot", "required", "reboot when convenient")]
        if "Reboot should not be necessary" in text:
            return []
        return None
    return None


def check_failed_units(run, which):
    """Failed systemd units, system and user scope."""
    failed = []
    looked = False
    for scope, extra in (("system", []), ("user", ["--user"])):
        done = _run(["systemctl", *extra, "--failed", "--plain", "--no-legend"], run, which)
        if done is not None and done.returncode == 0:
            looked = True
            failed += [f"{unit} ({scope})" for unit in parse_systemctl_failed(done.stdout)]
    if not looked:
        return None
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
    if not full:
        return []
    return [Finding("disk", ", ".join(full), "see the container findings, or `ncdu`")]


# Per engine: the prune that frees what `system df` counts, volumes excluded.
_PRUNE = {
    "docker": "docker builder prune && docker image prune",
    "podman": "podman image prune && podman container prune",
}


def check_containers(run, which):
    """Reclaimable Docker or Podman space past CONTAINER_RECLAIM_WARN_BYTES.

    Each engine installed is checked; none installed means nothing to reclaim.
    Volumes are left out of the total: they can hold data, so pruning them is
    never suggested.
    """
    found = []
    for engine, prune in _PRUNE.items():
        argv = [engine, "system", "df", "--format", "{{.Type}}\t{{.Reclaimable}}"]
        done = _run(argv, run, which)
        if done is None or done.returncode != 0:
            continue
        reclaim = {}
        for line in done.stdout.splitlines():
            kind, _, size = line.partition("\t")
            reclaim[kind] = parse_size(size)
        total = sum(size for kind, size in reclaim.items() if kind != "Local Volumes")
        if total < CONTAINER_RECLAIM_WARN_BYTES:
            continue
        cache = reclaim.get("Build Cache")
        extra = f" (build cache {cache / 1e9:.1f} GB)" if cache else ""
        found.append(Finding(engine, f"{total / 1e9:.1f} GB reclaimable{extra}", prune))
    return found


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


# (name, check, what to do when it returns None). Names are what the summary
# lists under "not checked".
CHECKS = (
    ("packages", check_packages, "unsupported distro, or apt/dnf missing"),
    ("snap", check_snap, ""),
    ("firmware", check_firmware, "install fwupd: `inv provision`"),
    ("reboot", check_reboot, "install dnf-plugins-core: `inv provision`"),
    ("systemd", check_failed_units, "systemctl unavailable"),
    ("disk", check_disk, ""),
    ("containers", check_containers, ""),
    ("checkouts", check_checkouts, ""),
)


@dataclasses.dataclass(frozen=True)
class Report:
    """What `run_checks` found: findings, checks that could not look, checks that broke."""

    findings: list
    unchecked: list
    broken: list


def run_checks(checks=CHECKS, run=subprocess.run, which=shutil.which, emit=print):
    """Run every check; print each finding with its fix, then what was not checked.

    A check that raises is listed in `broken` rather than stopping the others.
    """
    findings, unchecked, broken = [], [], []
    for name, check, why in checks:
        try:
            result = check(run, which)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            broken.append(f"{name}: {exc}")
            continue
        if result is None:
            unchecked.append(f"{name} ({why})" if why else name)
        else:
            findings += result
    for finding in findings:
        emit(f"{finding.check}: {finding.detail}")
        if finding.action:
            emit(f"  -> {finding.action}")
    for item in unchecked:
        emit(f"not checked: {item}")
    return Report(findings, unchecked, broken)
