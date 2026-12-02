import json

from asterisk_node_manager.blocklists import blocklist_state, queue_blocklist_reconciliation
from asterisk_node_manager.database import session_factory
from asterisk_node_manager.models import Setting


def test_blocklist_state_ignores_invalid_keys_and_payloads(db_session):
    rows = {
        "denylist:1000": '{"02000": "reason", "bad": "ignore"}',
        "denylist:1001": "not json",
        "denylist:1002": '["2000"]',
        "denylist:invalid": '{"2000": ""}',
        "denylist_pending:1000:02000": '{"action": "put"}',
        "denylist_pending:1000": '{"action": "put"}',
        "denylist_pending:1000:2001:extra": '{"action": "delete"}',
        "denylist_pending:invalid:2000": '{"action": "delete"}',
        "denylist_pending:1000:invalid": '{"action": "delete"}',
    }
    db_session.add_all(Setting(key=key, value=value) for key, value in rows.items())
    db_session.flush()

    assert blocklist_state(db_session) == ({1000: {"02000"}}, {(1000, "02000")})


def test_blocklist_reconciliation_retries_both_outboxes_using_restored_desired_state(database):
    sessions = session_factory(database)
    with sessions.begin() as db:
        db.add_all([
            Setting(key="denylist:1000", value='{"2000": "", "2001": "", "2002": ""}'),
            Setting(key="denylist_pending:1000:2001", value='{"action": "delete"}'),
            Setting(key="denylist_pending:1000:2004", value='{"action": "put"}'),
        ])
    previous_desired = {1000: {"2000", "2001"}, 1001: {"3000"}}
    previous_pending = {(1000, "2001"), (1000, "2003")}
    expected = {
        (1000, "2001"): "put",     # Still blocked; override the restored delete.
        (1000, "2002"): "put",     # Only present in the restored list.
        (1000, "2003"): "delete",  # Previously pending; absent from both lists.
        (1000, "2004"): "delete",  # Restored pending put is no longer desired.
        (1001, "3000"): "delete",  # Only present before the restore.
    }

    with sessions.begin() as db:
        queued = queue_blocklist_reconciliation(db, previous_desired, previous_pending)

    assert {(node, remote): action for node, remote, action in queued} == expected
    assert len(queued) == len(expected)
    with sessions() as db:
        desired, pending = blocklist_state(db)
        assert desired == {1000: {"2000", "2001", "2002"}}
        assert pending == set(expected)
        assert {
            (node, remote): json.loads(db.get(Setting, f"denylist_pending:{node}:{remote}").value)
            for node, remote in pending
        } == {key: {"action": action} for key, action in expected.items()}
