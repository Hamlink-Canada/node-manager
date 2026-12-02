import hashlib
import json
from io import BytesIO
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import event, func, select

from asterisk_node_manager.config import Settings
from asterisk_node_manager.database import (
    is_memory_database,
    session_factory,
    sqlite_snapshot,
)
from asterisk_node_manager.migrate import upgrade_database
from asterisk_node_manager.models import (Change, ConfigValue, CustomLine, CustomValue, Network,
                                          ModuleDirective, Node, PeerMapping, Setting, SimpleUSBSettings,
                                          USBRadioSettings)
from asterisk_node_manager.web import (
    _acknowledge_pending_apply,
    _apply_usb_assignment_change,
    _asterisk_uptime_seconds,
    _demo_diagnostic,
    _mark_pending_apply,
    _restart_observed,
    _set_restart_waiting,
    create_app,
)


def _dispose(sessions, database):
    if not is_memory_database(database):
        sessions.kw["bind"].dispose()


def _network_profile(key, name, **overrides):
    profile = {
        "schema_version": 2, "key": key, "name": name,
        "registration_method": "http", "http_registration_server": "",
        "iax_registration_server": "", "iax_registration_port": 4569,
        "stats_enabled": False, "stats_post_url": "", "stats_post_interval": 60,
        "node_lookup_method": "both", "dns_node_domain": "",
        "max_dns_node_length": 6, "external_node_file": "",
    }
    profile.update(overrides)
    return profile


def test_demo_diagnostics_use_registered_rpt_localnodes_command():
    assert "Node 1000" in _demo_diagnostic("rpt localnodes")
    assert "No demonstration output" in _demo_diagnostic("rpt show nodes")


def test_unchanged_usb_assignment_with_missing_serial_does_not_need_inventory():
    from types import SimpleNamespace

    node = SimpleNamespace(
        rxchannel="SimpleUSB/1000",
        simpleusb_settings=SimpleNamespace(devstr="hw:2,0", serial=None),
    )

    _apply_usb_assignment_change(None, node, {
        "rxchannel": "SimpleUSB/1000",
        "simpleusb_devstr": "hw:2,0",
        "simpleusb_serial": "",
    }, {}, None)


def test_incomplete_usb_inventory_does_not_use_serial_to_find_assignment_owner():
    from types import SimpleNamespace

    current = SimpleNamespace(
        id=1, node_number=1000, rxchannel="SimpleUSB/1000",
        simpleusb_settings=SimpleNamespace(devstr="hw:3,0", serial="SN-DUPLICATE"),
    )
    existing = SimpleNamespace(
        id=2, node_number=1001, rxchannel="SimpleUSB/1001",
        simpleusb_settings=SimpleNamespace(devstr="hw:3,0", serial="SN-DUPLICATE"),
    )

    class FakeDB:
        def scalars(self, _query):
            return SimpleNamespace(all=lambda: [existing])

    _apply_usb_assignment_change(FakeDB(), current, {
        "rxchannel": "SimpleUSB/1000",
        "simpleusb_devstr": "hw:2,0",
        "simpleusb_serial": "SN-DUPLICATE",
    }, {}, {"devices": [{"devstr": "hw:2,0", "serial": "SN-DUPLICATE"}],
           "complete": False})


def test_swap_rejects_a_source_serial_already_assigned_under_another_device_id():
    from types import SimpleNamespace
    from werkzeug.exceptions import Conflict

    current = SimpleNamespace(
        id=1, node_number=1000, rxchannel="SimpleUSB/1000",
        simpleusb_settings=SimpleNamespace(devstr="hw:old,0", serial="SN-OLD"),
    )
    owner = SimpleNamespace(
        id=2, node_number=1001, rxchannel="SimpleUSB/1001",
        simpleusb_settings=SimpleNamespace(devstr="hw:new,0", serial="SN-NEW"),
    )
    duplicate_source = SimpleNamespace(
        id=3, node_number=1002, rxchannel="SimpleUSB/1002",
        simpleusb_settings=SimpleNamespace(devstr="hw:other,0", serial="SN-OLD"),
    )

    class FakeDB:
        def scalars(self, _query):
            return SimpleNamespace(all=lambda: [owner, duplicate_source])

    with pytest.raises(Conflict, match="current device is already assigned elsewhere"):
        _apply_usb_assignment_change(FakeDB(), current, {
            "rxchannel": "SimpleUSB/1000",
            "simpleusb_devstr": "hw:new,0",
            "simpleusb_serial": "SN-NEW",
        }, {"usb_assignment_action": "swap", "usb_assignment_owner": "1001"}, {
            "devices": [
                {"devstr": "hw:new,0", "serial": "SN-NEW"},
                {"devstr": "hw:old,0", "serial": "SN-OLD"},
            ],
            "complete": True,
        })


def test_live_operation_rejects_json_integer_conversion_limit_as_bad_request(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    body = '{"driver":"simpleusb","operation":"read_settings","node_number":' \
        + ("9" * 5000) + "}"
    response = client.post("/api/live-operations", data=body, content_type="application/json")

    assert response.status_code == 400
    assert response.json["error"] == "A JSON object is required."


def test_demo_mode_login_and_node_configuration_work_without_writer_socket(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated", writer_socket=tmp_path / "absent.sock")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()

    login = client.post("/login")
    assert login.status_code == 302
    assert client.get("/").status_code == 200
    assert b"Demo Node North" in client.get("/").data

    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        node = session.query(Node).filter_by(node_number=1000).one()
        node.simpleusb_settings.devstr = "usb:1-2"
        node.simpleusb_settings.serial = "SN-12345"
        default_hangtime = session.query(ConfigValue).filter_by(
            file_name="rpt.conf", section="node-main", key="hangtime").one_or_none()
        if default_hangtime is None:
            session.add(ConfigValue(file_name="rpt.conf", section="node-main", key="hangtime",
                                    default_value="6000", secret=False))
        else:
            default_hangtime.value = "6000"
    overview = client.get("/")
    assert b"USB device" in overview.data
    assert b"Identifier:" in overview.data
    assert b"usb:1-2" in overview.data
    assert b"SN-12345" in overview.data

    try:
        with sessions() as session:
            node_id = session.query(Node).filter_by(node_number=1000).one().id
        response = client.get(f"/nodes/{node_id}/configuration")
        assert response.status_code == 200
        assert b"usb-device-refresh-col" in response.data
        assert b"Advanced settings" in response.data
        assert b'data-reset-default="field-hangtime"' in response.data
        assert b'Default: <code>6000</code>' in response.data
        assert b'data-interface-panel="SimpleUSB"' in response.data
        assert b'data-interface-panel="Radio" hidden' in response.data
        assert b'name="usbradio_rxdemod"' in response.data
        saved = client.post(f"/nodes/{node_id}/configuration", data={
            "rxchannel": "SimpleUSB/1000", "duplex": "0", "hangtime": "5000",
            "simpleusb_devstr": "usb:1-2", "simpleusb_serial": "SN-12345",
            "linktolink": "yes", "advanced_view": "yes",
        })
        assert saved.status_code == 302
        with sessions() as session:
            node = session.get(Node, node_id)
            assert node.hangtime == 5000
            assert node.duplex == 0
            assert node.simpleusb_settings.devstr == "usb:1-2"
            assert node.simpleusb_settings.serial == "SN-12345"
        generated_rpt = (settings.demo_output_directory / "rpt.conf").read_text()
        assert "linktolink = yes" in generated_rpt
        assert "duplex = 0" in generated_rpt
        generated_simpleusb = (settings.demo_output_directory / "simpleusb.conf").read_text()
        assert "rxboost = no" in generated_simpleusb
        assert "devstr = usb:1-2" in generated_simpleusb
        assert "serial = SN-12345" in generated_simpleusb
        switched = client.post(f"/nodes/{node_id}/configuration", data={
            "rxchannel": "Radio/1000", "duplex": "0", "hangtime": "5000",
            "usbradio_rxdemod": "speaker", "usbradio_rxvoiceadj": "0.625",
            "advanced_view": "yes",
        })
        assert switched.status_code == 302
        with sessions() as session:
            node = session.get(Node, node_id)
            assert node.usbradio_settings.rxdemod == "speaker"
            assert node.usbradio_settings.rxvoiceadj == "0.625"
        generated_radio = (settings.demo_output_directory / "usbradio.conf").read_text()
        assert "rxdemod = speaker" in generated_radio
        assert "rxvoiceadj = 0.625" in generated_radio
    finally:
        _dispose(sessions, settings.database)


def test_read_only_peer_page_shows_dns_error_and_last_successful_refresh(tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3",
                        writer_allowlist=tmp_path / "writers",
                        secret_key_file=tmp_path / "secret-key")
    settings.writer_allowlist.write_text("writer\n")
    settings.secret_key_file.write_text("test-secret-key")
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(PeerMapping(node_id="12345", host="radio.example.net", resolved_address="192.0.2.5",
                           last_checked_at=datetime(2025, 1, 2, 4, 5),
                           last_success_at=datetime(2025, 1, 2, 3, 4),
                           last_error="temporary DNS failure"))
        db.add(PeerMapping(node_id="12346", host="2001:db8::5", port=4570,
                           resolved_address="2001:db8::5"))

    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    with client.session_transaction() as browser_session:
        browser_session["username"] = "reader"
    response = client.get("/peers")

    assert response.status_code == 200
    assert b"DNS lookup failed. Check the hostname or network connection." in response.data
    assert b"temporary DNS failure" not in response.data
    assert b"Waiting for first check" not in response.data
    assert b"Last successful refresh: 2025-01-02 03:04:00 UTC" in response.data
    assert b"Last checked: 2025-01-02 04:05:00 UTC" in response.data
    assert b"[2001:db8::5]:4570" in response.data
    assert b"Remove" not in response.data
    sessions.kw["bind"].dispose()


def test_writer_can_save_dns_peer_while_holding_database_write_lock(monkeypatch, tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3",
                        writer_allowlist=tmp_path / "writers",
                        secret_key_file=tmp_path / "secret-key")
    settings.writer_allowlist.write_text("writer\n")
    settings.secret_key_file.write_text("test-secret-key")
    upgrade_database(settings.database)
    monkeypatch.setattr("asterisk_node_manager.peers.resolve_hostname",
                        lambda _hostname: "192.0.2.15")
    monkeypatch.setattr("asterisk_node_manager.web._request_generation", lambda _settings, **_kwargs: None)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    with client.session_transaction() as browser_session:
        browser_session["username"] = "writer"

    response = client.post("/peers", data={
        "action": "add", "node_id": "12345", "host": "radio.example.net", "port": ""
    })

    assert response.status_code == 302
    sessions = session_factory(settings.database)
    with sessions() as db:
        mapping = db.get(PeerMapping, "12345")
        assert mapping.host == "radio.example.net"
        assert mapping.resolved_address == "192.0.2.15"
    sessions.kw["bind"].dispose()


def test_dns_worker_retries_generation_until_pending_change_is_published(monkeypatch, tmp_path):
    from asterisk_node_manager import web
    from contextlib import contextmanager

    class StopAfterTwoWaits:
        waits = 0

        def is_set(self):
            return False

        def wait(self, _interval):
            self.waits += 1
            return self.waits == 2

    refresh_results = iter(({"12345"}, set()))
    monkeypatch.setattr(web, "refresh_dns_mappings",
                        lambda _database: next(refresh_results))
    generation_attempts = []
    lock_held = False

    @contextmanager
    def write_lock(_database):
        nonlocal lock_held
        lock_held = True
        try:
            yield
        finally:
            lock_held = False

    monkeypatch.setattr(web, "database_write_lock", write_lock)

    def request_generation(_settings, **_kwargs):
        assert lock_held
        generation_attempts.append(True)
        if len(generation_attempts) == 1:
            raise OSError("temporary writer failure")

    monkeypatch.setattr(web, "_request_generation", request_generation)
    stopping = StopAfterTwoWaits()
    settings = Settings(database=tmp_path / "manager.sqlite3", dns_refresh_interval=1)
    web._peer_dns_refresh_worker(settings, stopping)

    assert len(generation_attempts) == 2


def test_non_demo_routes_require_login_and_writers_file(tmp_path):
    settings = Settings(database=tmp_path / "web.sqlite3", writer_allowlist=tmp_path / "writers",
                        secret_key_file=tmp_path / "secret", writer_socket=tmp_path / "missing.sock")
    settings.writer_allowlist.write_text("writer\n")
    settings.secret_key_file.write_text("test-only-secret-key")
    upgrade_database(settings.database)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()

    assert client.get("/").status_code == 302
    assert client.get("/changes").status_code == 302
    with client.session_transaction() as browser_session:
        browser_session["username"] = "reader"
    assert client.get("/").status_code == 200
    assert client.get("/nodes/setup").status_code == 403
    assert client.post("/nodes", data={"node_number": "1200", "name": "Unauthorized"}).status_code == 403
    assert client.get("/backup").status_code == 403
    assert b"Download backup" not in client.get("/").data


def test_profile_availability_is_read_only_dynaconf_configuration(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=False)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    assert client.get("/networks").status_code == 404
    assert client.get("/settings").status_code == 200
    assert b'id="networksMenu"' not in client.get("/").data
    assert client.post("/settings", data={"network_profiles_enabled": "true"}).status_code == 400
    assert client.get("/networks").status_code == 404
    assert client.post("/settings/network-selection", data={"enabled": "true"}).status_code == 404


def test_guided_node_setup_commits_typed_settings_and_regenerates_once(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    page = client.get("/nodes/setup")
    assert page.status_code == 200
    assert b"Nothing is saved until you finish the review" in page.data
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            assert session.query(Node).filter_by(node_number=2345).count() == 0

        created = client.post("/nodes/setup", data={
            "node_number": "2345",
            "name": "Workshop Repeater",
            "callsign": "VE3ABC",
            "profile": "full_duplex_repeater",
            "interface": "SimpleUSB",
        })
        assert created.status_code == 302
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=2345).one()
            assert node.name == "Workshop Repeater"
            assert node.rxchannel == "SimpleUSB/2345"
            assert node.duplex is None
            assert node.idrecording == "|iVE3ABC"
            assert node.simpleusb_settings is not None

        generated = (settings.demo_output_directory / "rpt.conf").read_text()
        assert "[2345]" in generated
        assert "idrecording = |iVE3ABC" in generated
        assert "rxchannel = SimpleUSB/2345" in generated

        radio = client.post("/nodes/setup", data={
            "node_number": "2347",
            "name": "USB Radio Repeater",
            "callsign": "VE3XYZ",
            "profile": "full_duplex_repeater",
            "interface": "Radio",
        })
        assert radio.status_code == 302
        with sessions() as session:
            radio_node = session.query(Node).filter_by(node_number=2347).one()
            assert radio_node.usbradio_settings is not None
            assert session.query(USBRadioSettings).join(Node).filter(
                Node.node_number == 2347).count() == 1
        generated_radio = (settings.demo_output_directory / "usbradio.conf").read_text()
        assert "[2347]" in generated_radio
        assert "rxdemod = flat" in generated_radio

        hub = client.post("/nodes/setup", data={
            "node_number": "2346",
            "name": "Remote Hub",
            "callsign": "VE3XYZ",
            "profile": "hub_no_radio",
            "interface": "SimpleUSB",
        })
        assert hub.status_code == 302
        with sessions() as session:
            hub_node = session.query(Node).filter_by(node_number=2346).one()
            assert hub_node.rxchannel is None
            assert hub_node.duplex == 0
            assert hub_node.simpleusb_settings is None
    finally:
        _dispose(sessions, settings.database)


def test_guided_node_setup_rejects_duplicate_node_id_without_changing_it(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    response = client.post("/nodes/setup", data={
        "node_number": "1000",
        "name": "Duplicate",
        "callsign": "VE3ABC",
        "profile": "simplex_hotspot",
        "interface": "SimpleUSB",
    })
    assert response.status_code == 200
    assert b"That Node ID is already configured." in response.data


def test_node_creation_requires_at_least_four_digit_node_id(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    guided = client.post("/nodes/setup", data={
        "node_number": "123", "name": "Short ID", "callsign": "VE3ABC",
        "profile": "simplex_hotspot", "interface": "SimpleUSB",
    })
    assert guided.status_code == 200
    assert b"at least four digits" in guided.data
    assert client.post("/nodes", data={"node_number": "123", "name": "Short ID"}).status_code == 400
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            assert session.query(Node).filter_by(node_number=1000).count() == 1
    finally:
        _dispose(sessions, settings.database)


def test_network_profile_upload_validates_and_updates_by_stable_key(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    profile = _network_profile("example.net", "Example network",
                               registration_method="iax", iax_registration_server="example.invalid",
                               iax_registration_port=4570, stats_enabled=True,
                               stats_post_url="https://stats.example.net/update",
                               node_lookup_method="dns", dns_node_domain="nodes.example.net")
    preview = client.post("/networks/import", data={
        "network": (BytesIO(json.dumps(profile).encode()), "example.json")
    }, content_type="multipart/form-data")
    assert preview.status_code == 200
    assert b"Example network" in preview.data

    committed = client.post("/networks/import", data={
        "action": "commit", "schema_version": "2", **{
            key: ("true" if value else "false") if isinstance(value, bool) else str(value)
            for key, value in profile.items()},
    })
    assert committed.status_code == 302
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            original = session.query(Network).filter_by(stable_key="example.net").one()
            original_id = original.id

        replacement = client.post("/networks/import", data={
            "action": "commit", **{
                key: ("true" if value else "false") if isinstance(value, bool) else str(value)
                for key, value in _network_profile("example.net", "Updated network",
                    registration_method="http", http_registration_server="updated.invalid").items()},
        })
        assert replacement.status_code == 302
        with sessions() as session:
            network = session.query(Network).filter_by(stable_key="example.net").one()
            assert network.id == original_id
            assert network.name == "Updated network"
            assert network.source == "imported"
            assert network.http_registration_server == "updated.invalid"
            assert network.registration_method is None
            assert session.query(Network).filter_by(stable_key="allstarlink").count() == 1
    finally:
        _dispose(sessions, settings.database)


def test_network_add_and_import_are_separate_pages(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    overview = client.get("/networks")
    assert b"href=\"/networks/add\"" in overview.data
    assert b"href=\"/networks/import\"" in overview.data
    assert b'name="config"' not in overview.data
    add_form = client.get("/networks/add")
    assert b"Both HTTP and IAX endpoints can be entered here" in add_form.data
    assert b'name="http_registration_server"' in add_form.data
    assert b'name="iax_registration_server"' in add_form.data
    navbar = client.get("/").data
    assert b'<button class="nav-link dropdown-toggle" type="button" id="nodesMenu"' in navbar
    assert b'<button class="nav-link dropdown-toggle" type="button" id="networksMenu"' in navbar
    assert b'<button class="nav-link dropdown-toggle" type="button" id="toolsMenu"' in navbar
    assert b">Nodes</button>" in navbar
    assert b">Networks</button>" in navbar
    assert b">Tools</button>" in navbar
    assert b'class="dropdown-item" href="/changes">Recent changes</a>' in navbar
    assert navbar.index(b'id="toolsMenu"') < navbar.index(b'href="/changes">Recent changes</a>')
    assert navbar.index(b'href="/changes">Recent changes</a>') < navbar.index(b"</ul>", navbar.index(b'id="toolsMenu"'))
    assert b'class="dropdown-item" href="/files">Configuration files</a>' in navbar
    assert b'<a class="nav-link" href="/changes">' not in navbar
    add_page = client.get("/networks/add")
    assert add_page.status_code == 200
    assert b'value="4569"' in add_page.data
    assert b'data-reset-default="field-iax_registration_port"' in add_page.data
    assert b'Stable key <span class="text-danger">(Required)</span>' in add_page.data
    assert client.get("/networks/import").status_code == 200


def test_recent_changes_have_their_own_paginated_page(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        latest = db.scalar(select(func.max(Change.revision))) or 0
        db.add_all(Change(actor="tester", summary=f"Pagination change {number}",
                          revision=latest + number, details={})
                   for number in range(1, 46))

    overview = client.get("/")
    assert b'href="/changes"' in overview.data
    assert b"Pagination change 45" not in overview.data
    assert b"Recent changes</h2>" not in overview.data

    first_page = client.get("/changes")
    assert b"Pagination change 45" in first_page.data
    assert b"Pagination change 26" in first_page.data
    assert b"Pagination change 25" not in first_page.data
    assert b'aria-label="Recent changes pages"' in first_page.data

    second_page = client.get("/changes?page=2")
    assert b"Pagination change 25" in second_page.data
    assert b"Pagination change 6" in second_page.data
    assert b"Pagination change 26" not in second_page.data
    assert b'aria-current="page">2</a>' in second_page.data

    last_page = client.get("/changes?page=999")
    assert b"Pagination change 5" in last_page.data
    assert b"Pagination change 1" in last_page.data


def test_recent_changes_pagination_bounds_numbered_links(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        latest = db.scalar(select(func.max(Change.revision))) or 0
        db.add_all(Change(actor="tester", summary=f"Change {number}",
                          revision=latest + number, details={})
                   for number in range(1, 2001))
    page = client.get("/changes?page=50")
    assert page.status_code == 200
    assert page.data.count(b'class="page-link"') <= 11
    assert b">1</a>" in page.data
    assert b">101</a>" in page.data
    assert "…".encode() in page.data


def test_manual_network_form_previews_and_saves_explicit_service_fields(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    profile = _network_profile("manual.example", "Manual Network",
                               registration_method="iax", iax_registration_server="iax.example.net",
                               iax_registration_port=4568, stats_enabled=True,
                               stats_post_url="https://stats.example.net/update",
                               node_lookup_method="both", dns_node_domain="nodes.example.net",
                               max_dns_node_length=7,
                               external_node_file="/var/lib/asterisk/nodes")
    form = {key: ("true" if value else "false") if isinstance(value, bool) else str(value)
            for key, value in profile.items()}
    preview = client.post("/networks/manual", data=form)
    assert preview.status_code == 200
    assert b"IAX registration server" in preview.data
    assert b"nodes.example.net" in preview.data

    saved = client.post("/networks/manual", data={**form, "action": "commit"})
    assert saved.status_code == 302
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            network = session.query(Network).filter_by(stable_key="manual.example").one()
            assert network.registration_method == "iax"
            assert network.iax_registration_port == 4568
            assert network.stats_enabled is True
            assert network.stats_post_url == "https://stats.example.net/update"
            assert network.node_lookup_method is None
            assert network.max_dns_node_length == 7
            assert network.external_node_file == "/var/lib/asterisk/nodes"
            assert network.source == "manual"
    finally:
        _dispose(sessions, settings.database)


def test_manually_added_network_is_editable_and_deletion_is_blocked_while_referenced(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    form = {key: ("true" if value else "false") if isinstance(value, bool) else str(value)
            for key, value in _network_profile("manual.edit", "Editable network").items()}
    assert client.post("/networks/manual", data={**form, "action": "commit"}).status_code == 302
    sessions = session_factory(settings.database)
    try:
        with sessions() as db:
            profile = db.query(Network).filter_by(stable_key="manual.edit").one()
            profile_id = profile.id
            node = db.query(Node).filter_by(node_number=1000).one()
            node_id = node.id
        overview = client.get("/networks")
        assert b"Built in" in overview.data
        assert b"Manual" in overview.data
        assert f'href="/networks/{profile_id}/edit"'.encode() in overview.data
        edit = client.get(f"/networks/{profile_id}/edit")
        assert edit.status_code == 200
        updated = client.post(f"/networks/{profile_id}/edit", data={
            **form, "name": "Edited network", "http_registration_server": "updated.example.net",
            "action": "commit",
        })
        assert updated.status_code == 302
        with sessions.begin() as db:
            profile = db.get(Network, profile_id)
            assert profile.name == "Edited network"
            assert profile.http_registration_server == "updated.example.net"
            db.get(Node, node_id).network_id = profile_id
        blocked = client.post(f"/networks/{profile_id}/delete")
        assert blocked.status_code == 302
        assert b"assigned to one or more nodes" in client.get(blocked.location).data
        with sessions.begin() as db:
            db.get(Node, node_id).network_id = None
            db.add(Setting(key="advanced_node_networks", value="true"))
            db.add(Setting(key="default_network_key", value="manual.edit"))
        blocked_default = client.post(f"/networks/{profile_id}/delete")
        assert b"default network" in client.get(blocked_default.location).data
        with sessions.begin() as db:
            db.get(Setting, "default_network_key").value = "allstarlink"
            db.get(Setting, "advanced_node_networks").value = "false"
            db.get(Setting, "default_network_key").value = "manual.edit"
        still_blocked = client.post(f"/networks/{profile_id}/delete")
        assert b"default network" in client.get(still_blocked.location).data
        with sessions.begin() as db:
            db.get(Setting, "default_network_key").value = "allstarlink"
        removed = client.post(f"/networks/{profile_id}/delete")
        assert removed.status_code == 302
        with sessions() as db:
            assert db.get(Network, profile_id) is None
    finally:
        _dispose(sessions, settings.database)


def test_form_conflicts_keep_the_node_configuration_in_the_app(monkeypatch, tmp_path):
    from werkzeug.exceptions import Conflict

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions() as db:
        node_id = db.query(Node).filter_by(node_number=1000).one().id
    _dispose(sessions, settings.database)
    monkeypatch.setattr("asterisk_node_manager.web._apply_usb_assignment_change",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            Conflict("Choose Move instead.")))

    response = client.post(f"/nodes/{node_id}/configuration", data={
        "rxchannel": "SimpleUSB/1000", "hangtime": "6123",
        "simpleusb_devstr": "hw:2,0", "usb_assignment_action": "swap",
    })

    assert response.status_code == 409
    assert b"Asterisk Node Manager" in response.data
    assert b"Choose Move instead." in response.data
    assert b'name="hangtime" value="6123"' in response.data
    assert b'aria-invalid="true"' in response.data
    assert b'aria-describedby="usb-assignment-mode-error"' in response.data


def test_peer_mapping_validation_stays_on_styled_form_and_preserves_input(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    response = client.post("/peers", data={
        "action": "add", "node_id": "1234", "host": "not a valid host", "port": "4569",
    })

    assert response.status_code == 400
    assert b"Asterisk Node Manager" in response.data
    assert b"Enter an IPv4 address, IPv6 address, or DNS hostname" in response.data
    assert b'value="not a valid host"' in response.data
    assert b'value="4569"' in response.data
    assert b'aria-invalid="true"' in response.data
    assert b'aria-describedby="peer-add-host-error"' in response.data


def test_duplicate_peer_add_preserves_submitted_values(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(PeerMapping(node_id="1234", host="192.0.2.4", port=4569))
    response = client.post("/peers", data={
        "action": "add", "node_id": "1234", "host": "node.example.net", "port": "4570",
    })
    assert response.status_code == 409
    assert b'value="node.example.net"' in response.data
    assert b'value="4570"' in response.data
    assert b'aria-describedby="peer-add-node-id-error"' in response.data


def test_duplicate_manual_network_shows_error_in_form_with_values_preserved(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    form = {key: ("true" if value else "false") if isinstance(value, bool) else str(value)
            for key, value in _network_profile("duplicate.key", "First name").items()}
    assert client.post("/networks/manual", data={**form, "action": "commit"}).status_code == 302

    response = client.post("/networks/manual", data={**form, "name": "Keep my value"})

    assert response.status_code == 409
    assert b"Asterisk Node Manager" in response.data
    assert b"Import network to update an existing profile" in response.data
    assert b'value="Keep my value"' in response.data
    assert b'value="duplicate.key"' in response.data
    assert b'aria-invalid="true"' in response.data


def test_overview_has_narrow_stacked_node_cards_and_wizard_announces_step_state(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    overview = client.get("/")
    assert b"overview-node-table" in overview.data
    assert b"overview-node-cards" in overview.data
    css = client.get("/static/style.css")
    assert b"@media (max-width: 767.98px)" in css.data
    setup = client.get("/nodes/setup")
    assert setup.status_code == 200
    assert b"aria-current', 'step'" in setup.data
    assert b"wizard-step-state" in setup.data


def test_empty_configuration_preview_explains_there_are_no_differences(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    content = (settings.demo_output_directory / "rpt.conf").read_text()
    response = client.post("/files/rpt.conf", data={"action": "preview", "content": content})
    assert response.status_code == 200
    assert b"No differences found" in response.data


def test_rpt_editor_commit_preserves_previewed_comments_and_blank_lines(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    content = ((settings.demo_output_directory / "rpt.conf").read_text()
               + "\n; preserved by UX review\n\n")
    preview = client.post("/files/rpt.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    assert b"preserved by UX review" in preview.data
    committed = client.post("/files/rpt.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302
    generated = (settings.demo_output_directory / "rpt.conf").read_text()
    assert "; preserved by UX review" in generated
    assert "; preserved by UX review\n\n" in generated


def test_configuration_history_records_only_actual_changes_and_skips_noop(tmp_path):
    from asterisk_node_manager.configuration import node_config_values

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions() as db:
            node = db.query(Node).filter_by(node_number=1000).one()
            node_id = node.id
            defaults = {row.key: row.value for row in db.query(ConfigValue).filter_by(
                file_name="rpt.conf", section="node-main").all()}
            previous = node_config_values(node, defaults)["hangtime"]
            initial_count = db.query(Change).count()
        changed_value = str(int(previous) + 1)
        assert client.post(f"/nodes/{node_id}/configuration",
                           data={"hangtime": changed_value}).status_code == 302
        with sessions() as db:
            change = db.query(Change).order_by(Change.revision.desc()).first()
            assert change.details["changes"] == [{
                "key": "hangtime", "old_value": str(previous),
                "new_value": changed_value, "redacted": False,
            }]
            count_after_change = db.query(Change).count()
        assert count_after_change == initial_count + 1
        assert client.post(f"/nodes/{node_id}/configuration",
                           data={"hangtime": changed_value}).status_code == 302
        with sessions() as db:
            assert db.query(Change).count() == count_after_change
    finally:
        _dispose(sessions, settings.database)


def test_configuration_history_redacts_secret_values():
    from asterisk_node_manager.web import _configuration_changes, _editor_has_differences, _mask_secrets

    assert _configuration_changes({"password": "old secret"}, {"password": "new secret"}) == [{
        "key": "password", "old_value": "[redacted]", "new_value": "[redacted]", "redacted": True,
    }]
    assert _configuration_changes({"custom_field": "old"}, {"custom_field": "new"},
                                  {"custom_field"}) == [{
        "key": "custom_field", "old_value": "[redacted]",
        "new_value": "[redacted]", "redacted": True,
    }]
    assert "[hidden]" in _mask_secrets(";password = old-secret\n#api_key=abc\n")
    current = "[general]\npassword = old-secret\n"
    assert not _editor_has_differences(current, "[general]\npassword = [hidden]\n")
    assert not _editor_has_differences(current, "[general]\npassword=[hidden]\n")
    assert _editor_has_differences(current, "[general]\n;password = [hidden]\n")
    assert _editor_has_differences(current, "[general]\npassword = new-secret\n")
    repeated_secrets = "[general]\npassword=active\npassword=example\n"
    assert not _editor_has_differences(
        repeated_secrets, "[general]\npassword=[hidden]\npassword=[hidden]\n")
    assert not _editor_has_differences(
        repeated_secrets, "[general]\npassword=active\npassword=[hidden]\n")
    assert _editor_has_differences(
        repeated_secrets, "[general]\npassword=[hidden]\n;password=[hidden]\n")
    assert _mask_secrets(" " * 100_000) == " " * 100_000


def test_unauthenticated_origin_error_does_not_render_usb_assignments(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    sessions = session_factory(settings.database)
    with sessions() as db:
        node_id = db.query(Node).filter_by(node_number=1000).one().id
    response = client.post(f"/nodes/{node_id}/configuration", data={
        "usb_assignment_action": "swap",
    }, headers={"Origin": "http://attacker.invalid"})
    assert response.status_code == 400
    assert b"usb_assignment_action" not in response.data
    assert b"USB radio device and live tuning" not in response.data


def test_generator_keeps_hash_comments_inert_but_allows_includes(tmp_path):
    from asterisk_node_manager.generate import render_database

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add_all([
                CustomLine(file_name="rpt.conf", section="general", line_number=1000,
                           content="#exec rm -rf /tmp/not-run"),
                CustomLine(file_name="rpt.conf", section="general", line_number=1001,
                           content="#include \"custom/example.conf\""),
            ])
        rendered = render_database(settings.database)["rpt.conf"].decode()
        assert ";#exec rm -rf /tmp/not-run" in rendered
        assert "#include \"custom/example.conf\"" in rendered
    finally:
        _dispose(sessions, settings.database)


def test_demo_reload_restores_saved_radio_tuning_values():
    from pathlib import Path
    from asterisk_node_manager.live_operations.tasks import LiveTaskQueue, TaskRequest

    queue = LiveTaskQueue(Path("/unused"), demo_mode=True,
                          demo_saved_values=lambda driver, device: {"rx": 510}
                          if (driver, device) == ("simpleusb", "1000") else None)
    queue._demo_values[("simpleusb", "1000")]["rx"] = 520
    reload_task = TaskRequest("a" * 32, "demo", "simpleusb", "reload_driver",
                              None, None, None, None)
    read_task = TaskRequest("b" * 32, "demo", "simpleusb", "read_settings",
                            1000, "1000", None, None)
    assert "reloaded successfully" in queue._mock(reload_task)["output"]
    assert "Rx Level currently set to 510" in queue._mock(read_task)["output"]


def test_web_database_backup_and_restore_reverts_later_changes(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    backup = client.get("/backup")
    assert backup.status_code == 200
    backup_bytes = backup.data
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as session:
            session.add(Node(node_number=9090, name="Temporary node"))
        _dispose(sessions, settings.database)
        restored = client.post("/restore", data={
            "database": (BytesIO(backup_bytes), "backup.sqlite3")
        }, content_type="multipart/form-data")
        assert restored.status_code == 302
        restored_sessions = session_factory(settings.database)
        with restored_sessions() as session:
            assert session.query(Node).filter_by(node_number=9090).count() == 0
            assert session.query(Node).filter_by(node_number=1000).count() == 1
        _dispose(restored_sessions, settings.database)
    finally:
        _dispose(sessions, settings.database)


def test_backup_restore_queues_blocklist_changes_from_restored_database(tmp_path, monkeypatch):
    from asterisk_node_manager import web

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(Setting(key="denylist:1000", value=json.dumps({"1234": "blocked before backup"})))
        backup = client.get("/backup")
        assert backup.status_code == 200
        with sessions.begin() as db:
            db.get(Setting, "denylist:1000").value = "{}"

        monkeypatch.setattr(web, "_apply_blocklist_change",
                            lambda *_args, **_kwargs: "simulated Asterisk outage")
        restored = client.post("/restore", data={
            "database": (BytesIO(backup.data), "backup.sqlite3")
        }, content_type="multipart/form-data")
        assert restored.status_code == 302
        with sessions() as db:
            pending = db.get(Setting, "denylist_pending:1000:1234")
            assert pending is not None and pending.value == '{"action": "put"}'
    finally:
        _dispose(sessions, settings.database)


def test_restore_keeps_existing_restart_requirement_when_ports_match(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(Setting(key="iax_bind_port", value="4570"))

    backup = client.get("/backup")
    assert backup.status_code == 200
    _mark_pending_apply(settings.database, "restart")
    restored = client.post("/restore", data={
        "database": (BytesIO(backup.data), "backup.sqlite3")
    }, content_type="multipart/form-data")

    assert restored.status_code == 302
    state = client.get("/api/configuration-apply").get_json()["pending_apply_state"]
    assert state["level"] == "restart"


def test_pending_apply_ack_does_not_delete_a_concurrent_publication(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    state = _mark_pending_apply(settings.database, "reload")
    engine = session_factory(settings.database).kw["bind"]
    publication = {"generation": state["generation"] + 1,
                   "level": "reload", "restart_waiting": False}
    injected = False

    def publish_before_ack(connection, cursor, statement, _parameters, _context, _executemany):
        nonlocal injected
        if not injected and statement.lstrip().upper().startswith("DELETE FROM SETTINGS"):
            cursor.execute("UPDATE settings SET value = ? WHERE key = ?",
                           (json.dumps(publication), "asterisk_apply_pending"))
            cursor.execute("UPDATE settings SET value = ? WHERE key = ?",
                           (str(publication["generation"]), "asterisk_apply_generation"))
            injected = True

    event.listen(engine, "before_cursor_execute", publish_before_ack)
    try:
        _acknowledge_pending_apply(settings.database, "reload_config", state["generation"])
    finally:
        event.remove(engine, "before_cursor_execute", publish_before_ack)

    with session_factory(settings.database)() as db:
        pending = json.loads(db.get(Setting, "asterisk_apply_pending").value)
    assert injected
    assert pending["generation"] == publication["generation"]


def test_restart_ack_clears_restart_required_state(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    state = _mark_pending_apply(settings.database, "restart")
    _acknowledge_pending_apply(settings.database, "restart", state["generation"])
    with session_factory(settings.database)() as db:
        assert db.get(Setting, "asterisk_apply_pending") is None


def test_restart_waiting_update_does_not_overwrite_a_newer_publication(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    state = _mark_pending_apply(settings.database, "restart")
    engine = session_factory(settings.database).kw["bind"]
    publication = {"generation": state["generation"] + 1,
                   "level": "reload", "restart_waiting": False}
    injected = False

    def publish_before_update(connection, cursor, statement, _parameters, _context, _executemany):
        nonlocal injected
        if not injected and statement.lstrip().upper().startswith("UPDATE SETTINGS SET VALUE"):
            cursor.execute("UPDATE settings SET value = ? WHERE key = ?",
                           (json.dumps(publication), "asterisk_apply_pending"))
            cursor.execute("UPDATE settings SET value = ? WHERE key = ?",
                           (str(publication["generation"]), "asterisk_apply_generation"))
            injected = True

    event.listen(engine, "before_cursor_execute", publish_before_update)
    try:
        _set_restart_waiting(settings.database, state["generation"], True)
    finally:
        event.remove(engine, "before_cursor_execute", publish_before_update)

    with session_factory(settings.database)() as db:
        pending = json.loads(db.get(Setting, "asterisk_apply_pending").value)
    assert injected
    assert pending == publication


def test_settings_displays_effective_iax_bindport_without_managed_setting(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    with session_factory(settings.database).begin() as db:
        db.add(CustomValue(file_name="iax.conf", section="general", key="bindport",
                           value="4570", secret=False))

    response = client.get("/settings")

    assert response.status_code == 200
    assert b'value="4570"' in response.data


def test_usbradio_signal_query_uses_configured_channel_device(tmp_path, monkeypatch):
    from asterisk_node_manager import web as web_module

    calls = []

    class CapturingQueue:
        def __init__(self, *_args, **_kwargs):
            self.completion_callback = None

        def submit_query(self, actor, query, *, node_number=None, device=None):
            calls.append((actor, query, node_number, device))
            return {"task_id": "test-task", "status": "queued"}

    monkeypatch.setattr(web_module, "LiveTaskQueue", CapturingQueue)
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    with session_factory(settings.database).begin() as db:
        db.add(Node(node_number=1998, name="Radio node", rxchannel="Radio/radio0"))

    response = client.post("/api/live-operations", json={
        "driver": "asterisk", "operation": "query", "setting": "usbradio_signal",
        "node_number": "1998",
    })

    assert response.status_code == 202
    assert calls == [("demo", "usbradio_signal", 1998, "radio0")]


@pytest.mark.parametrize("baseline,uptime,observed", [
    (500, None, False),
    (500, 500, False),
    (500, 499, True),
    (None, 1, False),
    (True, 0, False),
])
def test_restart_requires_measured_uptime_reset(baseline, uptime, observed):
    assert _restart_observed(baseline, uptime) is observed


@pytest.mark.parametrize(("output", "expected"), [
    ("System uptime: 1 week, 1 second", 604801),
    ("System uptime: 1 year, 1 week, 1 second", 365 * 86400 + 604801),
    ("System uptime: 2 weeks", 14 * 86400),
    ("System uptime: 1 week, unknown", None),
])
def test_asterisk_uptime_parser_handles_long_durations_and_rejects_partial_output(
        output, expected, tmp_path, monkeypatch):
    from asterisk_node_manager import web as web_module

    class Socket:
        def __init__(self, _path):
            pass

        def run(self, _command):
            return output

    monkeypatch.setattr(web_module, "AsteriskSocket", Socket)
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=False,
                        asterisk_socket=tmp_path / "asterisk.sock")

    assert _asterisk_uptime_seconds(settings) == expected


def test_module_add_save_and_restore_actions_work(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    added = client.post("/settings", data={
        "action": "add_module", "module": "custom_test.so", "directive_action": "load",
    })
    with session_factory(settings.database)() as db:
        directive = db.scalar(select(ModuleDirective).where(
            ModuleDirective.module == "custom_test.so"))
        directive_id = directive.id
    saved = client.post("/settings", data={
        "action": "save_module", "module_id": str(directive_id),
        "module": "custom_test.so", "directive_action": "load",
    })
    restored = client.post("/settings", data={
        "action": "restore_module", "module_id": str(directive_id),
    })

    assert added.status_code == 302
    assert saved.status_code == 302
    assert restored.status_code == 302


def test_module_noload_is_rejected_for_preserved_http_registration(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    with session_factory(settings.database).begin() as db:
        network = Network(stable_key="http-fallback", name="HTTP fallback", schema_version=2,
                          registration_method="http", http_registration_server="")
        db.add(network)
        db.add(Node(node_number=1997, name="HTTP node", rxchannel="Local/pseudo", network=network))
        db.add(Setting(key="advanced_node_networks", value="true"))
        db.add(CustomLine(file_name="iax.conf", section="general", line_number=10,
                          content="register => 1997:secret@legacy.example.net"))
        directive = db.scalar(select(ModuleDirective).where(
            ModuleDirective.module == "res_rpt_http_registrations.so"))
        directive_id = directive.id

    response = client.post("/settings", data={
        "action": "save_module", "module_id": str(directive_id),
        "module": "res_rpt_http_registrations.so", "directive_action": "noload",
    })

    assert response.status_code == 409
    assert b"preserved HTTP registration line" in response.data


def test_iax_editor_uses_existing_effective_bindport_without_managed_setting(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        bindport = db.scalar(select(ConfigValue).where(
            ConfigValue.file_name == "iax.conf", ConfigValue.section == "general",
            ConfigValue.key == "bindport"))
        bindport.value = "4570"

    unchanged = "[general]\nbindport = 4570\n"
    preview = client.post("/files/iax.conf", data={"action": "preview", "content": unchanged})
    assert preview.status_code == 200
    changed = client.post("/files/iax.conf", data={
        "action": "preview", "content": "[general]\nbindport = 4571\n"
    })
    assert changed.status_code == 400


def test_file_database_restore_replaces_database_and_allows_a_later_write(monkeypatch, tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3",
                        writer_allowlist=tmp_path / "writers",
                        secret_key_file=tmp_path / "secret-key")
    settings.writer_allowlist.write_text("writer\n")
    settings.secret_key_file.write_text("test-secret-key")
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(Node(node_number=9080, name="Backup node"))
    backup = sqlite_snapshot(settings.database)
    try:
        with sessions.begin() as db:
            db.add(Node(node_number=9081, name="Later node"))
        monkeypatch.setattr("asterisk_node_manager.web._request_generation", lambda _settings, **_kwargs: None)
        app = create_app(settings)
        app.config.update(TESTING=True)
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["username"] = "writer"

        restored = client.post("/restore", data={
            "database": (BytesIO(backup.read_bytes()), "backup.sqlite3")
        }, content_type="multipart/form-data")
        assert restored.status_code == 302
        with sessions() as db:
            assert db.query(Node).filter_by(node_number=9080).one().name == "Backup node"
            assert db.query(Node).filter_by(node_number=9081).count() == 0
        with sessions.begin() as db:
            db.add(Node(node_number=9082, name="Post-restore write"))
        with sessions() as db:
            assert db.query(Node).filter_by(node_number=9082).one().name == "Post-restore write"
    finally:
        backup.unlink(missing_ok=True)
        sessions.kw["bind"].dispose()


def test_demo_memory_database_supports_download_and_restore(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    backup = client.get("/backup")
    assert backup.status_code == 200
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        session.add(Node(node_number=9091, name="Temporary memory node"))
    response = client.post("/restore", data={
        "database": (BytesIO(backup.data), "backup.sqlite3")
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    with session_factory(settings.database)() as session:
        assert session.query(Node).filter_by(node_number=9091).count() == 0
        assert session.query(Node).filter_by(node_number=1000).count() == 1


def test_advanced_simpleusb_file_editor_saves_known_and_unknown_fields(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    content = "[1000]\nrxmixerset=600\ncustomdriveroption=kept\n\n[1001]\nrxmixerset=501\n"

    preview = client.post("/files/simpleusb.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    committed = client.post("/files/simpleusb.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302

    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1000).one()
            assert node.simpleusb_settings.rxmixerset == 600
            custom = session.query(CustomValue).filter_by(
                file_name="simpleusb.conf", section="1000", key="customdriveroption").one()
            assert custom.value == "kept"
    finally:
        _dispose(sessions, settings.database)


def test_usb_editor_cannot_recreate_node_with_pending_blocklist_cleanup(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(Setting(key="denylist_pending:9876:54321", value='{"action": "delete"}'))
        content = "[9876]\nrxmixerset=500\n"
        preview = client.post("/files/simpleusb.conf", data={"action": "preview", "content": content})
        assert preview.status_code == 200
        committed = client.post("/files/simpleusb.conf", data={
            "action": "commit", "confirmed": "yes", "content": content,
            "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
        })
        assert committed.status_code == 400
        with sessions() as db:
            assert db.query(Node).filter_by(node_number=9876).one_or_none() is None
            assert db.get(Setting, "denylist_pending:9876:54321") is not None
    finally:
        _dispose(sessions, settings.database)


def test_advanced_usbradio_file_editor_saves_typed_and_unknown_fields(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    content = "[1000]\nrxdemod=speaker\nrxvoiceadj=0.625\ncustomdriveroption=kept\n"

    preview = client.post("/files/usbradio.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    committed = client.post("/files/usbradio.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302

    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1000).one()
            assert node.usbradio_settings.rxdemod == "speaker"
            assert node.usbradio_settings.rxvoiceadj == "0.625"
            custom = session.query(CustomValue).filter_by(
                file_name="usbradio.conf", section="1000", key="customdriveroption").one()
            assert custom.value == "kept"
    finally:
        _dispose(sessions, settings.database)


def test_rpt_editor_uses_submitted_node_defaults_for_overrides(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        default = session.query(ConfigValue).filter_by(
            file_name="rpt.conf", section="node-main", key="hangtime").one()
        default.value = "5000"
    content = "[1000]\nhangtime=5000\n[node-main]\nhangtime=6000\n"

    preview = client.post("/files/rpt.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    committed = client.post("/files/rpt.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1000).one()
            assert node.hangtime == 5000
    finally:
        _dispose(sessions, settings.database)


def test_rpt_editor_does_not_persist_managed_peer_output_as_custom_value(tmp_path):
    from asterisk_node_manager.generate import render_database

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(PeerMapping(node_id="12345", host="192.0.2.50",
                           resolved_address="192.0.2.50"))
    content = ("[nodes]\n12345 = radio@192.0.2.50/12345,NONE\n"
               "[general]\ncustomoption = kept\n")
    preview = client.post("/files/rpt.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    committed = client.post("/files/rpt.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302

    with sessions() as db:
        assert db.query(CustomValue).filter_by(
            file_name="rpt.conf", section="nodes", key="12345").one_or_none() is None
    with sessions.begin() as db:
        mapping = db.get(PeerMapping, "12345")
        mapping.node_id = "12346"
    after_rename = render_database(settings.database)["rpt.conf"].decode()
    assert "12346 = radio@192.0.2.50/12346,NONE" in after_rename
    assert "12345 = radio@192.0.2.50/12345,NONE" not in after_rename
    with sessions.begin() as db:
        db.delete(db.get(PeerMapping, "12346"))
    after_delete = render_database(settings.database)["rpt.conf"].decode()
    assert "radio@192.0.2.50" not in after_delete
    _dispose(sessions, settings.database)


def test_rpt_editor_does_not_normalize_against_removed_custom_defaults(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        primary = session.query(ConfigValue).filter_by(
            file_name="rpt.conf", section="node-main", key="hangtime").one()
        primary.value = "5000"
        session.add(CustomValue(file_name="rpt.conf", section="node-main", key="hangtime",
                                value="6000", secret=False))
    content = "[1000]\nhangtime=6000\n"

    preview = client.post("/files/rpt.conf", data={"action": "preview", "content": content})
    assert preview.status_code == 200
    committed = client.post("/files/rpt.conf", data={
        "action": "commit", "confirmed": "yes", "content": content,
        "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
    })
    assert committed.status_code == 302
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1000).one()
            assert node.hangtime == 6000
        generated = (settings.demo_output_directory / "rpt.conf").read_text()
        assert "hangtime = 6000" in generated
    finally:
        _dispose(sessions, settings.database)


def test_editor_rejects_text_that_differs_from_preview(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    response = client.post("/files/rpt.conf", data={
        "action": "commit", "confirmed": "yes", "preview_hash": "hash-of-earlier-text",
        "content": "[1000]\nhangtime=1234\n",
    })
    assert response.status_code == 400


def test_iax_register_credentials_are_masked_and_preserved_on_save(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as session:
            session.add(CustomLine(file_name="iax.conf", section="general", line_number=0,
                                   content="register => demo:secret@host.invalid"))
            session.add(CustomLine(file_name="iax.conf", section="general", line_number=1,
                                   content="register => demo:other@host.invalid"))
        _dispose(sessions, settings.database)
        page = client.get("/files/iax.conf")
        assert b"register =&gt; [hidden]" in page.data
        assert b"secret@host.invalid" not in page.data
        content = ("[general]\nbindport = 4569\n; added comment\nregister => [hidden]\n\n"
                   "; comment between registrations\nregister => [hidden]\n")
        preview = client.post("/files/iax.conf", data={"action": "preview", "content": content})
        assert preview.status_code == 200
        saved = client.post("/files/iax.conf", data={
            "action": "commit", "confirmed": "yes", "content": content,
            "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
        })
        assert saved.status_code == 302
        generated = (settings.demo_output_directory / "iax.conf").read_text()
        assert "register => demo:secret@host.invalid" in generated
        assert "register => demo:other@host.invalid" in generated
        unresolved = ("[general]\nbindport = 4569\nregister => [hidden]\n"
                      "register => [hidden]\nregister => [hidden]\n")
        preview = client.post("/files/iax.conf", data={"action": "preview", "content": unresolved})
        assert preview.status_code == 200
        response = client.post("/files/iax.conf", data={
            "action": "commit", "confirmed": "yes", "content": unresolved,
            "preview_hash": hashlib.sha256(unresolved.encode()).hexdigest(),
        })
        assert response.status_code == 400
    finally:
        _dispose(sessions, settings.database)


def test_primary_secret_values_are_restored_when_hidden_editor_value_is_unchanged(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(ConfigValue(file_name="iax.conf", section="general", key="secret",
                               default_value="primary-password", secret=True))
        _dispose(sessions, settings.database)
        page = client.get("/files/iax.conf")
        assert b"secret = [hidden]" in page.data
        content = "[general]\nbindport = 4569\nsecret = [hidden]\n"
        saved = client.post("/files/iax.conf", data={
            "action": "commit", "confirmed": "yes", "content": content,
            "preview_hash": hashlib.sha256(content.encode()).hexdigest(),
        })
        assert saved.status_code == 302
        rendered = (settings.demo_output_directory / "iax.conf").read_text()
        assert "secret = primary-password" in rendered
        assert "secret = [hidden]" not in rendered
    finally:
        _dispose(sessions, settings.database)


def test_login_ignores_external_redirect_and_rejects_oversized_node_number(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    login = client.post("/login?next=https://example.invalid/", follow_redirects=False)
    assert login.headers["Location"] == "/"
    response = client.post("/nodes", data={"node_number": "9223372036854775808", "name": "Too large"})
    assert response.status_code == 400


def test_network_selection_setting_saves_true_value_and_readonly_page_is_safe(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated",
                        network_profiles_enabled=True)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    assert b"Download backup" not in client.get("/").data
    assert b"Network profiles" in client.get("/").data
    assert client.get("/networks").status_code == 200
    assert client.get("/settings").status_code == 200
    assert b'href="/settings"' in client.get("/").data
    assert client.post("/settings", data={"network_profiles_enabled": "false"}).status_code == 400
    assert b'name="network_id"' not in client.get("/networks").data
    assert client.post("/settings/default-network", data={"network_id": "1"}).status_code == 404
    enabled = client.post("/settings/network-selection", data={"enabled": "true"})
    assert enabled.status_code == 302
    assert b"Advanced per-node network selection" in client.get("/networks").data
    assert b'name="network_id"' in client.get("/networks").data
    assert client.post("/settings/default-network", data={"network_id": "1"}).status_code == 302
    assert b"Network profiles" in client.get("/").data
    assert b"Download backup" not in client.get("/").data

    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            assert session.get(Setting, "advanced_node_networks").value == "true"
            assert session.get(Setting, "default_network_key").value == "allstarlink"
        with sessions.begin() as session:
            session.add(Node(node_number=9044, name="Read-only target"))
        _dispose(sessions, settings.database)
        with client.session_transaction() as browser_session:
            browser_session["username"] = "reader"
        page = client.get("/")
        assert page.status_code == 200
        assert b"Read-only target" in page.data
        assert b"Download backup" not in page.data
        assert b"assign_network" not in page.data
    finally:
        _dispose(sessions, settings.database)


def test_backup_restore_has_its_own_menu_page(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    assert b"Backup &amp; Restore" in client.get("/").data
    assert b"Download backup" not in client.get("/").data
    page = client.get("/backup-restore")
    assert page.status_code == 200
    assert b"Download backup" in page.data
    assert b"Restore database" in page.data


def test_demo_settings_choose_an_isolated_database_and_explicit_config_must_exist(monkeypatch, tmp_path):
    from asterisk_node_manager.config import load_settings
    monkeypatch.setenv("ASTNODE_WEB__DEMO_MODE", "yes")
    monkeypatch.delenv("ASTNODE_PATHS__DATABASE", raising=False)
    monkeypatch.delenv("ASTNODE_CONFIG", raising=False)
    settings = load_settings()
    assert settings.demo_mode is True
    assert settings.database == ":memory:"

    configured_database = tmp_path / "production.sqlite3"
    config = tmp_path / "demo.toml"
    config.write_text(f'[paths]\ndatabase = "{configured_database}"\n')
    monkeypatch.setenv("ASTNODE_PATHS__DATABASE", str(configured_database))
    assert load_settings(config).database == ":memory:"
    assert not configured_database.exists()
    from asterisk_node_manager.config import Settings
    for database_path in (Settings.database, configured_database):
        with pytest.raises(ValueError, match="in-memory database"):
            create_app(Settings(database=database_path, demo_mode=True,
                                secret_key_file=tmp_path / "missing-secret"))

    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "missing-explicit-config.toml")


def test_web_main_logs_mode_and_listen_address(monkeypatch, caplog):
    import logging
    import signal
    from asterisk_node_manager import web

    settings = Settings(database=":memory:", demo_mode=True, listen_address="127.0.0.1", port=8765)
    installed_handlers = {}
    monkeypatch.setattr(web, "load_settings", lambda: settings)
    monkeypatch.setattr(web, "create_app", lambda _settings: object())
    monkeypatch.setattr(web, "serve", lambda _app, **_kwargs: None)
    monkeypatch.setattr(web.signal, "signal", lambda signum, handler: installed_handlers.update({signum: handler}))

    with caplog.at_level(logging.INFO):
        assert web.main() == 0

    assert "Starting node-manager web service in demo mode" in caplog.text
    assert "Listening on http://127.0.0.1:8765" in caplog.text
    assert installed_handlers[signal.SIGTERM] is web._handle_shutdown
    assert installed_handlers[signal.SIGINT] is web._handle_shutdown


def test_web_shutdown_handler_exits_for_waitress_to_close(monkeypatch):
    from asterisk_node_manager import web

    with pytest.raises(SystemExit) as exc_info:
        web._handle_shutdown(15, None)
    assert exc_info.value.code == 0


def test_ami_accounts_are_remote_capable_and_secrets_are_shown_once(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    created = client.post("/ami/accounts", data={
        "username": "remote-client", "read": ["system"], "write": ["command"],
    }, follow_redirects=True)
    assert created.status_code == 200
    assert b"AMI secret for remote-client (shown once):" in created.data
    assert "no-store" in created.headers["Cache-Control"]
    assert b"AMI secret for remote-client" not in created.headers.get("Set-Cookie", "").encode()
    assert b"High privilege" in created.data

    manager_conf = (settings.demo_output_directory / "manager.conf").read_text()
    assert "[remote-client]" in manager_conf
    assert "read = system" in manager_conf
    assert "write = command" in manager_conf

    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            secret = session.scalar(select(CustomValue).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "remote-client",
                CustomValue.key == "secret"))
            assert secret is not None and secret.secret
            assert session.get(Setting, "ami_apply_pending").value == '{"generation": 1}'
    finally:
        _dispose(sessions, settings.database)

    assert b"AMI secret for remote-client" not in client.get("/ami").data
    rejected = client.post("/ami/listener", data={
        "enabled": "yes", "port": "5038", "bindaddr": "192.0.2.20",
    })
    assert rejected.status_code == 409

    unrestricted = client.post("/ami/accounts/remote-client", data={
        "read": ["system"], "write": ["system"], "permit": "0.0.0.0/0\n::/0",
    })
    assert unrestricted.status_code == 400

    updated = client.post("/ami/accounts/remote-client", data={
        "read": ["system"], "write": ["all"], "permit": "192.0.2.0/24\n2001:db8::10",
    })
    assert updated.status_code == 302
    enabled = client.post("/ami/listener", data={
        "enabled": "yes", "port": "5038", "bindaddr": "192.0.2.20",
    })
    assert enabled.status_code == 302
    manager_conf = (settings.demo_output_directory / "manager.conf").read_text()
    assert "permit = 192.0.2.0/24" in manager_conf
    assert "permit = 2001:db8::10/128" in manager_conf
    assert manager_conf.index("deny = 0.0.0.0/0.0.0.0") < manager_conf.index("permit = 192.0.2.0/24")
    assert manager_conf.index("deny = ::/0") < manager_conf.index("permit = 192.0.2.0/24")

    client.post("/ami/listener", data={"enabled": "yes", "port": "5038", "bindaddr": "127.0.0.1"})
    cleared = client.post("/ami/accounts/remote-client", data={"read": ["system"], "write": ["system"]})
    assert cleared.status_code == 302
    manager_conf = (settings.demo_output_directory / "manager.conf").read_text()
    assert "permit = " not in manager_conf
    remote_client_section = manager_conf.split("[remote-client]", 1)[1].split("\n[", 1)[0]
    assert "deny = 0.0.0.0/0.0.0.0" not in remote_client_section
    assert "deny = ::/0" not in remote_client_section


def test_ami_permission_normalization_expands_all_consistently():
    from asterisk_node_manager.web import AMI_PERMISSION_DETAILS, _normalize_ami_permissions

    all_permissions = set(AMI_PERMISSION_DETAILS) - {"all"}
    assert _normalize_ami_permissions("all") == all_permissions
    assert _normalize_ami_permissions("all,command") == all_permissions
    assert _normalize_ami_permissions("<none>") == set()


def test_ami_account_mutations_keep_inherited_source_section_identity(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(CustomValue(file_name="manager.conf", section="defaults(!)", key="read",
                               value="system", secret=False))
            db.add(CustomValue(file_name="manager.conf", section="defaults(!)", key="write",
                               value="none", secret=False))
            db.add(CustomValue(file_name="manager.conf", section="client(defaults)", key="secret",
                               value="secret", secret=True))

        updated = client.post("/ami/accounts/client", data={"read": ["call"], "write": ["command"]})
        assert updated.status_code == 302
        with sessions() as db:
            assert db.scalar(select(CustomValue.value).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "client(defaults)",
                CustomValue.key == "read")) == "call"
            assert db.scalar(select(CustomValue.value).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "client(defaults)",
                CustomValue.key == "write")) == "command"
            assert db.scalar(select(CustomValue.value).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "defaults(!)",
                CustomValue.key == "read")) == "system"

        deleted = client.post("/ami/accounts/client/delete")
        assert deleted.status_code == 302
        with sessions() as db:
            assert db.scalar(select(CustomValue.id).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "defaults(!)")) is not None
            assert db.scalar(select(CustomValue.id).where(
                CustomValue.file_name == "manager.conf", CustomValue.section == "client(defaults)")) is None
        assert "[client]" not in (settings.demo_output_directory / "manager.conf").read_text()
    finally:
        _dispose(sessions, settings.database)


def test_ami_true_remote_listener_requires_a_source_network(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(CustomValue(file_name="manager.conf", section="general", key="enabled",
                               value=" true ", secret=False))
            db.add(CustomValue(file_name="manager.conf", section="general", key="bindaddr",
                               value="192.0.2.10", secret=False))
        response = client.post("/ami/accounts", data={
            "username": "remote-client", "read": ["system"],
        })
        assert response.status_code == 400
        allowed = client.post("/ami/accounts", data={
            "username": "remote-client", "read": ["system"],
            "permit": "192.0.2.0/24",
        })
        assert allowed.status_code == 200
    finally:
        _dispose(sessions, settings.database)


def test_ami_reload_only_clears_the_generation_it_captured(tmp_path):
    from asterisk_node_manager.web import _acknowledge_ami_apply, _mark_ami_apply_pending

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            _mark_ami_apply_pending(db)
        _acknowledge_ami_apply(settings.database, 1)
        with sessions.begin() as db:
            row = db.get(Setting, "ami_apply_pending")
            assert row is None
            _mark_ami_apply_pending(db)
        _acknowledge_ami_apply(settings.database, 1)
        with sessions() as db:
            assert db.get(Setting, "ami_apply_pending").value == '{"generation": 2}'
        _acknowledge_ami_apply(settings.database, 2)
        with sessions() as db:
            assert db.get(Setting, "ami_apply_pending") is None
    finally:
        _dispose(sessions, settings.database)


def test_ami_pending_is_acknowledged_only_when_runtime_readback_matches(tmp_path, monkeypatch):
    from asterisk_node_manager import web
    from asterisk_node_manager.web import _ami_runtime_matches, _mark_ami_apply_pending

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        asterisk_socket=tmp_path / "asterisk.ctl")
    create_app(settings)
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as db:
            db.add(CustomValue(file_name="manager.conf", section="defaults(!)", key="read",
                               value="none", secret=False))
            db.add(CustomValue(file_name="manager.conf", section="defaults(!)", key="write",
                               value="none", secret=False))
            db.add(CustomValue(file_name="manager.conf", section="remote-client(defaults)", key="secret",
                               value="secret", secret=True))
            db.add(CustomLine(file_name="manager.conf", section="__node_manager_apply_1(!)",
                              line_number=1, content="; consumed marker-name template", is_default=False))
            db.add(CustomLine(file_name="manager.conf", section="marker-child(__node_manager_apply_1)",
                              line_number=1, content="; concrete child", is_default=False))
            _mark_ami_apply_pending(db)
        settings_output = "Manager (AMI): yes\nTCP Bindaddress: 127.0.0.1:5038\n"
        users_output = "\nusername\n--------\nremote-client\n-------------------\n1 manager users configured.\n"

        class FakeAsteriskSocket:
            def __init__(self, _path):
                pass

            def run(self, command):
                nonlocal users_output
                if command == "manager show users":
                    return users_output
                if command == "manager show user remote-client":
                    return "secret: <Set>\nread perm: <none>\nwrite perm: <none>\n"
                return settings_output if command == "manager show settings" else users_output

        class FakeListenerSocket:
            ready = True

            def __init__(self, *_args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                pass

            def connect(self, _address):
                if not self.ready:
                    raise OSError("listener failed to bind")

            def recv(self, _size):
                return b"Asterisk Call Manager/5.0\r\n"

        monkeypatch.setattr(web, "AsteriskSocket", FakeAsteriskSocket)
        monkeypatch.setattr(web.socket, "socket", FakeListenerSocket)
        users_output = ("\nusername\n--------\nremote-client\n"
                        "__node_manager_apply_1\n-------------------\n2 manager users configured.\n")
        assert _ami_runtime_matches(settings.database, settings.asterisk_socket, 1)
        users_output = users_output.replace("2 manager users configured.",
                                            "3 manager users configured.")
        assert not _ami_runtime_matches(settings.database, settings.asterisk_socket, 1)
        users_output = ("\nusername\n--------\nremote-client\n"
                        "__node_manager_apply_1\n-------------------\n2 manager users configured.\n")
        FakeListenerSocket.ready = False
        assert not _ami_runtime_matches(settings.database, settings.asterisk_socket, 1)
        FakeListenerSocket.ready = True
        original_run = FakeAsteriskSocket.run

        def stale_permissions(self, command):
            if command == "manager show user remote-client":
                return "secret: <Set>\nread perm: system\nwrite perm: <none>\n"
            return original_run(self, command)

        monkeypatch.setattr(FakeAsteriskSocket, "run", stale_permissions)
        assert not _ami_runtime_matches(settings.database, settings.asterisk_socket, 1)
        monkeypatch.setattr(FakeAsteriskSocket, "run", original_run)
        users_output = "There are no manager users.\n"
        assert not _ami_runtime_matches(settings.database, settings.asterisk_socket, 1)
        assert not _ami_runtime_matches(settings.database, settings.asterisk_socket, 2)
    finally:
        _dispose(sessions, settings.database)


def test_ami_acl_cleanup_recognizes_imported_generated_rules_and_keeps_manual_denies(tmp_path):
    from asterisk_node_manager.web import _replace_ami_source_acl

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    create_app(settings)
    sessions = session_factory(settings.database)
    marker = "; node-manager-managed-ami-source-acl"
    try:
        with sessions.begin() as db:
            db.add(CustomLine(file_name="manager.conf", section="account", line_number=1,
                              content="deny = 0.0.0.0/0.0.0.0", is_default=False))
            db.add(CustomLine(file_name="manager.conf", section="account", line_number=2,
                              content="deny = ::/0", is_default=False))
            db.add(CustomLine(file_name="manager.conf", section="account", line_number=3,
                              content="permit = 192.0.2.10/32", is_default=False))
            db.add(CustomLine(file_name="manager.conf", section="account", line_number=4,
                              content=f"deny = 0.0.0.0/0.0.0.0 {marker}", is_default=False))
            db.add(CustomLine(file_name="manager.conf", section="account", line_number=5,
                              content="deny = 0.0.0.0/0.0.0.0 ; manual rule", is_default=False))
            _replace_ami_source_acl(db, "account", ["192.0.2.0/24"])
        with sessions() as db:
            rows = db.scalars(select(CustomLine).where(
                CustomLine.file_name == "manager.conf", CustomLine.section == "account",
                CustomLine.is_default.is_(False))).all()
            marked = [row for row in rows if marker in row.content]
            assert len(marked) == 2
            assert all(row.line_number >= 10**6 for row in marked)
            assert any("manual rule" in row.content for row in rows)
        with sessions.begin() as db:
            _replace_ami_source_acl(db, "account", [])
        with sessions() as db:
            rows = db.scalars(select(CustomLine).where(
                CustomLine.file_name == "manager.conf", CustomLine.section == "account",
                CustomLine.is_default.is_(False))).all()
            assert [row.content for row in rows] == ["deny = 0.0.0.0/0.0.0.0 ; manual rule"]
    finally:
        _dispose(sessions, settings.database)


def test_deleted_node_keeps_failed_blocklist_cleanup_retryable(tmp_path, monkeypatch):
    from asterisk_node_manager import web
    from asterisk_node_manager.live_operations.base import OperationError

    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=False,
                        asterisk_directory=tmp_path / "asterisk",
                        asterisk_socket=tmp_path / "asterisk.ctl",
                        writer_allowlist=tmp_path / "writers",
                        secret_key_file=tmp_path / "secret")
    from asterisk_node_manager.migrate import upgrade_database
    upgrade_database(settings.database)
    settings.secret_key_file.write_text("test-secret-key")
    settings.writer_allowlist.write_text("testuser\n")
    monkeypatch.setattr(web, "_request_authentication", lambda _settings, _user, _password: True)
    monkeypatch.setattr(web, "_regenerate_or_503", lambda _settings: None)
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login", data={"username": "testuser", "password": "password"})
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(Node(node_number=4321, name="Test node"))
        db.add(Setting(key="denylist:4321", value=json.dumps({"12345": "reason"})))
        db.add(CustomValue(file_name="manager.conf", section="4321", key="secret",
                           value="account-secret", secret=True))
    with sessions() as db:
        node_id = db.scalar(select(Node.id).where(Node.node_number == 4321))
    calls = []

    class FakeAsteriskSocket:
        def __init__(self, path):
            self.path = path

        def run(self, command):
            calls.append(command)
            if len(calls) == 1:
                raise OperationError("socket unavailable")
            if command.startswith("database get"):
                return "Database entry not found."

    monkeypatch.setattr(web, "AsteriskSocket", FakeAsteriskSocket)
    removed = client.post(f"/nodes/{node_id}/delete", follow_redirects=True)
    assert removed.status_code == 200
    with sessions() as db:
        assert db.scalar(select(Node.id).where(Node.node_number == 4321)) is None
        assert db.get(Setting, "denylist:4321") is None
        assert json.loads(db.get(Setting, "denylist_pending:4321:12345").value) == {"action": "delete"}
        assert db.query(CustomValue).filter_by(
            file_name="manager.conf", section="4321", key="secret").one().value == "account-secret"
    page = client.get("/blocklists")
    assert b"Retry Asterisk cleanup" in page.data
    retried = client.post("/blocklists/4321/sync", follow_redirects=True)
    assert retried.status_code == 200
    with sessions() as db:
        assert db.get(Setting, "denylist_pending:4321:12345") is None
    assert calls.count("database del denylist 4321/12345") == 2
    _dispose(sessions, settings.database)


def test_ami_delete_confirmation_does_not_interpolate_username_as_javascript(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    malicious_name = "x');alert(1)//"
    try:
        with sessions.begin() as db:
            for key, value in (("secret", "hidden"), ("read", "system")):
                db.add(CustomValue(file_name="manager.conf", section=malicious_name,
                                   key=key, value=value, secret=(key == "secret")))
        response = client.get("/ami")
    finally:
        _dispose(sessions, settings.database)
    assert response.status_code == 200
    assert b"onsubmit=\"return confirm('Delete AMI account" not in response.data
    assert b"data-confirm=\"Delete AMI account x&#39;);alert(1)//?\"" in response.data


def test_blocklist_editor_validates_local_nodes_and_saves_reason(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")

    response = client.post("/blocklists/1000", data={
        "remote_node_id": "12345", "reason": "Repeated nuisance calls",
    })
    assert response.status_code == 302
    page = client.get("/blocklists")
    assert page.status_code == 200
    assert b"12345" in page.data and b"Repeated nuisance calls" in page.data
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            entries = json.loads(session.get(Setting, "denylist:1000").value)
            assert entries == {"12345": "Repeated nuisance calls"}
    finally:
        _dispose(sessions, settings.database)

    assert client.post("/blocklists/1000", data={
        "remote_node_id": "not-a-node", "reason": "bad input",
    }).status_code == 400
    assert client.post("/blocklists/999999", data={
        "remote_node_id": "12345", "reason": "unknown local node",
    }).status_code == 404
    removed = client.post("/blocklists/1000/12345/delete")
    assert removed.status_code == 302
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            assert session.get(Setting, "denylist:1000") is None
    finally:
        _dispose(sessions, settings.database)


def test_pending_blocklist_change_survives_failed_asterisk_update_and_retries(database, monkeypatch):
    from asterisk_node_manager import web
    from asterisk_node_manager.live_operations.base import OperationError

    sessions = session_factory(database)
    try:
        with sessions.begin() as db:
            db.add(Setting(key="denylist_pending:4321:12345", value='{"action": "put"}'))
        calls = []
        db_value = None

        class FakeAsteriskSocket:
            def __init__(self, path):
                self.path = path

            def run(self, command):
                nonlocal db_value
                calls.append(command)
                if len(calls) == 1:
                    raise OperationError("socket disconnected after sending the command")
                if command.startswith("database put"):
                    db_value = "blocked"
                    return "Updated database successfully"
                return f"Value: {db_value}" if db_value else "Database entry not found."

        monkeypatch.setattr(web, "AsteriskSocket", FakeAsteriskSocket)
        error = web._apply_blocklist_change(database, Path("/tmp/asterisk.ctl"), False,
                                            4321, "12345", "put")
        assert error == "socket disconnected after sending the command"
        with sessions() as db:
            assert db.get(Setting, "denylist_pending:4321:12345") is not None

        assert web._apply_blocklist_change(database, Path("/tmp/asterisk.ctl"), False,
                                           4321, "12345", "put") is None
        assert calls == [
            "database put denylist 4321/12345 blocked",
            "database put denylist 4321/12345 blocked",
            "database get denylist 4321/12345",
        ]
        with sessions() as db:
            assert db.get(Setting, "denylist_pending:4321:12345") is None
    finally:
        _dispose(sessions, database)


def test_blocklist_pending_is_kept_when_astdb_readback_does_not_match(database, monkeypatch):
    from asterisk_node_manager import web

    sessions = session_factory(database)
    try:
        with sessions.begin() as db:
            db.add(Setting(key="denylist_pending:4321:12345", value='{"action": "put"}'))

        class FakeAsteriskSocket:
            def __init__(self, _path):
                pass

            def run(self, _command):
                return "Updated database successfully" if _command.startswith("database put") else "Database entry not found."

        monkeypatch.setattr(web, "AsteriskSocket", FakeAsteriskSocket)
        error = web._apply_blocklist_change(database, Path("/tmp/asterisk.ctl"), False,
                                            4321, "12345", "put")
        assert error == "Asterisk did not confirm the blocklist value."
        with sessions() as db:
            assert db.get(Setting, "denylist_pending:4321:12345") is not None
    finally:
        _dispose(sessions, database)


def test_private_network_toggle_restores_dns_lookup_without_recreating_profile(tmp_path):
    settings = Settings(database=f":memory:{tmp_path.name}", demo_mode=True,
                        demo_output_directory=tmp_path / "generated")
    app = create_app(settings)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/login")
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        profile = db.scalar(select(Network).where(Network.stable_key == "allstarlink"))
        profile.node_lookup_method = "dns"
        profile.dns_node_domain = "private-mode-test.example.net"
        db.add(Node(node_number=4321, name="Test node", rxchannel="Local/pseudo"))
    rpt = settings.demo_output_directory / "rpt.conf"

    enabled = client.post("/settings", data={
        "action": "save_private_network_mode", "private_network_mode": "true",
    }, follow_redirects=True)
    assert enabled.status_code == 200
    assert b"Disable private mode" in enabled.data
    assert "private-mode-test.example.net" not in rpt.read_text()
    with sessions() as db:
        assert db.get(Setting, "private_network_mode").value == "true"

    disabled = client.post("/settings", data={
        "action": "save_private_network_mode", "private_network_mode": "false",
    }, follow_redirects=True)
    assert disabled.status_code == 200
    assert b"Enable private mode" in disabled.data
    assert "dns_node_domain = private-mode-test.example.net" in rpt.read_text()
    with sessions() as db:
        assert db.get(Setting, "private_network_mode").value == "false"


@pytest.mark.parametrize(("readback", "confirmed"), [
    ("Value: blocked", False),
    ("Database entry not found.", True),
    ("No such entry", True),
])
def test_blocklist_delete_requires_absence_in_astdb(database, monkeypatch, readback, confirmed):
    from asterisk_node_manager import web

    key = "denylist_pending:4321:12345"
    sessions = session_factory(database)
    with sessions.begin() as db:
        db.add(Setting(key=key, value='{"action": "delete"}'))
    commands = []

    class FakeAsteriskSocket:
        def __init__(self, _path):
            pass

        def run(self, command):
            commands.append(command)
            return readback if command == "database get denylist 4321/12345" else "Deleted"

    monkeypatch.setattr(web, "AsteriskSocket", FakeAsteriskSocket)

    error = web._apply_blocklist_change(database, Path("unused"), False, 4321, "12345", "delete")

    assert commands == ["database del denylist 4321/12345", "database get denylist 4321/12345"]
    assert (error is None) == confirmed
    with sessions() as db:
        assert (db.get(Setting, key) is None) == confirmed
