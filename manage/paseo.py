"""Paseo plugins: install the ones the manifest declares, report pending updates.

Paseo plugins are unsandboxed code the daemon runs, installed and updated
through the running daemon (`paseo plugin ...`), so everything here needs a
reachable local daemon. When there is none -- CI, a fresh machine before the
service starts, a daemon that wants a password -- each entry point says so and
changes nothing, rather than failing the run around it.

Updates are reported, never applied: an update swaps code inside the daemon
that may be hosting the agent running this, and trusting new plugin code is
the user's call (`paseo plugin update` shows what changes before applying).
"""

import json
import shutil
import subprocess

from manage.maintain import Outcome

# `paseo plugin update --check` outcomes. "current" means nothing to do and
# "update" means a newer revision exists; anything else is reported verbatim.
_CURRENT = "current"
_UPDATE = "update"


class Unavailable(Exception):
    """The paseo CLI is absent or its daemon could not be reached."""


def _paseo(args, run, which):
    """Run `paseo <args> --json` and return the parsed output.

    Raises Unavailable when the CLI is missing or exits non-zero; with --json
    the CLI reports errors as `{"error": {"code", "message"}}` on stdout.
    """
    exe = which("paseo")
    if exe is None:
        raise Unavailable("paseo is not installed")
    done = run(
        [exe, *args, "--json"],
        check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    try:
        payload = json.loads(done.stdout or "null")
    except json.JSONDecodeError:
        payload = None
    if done.returncode != 0:
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        reason = error.get("code") or (done.stderr or "").strip() or f"exit {done.returncode}"
        raise Unavailable(f"`paseo {' '.join(args)}` failed: {reason}")
    return payload


def missing_installs(declared, installed):
    """Install argv for each declared plugin whose ID is not configured yet.

    `declared` maps plugin ID to source (the manifest's `paseo_plugin:`);
    `installed` is `paseo plugin ls --json`. A configured plugin is skipped
    even when disabled or from another source: `paseo plugin install` refuses
    an ID that is already configured, and a disabled plugin was disabled on
    purpose.
    """
    present = {plugin["id"] for plugin in installed}
    return [
        ["plugin", "install", source, "--id", plugin_id]
        for plugin_id, source in declared.items()
        if plugin_id not in present
    ]


def install_plugins(declared, run=subprocess.run, which=shutil.which, emit=print):
    """Install every declared plugin the daemon does not have yet.

    Returns a one-line note. Skips (with the reason) when the daemon is
    unreachable; raises RuntimeError naming each install that failed.
    """
    if not declared:
        return "no Paseo plugins declared"
    try:
        installed = _paseo(["plugin", "ls"], run, which)
    except Unavailable as exc:
        return f"skipped Paseo plugins: {exc}"
    todo = missing_installs(declared, installed)
    if not todo:
        return "Paseo plugins: all declared plugins configured"
    failed = []
    for args in todo:
        emit("$ paseo " + " ".join(args))
        try:
            _paseo(args, run, which)
        except Unavailable as exc:
            failed.append(str(exc))
    if failed:
        raise RuntimeError("; ".join(failed))
    return "Paseo plugins installed: " + ", ".join(args[-1] for args in todo)


def update_outcome(checks):
    """The maintain Outcome for `paseo plugin update --all --check --json` output.

    "attention" names each plugin with an update (or an unexpected outcome)
    and the command that applies them; "ok" when every plugin is current.
    """
    pending = [
        plugin["id"] if plugin.get("outcome") == _UPDATE
        else f"{plugin['id']} ({plugin.get('outcome')})"
        for plugin in checks
        if plugin.get("outcome") != _CURRENT
    ]
    if pending:
        return Outcome(
            "attention",
            f"Paseo plugin updates: {', '.join(pending)}; review and apply with "
            "`paseo plugin update --all`",
        )
    return Outcome("ok")


def check_updates(run=subprocess.run, which=shutil.which):
    """Report pending Paseo plugin updates without applying any.

    Returns an Outcome: "partial" when the daemon could not be asked, so an
    unchecked run is never read as up to date.
    """
    try:
        checks = _paseo(["plugin", "update", "--all", "--check"], run, which)
    except Unavailable as exc:
        return Outcome("partial", f"Paseo plugins not checked: {exc}")
    return update_outcome(checks)
