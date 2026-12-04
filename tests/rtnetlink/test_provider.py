"""
tests/rtnetlink/test_provider.py
"""

from routesia.rtnetlink.events import InterfaceAddEvent, InterfaceRemoveEvent


async def test_link_added_is_tracked(ip, service, iproute_provider):
    ip.add_dummy_link("enp2s0")
    await service.wait_for_event(InterfaceAddEvent, ifname="enp2s0")

    ifindex = ip.get_links("enp2s0")["enp2s0"]["ifindex"]
    assert iproute_provider.interface_name_map["enp2s0"] == ifindex
    assert iproute_provider.interface_map[ifindex] == "enp2s0"


async def test_link_removed_is_not_tracked(ip, service, iproute_provider):
    ip.add_dummy_link("enp2s0")
    await service.wait_for_event(InterfaceAddEvent, ifname="enp2s0")
    ifindex = iproute_provider.interface_name_map["enp2s0"]

    ip.delete_link("enp2s0")
    await service.wait_for_event(InterfaceRemoveEvent, ifname="enp2s0")

    assert "enp2s0" not in iproute_provider.interface_name_map
    assert ifindex not in iproute_provider.interface_map


async def test_readded_link_is_tracked_under_its_new_index(
    ip, service, iproute_provider
):
    ip.add_dummy_link("enp2s0")
    await service.wait_for_event(InterfaceAddEvent, ifname="enp2s0")
    old_ifindex = iproute_provider.interface_name_map["enp2s0"]

    ip.delete_link("enp2s0")
    await service.wait_for_event(InterfaceRemoveEvent, ifname="enp2s0")
    ip.add_dummy_link("enp2s0")
    await service.wait_for_event(InterfaceAddEvent, ifname="enp2s0")

    new_ifindex = ip.get_links("enp2s0")["enp2s0"]["ifindex"]
    assert new_ifindex != old_ifindex
    assert iproute_provider.interface_name_map["enp2s0"] == new_ifindex
    assert iproute_provider.interface_map[new_ifindex] == "enp2s0"
    assert old_ifindex not in iproute_provider.interface_map
