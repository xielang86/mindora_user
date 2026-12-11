import asyncio
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from config import Config
from language import normalize_language
from analysis_content import _profile_language
from test_profile_storage_contracts import service, sample_profile, UID
from user_profile import UserProfile, Profile, BedtimeAdvice, SleepInsightReport, AnalysisTextReport, ANALYSIS_REPORT_KEYS


@pytest.mark.parametrize("value,expected", [
    ("zh-CN", "zh-Hans"), ("ZH-hant", "zh-Hant"), ("fr", "fr"),
    ("ru", "en"), ("unknown", "en"), ("", "en"), (None, "en"),
])
def test_language_allowlist(value, expected):
    assert normalize_language(value) == expected


def test_restricted_configuration_and_no_secondary_language_fallback(monkeypatch):
    monkeypatch.setattr(Config, "SUPPORTED_LANGUAGES", ["zh-Hans"])
    assert normalize_language("fr") == "en"
    assert normalize_language("zh-CN") == "zh-Hans"
    assert normalize_language("en") == "en"
    assert _profile_language(UserProfile(last_request_language="ru", profile=Profile(language="zh-CN"))) == "en"


def seed(service):
    service.repository._batch({UID.encode(): sample_profile().model_dump(mode="json")})


@pytest.mark.parametrize("source", ["envelope", "personal", "language_only"])
def test_language_change_is_persisted_and_equivalent_alias_is_idempotent(service, source):
    seed(service)
    incoming = UserProfile(profile=Profile(language="zh-CN")) if source == "personal" else UserProfile()
    if source == "language_only":
        incoming = None
    merged = service.update_profile_basic(UID, incoming, language=None if source == "personal" else "zh-Hans")
    assert merged.last_request_language == "zh-Hans"
    assert merged.llm_language_refresh["language"] == "zh-Hans"
    token = merged.llm_language_refresh["token"]
    again = service.update_profile_basic(UID, UserProfile(), language="zh-CN")
    assert again.llm_language_refresh["token"] == token
    assert service.get_profile(UID).llm_language_refresh == again.llm_language_refresh


def test_same_language_no_refresh_and_unsupported_becomes_english(service):
    seed(service)
    assert service.update_profile_basic(UID, UserProfile(), language="en").llm_language_refresh is None
    service.update_profile_basic(UID, UserProfile(), language="zh-Hans")
    p = service.update_profile_basic(UID, UserProfile(), language="xx")
    assert p.last_request_language == "en"
    assert p.llm_language_refresh["language"] == "en"


def mock_generators(service):
    service.calc_sleep_reco = Mock(return_value=[])
    service.calc_standard_sop_reco = Mock(return_value=[])
    def insight(uid, profile, force=False):
        assert force
        return SleepInsightReport(language=_profile_language(profile), generated_at=int(time.time()))
    def reports(uid, profile, force=False):
        assert force
        return {kind: [AnalysisTextReport(request_type=kind, date="2026-11-16", language=_profile_language(profile),
                                         generated_at=int(time.time()))] for kind in ANALYSIS_REPORT_KEYS}
    def advice(uid, profile, force=False):
        assert force
        return BedtimeAdvice(content="new", language=_profile_language(profile), generated_at=int(time.time()))
    service._content = SimpleNamespace(calc_sleep_insight=Mock(side_effect=insight),
                                       calc_analysis_reports=Mock(side_effect=reports),
                                       calc_bedtime_advice=Mock(side_effect=advice))


def test_all_generators_forced_even_with_skip_flags_and_fresh_advice(service, monkeypatch):
    monkeypatch.setattr(Config, "ENABLE_LLM", True)
    monkeypatch.setattr(Config, "ENABLE_SLEEP_RECO", True)
    seed(service)
    mock_generators(service)
    service.update_profile_basic(UID, UserProfile(), language="fr")
    assert service.update_profile_llm(UID, True, True)
    service.calc_sleep_reco.assert_called_once()
    service.calc_standard_sop_reco.assert_called_once()
    assert service.content.calc_sleep_insight.call_args.kwargs["force"] is True
    assert service.content.calc_analysis_reports.call_args.kwargs["force"] is True
    assert service.content.calc_bedtime_advice.call_args.kwargs["force"] is True
    profile = service.get_profile(UID)
    assert profile.sleep_insight.language == "fr"
    assert all(profile.analysis_reports[k][-1].language == "fr" for k in ANALYSIS_REPORT_KEYS)
    assert profile.bedtime_advice.language == "fr"
    assert profile.llm_language_refresh is None


def test_language_switch_during_generation_discards_stale_output(service):
    seed(service)
    mock_generators(service)
    service.update_profile_basic(UID, UserProfile(), language="zh-Hans")
    original = service.content.calc_sleep_insight.side_effect
    def change_language(uid, profile, force=False):
        service.update_profile_basic(UID, UserProfile(), language="fr")
        return original(uid, profile, force)
    service.content.calc_sleep_insight.side_effect = change_language
    assert service.update_profile_llm(UID) is False
    current = service.get_profile(UID)
    assert current.last_request_language == "fr"
    assert current.llm_language_refresh["language"] == "fr"
    assert current.sleep_insight is None


def test_synchronous_entry_refreshes_all(service):
    seed(service)
    mock_generators(service)
    assert service.update_profile(UID, UserProfile(), True, True, language="ja")
    result = service.get_profile(UID)
    assert result.bedtime_advice.language == "ja"
    assert result.revision == sample_profile().revision + 1


def test_language_refresh_bypasses_auto_and_client_skip(monkeypatch):
    from user_server import UserServer
    monkeypatch.setattr(Config, "LLM_ANALYSIS_AUTO_TRIGGER", False)
    calls = []
    async def capture(*args, **kwargs):
        calls.append((args, kwargs))
    server = UserServer.__new__(UserServer)
    server._schedule_llm_update_if_needed = capture
    profile = UserProfile(llm_language_refresh={"language": "ja", "token": "one"})
    asyncio.run(server._maybe_schedule_llm_update(UID, profile, True, True))
    assert calls == [((UID, False, False), {"delay": 0, "force": True})]


def test_force_scheduler_ignores_cooldown_and_queues_running_task(monkeypatch):
    from user_server import UserServer
    monkeypatch.setattr(Config, "ENABLE_LLM", True)
    monkeypatch.setattr(Config, "ENABLE_SLEEP_RECO", True)
    async def run():
        server = UserServer.__new__(UserServer)
        server._llm_tracker_lock = asyncio.Lock()
        server._llm_pending = {}
        server._llm_tasks = set()
        server._llm_update_tracker = {UID: time.monotonic()}
        profile = UserProfile(llm_language_refresh={"language": "ja", "token": "one"})
        async def query(*args):
            return profile
        server._run_query = query
        server.user_serv = SimpleNamespace(get_profile=lambda uid: profile)
        calls = []
        async def worker(*args):
            calls.append(args)
            profile.llm_language_refresh = None
        server._run_llm_update = worker
        # An existing unrelated generation must finish before the queued refresh.
        finish = asyncio.Event()
        pending = asyncio.create_task(finish.wait())
        server._llm_pending[UID] = pending
        await server._schedule_llm_update_if_needed(UID, force=True)
        finish.set()
        await pending
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(calls) == 1
        assert calls[0][-1] is True
    asyncio.run(run())


def test_request_languages_are_normalized():
    from user_profile import ProfileData, AnalysisData, PopupData, SurveyData, SleepPlanSyncData
    for model in (ProfileData, AnalysisData, PopupData, SurveyData, SleepPlanSyncData):
        assert model(language="xx").language == "en"


def test_new_profile_retains_envelope_language(service):
    p = service.update_profile_basic("new-language-user", UserProfile(), language="ja")
    assert p.last_request_language == "ja"


def test_config_removal_rebases_stored_language_once(service, monkeypatch):
    raw = sample_profile().model_dump(mode="json")
    raw["last_request_language"] = "fr"
    service.repository._batch({UID.encode(): raw})
    monkeypatch.setattr(Config, "SUPPORTED_LANGUAGES", ["en"])
    p = service.update_profile_basic(UID, UserProfile())
    assert p.last_request_language == "en"
    token = p.llm_language_refresh["token"]
    again = service.update_profile_basic(UID, UserProfile())
    assert again.llm_language_refresh["token"] == token


def test_internal_refresh_marker_not_returned_in_profile():
    from user_server import UserServer
    from user_profile import ProfileData
    p = sample_profile()
    p.llm_language_refresh = {"language": "ja", "token": "private"}
    assert "llm_language_refresh" not in UserServer._profile_response_body(p, ProfileData())


def test_background_worker_consumes_new_language_generation(monkeypatch):
    from user_server import UserServer
    async def run():
        server = UserServer.__new__(UserServer)
        server._llm_semaphore = asyncio.Semaphore(1)
        p = UserProfile(llm_language_refresh={"language": "ja", "token": "old"})
        server.user_serv = SimpleNamespace(update_profile_llm=lambda *args: None, get_profile=lambda uid: p,
                                           clear_analysis_pending=lambda *args: None)
        async def direct(fn, *args):
            return fn(*args)
        calls = []
        async def work(fn, *args):
            calls.append(args)
            if len(calls) == 1:
                p.llm_language_refresh = {"language": "fr", "token": "new"}
                return False
            p.llm_language_refresh = None
            return True
        server._run_query = server._run_update = direct
        server._run_llm_work = work
        server._analysis_needed = lambda p: (False, None)
        await server._run_llm_update(UID)
        assert len(calls) == 2
        assert all(args[-1] is True for args in calls)
    asyncio.run(run())
