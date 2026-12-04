"""
tests/route/test_entities.py
"""

import errno
from ipaddress import ip_address, ip_interface, ip_network
from types import SimpleNamespace

import pytest
from pyroute2 import NetlinkError

from routesia.dhcp.client.events import DHCPv4LeaseAcquired
from routesia.route.entities import (
    PROTO_ID,
    RT_SCOPE_LINK,
    RouteState,
    TableEntity,
)
from routesia.schema.v1 import route_pb2


class FakeIPRoute:
    def __init__(self):
        self.routes = []
        self.error = None

    def route(self, cmd, **kwargs):
        if self.error:
            raise self.error
        if cmd in ("replace", "delete"):
            self.routes = [
                route for route in self.routes if route["dst"] != kwargs["dst"]
            ]
        if cmd == "replace":
            self.routes.append(kwargs)


class FakeIPRouteProvider:
    def __init__(self):
        self.iproute = FakeIPRoute()
        self.interface_name_map = {"eth0": 2, "pppoe0": 3}
        self.interface_map = {ifindex: name for name, ifindex in self.interface_name_map.items()}

    def get_interface_name_by_index(self, index):
        return self.interface_map[index]


def make_table():
    provider = FakeIPRouteProvider()
    table = TableEntity(provider, 254, "main")
    return table, provider


def make_lease(address="192.168.1.10/24", gateway="192.168.1.1"):
    return DHCPv4LeaseAcquired(
        interface="eth0",
        table=0,
        address=ip_interface(address),
        gateway=ip_address(gateway),
        routes=[],
        mtu=1500,
        domain_name="",
        domain_name_servers=[],
        search_domains=[],
        ntp_servers=[],
        server_identifier=ip_address("192.168.1.254"),
    )


def destinations(provider):
    return [route["dst"] for route in provider.iproute.routes]


def test_dhcp_lease_installs_subnet_then_default_route():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))

    table.handle_dhcp_lease_acquired(make_lease())

    assert destinations(provider) == ["192.168.1.0/24", "0.0.0.0/0"]


def test_dhcp_lease_replaces_changed_routes():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    table.handle_dhcp_lease_acquired(make_lease())

    provider.iproute.routes.clear()
    table.handle_dhcp_lease_acquired(
        make_lease(address="192.168.2.10/24", gateway="192.168.2.1")
    )

    assert destinations(provider) == ["192.168.2.0/24", "0.0.0.0/0"]
    assert provider.iproute.routes[1]["gateway"] == "192.168.2.1"


def test_dhcp_routes_install_when_interface_appears():
    table, provider = make_table()
    table.handle_dhcp_lease_acquired(make_lease())

    assert destinations(provider) == []

    table.handle_interface_add(SimpleNamespace(ifname="eth0"))

    assert destinations(provider) == ["192.168.1.0/24", "0.0.0.0/0"]


def make_pppoe_table():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="pppoe0"))
    return table, provider


def test_pppoe_link_up_installs_default_route():
    table, provider = make_pppoe_table()

    table.handle_pppoe_link_up("pppoe0", 4)

    assert provider.iproute.routes == [
        {
            "table": 254,
            "dst": "0.0.0.0/0",
            "proto": PROTO_ID,
            "oif": 3,
            "scope": RT_SCOPE_LINK,
        }
    ]


def test_pppoe_ipv6_link_up_installs_default_route():
    table, provider = make_pppoe_table()

    table.handle_pppoe_link_up("pppoe0", 6)

    assert provider.iproute.routes == [
        {
            "table": 254,
            "dst": "::/0",
            "proto": PROTO_ID,
            "oif": 3,
            "scope": RT_SCOPE_LINK,
        }
    ]


def test_pppoe_link_up_is_idempotent():
    table, provider = make_pppoe_table()

    table.handle_pppoe_link_up("pppoe0", 4)
    table.handle_pppoe_link_up("pppoe0", 4)

    assert len(provider.iproute.routes) == 1


def test_pppoe_link_down_removes_default_route():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)

    table.handle_pppoe_link_down("pppoe0", 4)

    assert provider.iproute.routes == []
    assert "pppoe0" not in table.dynamic_routes


def test_pppoe_link_down_leaves_other_routes():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    table.handle_pppoe_link_up("pppoe0", 6)

    table.handle_pppoe_link_down("pppoe0", 4)

    assert destinations(provider) == ["::/0"]


def test_pppoe_link_down_tolerates_route_already_removed():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    provider.iproute.error = NetlinkError(errno.ESRCH, "No such process")

    table.handle_pppoe_link_down("pppoe0", 4)

    assert "pppoe0" not in table.dynamic_routes


def test_route_removal_reraises_unexpected_errors():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    provider.iproute.error = NetlinkError(errno.EPERM, "Operation not permitted")

    with pytest.raises(NetlinkError):
        table.handle_pppoe_link_down("pppoe0", 4)


def test_pppoe_route_add_is_retried_when_link_is_not_ready():
    table, provider = make_pppoe_table()
    provider.iproute.error = NetlinkError(errno.ENETDOWN, "Network is down")

    table.handle_pppoe_link_up("pppoe0", 4)

    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]
    assert route.state == RouteState.WAITING
    assert route.route_args is None

    provider.iproute.error = None
    table.handle_interface_add(SimpleNamespace(ifname="pppoe0"))

    assert route.state == RouteState.INSTALLED
    assert route.route_args["dst"] == "0.0.0.0/0"


def test_pppoe_route_waits_when_interface_index_is_stale():
    """
    The link comes up before the interface event that carries its new ifindex,
    so the kernel rejects the route
    """
    table, provider = make_pppoe_table()
    provider.iproute.error = NetlinkError(errno.ENODEV, "No such device")

    table.handle_pppoe_link_up("pppoe0", 4)

    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]
    assert route.state == RouteState.WAITING
    assert route.route_args is None


def test_pppoe_route_installs_when_interface_event_follows_failed_install():
    """
    The interface event that arrives after the failed install carries the
    ifindex the route needs
    """
    table, provider = make_pppoe_table()
    provider.interface_name_map["pppoe0"] = 9
    provider.iproute.error = NetlinkError(errno.ENODEV, "No such device")
    table.handle_pppoe_link_up("pppoe0", 4)
    provider.iproute.error = None

    provider.interface_name_map["pppoe0"] = 10
    table.handle_interface_add(SimpleNamespace(ifname="pppoe0"))

    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]
    assert route.state == RouteState.INSTALLED
    assert route.route_args["oif"] == 10


def test_pppoe_route_waits_when_interface_is_unknown():
    table, provider = make_table()
    del provider.interface_name_map["pppoe0"]

    table.handle_pppoe_link_up("pppoe0", 4)

    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]
    assert route.state == RouteState.WAITING
    assert destinations(provider) == []


def make_static_route_config(destination, interfaces):
    config = route_pb2.RouteConfig()
    config.destination = destination
    for interface in interfaces:
        nexthop = config.nexthop.add()
        nexthop.interface = interface
    return config


def make_static_route_table(destination, interface):
    table, provider = make_table()
    table.handle_config_change(
        SimpleNamespace(route=[make_static_route_config(destination, [interface])])
    )
    return table, provider


def test_static_route_waits_for_interface():
    table, provider = make_static_route_table("10.0.0.0/8", "eth1")

    assert destinations(provider) == []

    provider.interface_name_map["eth1"] = 4
    table.handle_interface_add(SimpleNamespace(ifname="eth1"))

    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.INSTALLED
    assert route.route_args["oif"] == 4


def test_static_multipath_route_installs():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    table.handle_interface_add(SimpleNamespace(ifname="pppoe0"))

    table.handle_config_change(
        SimpleNamespace(
            route=[make_static_route_config("10.0.0.0/8", ["eth0", "pppoe0"])]
        )
    )

    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.INSTALLED
    assert route.route_args["multipath"] == [{"oif": 2}, {"oif": 3}]


def test_static_route_replaces_changed_nexthop():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    table.handle_interface_add(SimpleNamespace(ifname="pppoe0"))
    table.handle_config_change(
        SimpleNamespace(route=[make_static_route_config("10.0.0.0/8", ["eth0"])])
    )

    table.handle_config_change(
        SimpleNamespace(route=[make_static_route_config("10.0.0.0/8", ["pppoe0"])])
    )

    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.INSTALLED
    assert route.route_args["oif"] == 3


def test_installed_static_route_is_removed_when_interface_is_unknown():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    table.handle_config_change(
        SimpleNamespace(route=[make_static_route_config("10.0.0.0/8", ["eth0"])])
    )

    table.handle_config_change(
        SimpleNamespace(route=[make_static_route_config("10.0.0.0/8", ["eth1"])])
    )

    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.WAITING
    assert destinations(provider) == []


def test_waiting_route_removal_does_not_touch_the_kernel():
    table, provider = make_static_route_table("10.0.0.0/8", "eth1")
    route = table.routes[ip_network("10.0.0.0/8")]

    route.handle_config_remove()

    assert route.state == RouteState.WAITING
    assert destinations(provider) == []


def test_route_install_reraises_unexpected_errors():
    table, provider = make_pppoe_table()
    provider.iproute.error = NetlinkError(errno.EPERM, "Operation not permitted")

    with pytest.raises(NetlinkError):
        table.handle_pppoe_link_up("pppoe0", 4)


def make_route_event(destination, attrs):
    return SimpleNamespace(
        destination=ip_network(destination),
        message={"proto": PROTO_ID, "scope": 0, "table": 254},
        attrs=attrs,
    )


def test_route_add_event_records_kernel_state():
    table, provider = make_table()

    table.handle_route_add_event(
        make_route_event(
            "10.1.0.0/16",
            {
                "RTA_OIF": 2,
                "RTA_GATEWAY": "10.1.0.1",
                "RTA_PREFSRC": "10.1.1.1",
            },
        )
    )

    route = table.routes[ip_network("10.1.0.0/16")]
    assert route.kernel_state.present is True
    assert route.kernel_state.destination == "10.1.0.0/16"
    assert route.kernel_state.preferred_source == "10.1.1.1"
    assert route.kernel_state.nexthop[0].interface == "eth0"
    assert route.kernel_state.nexthop[0].gateway == "10.1.0.1"


def test_interface_events_ignore_routes_without_config():
    table, provider = make_table()
    table.handle_route_add_event(make_route_event("10.1.0.0/16", {"RTA_OIF": 2}))
    route = table.routes[ip_network("10.1.0.0/16")]

    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    table.handle_interface_remove(SimpleNamespace(ifname="eth0"))

    assert route.state == RouteState.WAITING
    assert destinations(provider) == []


def test_route_add_event_records_multipath_nexthops():
    table, provider = make_table()

    table.handle_route_add_event(
        make_route_event(
            "10.1.0.0/16",
            {
                "RTA_MULTIPATH": [
                    {"oif": 2, "attrs": [("RTA_GATEWAY", "10.1.0.1")]},
                    {"oif": 3, "attrs": []},
                ]
            },
        )
    )

    route = table.routes[ip_network("10.1.0.0/16")]
    assert [n.interface for n in route.kernel_state.nexthop] == ["eth0", "pppoe0"]
    assert route.kernel_state.nexthop[0].gateway == "10.1.0.1"


def test_static_route_installs_when_its_gateway_becomes_reachable():
    table, provider = make_table()
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    config = route_pb2.RouteConfig()
    config.destination = "10.0.0.0/8"
    nexthop = config.nexthop.add()
    nexthop.gateway = "10.1.1.1"
    nexthop.interface = "eth0"
    table.handle_config_change(SimpleNamespace(route=[config]))
    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.WAITING

    table.handle_route_add_event(make_route_event("10.1.0.0/16", {"RTA_OIF": 2}))

    assert route.state == RouteState.INSTALLED
    assert route.route_args["gateway"] == "10.1.1.1"
    assert route.route_args["oif"] == 2


def test_route_remove_event_forgets_unconfigured_route():
    table, provider = make_table()
    table.handle_route_add_event(make_route_event("10.1.0.0/16", {"RTA_OIF": 2}))

    table.handle_route_remove_event(make_route_event("10.1.0.0/16", {}))

    assert ip_network("10.1.0.0/16") not in table.routes


def test_interface_removal_returns_installed_static_route_to_waiting():
    table, provider = make_static_route_table("10.0.0.0/8", "eth0")
    table.handle_interface_add(SimpleNamespace(ifname="eth0"))
    route = table.routes[ip_network("10.0.0.0/8")]
    assert route.state == RouteState.INSTALLED

    table.handle_interface_remove(SimpleNamespace(ifname="eth0"))

    assert route.state == RouteState.WAITING


def test_installed_route_is_reinstalled_when_kernel_drops_it():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]
    provider.iproute.routes.clear()

    route.handle_remove_event()

    assert route.state == RouteState.INSTALLED
    assert destinations(provider) == ["0.0.0.0/0"]


def test_interface_removal_returns_installed_route_to_waiting():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]

    table.handle_interface_remove(SimpleNamespace(ifname="pppoe0"))

    assert route.state == RouteState.WAITING
    assert route.route_args is None
    # The delete that goes with it fails with ENODEV against a real kernel
    # because the interface took the route with it, and is tolerated
    assert destinations(provider) == []


def test_reports_install_state():
    table, provider = make_pppoe_table()
    table.handle_pppoe_link_up("pppoe0", 4)
    route = table.dynamic_routes["pppoe0"][ip_network("0.0.0.0/0")]

    message = route_pb2.RouteState()
    route.to_message(message)
    assert message.state == route_pb2.RouteState.State.INSTALLED

    table.handle_interface_remove(SimpleNamespace(ifname="pppoe0"))
    message = route_pb2.RouteState()
    route.to_message(message)
    assert message.state == route_pb2.RouteState.State.WAITING
