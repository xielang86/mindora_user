"""Shared fixtures for mindora_user tests."""
import sys, os, pytest

# Ensure mindora_user package root is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
# tests/ 自身也可被导入：测试间共享的夹具模块（如 popup_config_fixture）
sys.path.insert(0, os.path.dirname(__file__))


def pytest_configure(config):
    """Override asyncio mode to 'auto' so async fixtures work without
    extra decorators."""
    config.option.asyncio_mode = "auto"


@pytest.fixture
def profile_http_server(tmp_path, monkeypatch):
    """Real handlers and profile storage without external services."""
    from types import SimpleNamespace
    from aiohttp import web
    import profile_service
    from config import Config
    from user_server import UserServer

    monkeypatch.setattr(profile_service, "run_dir", str(tmp_path))
    monkeypatch.setattr(Config, "USER_PROFILE_STORAGE_MODE", "txt_json")
    monkeypatch.setattr(Config, "IS_DEBUG", True)
    monkeypatch.setattr(Config, "ENABLE_LLM", False)
    monkeypatch.setattr(Config, "ENABLE_SLEEP_RECO", False)

    server = UserServer.__new__(UserServer)
    server.llm = SimpleNamespace(enabled=False)
    server.user_serv = profile_service.UserProfileServ(llm=server.llm)
    server.debug_uid_set = {"test_uid", "mindora_test_uid1"}
    server._query_executor = server._update_executor = None
    server._activity = {}
    server._llm_last_attempt = {}
    server.app = web.Application()
    server.app.router.add_post("/analysis", server.handle_analysis_http)
    server.app.router.add_post("/sleep_plan", server.handle_sleep_plan_http)
    yield server
    server.user_serv.close()
