"""
tests/netfilter/test_provider.py
"""

from routesia.rtnetlink.events import InterfaceAddEvent, InterfaceRemoveEvent
from routesia.schema.v1 import config_pb2


def duplicate_config():
    config = config_pb2.Config()
    duplicate = config.netfilter.duplicate.add()
    duplicate.destination = "255.255.255.255"
    duplicate.interface = "eth2"
    duplicate.ip.add().destination.append("255.255.255.255")
    duplicate.udp.add().destination.append("6667")
    return config


async def test_device_rule_applied_when_interface_appears(
    ip, service, config_provider, netfilter_provider, nftables
):
    config = duplicate_config()
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)
    assert "ip" not in nftables.get_ruleset()

    ip.add_dummy_link("eth2")
    await service.wait_for_event(InterfaceAddEvent, ifname="eth2")

    assert "ip" in nftables.get_ruleset()


async def test_device_rule_removed_when_interface_disappears(
    ip, service, config_provider, netfilter_provider, nftables
):
    ip.add_dummy_link("eth2")
    await service.wait_for_event(InterfaceAddEvent, ifname="eth2")

    config = duplicate_config()
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)
    assert "ip" in nftables.get_ruleset()

    ip.delete_link("eth2")
    await service.wait_for_event(InterfaceRemoveEvent, ifname="eth2")

    assert "ip" not in nftables.get_ruleset()


async def test_unrelated_interface_does_not_reapply_ruleset(
    ip, service, config_provider, netfilter_provider, nftables
):
    ip.add_dummy_link("eth2")
    await service.wait_for_event(InterfaceAddEvent, ifname="eth2")

    config = duplicate_config()
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)
    ruleset = nftables.get_ruleset()

    ip.add_dummy_link("eth9")
    await service.wait_for_event(InterfaceAddEvent, ifname="eth9")

    assert nftables.get_ruleset() == ruleset


async def test_flushes_when_config_has_no_content(
    ip, service, config_provider, netfilter_provider, nftables
):
    ip.add_dummy_link("eth2")
    await service.wait_for_event(InterfaceAddEvent, ifname="eth2")

    config = duplicate_config()
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)
    assert "ip" in nftables.get_ruleset()

    config_provider.data.Clear()
    netfilter_provider.on_config_change(config_provider.data)

    assert nftables.get_ruleset() == {}


async def test_mss_clamp_updated_when_interface_config_changes(
    service, config_provider, netfilter_provider, nftables
):
    config = config_pb2.Config()
    interface = config.interfaces.interface.add()
    interface.name = "eth2"
    interface.mss_clamp.mtu = 1492
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)

    rules = nftables.get_ruleset()["ip"]["mangle"]["chains"]["postrouting"]["rules"]
    assert rules[0]["expr"][-1]["mangle"]["value"] == 1452

    config.interfaces.interface[0].mss_clamp.mtu = 1400
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)

    rules = nftables.get_ruleset()["ip"]["mangle"]["chains"]["postrouting"]["rules"]
    assert rules[0]["expr"][-1]["mangle"]["value"] == 1360


async def test_interface_forgotten_when_no_longer_configured(
    service, config_provider, netfilter_provider, nftables
):
    config = config_pb2.Config()
    interface = config.interfaces.interface.add()
    interface.name = "eth2"
    interface.mss_clamp.mtu = 1492
    config_provider.data.CopyFrom(config)
    netfilter_provider.on_config_change(config)
    assert "ip" in nftables.get_ruleset()

    config_provider.data.Clear()
    netfilter_provider.on_config_change(config_provider.data)

    assert netfilter_provider.interfaces == {}
    assert nftables.get_ruleset() == {}
