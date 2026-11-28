"""
routesia/netfilter/provider.py - Netfilter provider
"""

import logging

from routesia.config.provider import ConfigProvider
from routesia.service import Provider, Service
from routesia.netfilter.config import NetfilterConfig
from routesia.netfilter.nftables import Nftables
from routesia.rtnetlink.events import InterfaceAddEvent, InterfaceRemoveEvent
from routesia.rpc import RPC
from routesia.schema.v1 import netfilter_pb2


logger = logging.getLogger("netfilter")


class Interface:
    """
    Represents an interface
    """

    def __init__(self, config=None, event=None):
        self.config = config
        self.event = event


class NetfilterProvider(Provider):
    def __init__(self, config: ConfigProvider, rpc: RPC, service: Service):
        self.config = config
        self.rpc = rpc
        self.service = service
        self.nft = Nftables()
        self.current_ruleset = None

        self.interfaces: dict[str, Interface] = {}

        self.config.register_change_handler(self.on_config_change)
        self.service.subscribe_event(InterfaceAddEvent, self.handle_interface_add)
        self.service.subscribe_event(InterfaceRemoveEvent, self.handle_interface_remove)

        self.rpc.register("netfilter/config/get", self.rpc_config_get)
        self.rpc.register("netfilter/config/update", self.rpc_config_update)

    def on_config_change(self, config):
        self.update_interface_configs()
        self.apply()

    def update_interface_configs(self):
        current_interface_names = set(self.interfaces.keys())
        new_interface_names = set()

        for interface_config in self.config.data.interfaces.interface:
            name = interface_config.name
            new_interface_names.add(name)
            if name in self.interfaces:
                self.interfaces[name].config = interface_config
            else:
                self.interfaces[name] = Interface(config=interface_config)

        for name in current_interface_names - new_interface_names:
            if not self.interfaces[name].event:
                del self.interfaces[name]
            else:
                self.interfaces[name].config = None

    async def handle_interface_add(self, interface_event):
        interface = self.interfaces.get(interface_event.ifname)
        if interface is None:
            interface = Interface()
            self.interfaces[interface_event.ifname] = interface
        interface.event = interface_event
        self.apply()

    async def handle_interface_remove(self, interface_event):
        interface = self.interfaces.get(interface_event.ifname)
        if interface is not None:
            interface.event = None
            if interface.config is None:
                del self.interfaces[interface_event.ifname]
        self.apply()

    def build_ruleset(self):
        config = NetfilterConfig(self.config.data.netfilter, self.interfaces)
        if not config.has_content():
            return None
        return str(config)

    def apply(self):
        ruleset = self.build_ruleset()
        if ruleset == self.current_ruleset:
            return
        if ruleset is None:
            self.flush()
        else:
            logger.info("Applying nftables")
            self.nft.cmd(ruleset)
            self.current_ruleset = ruleset

    def flush(self):
        logger.info("Flushing nftables")
        self.nft.cmd("flush ruleset")
        self.current_ruleset = None

    def start(self):
        self.update_interface_configs()
        self.apply()

    def stop(self):
        self.flush()

    async def rpc_config_get(self) -> netfilter_pb2.NetfilterConfig:
        return self.config.staged_data.netfilter

    async def rpc_config_update(self, msg: netfilter_pb2.NetfilterConfig) -> None:
        self.config.staged_data.netfilter.CopyFrom(msg)
