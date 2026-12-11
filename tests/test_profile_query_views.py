"""Fixed query_profile views read only their storage parts and return client fields."""
from types import SimpleNamespace

import plyvel
import pytest

import profile_query_gate
from profile_repository import ProfileRepository
from user_profile import ProfileData, ProfileRequest, UserProfile
from user_server import (
    APP_PROFILE_FIELDS, DEVICE_PROFILE_FIELDS, DEVICE_TOP_FIELDS,
    QUERY_PROFILE_PARTS, UserServer,
)
from analysis_score import INDEX_VERSION


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_query_gate, "is_query_allowed", lambda uid: True)
    monkeypatch.setenv("TRENDING_SOURCE_MODE", "file_only")
    monkeypatch.delenv("TRENDING_FILE_PATH", raising=False)
    db = plyvel.DB(str(tmp_path / "profiles"), create_if_missing=True)
    repo = ProfileRepository(SimpleNamespace(storage_mode="leveldb", db=db))
    source = UserProfile.model_validate({
        "revision": 0,
        "profile": {
            "nickname": "A", "phone": "123", "avatar_base64": "x" * 4096,
            "address_list": [{"id": "addr1", "is_default": True, "region": "北京",
                              "detail": "一号", "name": "A", "phone": "+8613800000000"}],
            "religion": "none",
        },
        "basic_info": {"goal": "sleep"},
        "sleep_health": {"stress_type": "work"},
        "sleep_mode": {"start_time": "22:00"},
        "uid_emb": [0.1],
        "long_term_profile": [["quiet", 0.5]],
        "sleep_plan": {"target_duration_min": 480, "updated_at": 100},
        "sleep_data": [
            {"timestamp": 1000, "score_version": "mindora-score-unavailable-v1", "index_version": INDEX_VERSION},
            {"timestamp": 2000, "score_version": "mindora-score-unavailable-v1", "index_version": INDEX_VERSION},
        ],
        "behaviors": {"heart_rate": [[1000, 60]]},
        "playback_recommendations": {
            "day": "2026-12-11", "generated_at": 1796947200,
            "items": [{"cmd": "sleep.pure_music.babbling_brook", "completed_count": 1}],
        },
    })
    repo.save("u1", source.model_dump())
    reads = []

    class Service:
        def get_profile(self, uid, parts=None):
            reads.append(parts)
            data = repo.read(uid, parts)
            return UserProfile.model_validate(data) if data is not None else None

    srv = UserServer.__new__(UserServer)
    srv._parse_for_uid = lambda data: "u1"
    srv.user_serv = Service()
    yield srv, reads
    db.close()


def _query(server, device_type, **options):
    req = ProfileRequest(
        request_type="query_profile", timestamp=1,
        data=ProfileData(uid="u1", jwt_token="test", device_type=device_type, **options),
    )
    resp = server.handle_query_profile(req)
    assert resp.code == 0
    return resp.data["user_profile"]


@pytest.mark.parametrize("device_type", ["ios", "android", None])
def test_app_view_reads_two_parts_and_only_personal_fields(server, device_type):
    srv, reads = server
    body = _query(srv, device_type, profile_view="all")
    assert reads == [QUERY_PROFILE_PARTS["app"]]
    assert set(body) == {"revision", "profile"}
    assert set(body["profile"]) == APP_PROFILE_FIELDS
    assert body["profile"]["avatar_base64"] == "x" * 4096
    assert body["profile"]["nickname"] == "A"


def test_device_view_reads_once_and_omits_avatar_history_and_plan(server):
    srv, reads = server
    body = _query(srv, "mindora", sleep_data_count=30, include_behaviors=True,
                  profile_view="app")
    assert reads == [QUERY_PROFILE_PARTS["device"]]
    assert "plans:state" not in reads[0]
    assert "analysis:context" not in reads[0]
    assert "playback_recommendations" not in body
    assert set(body["recommendations"]) == {"smart", "preference", "trending"}
    assert body["recommendations"]["preference"][0]["stages"][0]["cmd_name"] == "sleep.pure_music.babbling_brook"
    assert "mindora_record" not in body
    assert set(body) <= DEVICE_TOP_FIELDS
    assert set(body["profile"]) == DEVICE_PROFILE_FIELDS
    assert "avatar_base64" not in body["profile"]
    assert "address_list" not in body["profile"]
    assert "behaviors" not in body
    assert "sleep_plans" not in body
    assert "sleep_plan" not in body
    assert body["basic_info"] == {"goal": "sleep"}
    assert body["sleep_health"]["stress_type"] == "work"
    assert body["sleep_mode"]["start_time"] == "22:00"
    assert [night["timestamp"] for night in body["sleep_data"]] == [2000]
    assert set(body["analysis_reports"]) == {"analysis_sleep_day"}


def test_all_view_keeps_complete_query_and_legacy_flags(server):
    srv, reads = server
    body = _query(srv, "pc", sleep_data_count=2, include_behaviors=True)
    assert reads == [None]
    assert "behaviors" in body
    assert "avatar_base64" in body["profile"]
    assert body["sleep_plan"]["target_duration_min"] == 480
    assert len(body["sleep_data"]) == 2


def test_omitted_device_type_uses_app_view_even_with_legacy_profile_view(server):
    srv, reads = server
    req = ProfileRequest(request_type="query_profile", timestamp=1,
                         data=ProfileData(uid="u1", jwt_token="test",
                                          sleep_data_count=30, include_behaviors=True,
                                          profile_view="device"))
    body = srv.handle_query_profile(req).data["user_profile"]
    assert reads == [QUERY_PROFILE_PARTS["app"]]
    assert set(body) == {"revision", "profile"}
    assert set(body["profile"]) == APP_PROFILE_FIELDS
    assert body["profile"]["phone"] == "123"
    assert body["profile"]["avatar_base64"] == "x" * 4096
    assert body["profile"]["address_list"][0]["id"] == "addr1"
    assert "sleep_data" not in body


def test_unknown_device_type_rejected(server):
    srv, reads = server
    req = ProfileRequest(request_type="query_profile", timestamp=1,
                         data=ProfileData(uid="u1", jwt_token="test", device_type="unknown"))
    resp = srv.handle_query_profile(req)
    assert resp.code == 400
    assert reads == []
