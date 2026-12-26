"""Tests for the report-only system checks, fed output recorded from real tools.

Debian and RedHat cases sit side by side: the point of the module is that both
families get the same checks, and that a check unable to look says so.
"""

# Test names document each case.
# Each check returns a list, unpacked as `[finding] =` to assert exactly one.
# pylint: disable=missing-function-docstring,unbalanced-tuple-unpacking

import subprocess
import types

from manage import system_checks as sc

_Done = types.SimpleNamespace  # stands in for subprocess.CompletedProcess


def _fake(outputs):
    """A `run` answering from recorded (returncode, stdout) keyed by the first two words."""

    def run(argv, **_):
        key = " ".join(argv[:2])
        if key not in outputs:
            raise AssertionError(f"unexpected command: {argv}")
        code, out = outputs[key]
        return _Done(returncode=code, stdout=out, stderr="")

    return run


def _all_installed(name):
    return f"/usr/bin/{name}"


def _none_installed(_name):
    return None


# --- os family ---------------------------------------------------------------


def test_os_family_reads_id_and_id_like(tmp_path):
    release = tmp_path / "os-release"
    cases = {
        'ID=ubuntu\nID_LIKE=debian\n': "Debian",
        'ID="rhel"\nID_LIKE="fedora"\n': "RedHat",
        'ID="rocky"\nID_LIKE="rhel centos fedora"\n': "RedHat",
        'ID=fedora\n': "RedHat",
        'ID=arch\n': None,
    }
    for text, family in cases.items():
        release.write_text(text)
        assert sc.os_family(release) == family, text


def test_os_family_is_none_without_os_release(tmp_path):
    assert sc.os_family(tmp_path / "missing") is None


# --- parsers -----------------------------------------------------------------


def test_apt_output_skips_its_listing_header():
    text = "Listing...\nvim/noble 2:9.1 amd64 [upgradable from: 2:9.0]\ncurl/noble 8 amd64\n"

    assert sc.parse_apt_upgradable(text) == ["vim", "curl"]


def test_dnf_output_handles_wrapped_lines_and_stops_at_obsoletes():
    text = (
        "\n"
        "kernel.x86_64                     5.14.0-503.el9          baseos\n"
        "python3-a-very-long-package-name-indeed.noarch\n"
        "                                  1.2-3.el9               appstream\n"
        "Obsoleting Packages\n"
        "grub2-tools.x86_64                1:2.06-80.el9           baseos\n"
    )

    assert sc.parse_dnf_check_update(text) == [
        "kernel",
        "python3-a-very-long-package-name-indeed",
    ]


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


def test_container_sizes_are_decimal():
    assert sc.parse_size("9.543GB") == 9_543_000_000
    assert sc.parse_size("127kB") == 127_000
    assert sc.parse_size("1.459GB (12%)") == 1_459_000_000
    assert sc.parse_size("0B") == 0


# --- packages ----------------------------------------------------------------


def test_apt_upgrades_name_the_command_to_run():
    run = _fake({"apt list": (0, "Listing...\nvim/noble 2 amd64\n")})

    [finding] = sc.check_packages(run, _all_installed, family="Debian")

    assert finding.detail.startswith("1 apt upgradable")
    assert "sudo apt full-upgrade" in finding.action


def test_dnf_exit_100_means_updates():
    run = _fake({"dnf check-update": (100, "kernel.x86_64  5.14.0-503.el9  baseos\n")})

    [finding] = sc.check_packages(run, _all_installed, family="RedHat")

    assert finding.detail == "1 dnf upgradable"
    assert finding.action == "sudo dnf upgrade"


def test_dnf_exit_0_means_current():
    run = _fake({"dnf check-update": (0, "")})

    assert not sc.check_packages(run, _all_installed, family="RedHat")


def test_a_dnf_error_is_not_checked_rather_than_clean():
    run = _fake({"dnf check-update": (1, "")})

    assert sc.check_packages(run, _all_installed, family="RedHat") is None


def test_packages_are_not_checked_on_an_unknown_distro():
    assert sc.check_packages(_fake({}), _all_installed, family="Arch") is None
    assert sc.check_packages(_fake({}), _none_installed, family="Debian") is None


# --- reboot ------------------------------------------------------------------


def test_debian_reboot_lists_the_packages_that_need_it(tmp_path):
    flag = tmp_path / "reboot-required"
    flag.write_text("*** System restart required ***\n")
    (tmp_path / "reboot-required.pkgs").write_text("linux-base\nlinux-base\nlibc6\n")

    [finding] = sc.check_reboot(None, None, family="Debian", flag=flag)

    assert finding.detail == "required: libc6, linux-base"


def test_debian_without_the_flag_needs_no_reboot(tmp_path):
    assert not sc.check_reboot(None, None, family="Debian", flag=tmp_path / "reboot-required")


def test_redhat_reboot_reads_needs_restarting():
    needed = "Core libraries or services have been updated since boot-up:\n  * kernel\n\n" \
             "Reboot is required to fully utilize these updates.\n"
    fine = "No core libraries or services have been updated since boot-up.\n" \
           "Reboot should not be necessary.\n"

    [finding] = sc.check_reboot(_fake({"dnf needs-restarting": (1, needed)}), _all_installed,
                                family="RedHat")
    assert finding.detail == "required"
    assert not sc.check_reboot(_fake({"dnf needs-restarting": (0, fine)}), _all_installed,
                               family="RedHat")


def test_redhat_without_the_plugin_is_not_checked():
    run = _fake({"dnf needs-restarting": (1, "No such command: needs-restarting.")})

    assert sc.check_reboot(run, _all_installed, family="RedHat") is None


# --- the rest ----------------------------------------------------------------


def test_firmware_without_fwupd_is_not_checked():
    assert sc.check_firmware(_fake({}), _none_installed) is None


def test_a_timed_out_tool_is_not_checked():
    def run(argv, **_):
        raise subprocess.TimeoutExpired(argv, 1)

    assert sc.check_firmware(run, _all_installed) is None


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
    which = {"docker": "/usr/bin/docker"}.get

    assert not sc.check_containers(_fake({"docker system": (0, text)}), which)


def test_docker_and_podman_are_each_checked():
    outputs = {
        "docker system": (0, "Images\t1GB (12%)\nBuild Cache\t9.5GB\n"),
        "podman system": (0, "Images\t6GB (40%)\nContainers\t0B (0%)\n"),
    }

    docker, podman = sc.check_containers(_fake(outputs), _all_installed)

    assert docker.detail == "10.5 GB reclaimable (build cache 9.5 GB)"
    assert podman.detail == "6.0 GB reclaimable"
    assert podman.action.startswith("podman image prune")
    assert "volume" not in docker.action + podman.action


def test_checkouts_report_uncommitted_and_unpushed_work(tmp_path):
    (tmp_path / "dotfiles_local" / ".git").mkdir(parents=True)

    def run(argv, **_):
        out = " M README.md\n" if "status" in argv else "2\n"
        return _Done(returncode=0, stdout=out, stderr="")

    [finding] = sc.check_checkouts(run, _all_installed, home=tmp_path)

    assert finding.check == "dotfiles_local"
    assert finding.detail == "1 uncommitted, 2 unpushed commit(s)"


# --- run_checks --------------------------------------------------------------


def test_run_checks_reports_findings_unchecked_and_broken_separately():
    def fine(_run, _which):
        return [sc.Finding("packages", "3 apt upgradable", "sudo apt full-upgrade")]

    def cannot_look(_run, _which):
        return None

    def broken(_run, _which):
        raise OSError("nope")

    lines = []
    report = sc.run_checks(
        [
            ("broken", broken, ""),
            ("packages", fine, ""),
            ("firmware", cannot_look, "install fwupd"),
        ],
        emit=lines.append,
    )

    assert [f.check for f in report.findings] == ["packages"]
    assert report.unchecked == ["firmware (install fwupd)"]
    assert report.broken == ["broken: nope"]
    assert lines == [
        "packages: 3 apt upgradable",
        "  -> sudo apt full-upgrade",
        "not checked: firmware (install fwupd)",
    ]
