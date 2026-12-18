"""起動の DB の定義の見張り: 削除の文は全部が理由つきの許可の一覧にあり、作る表は全部に区分がある。DB は使わない。"""
from __future__ import annotations

import pytest

from sherpa.store import destructive_ddl, table_classes

pytestmark = pytest.mark.unit


def test_every_destructive_statement_is_allowed():
    assert destructive_ddl.not_allowed(destructive_ddl.startup_ddl()) == []


def test_no_unused_allowed_entry():
    found = [s.lower() for s in destructive_ddl.statements(destructive_ddl.startup_ddl())]
    unused = [head for head, _why, _ver in destructive_ddl.ALLOWED
              if not any(s.startswith(head.lower()) for s in found)]
    assert unused == []


def test_allowed_entries_carry_reason_and_version():
    for head, why, ver in destructive_ddl.ALLOWED:
        assert why.strip() and ver.strip(), head


@pytest.mark.parametrize("stmt", [
    "DELETE FROM usage_events WHERE kind = 'chat'",
    "DROP TABLE messages",
    "TRUNCATE audit_log",
    "ALTER TABLE conversations DROP COLUMN title",
])
def test_new_destructive_statement_is_caught(stmt):
    assert destructive_ddl.not_allowed([*destructive_ddl.startup_ddl(), stmt]) != []


def test_every_table_has_a_class():
    assert table_classes.unclassified(destructive_ddl.startup_ddl()) == []
    assert set(table_classes.CLASSES.values()) <= set(table_classes.KINDS)


def test_no_class_for_a_table_that_is_not_created():
    assert set(table_classes.CLASSES) - table_classes.tables(destructive_ddl.startup_ddl()) == set()


def test_new_table_without_class_is_caught():
    ddl = [*destructive_ddl.startup_ddl(), "CREATE TABLE IF NOT EXISTS brand_new_things (id BIGSERIAL PRIMARY KEY)"]
    assert table_classes.unclassified(ddl) == ["brand_new_things"]
