import pytest
from langgraph.checkpoint.mysql.pymysql import PyMySQLSaver
from scr.stores.Orchestration.native_checkpoint import NativePyMySQLSaver


def test_native_saver_changes_only_exact_checkpoint_channel_identity_join():
    where = "WHERE thread_id = %s AND checkpoint_ns_hash = UNHEX(MD5(%s))"
    vendor = PyMySQLSaver._select_sql(where)
    actual = NativePyMySQLSaver._select_sql(where)
    assert actual.replace("on BINARY bl.channel = BINARY channel_versions.channel", "on bl.channel = channel_versions.channel") == vendor
    assert actual.count("on BINARY bl.channel = BINARY channel_versions.channel") == 1
    assert actual.count(where) == vendor.count(where)


def test_native_saver_fails_closed_when_pinned_vendor_query_changes(monkeypatch):
    monkeypatch.setattr(PyMySQLSaver, "_select_sql", staticmethod(lambda where: "changed query"))
    with pytest.raises(RuntimeError, match="query contract changed"):
        NativePyMySQLSaver._select_sql("WHERE thread_id = %s")


def test_native_saver_rejects_unreviewed_package_version(monkeypatch):
    import scr.stores.Orchestration.native_checkpoint as native
    monkeypatch.setattr(native, "_MYSQL_CHECKPOINT_VERSION", "3.1.0")
    with pytest.raises(RuntimeError, match="package version changed"):
        NativePyMySQLSaver._select_sql("WHERE thread_id = %s")
