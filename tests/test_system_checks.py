"""Tests for the report-only system checks, fed output recorded from real tools."""

# Test names document each case.
# Each check returns a list, unpacked as `[finding] =` to assert exactly one.
# pylint: disable=missing-function-docstring,unbalanced-tuple-unpacking

import subprocess
import types

from manage import system_checks as sc

_Done = types.SimpleNamespace  # stands in for subprocess.CompletedProcess


def _fake(outputs):
    """A `run` returning recorded stdout keyed by the command's first two words."""

    def run(argv, **_):
        key = " ".join(argv[:2])
        if key not in outputs:
            raise AssertionError(f"unexpected command: {argv}")
        return _Done(returncode=0, stdout=outputs[key], stderr="")

    return run


def _all_installed(name):
    return f"/usr/bin/{name}"


def _none_installed(_name):
    return None


# --- parsers -----------------------------------------------------------------


def test_apt_output_skips_its_listing_header():
    text = "Listing...\nvim/noble 2:9.1 amd64 [upgradable from: 2:9.0]\ncurl/noble 8 amd64\n"

    assert sc.parse_apt_upgradable(text) == ["vim", "curl"]


def test_snap_reports_nothing_when_all_are_current():
    assert not sc.parse_snap_refresh("All snaps up to date.\n")


def test_snap_lists_pending_refreshes():
    text = "Name  Version  Rev  Size  Publisher  Notes\nfirefox  162  9387  313MB  mozilla  -\n"

    assert sc.parse_snap_refresh(text) == ["firefox"]


def test_fwupd_json_gives_device_and_version():
    text = '{"Devices": [{"Name": "UEFI CA", "Releases": [{"Version": "2023"}]}]}'

    assert sc.parse_fwupd(text) == [("UEFI CA", "2023")]


def test_fwupd_plain_text_means_no_updates():
    assert not sc.parse_fwupd("No updatable devices")


def test_systemctl_failed_gives_unit_names():
    text = "logrotate.service loaded failed failed Rotate log files\n"

    assert sc.parse_systemctl_failed(text) == ["logrotate.service"]


def test_docker_sizes_are_decimal():
    assert sc.parse_docker_size("9.543GB") == 9_543_000_000
    assert sc.parse_docker_size("127kB") == 127_000
    assert sc.parse_docker_size("1.459GB (12%)") == 1_459_000_000
    assert sc.parse_docker_size("0B") == 0


# --- checks ------------------------------------------------------------------


def test_every_check_is_quiet_when_no_tool_is_installed(tmp_path):
    checks = [c for c in sc.CHECKS if c not in (sc.check_reboot, sc.check_disk)]
    for check in checks:
        assert check(_fake({}), _none_installed) == [], check.__name__
    assert not sc.check_reboot(None, None, flag=tmp_path / "reboot-required")


def test_apt_upgrades_name_the_command_to_run():
    run = _fake({"apt list": "Listing...\nvim/noble 2 amd64\n"})

    [finding] = sc.check_apt(run, _all_installed)

    assert finding.detail.startswith("1 upgradable")
    assert "sudo apt full-upgrade" in finding.action


def test_reboot_lists_the_packages_that_need_it(tmp_path):
    flag = tmp_path / "reboot-required"
    flag.write_text("*** System restart required ***\n")
    (tmp_path / "reboot-required.pkgs").write_text("linux-base\nlinux-base\nlibc6\n")

    [finding] = sc.check_reboot(None, None, flag=flag)

    assert finding.detail == "required: libc6, linux-base"


def test_failed_units_cover_system_and_user_scope():
    def run(argv, **_):
        unit = "user.service" if "--user" in argv else "logrotate.service"
        return _Done(returncode=0, stdout=f"{unit} loaded failed failed x\n", stderr="")

    [finding] = sc.check_failed_units(run, _all_installed)

    assert finding.detail == "failed: logrotate.service (system), user.service (user)"


def test_disk_warns_only_past_the_threshold():
    def usage(mount):
        return types.SimpleNamespace(total=100, used=90 if mount == "/" else 10)

    [finding] = sc.check_disk(None, None, mounts=("/", "/home"), usage=usage)

    assert finding.detail == "/ 90%"


def test_docker_ignores_volumes_when_counting_reclaimable_space():
    text = "Images\t1GB (12%)\nLocal Volumes\t50GB (80%)\nBuild Cache\t2GB\n"

    assert not sc.check_docker(_fake({"docker system": text}), _all_installed)


def test_docker_warns_on_a_large_build_cache():
    text = "Images\t1GB (12%)\nBuild Cache\t9.5GB\n"

    [finding] = sc.check_docker(_fake({"docker system": text}), _all_installed)

    assert finding.detail == "10.5 GB reclaimable (build cache 9.5 GB)"
    assert "volume" not in finding.action


def test_checkouts_report_uncommitted_and_unpushed_work(tmp_path):
    (tmp_path / "dotfiles_local" / ".git").mkdir(parents=True)

    def run(argv, **_):
        out = " M README.md\n" if "status" in argv else "2\n"
        return _Done(returncode=0, stdout=out, stderr="")

    [finding] = sc.check_checkouts(run, _all_installed, home=tmp_path)

    assert finding.check == "dotfiles_local"
    assert finding.detail == "1 uncommitted, 2 unpushed commit(s)"


def test_a_timed_out_tool_is_treated_as_absent():
    def run(argv, **_):
        raise subprocess.TimeoutExpired(argv, 1)

    assert not sc.check_firmware(run, _all_installed)


# --- run_checks --------------------------------------------------------------


def test_run_checks_prints_each_finding_with_its_fix_and_keeps_going():
    def fine(_run, _which):
        return [sc.Finding("apt", "3 upgradable", "sudo apt full-upgrade")]

    def broken(_run, _which):
        raise OSError("nope")

    lines = []
    findings, broken_list = sc.run_checks([broken, fine], emit=lines.append)

    assert [f.check for f in findings] == ["apt"]
    assert broken_list == ["broken: nope"]
    assert lines == ["apt: 3 upgradable", "  -> sudo apt full-upgrade"]
