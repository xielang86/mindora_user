"""Exercise existing HTTP handlers against legacy and split storage, without LLM/network."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from profile_service import UserProfileServ
from user_profile import Profile, SleepElement, SleepResult, UserProfile


UID = "mindora_test_uid1"
NOW = 1793318400


def sample_profile():
    return UserProfile(
        revision=9, profile=Profile(nickname="nickname", avatar_base64="avatar"),
        last_request_timezone="UTC", last_request_language="en", last_request_at=NOW,
        sleep_data=[SleepResult(
            timestamp=NOW - 86400, sleep_quality=80, onset=20,
            sleep_status=[SleepElement(start_time=NOW - 86400 - 6 * 3600, duration=360, sleep_type="core")],
        )],
        mindora_record={"sleep.scene.cocos_island_moonlight": [[NOW - 90000, 500]]},
    )


@pytest.fixture(params=["txt_json", "leveldb"])
def service(request, tmp_path):
    ps = UserProfileServ.__new__(UserProfileServ)
    ps.lock = threading.RLock()
    ps.storage_mode = request.param
    ps.text_profiles = {}
    ps.json_path = tmp_path / "profiles.json"
    ps.db = None
    ps.llm = None
    if request.param == "leveldb":
        import plyvel
        ps.db = plyvel.DB(str(tmp_path / "leveldb"), create_if_missing=True)
    yield ps
    ps.close()


def make_server(service, monkeypatch, tmp_path):
    monkeypatch.setenv("RUN_DIR", str(tmp_path))
    from user_server import UserServer
    from config import Config
    monkeypatch.setattr(Config, "IS_DEBUG", True)
    monkeypatch.setattr(Config, "SLEEP_PLAN_CHECK_MEMBERSHIP", False)
    server = UserServer.__new__(UserServer)
    server.user_serv = service
    server.debug_uid_set = {UID}
    server._activity = {}
    server._tier_cache = {}
    server.server_semaphore = asyncio.Semaphore(1)
    async def direct(func, *args, **kwargs):
        return func(*args, **kwargs)
    async def noop(*args, **kwargs):
        return None
    server._run_query = direct
    server._run_update = direct
    server._analysis_needed = lambda profile: (False, None)
    server._maybe_schedule_llm_update = noop
    server._schedule_llm_update_if_needed = noop
    return server


def call(server, method, request_type, **data):
    payload = {"request_type": request_type, "timestamp": NOW, "version": "1.0",
               "data": {"uid": UID, **data}}
    async def body():
        return payload
    response = asyncio.run(getattr(server, method)(SimpleNamespace(json=body, headers={})))
    assert response.status == 200, response.text
    result = json.loads(response.text)
    assert result["code"] == 0, result
    return result


@pytest.mark.parametrize("request_type", ["analysis_overview", "analysis_sleep_day", "analysis_sleep_week",
                                         "analysis_sleep_month", "analysis_explore"])
def test_analysis_same_dto_before_and_after_migration(service, monkeypatch, tmp_path, request_type):
    server = make_server(service, monkeypatch, tmp_path)
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})
    options = dict(date="2026-10-30", start_date="2026-10-01", end_date="2026-10-30",
                   timezone="UTC", language="en")
    # Old /analysis consumed the full profile, including the domains the new
    # loader excludes. Compare that full context, not two partial contexts.
    with monkeypatch.context() as m:
        m.setattr(service, "get_profile_and_note_request_meta", lambda uid, *args: service.get_profile(uid))
        before = call(server, "handle_analysis_http", request_type, **options)
    service.repository.migrate(UID)
    after = call(server, "handle_analysis_http", request_type, **options)
    assert after == before
    # An /analysis metadata fill or fallback must never erase the unread avatar.
    assert service.get_profile(UID).profile.avatar_base64 == "avatar"


def test_original_profile_revision_and_health_contracts(service, monkeypatch, tmp_path):
    server = make_server(service, monkeypatch, tmp_path)
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})
    options = dict(sleep_data_count=1, include_behaviors=True, include_mindora_record=True,
                   include_sop_tag_profile=True, include_sop_recommendation_details=True)
    before = call(server, "handle_profile_request_http", "query_profile", **options)
    rev = call(server, "handle_profile_request_http", "query_revision")
    health = call(server, "handle_profile_request_http", "query_health_sync_state",
                  start_date="2026-10-01", end_date="2026-10-30", timezone="UTC")
    service.repository.migrate(UID)
    assert call(server, "handle_profile_request_http", "query_profile", **options) == before
    assert call(server, "handle_profile_request_http", "query_revision") == rev
    assert call(server, "handle_profile_request_http", "query_health_sync_state",
                start_date="2026-10-01", end_date="2026-10-30", timezone="UTC") == health
    ack = call(server, "handle_profile_request_http", "update_profile",
               user_profile={"profile": {"nickname": "changed"}},
               skip_sleep_scenarios_reco_update=True, skip_sleep_analysis_update=True)
    assert set(ack["data"]) == {"accepted", "revision"}
    assert ack["data"]["revision"] == rev["data"]["revision"] + 1
    assert service.get_profile(UID).profile.avatar_base64 == "avatar"


def test_operational_and_plan_handlers_preserve_unrelated_data(service, monkeypatch, tmp_path):
    server = make_server(service, monkeypatch, tmp_path)
    import engagement_service
    monkeypatch.setattr(engagement_service, "_load_ops_config", lambda: ([], {}, None))
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})
    service.repository.migrate(UID)
    call(server, "handle_popup_http", "query_popups")
    call(server, "handle_footprint_http", "upload_footprint",
         days=[{"date": "2026-10-30", "app_active": True}])
    call(server, "handle_footprint_http", "query_footprint", scope="month", year=2026, month=10)
    call(server, "handle_sleep_plan_http", "query_plans", timezone="UTC", language="en")
    call(server, "handle_sleep_plan_http", "sync_plans", plans=[{
        "plan_id": "deleted-plan", "deleted": True, "deleted_at": NOW, "updated_at": NOW,
    }], timezone="UTC", language="en")
    stored = service.get_profile(UID)
    assert stored.profile == sample_profile().profile
    assert stored.sleep_data == sample_profile().sleep_data
    assert stored.mindora_record == sample_profile().mindora_record
    assert stored.footprint_days["2026-10-30"].app_active
    assert stored.sleep_plans[0].deleted


def test_partial_reads_survive_concurrent_updates(service):
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})
    def update(number):
        with service.uid_lock(UID):
            p = service.get_or_create_parts(UID, {"engagement:footprint"})
            from user_profile import FootprintDay
            p.footprint_days[f"2026-10-{number:02d}"] = FootprintDay(date=f"2026-10-{number:02d}", app_active=True)
            service.save_profile(UID, p)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(update, range(1, 16)))
    result = service.get_profile(UID)
    assert len(result.footprint_days) == 15
    assert result.revision == 24
    assert result.profile == sample_profile().profile
    assert result.sleep_data == sample_profile().sleep_data


def test_survey_popup_and_health_upload_roundtrip(service, monkeypatch, tmp_path):
    server = make_server(service, monkeypatch, tmp_path)
    import engagement_service
    survey = {"i18n": {"en": {"title": "Survey", "questions": [
        {"question_id": "q", "type": "text", "required": False},
    ]}}}
    popup = {"popup_id": "popup", "type": "survey", "push_message": True,
             "action_payload": {"survey_id": "survey"}, "i18n": {"en": {"title": "Survey"}}}
    monkeypatch.setattr(engagement_service, "_load_ops_config", lambda: ([popup], {"survey": survey}, None))
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})
    service.repository.migrate(UID)
    call(server, "handle_survey_http", "query_survey", survey_id="survey", language="en")
    call(server, "handle_popup_http", "query_popups", language="en")
    call(server, "handle_popup_http", "report_popup", popup_id="popup", event="impression", event_at=NOW)
    answers = [{"question_id": "q", "type": "text", "text": "answer"}]
    first = call(server, "handle_survey_http", "submit_survey", survey_id="survey", language="en", answers=answers)
    second = call(server, "handle_survey_http", "submit_survey", survey_id="survey", language="en", answers=answers)
    assert first["data"]["submission_id"] == second["data"]["submission_id"]
    assert call(server, "handle_popup_http", "query_popups", language="en")["data"]["popups"] == []
    call(server, "handle_profile_request_http", "update_profile", health_schema_version=2, timezone="UTC",
         language="en", skip_sleep_scenarios_reco_update=True, skip_sleep_analysis_update=True,
         user_profile={"behaviors": {"sleep_heart_rate_min": [[NOW, 55]]}})
    state = call(server, "handle_profile_request_http", "query_health_sync_state",
                 start_date="2026-10-01", end_date="2026-11-30", timezone="UTC")
    assert state["data"]["days"]
    profile = service.get_profile(UID)
    assert profile.profile.avatar_base64 == "avatar"
    assert profile.survey_submissions["survey"].submission_id == first["data"]["submission_id"]
    assert profile.popup_states["popup"].show_count == 1


def test_analysis_metadata_fill_preserves_avatar_and_engagement(service, monkeypatch, tmp_path):
    server = make_server(service, monkeypatch, tmp_path)
    raw = sample_profile().model_dump(mode="json")
    raw["last_request_language"] = None
    raw["last_request_timezone"] = None
    service.repository._batch({UID.encode(): raw})
    call(server, "handle_analysis_http", "analysis_sleep_day", language="en", timezone="UTC", date="2026-10-30")
    profile = service.get_profile(UID)
    assert profile.last_request_language == "en"
    assert profile.profile.avatar_base64 == "avatar"


def test_zero_sleep_fallback_never_overwrites_unread_profile_parts(service, monkeypatch, tmp_path):
    server = make_server(service, monkeypatch, tmp_path)
    raw = sample_profile().model_dump(mode="json")
    raw["sleep_data"] = []
    service.repository._batch({UID.encode(): raw})
    call(server, "handle_analysis_http", "analysis_explore", language="en", timezone="UTC", date="2026-10-30")
    profile = service.get_profile(UID)
    assert profile.profile.avatar_base64 == "avatar"
    assert profile.sleep_insight is not None


def test_model_save_preserves_unknown_legacy_fields(service):
    raw = sample_profile().model_dump(mode="json")
    raw["future_field"] = {"preserve": True}
    raw["profile"]["future_detail"] = "preserve"
    service.repository._batch({UID.encode(): raw})
    profile = service.get_profile(UID)
    profile.profile.nickname = "changed"
    service.save_profile(UID, profile)
    stored = service.repository.read(UID)
    assert stored["future_field"] == {"preserve": True}
    assert stored["profile"]["future_detail"] == "preserve"
