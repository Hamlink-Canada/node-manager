from asterisk_node_manager import cli
from asterisk_node_manager.config import Settings
from asterisk_node_manager.database import session_factory
from asterisk_node_manager.configuration import node_config_values
from asterisk_node_manager.models import CustomLine, CustomValue, Node, PeerMapping, Setting
from asterisk_node_manager.generate import render_database
import pytest
from asterisk_node_manager.migrate import upgrade_database
import sqlite3
from contextlib import contextmanager


def test_import_preview_does_not_create_database_or_change_files(tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text("[1234]\nrxchannel=SimpleUSB/1234\nduplex=0\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")

    assert cli._import_config(source, False, settings) == 0
    assert not settings.database.exists()
    assert not settings.asterisk_directory.exists()


def test_import_commit_maps_known_fields_and_regenerates(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text(
        "[1234]\nrxchannel=SimpleUSB/1234\nduplex=0\nhangtime=2222\ncustomoption=kept\n"
    )
    (source / "simpleusb.conf").write_text("[1234]\nrxmixerset=632\nrxboost=yes\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1234).one()
            assert node.rxchannel == "SimpleUSB/1234"
            assert node.duplex == 0
            assert node.hangtime == 2222
            assert node.simpleusb_settings.rxmixerset == 632
            assert node.simpleusb_settings.rxboost is True
            assert session.query(Node).count() == 1
            assert session.query(CustomValue).filter_by(
                file_name="rpt.conf", section="1234", key="customoption").one().value == "kept"
        assert "customoption = kept" in render_database(settings.database)["rpt.conf"].decode()
    finally:
        sessions.kw["bind"].dispose()


def test_import_commit_includes_manager_accounts_and_repeated_source_permits(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "manager.conf").write_text(
        "[general]\nenabled=yes\nport=5038\nbindaddr=0.0.0.0\n"
        "[remote-client]\nsecret=keep-this-secret\nread=system\nwrite=command\n"
        "permit=192.0.2.10/32\npermit=2001:db8::10/128\n"
    )
    (source / "custom-extra.conf").write_text("[general]\ncustom-option=preserved\n")
    with sqlite3.connect(source / "astdb.sqlite3") as astdb:
        astdb.execute("CREATE TABLE astdb (key TEXT PRIMARY KEY, value TEXT)")
        astdb.execute("INSERT INTO astdb VALUES ('/denylist/1234/2345', 'blocked')")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0

    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            secret = session.query(CustomValue).filter_by(
                file_name="manager.conf", section="remote-client", key="secret").one()
            assert secret.value == "keep-this-secret"
            assert secret.secret is True
            extra_lines = session.query(CustomLine).filter_by(
                file_name="custom-extra.conf", section="general").all()
            assert any(line.content == "custom-option=preserved" for line in extra_lines)
            assert session.get(Setting, "denylist:1234") is None
            assert session.get(Setting, "denylist_pending:1234:2345") is None
        manager = render_database(settings.database)["manager.conf"].decode()
        assert "[remote-client]" in manager
        assert "secret = keep-this-secret" in manager
        assert "permit=192.0.2.10/32" in manager
        assert "permit=2001:db8::10/128" in manager
        assert "bindaddr = 0.0.0.0" in manager
    finally:
        sessions.kw["bind"].dispose()


def test_import_skips_generated_entries_for_managed_peers(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text(
        "[nodes]\n12345 = radio@192.0.2.50/12345,NONE\n"
        "23456 = radio@192.0.2.60/23456,NONE\n"
    )
    settings = Settings(database=tmp_path / "manager.sqlite3",
                        asterisk_directory=tmp_path / "asterisk")
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        session.add(PeerMapping(node_id="12345", host="peer.example.net",
                                resolved_address="192.0.2.70"))
    sessions.kw["bind"].dispose()
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    sessions = session_factory(settings.database)
    try:
        with sessions.begin() as session:
            assert session.query(CustomValue).filter_by(
                file_name="rpt.conf", section="nodes", key="12345").one_or_none() is None
            assert session.query(CustomValue).filter_by(
                file_name="rpt.conf", section="nodes", key="23456").one_or_none() is not None
            session.delete(session.get(PeerMapping, "12345"))
        rendered = render_database(settings.database)["rpt.conf"].decode()
        assert "192.0.2.50" not in rendered
        assert "192.0.2.60" in rendered
    finally:
        sessions.kw["bind"].dispose()


def test_import_node_overrides_compare_against_incoming_template_defaults(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text(
        "[node-main]\nhangtime=6000\n[1234](node-main)\nhangtime=5000\n"
    )
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        from asterisk_node_manager.models import ConfigValue
        default = session.query(ConfigValue).filter_by(
            file_name="rpt.conf", section="node-main", key="hangtime").one()
        default.default_value = "5000"
    sessions.kw["bind"].dispose()
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1234).one()
            assert node.hangtime == 5000
    finally:
        sessions.kw["bind"].dispose()


def test_import_usbradio_without_rpt_section_selects_radio_and_renders(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "usbradio.conf").write_text("[1234]\nrxdemod=speaker\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1234).one()
            assert node.rxchannel == "Radio/1234"
            assert node.usbradio_settings.rxdemod == "speaker"
        assert "rxdemod = speaker" in render_database(settings.database)["usbradio.conf"].decode()
    finally:
        sessions.kw["bind"].dispose()


def test_import_usbradio_preserves_explicit_local_channel(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text("[1234](node-main)\nrxchannel=Local/pseudo\n")
    (source / "usbradio.conf").write_text("[1234]\nrxdemod=speaker\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    sessions = session_factory(settings.database)
    try:
        with sessions() as session:
            node = session.query(Node).filter_by(node_number=1234).one()
            assert node_config_values(node)["rxchannel"] == "Local/pseudo"
            assert node.usbradio_settings.rxdemod == "speaker"
    finally:
        sessions.kw["bind"].dispose()


def test_import_rejects_node_ids_with_fewer_than_four_digits(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text("[123]\nrxchannel=Local/pseudo\n")
    settings = Settings(database=tmp_path / "manager.sqlite3")
    monkeypatch.setattr(cli, "_require_root", lambda: None)

    assert cli._import_config(source, True, settings) == 2
    assert not settings.database.exists()


def test_import_does_not_reuse_node_with_pending_blocklist_cleanup(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "rpt.conf").write_text("[1234]\nrxchannel=Local/pseudo\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(Setting(key="denylist_pending:1234:54321", value='{"action": "delete"}'))

    assert cli._import_config(source, True, settings) == 2
    with sessions() as db:
        assert db.query(Node).filter_by(node_number=1234).one_or_none() is None
    sessions.kw["bind"].dispose()


@pytest.mark.parametrize("filename", ["simpleusb.conf", "usbradio.conf"])
def test_import_usb_file_does_not_reuse_node_with_pending_blocklist_cleanup(
        monkeypatch, tmp_path, filename):
    source = tmp_path / "existing"
    source.mkdir()
    (source / filename).write_text("[1234]\nrxdemod=speaker\n")
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as db:
        db.add(Setting(key="denylist_pending:1234:54321", value='{"action": "delete"}'))

    assert cli._import_config(source, True, settings) == 2
    with sessions() as db:
        assert db.query(Node).filter_by(node_number=1234).one_or_none() is None
    sessions.kw["bind"].dispose()


def test_imported_codec_directives_keep_source_order_when_regenerated(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "iax.conf").write_text(
        "[general]\nallow = all\ndisallow = all\nallow = ulaw\n"
    )
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    rendered = render_database(settings.database)["iax.conf"].decode().splitlines()
    section = ""
    codec_lines = []
    for line in rendered:
        if line.startswith("["):
            section = line
        elif section == "[general]" and line.strip().startswith(("allow =", "disallow =")):
            codec_lines.append(line.strip())
    assert codec_lines == ["allow = all", "disallow = all", "allow = ulaw"]


def test_import_preserves_asterisk_include_directives(monkeypatch, tmp_path):
    source = tmp_path / "existing"
    source.mkdir()
    (source / "iax.conf").write_text('[general]\n#include "extra.conf"\n#tryinclude "optional.conf"\n')
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)

    assert cli._import_config(source, True, settings) == 0
    rendered = render_database(settings.database)["iax.conf"].decode()
    assert '#include "extra.conf"' in rendered
    assert '#tryinclude "optional.conf"' in rendered


def test_generated_node_configuration_imports_back_as_a_node(monkeypatch, tmp_path):
    source = tmp_path / "generated"
    source.mkdir()
    initial = Settings(database=tmp_path / "initial.sqlite3", asterisk_directory=tmp_path / "initial-asterisk")
    upgrade_database(initial.database)
    sessions = session_factory(initial.database)
    with sessions.begin() as session:
        session.add(Node(node_number=1234, name="Imported node", rxchannel="Radio/1234", duplex=0))
    (source / "rpt.conf").write_bytes(render_database(initial.database)["rpt.conf"])
    sessions.kw["bind"].dispose()

    restored = Settings(database=tmp_path / "restored.sqlite3", asterisk_directory=tmp_path / "restored-asterisk")
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *args: None)
    assert cli._import_config(source, True, restored) == 0
    restored_sessions = session_factory(restored.database)
    try:
        with restored_sessions() as session:
            node = session.query(Node).filter_by(node_number=1234).one()
            assert node_config_values(node)["rxchannel"] == "Radio/1234"
            assert node.duplex == 0
    finally:
        restored_sessions.kw["bind"].dispose()


def test_restore_rejects_unrelated_sqlite_database_without_replacing_current(monkeypatch, tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3")
    upgrade_database(settings.database)
    sessions = session_factory(settings.database)
    with sessions.begin() as session:
        session.add(Node(node_number=1234, name="Existing node"))
    unrelated = tmp_path / "unrelated.sqlite3"
    with sqlite3.connect(unrelated) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
    monkeypatch.setattr(cli, "load_settings", lambda _path=None: settings)
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("sys.argv", ["astnode", "restore", str(unrelated)])

    assert cli.main() == 2
    with sessions() as session:
        assert session.query(Node).filter_by(node_number=1234).one().name == "Existing node"


def test_generate_holds_database_write_lock_through_render_and_publish(monkeypatch, tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3", asterisk_directory=tmp_path / "asterisk")
    lock_held = False
    rendered = []
    published = []

    @contextmanager
    def write_lock(_database):
        nonlocal lock_held
        lock_held = True
        try:
            yield
        finally:
            lock_held = False

    def render(database, **_kwargs):
        assert lock_held
        rendered.append(database)
        return {"rpt.conf": b"[general]\n"}

    def publish(directory, files):
        assert lock_held
        published.append((directory, files))

    monkeypatch.setattr(cli, "load_settings", lambda _path=None: settings)
    monkeypatch.setattr(cli, "require_encryption_key", lambda _key: None)
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr(cli, "database_write_lock", write_lock)
    monkeypatch.setattr("asterisk_node_manager.generate.render_database", render)
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", publish)
    monkeypatch.setattr("sys.argv", ["astnode", "generate"])

    assert cli.main() == 0
    assert rendered == [settings.database]
    assert published == [(settings.asterisk_directory, {"rpt.conf": b"[general]\n"})]
    assert not lock_held


def test_peer_mapping_change_rolls_back_when_configuration_publish_fails(monkeypatch, tmp_path):
    settings = Settings(database=tmp_path / "manager.sqlite3",
                        asterisk_directory=tmp_path / "asterisk")
    upgrade_database(settings.database)
    monkeypatch.setattr(cli, "load_settings", lambda _path=None: settings)
    monkeypatch.setattr(cli, "require_encryption_key", lambda _key: None)
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("sys.argv", ["astnode", "peers", "add", "12345", "192.0.2.25"])
    monkeypatch.setattr("asterisk_node_manager.writer._replace_files",
                        lambda *_args: (_ for _ in ()).throw(OSError("disk unavailable")))

    with pytest.raises(OSError, match="disk unavailable"):
        cli.main()
    sessions = session_factory(settings.database)
    with sessions() as db:
        assert db.get(PeerMapping, "12345") is None

    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", lambda *_args: None)
    assert cli.main() == 0
    with sessions() as db:
        assert db.get(PeerMapping, "12345").resolved_address == "192.0.2.25"
    sessions.kw["bind"].dispose()


def test_cli_restore_queues_removed_and_restored_blocklist_entries(database, monkeypatch, tmp_path, capsys):
    settings = Settings(database=database, asterisk_directory=tmp_path / "asterisk")
    backup = tmp_path / "backup.sqlite3"
    upgrade_database(backup)
    with session_factory(backup).begin() as db:
        db.add(Setting(key="denylist:1234", value='{"2345": "from backup"}'))
    with session_factory(database).begin() as db:
        db.add(Setting(key="denylist:1234", value='{"3456": "added since backup"}'))
    published = {}

    def publish(directory, files):
        assert directory == settings.asterisk_directory
        published.update(files)

    monkeypatch.setattr("asterisk_node_manager.writer._replace_files", publish)
    monkeypatch.setattr(cli, "require_encryption_key", lambda _key: None)
    monkeypatch.setattr(cli, "load_settings", lambda _path=None: settings)
    monkeypatch.setattr(cli, "_require_root", lambda: None)
    monkeypatch.setattr("sys.argv", ["astnode", "restore", str(backup)])

    assert cli.main() == 0

    assert "2 blocklist change(s) are pending Asterisk reconciliation" in capsys.readouterr().out
    assert "manager.conf" in published
    with session_factory(database)() as db:
        assert db.get(Setting, "denylist:1234").value == '{"2345": "from backup"}'
        assert db.get(Setting, "denylist_pending:1234:2345").value == '{"action": "put"}'
        assert db.get(Setting, "denylist_pending:1234:3456").value == '{"action": "delete"}'
    with session_factory(backup)() as db:
        assert db.get(Setting, "denylist_pending:1234:2345") is None
