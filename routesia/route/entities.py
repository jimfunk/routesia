"""
routesia/route/route.py - Route support
"""

import errno
from enum import IntEnum
from ipaddress import (
    IPv4Address,
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_address,
    ip_network,
)
import logging
from pyroute2 import NetlinkError

from routesia.dhcp.client.events import DHCPv4LeasePreinit
from routesia.schema.v1 import route_pb2


logger = logging.getLogger(__name__)


PROTO_ID = 52

RT_SCOPE_UNIVERSE = 0
RT_SCOPE_SITE = 200
RT_SCOPE_LINK = 253
RT_SCOPE_HOST = 254
RT_SCOPE_NOWHERE = 255


class RouteState(IntEnum):
    WAITING = route_pb2.RouteState.State.WAITING
    INSTALLED = route_pb2.RouteState.State.INSTALLED


class TableEntity:
    def __init__(self, iproute, id, name=None, config=None):
        super().__init__()
        self.config = config
        self.iproute = iproute
        self.id = id
        self.name = name
        if self.config and self.config.name:
            self.name = self.config.name
        self.routes = {}
        self.dynamic_routes: dict[
            str, dict[IPv4Network | IPv6Network, DynamicRouteEntity]
        ] = {}
        self.interfaces = set()

    def handle_config_change(self, config):
        self.config = config
        self.apply()

    def apply(self):
        configured_destinations = []

        for route_config in self.config.route:
            destination = ip_network(route_config.destination)
            configured_destinations.append(destination)
            if destination not in self.routes:
                self.routes[destination] = RouteEntity(self.iproute, self, destination)
            self.routes[destination].handle_config_change(route_config)

        for destination, route in self.routes.items():
            if destination not in configured_destinations and route.config:
                route.handle_config_remove()

    def find_route_config(self, event):
        if not self.config:
            return None
        for route_config in self.config.route:
            if ip_network(route_config.destination) == event.destination:
                return route_config
        return None

    def nexthop_accessible(self, nexthop):
        """
        Returns True if the nexthop is accessible
        """
        if not nexthop.gateway:
            # Interface route
            return nexthop.interface in self.interfaces

        gateway = ip_address(nexthop.gateway)

        for destination, route in self.routes.items():
            if gateway not in destination:
                continue
            for candidate in route.kernel_state.nexthop:
                if not candidate.interface:
                    continue
                if nexthop.interface and candidate.interface != nexthop.interface:
                    continue
                return True
        return False

    def handle_dhcp_lease_preinit(self, event: DHCPv4LeasePreinit):
        if event.address and event.interface in self.dynamic_routes:
            if event.address.network in self.dynamic_routes[event.interface]:
                route = self.dynamic_routes[event.interface][event.address.network]
                route.remove()
                del self.dynamic_routes[event.interface][event.address.network]
                if not self.dynamic_routes[event.interface]:
                    del self.dynamic_routes[event.interface]

    def handle_dhcp_lease_acquired(self, event: DHCPv4LeasePreinit):
        existing_interface_routes = set()
        existing_gateway_routes = set()
        if event.interface in self.dynamic_routes:
            for route in self.dynamic_routes[event.interface].values():
                if route.gateway:
                    existing_gateway_routes.add((route.destination, route.gateway))
                else:
                    existing_interface_routes.add((route.destination, route.gateway))
        else:
            self.dynamic_routes[event.interface] = {}

        new_interface_routes = {(event.address.network, None)}
        new_gateway_routes = set()
        if event.gateway:
            new_gateway_routes.add((ip_network("0.0.0.0/0"), event.gateway))
        for route in event.routes:
            if route.gateway:
                new_gateway_routes.add((route.destination, route.gateway))
            else:
                new_interface_routes.add((route.destination, route.gateway))

        for destination, _ in existing_gateway_routes - new_gateway_routes:
            route = self.dynamic_routes[event.interface].pop(destination)
            route.remove()

        for destination, _ in existing_interface_routes - new_interface_routes:
            route = self.dynamic_routes[event.interface].pop(destination)
            route.remove()

        for routes in (
            new_interface_routes - existing_interface_routes,
            new_gateway_routes - existing_gateway_routes,
        ):
            for destination, gateway in routes:
                logger.info(
                    f"Adding DHCP route {destination} via {gateway or event.interface}"
                )
                self.dynamic_routes[event.interface][destination] = DynamicRouteEntity(
                    self.iproute,
                    self,
                    event.interface,
                    destination,
                    gateway,
                    event.address.ip,
                )
                self.dynamic_routes[event.interface][destination].apply()

    def handle_dhcp_lease_lost(self, event: DHCPv4LeasePreinit):
        if event.interface in self.dynamic_routes:
            for route in self.dynamic_routes[event.interface].values():
                route.remove()
            del self.dynamic_routes[event.interface]

    def handle_pppoe_link_up(self, interface: str, family: int):
        destination = ip_network("0.0.0.0/0" if family == 4 else "::/0")
        routes = self.dynamic_routes.setdefault(interface, {})
        if destination not in routes:
            logger.info(f"Adding PPPoE route {destination} via {interface}")
            routes[destination] = DynamicRouteEntity(
                self.iproute, self, interface, destination, None
            )
        routes[destination].apply()

    def handle_pppoe_link_down(self, interface: str, family: int):
        routes = self.dynamic_routes.get(interface, {})
        for destination in [d for d in routes if d.version == family]:
            routes.pop(destination).remove()
        if not routes:
            self.dynamic_routes.pop(interface, None)

    def handle_route_add_event(self, event):
        if event.destination not in self.routes:
            self.routes[event.destination] = RouteEntity(
                self.iproute, self, event.destination
            )
        self.routes[event.destination].handle_add_event(event)

        # A route that appeared may make another route installable
        for route in self.routes.values():
            if route.config and route.state != RouteState.INSTALLED:
                route.apply()

    def handle_route_remove_event(self, event):
        if event.destination in self.routes:
            route = self.routes[event.destination]
            route.handle_remove_event()
            if not route.config:
                del self.routes[event.destination]

    def handle_interface_add(self, event):
        self.interfaces.add(event.ifname)
        # Routes may be waiting for the interface, or for its ifindex
        for route in self.routes.values():
            route.apply()
        for routes in self.dynamic_routes.values():
            for route in routes.values():
                route.apply()

    def handle_interface_remove(self, event):
        self.interfaces.remove(event.ifname)
        for route in self.routes.values():
            route.apply()
        for routes in self.dynamic_routes.values():
            for route in routes.values():
                route.apply()


class RouteEntity:
    """
    A route in a table.

    The kernel has a route of its own accord after any configuration change, so
    the install state and the kernel's view are separate: ``state`` is whether
    this entity has put the route in the kernel, ``kernel_state`` is what the
    kernel has.

    This operates as a state machine::

        WAITING -> apply() -> INSTALLED
        WAITING -> apply() -> WAITING
        INSTALLED -> apply() -> INSTALLED
        INSTALLED -> apply() -> WAITING
        INSTALLED -> remove() -> WAITING
        INSTALLED -> handle_remove_event() -> WAITING -> apply()
    """

    def __init__(self, iproute, table: TableEntity, destination):
        super().__init__()
        self.config = None
        self.table = table
        self.destination = destination
        self.iproute = iproute
        self.state: RouteState = RouteState.WAITING
        self.kernel_state = route_pb2.RouteState()
        self.route_args = None

    @property
    def insertable(self):
        """
        Returns whether the route can be inserted
        """
        if self.config is None:
            return False
        if not all(self.table.nexthop_accessible(n) for n in self.config.nexthop):
            return False
        return all(
            not n.interface or n.interface in self.iproute.interface_name_map
            for n in self.config.nexthop
        )

    def get_route_args(self):
        kwargs = {
            "table": self.table.id,
            "dst": str(self.destination),
            "proto": PROTO_ID,
        }
        if len(self.config.nexthop) == 1:
            nexthop = self.config.nexthop[0]
            if nexthop.gateway:
                kwargs["gateway"] = nexthop.gateway
            if nexthop.interface:
                kwargs["oif"] = self.iproute.interface_name_map[nexthop.interface]
        elif self.config.nexthop:
            multipath = []
            for nexthop in self.config.nexthop:
                nexthop_args = {}
                if nexthop.gateway:
                    nexthop_args["gateway"] = nexthop.gateway
                if nexthop.interface:
                    nexthop_args["oif"] = self.iproute.interface_name_map[
                        nexthop.interface
                    ]
                multipath.append(nexthop_args)
            kwargs["multipath"] = multipath
        return kwargs

    def apply(self):
        if not self.insertable:
            if self.state == RouteState.INSTALLED:
                self.remove()
            return

        kwargs = self.get_route_args()
        if self.state == RouteState.INSTALLED and kwargs == self.route_args:
            return
        self.install(kwargs)

    def install(self, kwargs):
        try:
            self.iproute.iproute.route("replace", **kwargs)
        except NetlinkError as e:
            # A dynamic route from PPPoE may have been received before the interface
            # exists or is up
            if e.code not in (errno.ENETDOWN, errno.ENODEV, errno.ESRCH):
                raise
            logger.warning("Could not add route %s: %s" % (self.destination, e))
            return
        self.route_args = kwargs
        self.state = RouteState.INSTALLED

    def remove(self):
        if self.state != RouteState.INSTALLED:
            return
        try:
            self.iproute.iproute.route("delete", **self.route_args)
        except NetlinkError as e:
            # The kernel flushes routes when their interface goes away, so the
            # route may already be gone by the time we are told about it
            if e.code not in (errno.ENODEV, errno.ESRCH):
                raise
        self.route_args = None
        self.state = RouteState.WAITING

    def handle_add_event(self, event):
        self.kernel_state.present = True
        self.kernel_state.table_id = self.table.id
        self.kernel_state.destination = str(self.destination)
        self.kernel_state.protocol = event.message["proto"]
        self.kernel_state.scope = event.message["scope"]
        if "RTA_PREFSRC" in event.attrs:
            self.kernel_state.preferred_source = event.attrs["RTA_PREFSRC"]
        del self.kernel_state.nexthop[:]
        if "RTA_GATEWAY" in event.attrs or "RTA_OIF" in event.attrs:
            nexthop = self.kernel_state.nexthop.add()
            if "RTA_GATEWAY" in event.attrs:
                nexthop.gateway = event.attrs["RTA_GATEWAY"]
            if "RTA_OIF" in event.attrs:
                nexthop.interface = self.iproute.get_interface_name_by_index(
                    event.attrs["RTA_OIF"]
                )
        elif "RTA_MULTIPATH" in event.attrs:
            for message in event.attrs["RTA_MULTIPATH"]:
                attrs = dict(message["attrs"])
                nexthop = self.kernel_state.nexthop.add()
                nexthop.interface = self.iproute.get_interface_name_by_index(
                    message["oif"]
                )
                if "RTA_GATEWAY" in attrs:
                    nexthop.gateway = attrs["RTA_GATEWAY"]

        logger.debug("Route %s added in table %s" % (self.destination, self.table.id))

    def handle_remove_event(self):
        logger.debug(
            "Route %s removed from table %s" % (self.destination, self.table.id)
        )
        self.kernel_state.Clear()
        if self.state == RouteState.INSTALLED:
            self.route_args = None
            self.state = RouteState.WAITING
            self.apply()

    def handle_config_change(self, config):
        logger.debug("New route config in table %s:\n%s" % (self.table.id, config))
        self.config = config
        self.apply()

    def handle_config_remove(self):
        logger.debug(
            "Removed config for route %s in table %s"
            % (self.destination, self.table.id)
        )
        self.config = None
        self.remove()

    def to_message(self, message):
        "Set message parameters from entity state"
        message.CopyFrom(self.kernel_state)
        message.state = self.state


class DynamicRouteEntity(RouteEntity):
    def __init__(
        self,
        iproute,
        table: TableEntity,
        interface: str,
        destination: IPv4Network | IPv6Network,
        gateway: IPv4Address | IPv6Address | None,
        prefsrc: IPv4Address | IPv6Address | None = None,
    ):
        self.interface = interface
        self.gateway = gateway
        self.prefsrc = prefsrc
        super().__init__(iproute, table, destination)

    @property
    def insertable(self):
        """
        Returns whether the route can be inserted
        """
        return (
            self.interface in self.iproute.interface_name_map
            and self.interface in self.table.interfaces
        )

    def get_route_args(self):
        """
        Returns the arguments to install the route
        """
        kwargs = {
            "table": self.table.id,
            "dst": str(self.destination),
            "proto": PROTO_ID,
            "oif": self.iproute.interface_name_map[self.interface],
        }
        if self.gateway:
            kwargs["gateway"] = str(self.gateway)
        if self.prefsrc:
            kwargs["prefsrc"] = str(self.prefsrc)
        if not self.gateway:
            kwargs["scope"] = RT_SCOPE_LINK
        return kwargs

    def to_message(self, message):
        "Set message parameters from entity state"
        self.kernel_state.dynamic = True
        super().to_message(message)
