# Tests for aiab.provision's in-place upgrade, against a recording container.

from typing import Any

from aiab import provision


class _RecordingContainer:
    name = "rhema-proj-abc123"

    def __init__(self):
        self.cmds = []

    def exec(self, cmd, **kwargs):
        self.cmds.append(cmd)


def test_upgrade_in_place_skips_apt_without_system_packages():
    container: Any = _RecordingContainer()
    provision.upgrade_in_place(
        container,
        update_cmds=[("Updating ...", ["installer", "--go"])],
        system_packages=False,
    )
    assert not any("apt-get" in cmd for cmd in container.cmds)
    assert container.cmds[-1] == ["installer", "--go"]


def test_upgrade_in_place_runs_every_network_step_with_the_env():
    # In a restricted container the proxy variables have to reach apt and the
    # installer alike, or they go straight at a masked NIC.
    container: Any = _RecordingContainer()
    provision.upgrade_in_place(
        container,
        update_cmds=[("Updating ...", ["installer"])],
        system_packages=True,
        env={"HTTPS_PROXY": "http://127.0.0.1:3129"},
    )
    networked = [c for c in container.cmds if "apt-get" in c or "installer" in c]
    assert len(networked) == 3
    for cmd in networked:
        assert cmd[:2] == ["env", "HTTPS_PROXY=http://127.0.0.1:3129"]


def test_upgrade_in_place_masks_wait_online():
    # Containers built before the fixup pick it up on upgrade, so a restricted
    # one stops sitting out networkd's two-minute wait for a masked eth0.
    container: Any = _RecordingContainer()
    provision.upgrade_in_place(container, update_cmds=[], system_packages=False)
    assert ["systemctl", "mask", "systemd-networkd-wait-online.service"] in (
        container.cmds
    )
