from datetime import datetime, timezone
from contextlib import contextmanager

import pytest

from asterisk_node_manager import peers
from asterisk_node_manager.database import session_factory
from asterisk_node_manager.models import PeerMapping


@pytest.mark.parametrize("node_id", ["123", "12ab"])
def test_normalize_peer_mapping_rejects_invalid_node_ids(node_id):
    with pytest.raises(ValueError):
        peers.normalize_peer_mapping(node_id, "radio.example.net")


def test_normalize_peer_mapping_accepts_hostname_and_optional_port():
    assert peers.normalize_peer_mapping("12345", "Radio.Example.NET.", "4570") == (
        "12345", "radio.example.net", 4570, None)


@pytest.mark.parametrize("host,expected", [
    ("192.0.2.10", "192.0.2.10"),
    ("2001:0db8::10", "2001:db8::10"),
    ("[2001:db8::10]", "2001:db8::10"),
])
def test_normalize_peer_mapping_accepts_ip_literals(host, expected):
    node_id, normalized_host, port, resolved = peers.normalize_peer_mapping("12345", host)
    assert (node_id, normalized_host, port, resolved) == ("12345", expected, None, expected)


@pytest.mark.parametrize("port", [0, 65536, "udp", "4569/tcp"])
def test_normalize_peer_mapping_rejects_invalid_ports(port):
    with pytest.raises(ValueError, match="IAX port"):
        peers.normalize_peer_mapping("12345", "radio.example.net", port)


def test_render_peer_entry_formats_ipv4_ipv6_and_optional_port():
    assert peers.render_peer_entry(PeerMapping(node_id="12345", host="radio.example.net",
                                                resolved_address="192.0.2.5")) == (
        "12345 = radio@192.0.2.5/12345,NONE")
    assert peers.render_peer_entry(PeerMapping(node_id="12346", host="2001:db8::5", port=4570,
                                                resolved_address="2001:db8::5")) == (
        "12346 = radio@[2001:db8::5]:4570/12346,NONE")
    assert peers.render_peer_entry(PeerMapping(node_id="12347", host="waiting.example.net")) is None


def test_render_peer_entry_omits_explicit_default_port():
    mapping = PeerMapping(node_id="12345", host="radio.example.net", port=4569,
                          resolved_address="2001:db8::5")
    assert peers.render_peer_entry(mapping) == (
        "12345 = radio@[2001:db8::5]/12345,NONE")


@pytest.mark.parametrize(("host", "port", "expected"), [
    ("2001:db8::5", 4570, "[2001:db8::5]:4570"),
    ("2001:db8::5", 4569, "2001:db8::5"),
    ("192.0.2.5", 4570, "192.0.2.5:4570"),
    ("radio.example.net", 4570, "radio.example.net:4570"),
    ("radio.example.net", None, "radio.example.net"),
])
def test_format_peer_endpoint(host, port, expected):
    assert peers.format_peer_endpoint(host, port) == expected


def test_refresh_dns_mappings_updates_changed_address_and_retains_last_good_on_error(
        database, monkeypatch):
    sessions = session_factory(database)
    with sessions.begin() as session:
        session.add_all([
            PeerMapping(node_id="12345", host="radio.example.net", resolved_address="192.0.2.1"),
            PeerMapping(node_id="12346", host="offline.example.net", resolved_address="192.0.2.2"),
        ])

    def resolve(host):
        if host == "radio.example.net":
            return "2001:db8::5"
        raise OSError("resolver unavailable")

    monkeypatch.setattr(peers, "resolve_hostname", resolve)
    assert peers.refresh_dns_mappings(database) == {"12345"}

    with sessions() as session:
        changed = session.get(PeerMapping, "12345")
        failed = session.get(PeerMapping, "12346")
        assert changed.resolved_address == "2001:db8::5"
        assert changed.last_success_at is not None
        assert changed.last_error is None
        assert failed.resolved_address == "192.0.2.2"
        assert failed.last_error == "resolver unavailable"
        assert failed.last_checked_at is not None
    sessions.kw["bind"].dispose()


def test_refresh_dns_resolves_outside_write_lock(database, monkeypatch):
    sessions = session_factory(database)
    with sessions.begin() as session:
        session.add(PeerMapping(node_id="12345", host="radio.example.net",
                                resolved_address="192.0.2.1"))
    locked = False

    @contextmanager
    def write_lock(_database):
        nonlocal locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def resolve(_host):
        assert not locked
        return "192.0.2.2"

    monkeypatch.setattr(peers, "database_write_lock", write_lock)
    monkeypatch.setattr(peers, "resolve_hostname", resolve)
    assert peers.refresh_dns_mappings(database) == {"12345"}
    with sessions() as session:
        assert session.get(PeerMapping, "12345").resolved_address == "192.0.2.2"
    sessions.kw["bind"].dispose()


def test_refresh_dns_discards_result_if_host_changed_during_lookup(database, monkeypatch):
    sessions = session_factory(database)
    with sessions.begin() as session:
        session.add(PeerMapping(node_id="12345", host="old.example.net",
                                resolved_address="192.0.2.1"))

    def resolve(_host):
        with sessions.begin() as session:
            mapping = session.get(PeerMapping, "12345")
            mapping.host = "new.example.net"
            mapping.resolved_address = None
        return "192.0.2.2"

    monkeypatch.setattr(peers, "resolve_hostname", resolve)
    assert peers.refresh_dns_mappings(database) == set()
    with sessions() as session:
        mapping = session.get(PeerMapping, "12345")
        assert mapping.host == "new.example.net"
        assert mapping.resolved_address is None
    sessions.kw["bind"].dispose()


def test_refresh_dns_discards_result_if_newer_refresh_superseded_it(database, monkeypatch):
    sessions = session_factory(database)
    with sessions.begin() as session:
        session.add(PeerMapping(node_id="12345", host="radio.example.net",
                                resolved_address="192.0.2.1"))

    def resolve(_host):
        with sessions.begin() as session:
            mapping = session.get(PeerMapping, "12345")
            mapping.refresh_version += 1
            mapping.resolved_address = "192.0.2.3"
        return "192.0.2.2"

    monkeypatch.setattr(peers, "resolve_hostname", resolve)
    assert peers.refresh_dns_mappings(database) == set()
    with sessions() as session:
        mapping = session.get(PeerMapping, "12345")
        assert mapping.resolved_address == "192.0.2.3"
        assert mapping.refresh_version == 1
    sessions.kw["bind"].dispose()
