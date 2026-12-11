import copy
import threading
from types import SimpleNamespace

import pytest

from profile_repository import PARTS, ProfileRepository, assemble, decompose, key


@pytest.fixture(params=["text", "leveldb"])
def storage(request, tmp_path):
    if request.param == "leveldb":
        import plyvel
        db = plyvel.DB(str(tmp_path / "db"), create_if_missing=True)
        service = SimpleNamespace(storage_mode="leveldb", db=db)
    else:
        service = SimpleNamespace(storage_mode="txt_json", text_profiles={}, lock=threading.RLock(),
                                  _flush_text_profiles_unlocked=lambda: None)
    repository = ProfileRepository(service)
    yield repository
    if request.param == "leveldb":
        service.db.close()


def legacy_profile():
    return {
        "revision": 17,
        "profile": {"nickname": "小明", "avatar_base64": "large", "avatar_mime_type": "image/png",
                    "address_list": [], "custom": "preserve"},
        "behaviors": {"plays": [[1, {"cmd": "x"}]], "sleep_in_bed": [[2, 3]], "unknown": []},
        "sleep_data": [{"timestamp": 123, "sleep_status": []}],
        "sleep_analysis": {"recent_scene": {"cmd": "x"}, "insight_memory": {"history": [1]}, "custom": 9},
        "sleep_scenarios_reco": [], "standard_sop_reco": [],
        "analysis_reports": {"analysis_sleep_day": [{"date": "2026-10-29", "language": "zh-Hans"}]},
        "sleep_plans": [{"deleted": True}], "footprint_days": {}, "unknown_top": {"nested": True},
    }


def seed(repository, uid, value):
    repository._batch({uid.encode(): value})


def test_lossless_legacy_read_migration_and_retry(storage):
    raw = legacy_profile()
    seed(storage, "u:中文/%", raw)
    assert storage.read("u:中文/%") == raw
    assert storage.migrate("u:中文/%", dry_run=True) == "would_migrate"
    with storage.snapshot() as reader:
        assert storage._get(reader, key("u:中文/%", "meta")) is None
    assert storage.migrate("u:中文/%") == "migrated"
    assert storage.read("u:中文/%") == raw
    assert storage.migrate("u:中文/%") == "already_migrated"
    assert storage.list_uids() == ["u:中文/%"]
    with storage.snapshot() as reader:
        assert storage._get(reader, b"u:\xe4\xb8\xad\xe6\x96\x87/%") == raw


@pytest.mark.parametrize("field", ["profile", "behaviors", "sleep_analysis"])
@pytest.mark.parametrize("value", [None, {}])
def test_null_empty_and_absent_roundtrip(field, value):
    for raw in [{field: value}, {}]:
        parts, revision = decompose(raw)
        assert assemble(parts, revision) == {**raw, "revision": 0}


def test_partial_save_preserves_unread_parts_and_revision(storage):
    raw = legacy_profile()
    seed(storage, "u", raw)
    part = storage.read("u", {"profile:details"})
    assert "avatar_base64" not in part["profile"]
    part["profile"]["nickname"] = "new"
    # Saving a partial legacy read also migrates all the other original parts.
    assert storage.save("u", part, {"profile:details"}) == 18
    expected = copy.deepcopy(raw)
    expected["profile"]["nickname"] = "new"
    expected["revision"] = 18
    assert storage.read("u") == expected
    meta_before = None
    with storage.snapshot() as reader:
        meta_before = storage._get(reader, key("u", "meta"))
    assert storage.save("u", {"footprint_days": {"2026-10-30": {"app_active": True}}},
                        {"engagement:footprint"}) == 19
    after = storage.read("u")
    assert after["profile"] == expected["profile"]
    assert after["analysis_reports"] == raw["analysis_reports"]
    with storage.snapshot() as reader:
        meta_after = storage._get(reader, key("u", "meta"))
    assert meta_after["part_revisions"]["recommendation:current"] == meta_before["part_revisions"]["recommendation:current"]


def test_targeted_v2_reads_never_touch_legacy_or_large_values(storage, monkeypatch):
    seed(storage, "u", legacy_profile())
    storage.migrate("u")
    reads = []
    original = storage._get
    def track(reader, k):
        reads.append(k)
        return original(reader, k)
    monkeypatch.setattr(storage, "_get", track)
    storage.read("u", {"profile:details", "recommendation:current"})
    assert set(reads) == {key("u", "meta"), key("u", "profile:details"), key("u", "recommendation:current")}


def test_no_sleep_index_or_individual_night_keys(storage):
    storage.save("u", legacy_profile())
    with storage.snapshot() as reader:
        records = storage._get(reader, key("u", "sleep:records"))
        recommendation = storage._get(reader, key("u", "recommendation:current"))
    assert records == {"sleep_data": legacy_profile()["sleep_data"]}
    assert set(recommendation) == {"sleep_scenarios_reco", "standard_sop_reco"}
    assert not any(p.startswith("sleep:index") or p.startswith("sleep:record:") for p in PARTS)


def test_atomic_failure_keeps_legacy_readable(storage, monkeypatch):
    seed(storage, "u", legacy_profile())
    def fail(values):
        raise OSError("injected failure before batch commit")
    monkeypatch.setattr(storage, "_batch", fail)
    with pytest.raises(OSError):
        storage.migrate("u")
    assert storage.read("u") == legacy_profile()


def test_committed_missing_part_fails_instead_of_reviving_legacy(storage):
    seed(storage, "u", legacy_profile())
    storage.migrate("u")
    if storage.service.storage_mode == "leveldb":
        storage.service.db.delete(key("u", "profile:details"))
    else:
        del storage.service.text_profiles[key("u", "profile:details").decode()]
    with pytest.raises(ValueError, match="missing committed"):
        storage.read("u")


def test_snapshot_cannot_mix_commits(storage):
    if storage.service.storage_mode != "leveldb":
        return
    storage.save("u", legacy_profile())
    with storage.snapshot() as reader:
        before = storage._get(reader, key("u", "meta"))
        storage.save("u", {"profile": {"nickname": "new"}}, {"profile:details"})
        assert storage._get(reader, key("u", "profile:details"))["profile"]["nickname"] == "小明"
        assert storage._get(reader, key("u", "meta")) == before
    assert storage.read("u")["profile"]["nickname"] == "new"


def test_unknown_parts_rejected(storage):
    with pytest.raises(ValueError):
        storage.read("u", {"arbitrary"})


def test_migration_cli_and_rollback_export(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    import plyvel
    root = Path(__file__).resolve().parents[1]
    db_path = str(tmp_path / "cli-db")
    db = plyvel.DB(db_path, create_if_missing=True)
    repository = ProfileRepository(SimpleNamespace(storage_mode="leveldb", db=db))
    seed(repository, "u", legacy_profile())
    db.close()
    def command(mode):
        result = subprocess.run([sys.executable, str(root / "tool/migrate_profile_v2.py"),
                                 "--db", db_path, "--mode", mode], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["counts"]
    assert command("inspect") == {"would_migrate": 1}
    assert command("migrate") == {"migrated": 1}
    assert command("migrate") == {"already_migrated": 1}
    assert command("verify") == {"verified_equal": 1}
    db = plyvel.DB(db_path, create_if_missing=False)
    repository = ProfileRepository(SimpleNamespace(storage_mode="leveldb", db=db))
    repository.save("u", {"profile": {"nickname": "latest"}}, {"profile:details"})
    db.close()
    assert command("verify") == {"verified_v2_legacy_stale": 1}
    assert command("rebuild-legacy") == {"legacy_rebuilt": 1}
    assert command("verify") == {"verified_equal": 1}
