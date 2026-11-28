"""
routesia/netfilter/config.py - Netfilter config
"""

from routesia.schema.v1 import interface_pb2, netfilter_pb2


class SkipRule(Exception):
    "Raised when a rule is not valid and should be skipped"
    pass


class Zone:
    def __init__(self, config):
        self.name = config.name
        self.interfaces = []
        for interface in config.interface:
            self.interfaces.append(interface)


class Rule:
    family = "inet"

    verdict_map = {
        netfilter_pb2.Rule.Verdict.Value("ACCEPT"): "accept",
        netfilter_pb2.Rule.Verdict.Value("DROP"): "drop",
    }

    def __init__(self, config, zones, interfaces):
        self.config = config
        self.zones = zones
        self.interfaces = interfaces

    def get_value_set(self, field):
        values = set()
        for value in field:
            values.add(value)
        return values

    def make_rule_match(self, match_type, parameter, values, negate):
        s = ""
        if values:
            values = [str(value) for value in values]
            s += "%s %s " % (match_type, parameter)
            if negate:
                s += "!= "
            if len(values) > 1:
                s += "{"
            s += ", ".join(values)
            if len(values) > 1:
                s += "}"
            s += " "
        return s

    def render(self):
        s = ""

        zone_input_interfaces = {
            name
            for zone_name in self.config.source_zone
            if zone_name in self.zones
            for name in self.zones[zone_name].interfaces
            if name in self.interfaces and self.interfaces[name].event is not None
        }
        if self.config.source_zone and not zone_input_interfaces:
            raise SkipRule
        if zone_input_interfaces:
            s += self.make_rule_match("meta", "iifname", zone_input_interfaces, False)

        zone_output_interfaces = {
            name
            for zone_name in self.config.destination_zone
            if zone_name in self.zones
            for name in self.zones[zone_name].interfaces
            if name in self.interfaces and self.interfaces[name].event is not None
        }
        if self.config.destination_zone and not zone_output_interfaces:
            raise SkipRule
        if zone_output_interfaces:
            s += self.make_rule_match("meta", "oifname", zone_output_interfaces, False)

        s += self.make_matches()
        s += self.verdict_map[self.config.verdict]

        if self.config.description:
            s += ' comment "%s"' % self.config.description

        return s

    def make_matches(self):
        s = ""

        for match in self.config.ip:
            s += self.make_rule_match(
                "ip", "protocol", self.get_value_set(match.protocol), match.negate
            )
            s += self.make_rule_match(
                "ip", "saddr", self.get_value_set(match.source), match.negate
            )
            s += self.make_rule_match(
                "ip", "daddr", self.get_value_set(match.destination), match.negate
            )

        for match in self.config.ip6:
            s += self.make_rule_match(
                "ip6", "nexthdr", self.get_value_set(match.protocol), match.negate
            )
            s += self.make_rule_match(
                "ip6", "saddr", self.get_value_set(match.source), match.negate
            )
            s += self.make_rule_match(
                "ip6", "daddr", self.get_value_set(match.destination), match.negate
            )

        for match in self.config.tcp:
            s += self.make_rule_match(
                "tcp", "sport", self.get_value_set(match.source), match.negate
            )
            s += self.make_rule_match(
                "tcp", "dport", self.get_value_set(match.destination), match.negate
            )

        for match in self.config.udp:
            s += self.make_rule_match(
                "udp", "sport", self.get_value_set(match.source), match.negate
            )
            s += self.make_rule_match(
                "udp", "dport", self.get_value_set(match.destination), match.negate
            )

        for match in self.config.icmp:
            s += self.make_rule_match(
                "icmp", "type", self.get_value_set(match.type), match.negate
            )
            s += self.make_rule_match(
                "icmp", "code", self.get_value_set(match.code), match.negate
            )

        for match in self.config.icmp6:
            s += self.make_rule_match(
                "icmpv6", "type", self.get_value_set(match.type), match.negate
            )
            s += self.make_rule_match(
                "icmpv6", "code", self.get_value_set(match.code), match.negate
            )

        for match in self.config.ct:
            s += self.make_rule_match(
                "ct", "state", self.get_value_set(match.state), match.negate
            )

        for match in self.config.meta:
            input_interfaces = {
                name
                for name in match.input_interface
                if name in self.interfaces and self.interfaces[name].event is not None
            }
            if match.input_interface and not match.negate and not input_interfaces:
                raise SkipRule
            output_interfaces = {
                name
                for name in match.output_interface
                if name in self.interfaces and self.interfaces[name].event is not None
            }
            if match.output_interface and not match.negate and not output_interfaces:
                raise SkipRule
            s += self.make_rule_match("meta", "iifname", input_interfaces, match.negate)
            s += self.make_rule_match(
                "meta", "oifname", output_interfaces, match.negate
            )
            s += self.make_rule_match(
                "meta", "protocol", self.get_value_set(match.protocol), match.negate
            )

        return s


class MasqueradeRule(Rule):
    def __init__(self, config):
        super().__init__(config, {}, {})

    @property
    def family(self):
        return "ip6" if self.config.family == netfilter_pb2.IPV6 else "ip"

    def render(self):
        return f'meta oifname "{self.config.interface}" masquerade'


class PortForwardRule(Rule):
    def __init__(self, masquerade, ip_forward):
        super().__init__(masquerade, {}, {})
        self.ip_forward = ip_forward

    @property
    def family(self):
        return "ip6" if self.config.family == netfilter_pb2.IPV6 else "ip"

    def render(self):
        if self.config.family == netfilter_pb2.IPV6:
            protocol_match = "ip6 nexthdr"
            dnat = "dnat ip6 addr . port"
            dnat_to = "dnat ip6 to"
        else:
            protocol_match = "ip protocol"
            dnat = "dnat ip addr . port"
            dnat_to = "dnat to"

        rules = []

        if self.ip_forward.port_map:
            udp_ports = {}
            tcp_ports = {}
            sctp_ports = {}
            for port_map in self.ip_forward.port_map:
                if port_map.protocol == netfilter_pb2.IPForwardProtocol.TCP:
                    tcp_ports[port_map.port] = (
                        port_map.destination_port
                        if port_map.destination_port
                        else port_map.port
                    )
                if port_map.protocol == netfilter_pb2.IPForwardProtocol.UDP:
                    udp_ports[port_map.port] = (
                        port_map.destination_port
                        if port_map.destination_port
                        else port_map.port
                    )
                if port_map.protocol == netfilter_pb2.IPForwardProtocol.SCTP:
                    sctp_ports[port_map.port] = (
                        port_map.destination_port
                        if port_map.destination_port
                        else port_map.port
                    )
            if udp_ports:
                map = ", ".join(
                    [
                        f"{port} : {self.ip_forward.destination} . {dest_port}"
                        for port, dest_port in udp_ports.items()
                    ]
                )
                rules.append(
                    f'iifname "{self.config.interface}" {protocol_match} udp {dnat} to udp dport map {{ {map} }}'
                )
            if tcp_ports:
                map = ", ".join(
                    [
                        f"{port} : {self.ip_forward.destination} . {dest_port}"
                        for port, dest_port in tcp_ports.items()
                    ]
                )
                rules.append(
                    f'iifname "{self.config.interface}" {protocol_match} tcp {dnat} to tcp dport map {{ {map} }}'
                )
            if sctp_ports:
                map = ", ".join(
                    [
                        f"{port} : {self.ip_forward.destination} . {dest_port}"
                        for port, dest_port in sctp_ports.items()
                    ]
                )
                rules.append(
                    f'iifname "{self.config.interface}" {protocol_match} sctp {dnat} to sctp dport map {{ {map} }}'
                )
        else:
            rules.append(
                f'iifname "{self.config.interface}" {dnat_to} {self.ip_forward.destination}'
            )

        return "\n".join(rules)


class MSSClampRule(Rule):
    def __init__(self, config, family):
        super().__init__(config, {}, {})
        self.family = family

    def render(self):
        overhead = 60 if self.family == "ip6" else 40
        return (
            f'meta oifname "{self.config.name}" tcp flags syn '
            f"tcp option maxseg size set {self.config.mss_clamp.mtu - overhead}"
        )


class DuplicateRule(Rule):
    def __init__(self, config, interfaces):
        super().__init__(config, {}, interfaces)

    @property
    def family(self):
        return "ip6" if self.config.family == netfilter_pb2.IPV6 else "ip"

    def render(self):
        if self.config.interface:
            interface = self.interfaces.get(self.config.interface)
            if interface is None or interface.event is None:
                raise SkipRule
        s = self.make_matches()
        s += "dup to %s" % self.config.destination
        if self.config.interface:
            s += ' device "%s"' % self.config.interface
        if self.config.description:
            s += ' comment "%s"' % self.config.description
        return s


class Chain:
    def __init__(self, name, chaintype, hook, priority, policy):
        self.name = name
        self.chaintype = chaintype
        self.hook = hook
        self.priority = priority
        self.policy = policy
        self.rules = []

    def __str__(self):
        s = "\tchain %s {\n" % self.name
        s += "\t\ttype %s hook %s priority %s; policy %s;\n\n" % (
            self.chaintype,
            self.hook,
            self.priority,
            self.policy,
        )

        for rule in self.rules:
            s += "\t\t%s\n" % rule

        s += "\t}\n"
        return s

    def add_rule(self, rule):
        try:
            rendered = rule.render()
        except SkipRule:
            return
        if rendered:
            self.rules.append(rendered)

    @property
    def should_exist(self):
        return bool(self.rules) or self.policy == "drop"


class Table:
    def __init__(self, name, tabletype):
        self.name = name
        self.tabletype = tabletype
        self.chains = {}

    def __str__(self):
        s = "table %s %s {\n" % (self.tabletype, self.name)
        for chain in self.chains.values():
            s += "%s\n" % chain
        s += "}\n"
        return s

    def add_chain(self, chain):
        self.chains[chain.name] = chain


class NetfilterConfig:
    def __init__(self, config, interfaces):
        self.config = config
        self.interfaces = interfaces
        self.zones = {}
        self.tables = {}
        self.chains = {}
        self.load()

    def add_chain(
        self,
        family,
        table,
        name,
        chaintype="filter",
        priority=0,
        policy=netfilter_pb2.ACCEPT,
    ):
        self.chains[(family, table, name)] = Chain(
            name,
            chaintype,
            name,
            priority,
            "drop" if policy == netfilter_pb2.DROP else "accept",
        )

    def __str__(self):
        s = "flush ruleset\n\n"
        for table in self.tables.values():
            s += "%s\n" % table
        return s

    def has_content(self):
        return bool(self.tables)

    def load(self):
        self.zones = {
            zone_config.name: Zone(zone_config) for zone_config in self.config.zone
        }
        self.add_chain("inet", "filter", "input", policy=self.config.input.policy)
        self.add_chain("inet", "filter", "forward", policy=self.config.forward.policy)
        for family in ("ip", "ip6"):
            self.add_chain(family, "nat", "prerouting", chaintype="nat")
            self.add_chain(
                family, "nat", "postrouting", chaintype="nat", priority=100
            )
            self.add_chain(family, "mangle", "prerouting", priority="mangle")
            self.add_chain(family, "mangle", "postrouting")

        self.add_input_rules()
        self.add_forward_rules()
        self.add_masquerade_rules()
        self.add_port_forward_rules()
        self.add_duplicate_rules()
        self.add_mss_clamp_rules()

        for chain_id, chain in self.chains.items():
            if chain.should_exist:
                family, table_name = chain_id[:2]
                table = self.tables.setdefault(
                    (family, table_name), Table(table_name, family)
                )
                table.add_chain(chain)

    def add_input_rules(self):
        for rule_config in self.config.input.rule:
            self.chains[("inet", "filter", "input")].add_rule(
                Rule(rule_config, self.zones, self.interfaces)
            )

    def add_forward_rules(self):
        for rule_config in self.config.forward.rule:
            self.chains[("inet", "filter", "forward")].add_rule(
                Rule(rule_config, self.zones, self.interfaces)
            )

    def add_masquerade_rules(self):
        for masquerade in self.config.masquerade:
            rule = MasqueradeRule(masquerade)
            self.chains[(rule.family, "nat", "postrouting")].add_rule(rule)

    def add_port_forward_rules(self):
        for masquerade in self.config.masquerade:
            for ip_forward in masquerade.ip_forward:
                rule = PortForwardRule(masquerade, ip_forward)
                self.chains[(rule.family, "nat", "prerouting")].add_rule(rule)

    def add_duplicate_rules(self):
        for duplicate_config in self.config.duplicate:
            rule = DuplicateRule(duplicate_config, self.interfaces)
            self.chains[(rule.family, "mangle", "prerouting")].add_rule(rule)

    def add_mss_clamp_rules(self):
        for interface in self.interfaces.values():
            if interface.config is None:
                continue
            clamp = interface.config.mss_clamp
            if not clamp.mtu:
                continue
            families = ["ip", "ip6"]
            if clamp.family == interface_pb2.MSSClamp.IPV4:
                families = ["ip"]
            elif clamp.family == interface_pb2.MSSClamp.IPV6:
                families = ["ip6"]
            for family in families:
                rule = MSSClampRule(interface.config, family)
                self.chains[(rule.family, "mangle", "postrouting")].add_rule(rule)
