"""user_server.py — Mindora user server 对外 HTTP API 层。

只保留 API 关注点：路由、鉴权（RS256 公钥验签）、请求 handler、远端同步、进程启动。
业务实现已拆分为：
  - profile_service.py     画像存储 / 行为聚合 / 更新编排（UserProfileServ 门面）
  - analysis_content.py    LLM 分析内容生成与检索
  - analysis_builders.py   /analysis 响应骨架（纯函数）
  - engagement_service.py  弹窗 / 问卷 / 陪伴足迹
  - ops_config.py          弹窗问卷运营配置加载
"""
import asyncio,copy,datetime,hashlib,json,logging,os,re,time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Optional
from uuid import uuid4
from dotenv import load_dotenv
import jwt
from pydantic import BaseModel, ValidationError
from aiohttp import ClientSession, web

import analysis_builders
import profile_query_gate
from analysis_content import AnalysisContentService, explore_input_fingerprint, _profile_language, bedtime_advice_data_stale, decide_weekly_sleep_copy
from analysis_fallback import fallback_modules_for
from common.languages import normalize_language
from common.sleep_copy import apply_analysis_copy
from config import Config
from common.jwt_keys import verify_token
from profile_service import UserProfileServ
from sop_ranking import short_play_refresh_due
from profile_repository import PARTS, DEVICE_PARTS
from user_profile import (
  UserProfile, ProfileRequest, ProfileResponse, ProfileData,
  ENGAGEMENT_RESPONSE_KEYS, keep_latest_engagement,
  InvalidOrExpiredTokenResp, InvalidReqFormatResp, BaseResponse,
  AnalysisRequest, AnalysisResponse,
  PopupRequest, SurveyRequest, FootprintRequest,
  bedtime_advice_due,
)
from auth import AuthRequest, AuthData
from ops_config import append_popup, save_survey
from insight_rules_config import save_insight_rules, insight_rules_status
from uid.uuid import get_or_create_uuid
from llm import SleepAnalysisLLM, deep_merge
from llm.reco import configure_llm_trace
import sleep_plan_service
from user_profile import SleepPlanSyncRequest
import logger
import copy

load_dotenv()
run_dir = os.getenv("RUN_DIR") or os.path.dirname(os.path.abspath(__file__))
logger.init_log(f"{run_dir}/user_server_logs")
# JWT 验签改用 RS256 公钥（见 common/jwt_keys.py），不再需要本地保存签名密钥


def get_http_status(resp: BaseResponse):
  status = 200
  if resp.code != 0:
    status = resp.code
  return status


# Schema v6 stores mindora_record in analysis:context. Include it in the
# same snapshot when building preference recommendations.
PREFERENCE_HISTORY_PART = "analysis:context"
RECOMMENDATION_CATEGORIES = ("smart", "preference", "trending")
QUERY_PROFILE_PARTS = {
  "app": frozenset({"profile:details", "profile:avatar"}),
  "device": DEVICE_PARTS | {PREFERENCE_HISTORY_PART},
}
QUERY_PROFILE_VIEW_BY_DEVICE_TYPE = {
  None: "app",  # 当前 iOS 查询尚未发送 device_type
  "ios": "app", "android": "app", "mindora": "device", "pc": "all",
}
APP_PROFILE_FIELDS = frozenset({
  "nickname", "gender", "age", "birthday", "email", "phone", "weight", "height",
  "address_list", "avatar_base64", "avatar_mime_type",
})
DEVICE_PROFILE_FIELDS = frozenset({
  "nickname", "gender", "age", "birthday", "email", "weight", "height",
  "religion", "coacher",
})
DEVICE_TOP_FIELDS = frozenset({
  "revision", "profile", "basic_info", "uid_emb", "long_term_profile",
  "sleep_data", "sleep_analysis", "analysis_reports", "bedtime_advice",
  "sleep_scenarios_reco", "standard_sop_reco", "sleep_health", "sleep_mode",
  "recommendations", "recommendation_status",
})
assert all(parts <= PARTS for parts in QUERY_PROFILE_PARTS.values())


# -------------------- 弹窗主图上传（ops 后台） --------------------
# 运营在发布页可贴 URL 或直接上传图片；上传的文件按内容哈希命名存
# data/popup_images/，经 GET /popup_images/<name> 公开访问（App 按完整 URL 拉取）。
POPUP_IMAGE_MAX_BYTES = 2 * 1024 * 1024  # 弹窗主图约 590×286，2MB 上限足够

# 魔数 → (扩展名, Content-Type)；不信任上传文件名里的扩展名
_POPUP_IMAGE_MAGIC = (
  (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
  (b"\xff\xd8\xff", "jpg", "image/jpeg"),
  (b"RIFF", "webp", "image/webp"),  # 需再确认偏移 8 处为 WEBP
)
_POPUP_IMAGE_NAME_RE = re.compile(r"^[a-f0-9]{16}\.(png|jpg|webp)$")


def _popup_image_dir() -> str:
  d = os.path.join(run_dir, "data", "popup_images")
  os.makedirs(d, exist_ok=True)
  return d


def save_popup_image(data: bytes) -> tuple[Optional[str], Optional[str]]:
  """校验并保存弹窗主图，返回 (公开 URL, 错误信息)。同名内容幂等（哈希命名）。"""
  if not data:
    return None, "空文件"
  if len(data) > POPUP_IMAGE_MAX_BYTES:
    return None, f"图片超过 {POPUP_IMAGE_MAX_BYTES // 1024 // 1024}MB 上限"
  ext = mime = None
  for magic, e, m in _POPUP_IMAGE_MAGIC:
    if data.startswith(magic):
      ext, mime = e, m
      break
  if ext == "webp" and data[8:12] != b"WEBP":
    ext = None
  if ext is None:
    return None, "仅支持 png / jpg / webp 图片"
  name = hashlib.sha1(data).hexdigest()[:16] + "." + ext
  path = os.path.join(_popup_image_dir(), name)
  if not os.path.exists(path):
    with open(path, "wb") as f:
      f.write(data)
  return f"{Config.PUBLIC_API_BASE}/popup_images/{name}", None


class MembershipLookupError(RuntimeError):
  """无法确认会员权益；不得当作免费用户继续同步。"""


def _latest_reports(reports, limit: int):
  """analysis_reports 单类截尾保留最新 limit 份。

  排序键与写入侧 AnalysisContentService._upsert_analysis_report 完全一致
  （end_date or date, generated_at）——写入侧已保证顺序，这里再排一次是为了
  存量数据：盲切 [-N:] 一旦顺序不对就会把旧报告当成最新的返回。
  """
  if not isinstance(reports, list) or len(reports) <= limit:
    return reports
  ordered = sorted(
    reports,
    key=lambda r: (r.get("end_date") or r.get("date") or "", r.get("generated_at") or 0),
  )
  return ordered[-limit:]


class UserServer:
  @staticmethod
  def _request_for_log(req_or_data) -> Any:
    """Return a log-safe copy: jwt_token 打码，behaviors 按条数汇总。"""
    if isinstance(req_or_data, BaseModel):
      data = req_or_data.model_dump(mode="json", exclude_none=True)
    elif isinstance(req_or_data, dict):
      data = copy.deepcopy(req_or_data)
    else:
      return req_or_data

    d = data.get("data")
    if isinstance(d, dict) and d.get("jwt_token"):
      d["jwt_token"] = "***"

    up = ((data.get("data") or {}).get("user_profile") or {})
    if isinstance(up.get("behaviors"), dict):
      up["behaviors"] = {
        k: len(v) if isinstance(v, list) else v for k, v in up["behaviors"].items()
      }
    return data

  @staticmethod
  def _update_summary_for_log(up) -> str:
    """update_profile 请求体的一行结构摘要：只看客户端实际传了哪些键
    （model_fields_set，决定合并语义"键不出现→保持原值"）和数据规模，
    不打原始内容（心率序列、个人资料属隐私）。"""
    if up is None:
      return "user_profile=None"
    parts = [f"keys={sorted(up.model_fields_set)}"]
    behaviors = up.behaviors or {}
    if behaviors:
      parts.append("behaviors={" + ",".join(
        f"{k}:{len(v)}" if isinstance(v, list) else str(k)
        for k, v in behaviors.items()
      ) + "}")
    sd = up.sleep_data or []
    if sd:
      latest = max((int(r.timestamp or 0) for r in sd), default=0)
      parts.append(f"sleep_data={len(sd)}晚 latest_ts={latest}")
    prof = getattr(up, "profile", None)
    if prof is not None:
      parts.append(f"profile_keys={sorted(prof.model_fields_set)}")
    return " ".join(parts)

  def __init__(self):
    self.server_semaphore = asyncio.Semaphore(Config.MaxServerConcurrent)
    self.host = Config.HOST
    self.port = Config.PORT
    self.llm = SleepAnalysisLLM()
    self.user_serv = UserProfileServ(llm=self.llm)
    self._query_executor = ThreadPoolExecutor(
      max_workers=Config.QUERY_EXECUTOR_WORKERS, thread_name_prefix="profile-query",
    )
    self._update_executor = ThreadPoolExecutor(
      max_workers=Config.UPDATE_EXECUTOR_WORKERS, thread_name_prefix="profile-update",
    )
    self._llm_executor = ThreadPoolExecutor(
      max_workers=Config.MAX_LLM_BACKGROUND_TASKS, thread_name_prefix="profile-llm",
    )
    self.app = web.Application()
    self.system_uid = get_or_create_uuid()
    self.debug_uid_set = {"mindora_test_uid1", "mindora_test_uid2", "mindora_test_uid3", "test_debug_user_001"}
    # Per-user LLM background-update rate limiting and task tracking.
    self._llm_tracker_lock = asyncio.Lock()
    self._llm_update_tracker: dict[str, float] = {}
    self._llm_tasks: set[asyncio.Task] = set()
    self._llm_semaphore = asyncio.Semaphore(Config.MAX_LLM_BACKGROUND_TASKS)
    # 醒后自动触发（方案A）：uid -> 防抖中的调度任务 / 上次触发时最新 sleep_data ts。
    # 判定所需的状态（最新报告日期、最新夜晚 ts）都在画像里，重启后可重建；
    # 这两个内存结构只做"别重复烧 LLM"的节流，丢了最多多扫一次。
    self._llm_pending: dict[str, asyncio.Task] = {}
    self._llm_last_attempt: dict[str, int] = {}
    # 活跃表：uid -> 最近一次活跃信号的时间戳（time.time()）。
    # 收窄后的活跃信号只认两类：/analysis 请求（用户在看法分析页）、
    # plays 事件（设备/场景真实使用）。query_profile 等纯打开不算。
    self._activity: dict[str, float] = {}
    # 睡眠计划：uid -> (effective_user_level, fetched_at)，auth_server 查询短缓存
    self._tier_cache: dict[str, tuple[str, float]] = {}
    self.setup_routes()

  def close(self):
    self.user_serv.close()
    for attr in ("_sweeper_task", "_activity_log_task"):
      task = getattr(self, attr, None)
      if task:
        task.cancel()
    # Cancel pending LLM background tasks.
    for task in list(self._llm_tasks):
      task.cancel()
    self._llm_tasks.clear()
    self._query_executor.shutdown(wait=False, cancel_futures=True)
    self._update_executor.shutdown(wait=False, cancel_futures=True)
    self._llm_executor.shutdown(wait=False, cancel_futures=True)

  async def _run_query(self, func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(self._query_executor, partial(func, *args, **kwargs))

  async def _run_update(self, func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(self._update_executor, partial(func, *args, **kwargs))

  async def _run_llm_work(self, func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(self._llm_executor, partial(func, *args, **kwargs))

  async def _query_response(self, response_obj: BaseResponse) -> web.Response:
    """Dump and JSON-encode potentially large query responses off the event loop."""
    body = await self._run_query(
      lambda: json.dumps(
        response_obj.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"),
      ).encode("utf-8")
    )
    return web.Response(
      body=body, status=get_http_status(response_obj), content_type="application/json",
    )

  def setup_routes(self):
    """设置HTTP路由"""
    self.app.router.add_post('/user_profile', self.handle_profile_request_http)
    self.app.router.add_post('/login', self.handle_login_http)
    self.app.router.add_post('/analysis', self.handle_analysis_http)
    self.app.router.add_post('/popup', self.handle_popup_http)
    self.app.router.add_post('/survey', self.handle_survey_http)
    self.app.router.add_post('/companion_footprint', self.handle_footprint_http)
    self.app.router.add_post('/sleep_plan', self.handle_sleep_plan_http)
    # 运营后台接口（管理员校验：JWT + auth_server 查 ops_role）
    self.app.router.add_post('/ops/push', self.handle_ops_push_http)
    self.app.router.add_post('/ops/survey_records', self.handle_ops_survey_records_http)
    self.app.router.add_post('/ops/publish_logs', self.handle_ops_publish_logs_http)
    self.app.router.add_post('/ops/popup_meta', self.handle_ops_popup_meta_http)
    self.app.router.add_post('/ops/save_survey', self.handle_ops_save_survey_http)
    self.app.router.add_post('/ops/save_insight_rules', self.handle_ops_save_insight_rules_http)
    self.app.router.add_post('/ops/insight_rules', self.handle_ops_insight_rules_http)
    self.app.router.add_post('/ops/survey_list', self.handle_ops_survey_list_http)
    self.app.router.add_post('/ops/upload_image', self.handle_ops_upload_image_http)
    self.app.router.add_post('/ops/refresh_user_llm', self.handle_ops_refresh_user_llm_http)
    # 弹窗主图公开访问（文件名是内容哈希，长缓存；路径即 ops/upload_image 返回的 URL）
    self.app.router.add_get('/popup_images/{name}', self.handle_popup_image_http)

  # -------------------- 鉴权 --------------------
  def _check_token(self, jwt_token: str)-> dict | None:
    try:
      payload = verify_token(jwt_token)
    except jwt.ExpiredSignatureError:
      logging.error("login token expired")
      return None
    except jwt.InvalidTokenError:
      logging.error("login token invalid")
      return None


    logging.debug("verified jwt payload uid=%s", payload.get("uid"))
    return payload

  def _parse_for_uid(self, data: Any):
    uid = None
    if data.jwt_token is not None:
      payload = self._check_token(data.jwt_token)
      if payload is None:
        return None
      uid = payload.get("uid")
    elif Config.IS_DEBUG and data.uid is not None and len(data.uid) > 3 and data.uid in self.debug_uid_set:
      uid = data.uid

    return uid

  def _parse_uid_email(self, data: Any) -> tuple[Optional[str], Optional[str]]:
    """解析 (uid, email)；email 来自 JWT payload（问卷记录展示用），debug uid 无 email。"""
    if data.jwt_token is not None:
      payload = self._check_token(data.jwt_token)
      if payload is None:
        return None, None
      return payload.get("uid"), payload.get("email")
    if Config.IS_DEBUG and data.uid is not None and len(data.uid) > 3 and data.uid in self.debug_uid_set:
      return data.uid, None
    return None, None

  # -------------------- 画像响应体（query_profile / update_profile 共用） --------------------
  @staticmethod
  def _profile_response_body(profile, data: ProfileData, apply_defaults: bool = True) -> dict:
    """画像 → 响应 dict：注入 sequence_summaries 并按请求开关裁剪体积大头。

    裁剪口径（仅 query_profile 的 all 视图生效）：
      - sleep_data 限量（0=不携带，缺省 1=只回最近一晚）；顺序与存库/快照一致
        （timestamp 升序，[-1] 是最新一晚），截尾保留最新 N 条
      - engagement_count 限量 footprint_days / inbox_messages / popup_states /
        survey_submissions（各按自己的时间戳截尾保留最新 N 条，缺省 1，0=均不携带）
      - analysis_reports 每类截尾保留最新 N 份（缺省 1，0=不携带）
      - include_behaviors=False 时同时去掉 health_sync_days（健康数据对账状态）
      - include_mindora_record=False 去掉播放历史（behaviors.plays 的服务端聚合态）
      - SOP 标签画像及推荐详情默认不携带，各自 include 开关为 True 时返回

    sequence_summaries（各阶段时长/觉醒统计）是 SleepResult 的计算属性，property 不进
    model_dump，必须手动注入——两个端点都注入，否则客户端拿不到 time_in_bed。

    apply_defaults=False（旧 update_profile 兼容逻辑）：只认客户端显式携带的开关，其余字段
    全量返回。update_profile 的响应是客户端的本地快照基准（个人资料同步约定 §2/§3），
    默认裁剪会让老客户端把没回来的 sleep_data / behaviors 当成「服务端没有」而抹掉本地历史。
    """
    from sleep_session_builder import resolve_sleep_onset, resolve_sleep_onset_efficiency
    profile_dict = profile.model_dump()
    profile_dict.pop("playback_state", None)
    if isinstance(profile_dict.get("mindora_record"), dict):
      profile_dict["mindora_record"] = {cmd: [row[:2] for row in rows] for cmd, rows in profile_dict["mindora_record"].items()}
    profile_dict.pop("weekly_sleep_copy", None)
    if profile_dict.get("bedtime_advice"):
      profile_dict["bedtime_advice"].pop("llm_used", None)
    profile_dict.pop("health_sync_field_versions", None)
    profile_dict.pop("health_sync_timezone", None)

    def _switch(name):
      """apply_defaults=False 时，客户端没显式传的开关一律按「不裁剪」处理。"""
      if apply_defaults or name in data.model_fields_set:
        return getattr(data, name)
      return None

    count = _switch("sleep_data_count")
    if count is not None and count <= 0:
      profile_dict.pop("sleep_data", None)
    else:
      # 落盘不变式是按 timestamp 升序（save_profile 收口），这里仍按时间戳再排一次：
      # 上线前写入的存量行没有这条保证，盲切 [-N:] 会把中间那晚当成最新一晚返回。
      records = sorted(profile.sleep_data, key=lambda r: r.timestamp)
      if count is not None and len(records) > count:
        records = records[-count:]
      profile_dict["sleep_data"] = [
        {**r.model_dump(), "onset": resolve_sleep_onset(r),
         "soe": r.soe, "sequence_summaries": r.sequence_summaries}
        for r in records
      ]
      if _switch("include_sleep_status") is False:
        for record in profile_dict["sleep_data"]:
          record.pop("sleep_status", None)

    # 运营/陪伴四件套：画像里只是副本，完整数据走 /footprint、/popup、/survey，
    # 所以这里缺省只回最新 1 条。各自按自己的时间戳排序后截尾。
    engagement = _switch("engagement_count")
    if engagement is not None:
      for key in ENGAGEMENT_RESPONSE_KEYS:
        profile_dict[key] = keep_latest_engagement(key, profile_dict.get(key), engagement)
        if profile_dict[key] is None:
          profile_dict.pop(key)

    report_count = _switch("analysis_report_count")
    if report_count is not None:
      if report_count <= 0:
        profile_dict.pop("analysis_reports", None)
      else:
        reports = profile_dict.get("analysis_reports")
        if isinstance(reports, dict):
          profile_dict["analysis_reports"] = {
            k: _latest_reports(v, report_count) for k, v in reports.items()
          }

    if _switch("include_behaviors") is False:
      profile_dict.pop("behaviors", None)
      profile_dict.pop("health_sync_days", None)
    # mindora_record 是 behaviors.plays 的服务端聚合态（设备端不展示，回传也不被采信）
    if _switch("include_mindora_record") is False:
      profile_dict.pop("mindora_record", None)
    for key in ("sop_tag_profile", "sop_recommendation_details"):
      if _switch(f"include_{key}") is False:
        profile_dict.pop(key, None)
    return profile_dict

  # -------------------- /user_profile --------------------
  def handle_query_profile(self, request: ProfileRequest) -> BaseResponse:
    logging.debug("handle query_profile request=%s", self._request_for_log(request))
    """查询用户画像（从LevelDB按需读取）"""
    if request.data is None:
      logging.error("query request without any data")
      return InvalidOrExpiredTokenResp()

    uid = self._parse_for_uid(request.data)
    logging.debug("query_profile uid=%s", uid)

    if uid is None:
      return InvalidOrExpiredTokenResp()

    # uid 时段黑名单（profile_query_gate）：所有画像查询视图共用原查询门禁；
    # 时段外直接 403；update_profile / query_revision 不受影响。
    if not profile_query_gate.is_query_allowed(uid):
      logging.warning("query_profile denied by time gate uid=%s", uid)
      return ProfileResponse(
        code=403, msg="query_profile is not allowed for this uid at this time",
        request_type=request.request_type, data=None,
      )

    view = QUERY_PROFILE_VIEW_BY_DEVICE_TYPE.get(request.data.device_type)
    if view is None:
      return ProfileResponse(
        code=400, msg="unsupported device_type for query_profile",
        request_type=request.request_type, data=None,
      )
    parts = QUERY_PROFILE_PARTS.get(view)
    if view == "app" and request.data.reco_category == "preference":
      parts = parts | {PREFERENCE_HISTORY_PART}
    profile = self.user_serv.get_profile(uid, parts) if parts is not None else self.user_serv.get_profile(uid)
    if profile:
      from sleep_score_cache import score_cache_ready
      if profile.sleep_data and not score_cache_ready(profile):
        if self.user_serv.refresh_score_cache_for_uid(uid):
          profile = self.user_serv.get_profile(uid, parts) if parts is not None else self.user_serv.get_profile(uid)
      logging.debug("profile found uid=%s", uid)
      if view == "app":
        details = profile.profile.model_dump() if profile.profile is not None else None
        profile_dict = {"revision": profile.revision, "profile": (
          {field: value for field, value in details.items() if field in APP_PROFILE_FIELDS}
          if details is not None else None
        )}
      else:
        options = request.data if view == "all" else request.data.model_copy(update={
          "sleep_data_count": 1, "analysis_report_count": 1, "engagement_count": 0,
          "include_behaviors": False, "include_mindora_record": False,
          "include_sop_tag_profile": False, "include_sop_recommendation_details": False,
        })
        profile_dict = self._profile_response_body(profile, options)
        if view == "device":
          profile_dict = {field: value for field, value in profile_dict.items()
                          if field in DEVICE_TOP_FIELDS}
          if isinstance(profile_dict.get("profile"), dict):
            profile_dict["profile"] = {
              field: value for field, value in profile_dict["profile"].items()
              if field in DEVICE_PROFILE_FIELDS
            }
          if isinstance(profile_dict.get("analysis_reports"), dict):
            profile_dict["analysis_reports"] = {
              "analysis_sleep_day": profile_dict["analysis_reports"].get("analysis_sleep_day", [])
            }
      selected_category = request.data.reco_category
      categories = RECOMMENDATION_CATEGORIES if view == "device" else ()
      if not categories and selected_category != "smart":
        categories = (selected_category,)
      if categories:
        from recommendation_service import RecommendationService
        from llm.reco import _build_sop_reco_scenario

        if not hasattr(self, "_recommendation_service"):
          self._recommendation_service = RecommendationService()
        groups, statuses = {}, {}
        for category in categories:
          result = self._recommendation_service.query(
            profile, category=category, limit=request.data.reco_limit,
          )
          groups[category] = [
            row.get("scenario") or _build_sop_reco_scenario(row["cmd"]).model_dump(mode="json")
            for row in result["items"]
          ]
          statuses[category] = result["status"]
        if view == "device":
          profile_dict["recommendations"] = groups
          profile_dict["recommendation_status"] = statuses
        if selected_category != "smart":
          profile_dict["standard_sop_reco"] = groups[selected_category]
          profile_dict["sleep_scenarios_reco"] = groups[selected_category]
          profile_dict["reco_category"] = selected_category
          profile_dict["reco_status"] = statuses[selected_category]
      for field in ("standard_sop_reco", "sleep_scenarios_reco"):
        if field in profile_dict:
          profile_dict[field] = (profile_dict[field] or [])[:request.data.reco_limit]
      return ProfileResponse(code=0, msg="succ", request_type=request.request_type, data={"user_profile": profile_dict})
    else:
      logging.warning("uid=%s query not found request=%s", uid, self._request_for_log(request))
      return ProfileResponse(code=0, msg=f"User with uid '{uid}' not found", request_type=request.request_type, data=None)

    # incr update the behaviors by time, and update long term weight
  def handle_query_revision(self, request: ProfileRequest) -> BaseResponse:
    """轻量变更探测：只返回画像当前 revision（几十字节）。

    设备端两级刷新：60s 探测本接口，revision 与本地基线一致则不动作，变了才全量
    query_profile + LWW 合并；300s 强制全量兜底。设备自己推云成功后以 update_profile
    响应里的新 revision 为基线（回显过滤）。未知用户返回 revision=0。
    """
    if request.data is None:
      return InvalidOrExpiredTokenResp()
    uid = self._parse_for_uid(request.data)
    if uid is None:
      return InvalidOrExpiredTokenResp()
    return ProfileResponse(
      code=0, msg="success", request_type=request.request_type,
      data={"revision": self.user_serv.get_revision(uid)},
    )

  def handle_query_health_sync_state(self, request: ProfileRequest) -> BaseResponse:
    """健康数据对账（健康数据同步接口_0814.md §8.4）：返回窗口内已有数据的天+口径版本。"""
    if request.data is None:
      return InvalidOrExpiredTokenResp()
    uid = self._parse_for_uid(request.data)
    if uid is None:
      return InvalidOrExpiredTokenResp()

    d = request.data
    try:
      start = datetime.date.fromisoformat(d.start_date or "")
      end = datetime.date.fromisoformat(d.end_date or "")
    except ValueError:
      return ProfileResponse(
        code=400, msg="start_date/end_date required (yyyy-MM-dd)",
        request_type=request.request_type, data=None,
      )
    if start > end:
      return ProfileResponse(
        code=400, msg="start_date must not be after end_date",
        request_type=request.request_type, data=None,
      )

    days = self.user_serv.query_health_sync_days(uid, d.start_date, d.end_date, d.timezone)
    if days is None:
      return ProfileResponse(
        code=0, msg=f"User with uid '{uid}' not found",
        request_type=request.request_type, data={"days": []},
      )
    return ProfileResponse(
      code=0, msg="success", request_type=request.request_type, data={"days": days},
    )

  async def handle_update_profile(self, request: ProfileRequest) -> BaseResponse:
    """写入用户行为（仅更新单个用户数据）"""
    if request.data is None:
      logging.error("update request without any data")
      return InvalidOrExpiredTokenResp()

    uid = self._parse_for_uid(request.data)
    logging.info(
      "update_profile request uid=%s skip_reco=%s skip_analysis=%s hs_ver=%s tz=%s lang=%s | %s",
      uid,
      request.data.skip_sleep_scenarios_reco_update,
      request.data.skip_sleep_analysis_update,
      request.data.health_schema_version,
      request.data.timezone,
      request.data.language,
      self._update_summary_for_log(request.data.user_profile),
    )

    if uid is None:
      return InvalidOrExpiredTokenResp()

    async with self.server_semaphore:
      merged = await self._run_update(
        self.user_serv.update_profile_basic,
        uid,
        request.data.user_profile,
        request.data.health_schema_version,
        request.data.timezone,
        request.data.language,
      )
    if merged is None:
      return ProfileResponse(code=500, msg=f"update profile failed", request_type=request.request_type, data=None)

    # 本批含 plays（场景/设备真实使用）→ 记活跃信号
    up = request.data.user_profile
    if up is not None and (up.behaviors or {}).get("plays"):
      self._mark_activity(uid)

    needed, newest_ts = self._analysis_needed(merged)
    if needed and newest_ts is not None:
      due_at = int(time.time()) + Config.LLM_ANALYSIS_DEBOUNCE_SECONDS
      await self._run_update(self.user_serv.mark_analysis_pending, uid, newest_ts, due_at)

    # Persist the recovery job before creating an in-memory task, so a very
    # fast task cannot finish and clear the job before it has been recorded.
    await self._maybe_schedule_llm_update(
      uid,
      merged,
      request.data.skip_sleep_scenarios_reco_update,
      request.data.skip_sleep_analysis_update,
    )

    return ProfileResponse(
      code=0,
      msg=f"update profile for '{uid}' succ",
      request_type=request.request_type,
      data={"accepted": True, "revision": merged.revision},
    )

  # -------------------- 活跃门（醒后预生成的成本闸门） --------------------
  def _mark_activity(self, uid: str) -> None:
    """记录一次活跃信号（/analysis 请求或 plays 批次）。"""
    if uid:
      self._activity[uid] = time.time()

  def _is_active(self, uid: str, profile) -> bool:
    """活跃门：窗口（LLM_ANALYSIS_ACTIVITY_WINDOW_SECONDS）内有活跃信号。

    两个来源（只认这两类，query_profile 等纯打开不算）：
      - 内存活跃表：/analysis 请求、含 plays 的 update 批次（实时，重启丢失）
      - 持久化兜底：画像 behaviors.plays 的最新事件时间戳（重启后仍正确）
    """
    now = time.time()
    window = Config.LLM_ANALYSIS_ACTIVITY_WINDOW_SECONDS
    if now - self._activity.get(uid, 0) < window:
      return True
    plays = ((profile.behaviors or {}).get("plays")) if profile else None
    if plays:
      try:
        latest = max(int(p[0]) for p in plays if p)
        return now - latest < window
      except (TypeError, ValueError, IndexError):
        return False
    return False

  @staticmethod
  def _newest_sleep_ts(profile) -> Optional[int]:
    """画像中最新一晚 sleep_data 的时间戳（醒来的那一刻）；无数据返回 None。"""
    if not profile or not profile.sleep_data:
      return None
    return max((int(r.timestamp or 0) for r in profile.sleep_data), default=0) or None

  def _analysis_needed(self, profile) -> tuple[bool, Optional[int]]:
    """每日触发门：最新一夜（按画像最近时区归日）是否还没有对应的日级分析报告。

    返回 (是否需要, 最新夜晚 ts)。状态全部来自持久化画像，重启后判定不变：
      - 有夜晚但从未生成过日报告 → 需要
      - 最新夜晚日期 > 最新日报告日期 → 需要（醒来了新的一天）
      - 同日的零数据兜底与实际夜晚指纹不同 → 需要
      - 同日规则报告或润色报告的事实指纹仍匹配 → 不需要
    """
    newest_ts = self._newest_sleep_ts(profile)
    if newest_ts is None:
      return False, None
    tz = UserProfileServ._resolve_tz(getattr(profile, "last_request_timezone", None), warn=False)
    newest_night = datetime.datetime.fromtimestamp(newest_ts, tz).date().isoformat()
    day_reports = (profile.analysis_reports or {}).get("analysis_sleep_day") or []
    latest_report = max(
      (r for r in day_reports if r.date),
      key=lambda r: (r.date, r.generated_at or 0),
      default=None,
    )
    if latest_report is None:
      return True, newest_ts
    if newest_night > latest_report.date:
      return True, newest_ts
    if latest_report.input_fingerprint != explore_input_fingerprint(profile, latest_report.language):
      return True, newest_ts
    return False, newest_ts

  @staticmethod
  def _language_refresh_needed(profile: UserProfile, language: str) -> bool:
    if profile.sleep_insight is None or profile.sleep_insight.language != language:
      return True
    if profile.bedtime_advice is None or profile.bedtime_advice.language != language:
      return True
    reports = profile.analysis_reports or {}
    return any(
      not any(
        report.language == language and (report.start_date, report.end_date, report.date) == (start, end, date)
        for report in reports.get(request_type, [])
      )
      for request_type, start, end, date, _ in AnalysisContentService._analysis_specs(
        profile.last_request_timezone, profile,
      )
    )

  async def _maybe_schedule_llm_update(
    self,
    uid: str,
    profile,
    skip_reco: Optional[bool],
    skip_analysis: Optional[bool],
  ) -> None:
    """三态开关 + 醒后自动触发的决策层。

    skip_* 语义：True=客户端要求跳过；False=客户端要求立即强制（跳过防抖）；
    None=服务端自动。有未分析的新夜晚且活跃门通过时预生成分析；
    当前推荐有新的重复短播时，也可独立刷新推荐。自动任务带防抖。
    """
    auto_needed, newest_ts = False, None
    if Config.LLM_ANALYSIS_AUTO_TRIGGER:
      auto_needed, newest_ts = self._analysis_needed(profile)
      if auto_needed and self._llm_last_attempt.get(uid) == newest_ts:
        # 已经为这一夜尝试过一次（可能失败了）：同夜的零散包不再触发，
        # 交给每小时兜底扫描重试，避免 LLM 故障时被碎片化上传反复点燃
        auto_needed = False
      if auto_needed and not self._is_active(uid, profile):
        logging.info("skip auto llm for uid=%s: inactive (no /analysis or plays in window)", uid)
        auto_needed = False

    # 睡前建议独立按七天检查；即使本次没有新的睡眠夜晚，也可单独调度。
    llm = getattr(self, "llm", None)
    run_advice = bool(profile is not None and llm is not None and (
      bedtime_advice_due(profile, language=_profile_language(profile))
      or bedtime_advice_data_stale(profile, int(time.time()))
      or (llm.enabled and decide_weekly_sleep_copy(profile, int(time.time())) is not None)
    ))
    language_changed = getattr(profile, "_account_language_changed", False)
    feedback_due = (skip_reco is None and Config.ENABLE_SLEEP_RECO
                    and (short_play_refresh_due(profile, int(time.time())) or (
                        bool(profile and any(rows and rows[-1][0] > (profile.sop_recommendation_details or {}).get("generated_at", 0) for rows in profile.mindora_record.values()))
                        and time.time() - (profile.sop_recommendation_details or {}).get("generated_at", 0) >= 21600)))
    run_reco = skip_reco is False or (skip_reco is None and (auto_needed or feedback_due))
    run_analysis = language_changed or skip_analysis is False or (auto_needed and skip_analysis is not True)
    if not (run_reco or run_analysis or run_advice):
      return

    forced = language_changed or skip_reco is False or skip_analysis is False
    delay = 0 if forced or (run_advice and not auto_needed and not feedback_due) else Config.LLM_ANALYSIS_DEBOUNCE_SECONDS
    if auto_needed and newest_ts is not None:
      self._llm_last_attempt[uid] = newest_ts
    options = {}
    if run_advice and not run_reco and (not run_analysis or not Config.ENABLE_LLM):
      options["advice_only"] = True
    if language_changed:
      options["bypass_cooldown"] = True
    await self._schedule_llm_update_if_needed(uid, not run_reco, not run_analysis, delay=delay, **options)

  async def _schedule_llm_update_if_needed(
    self,
    uid: str,
    skip_sleep_scenarios_reco_update: bool = False,
    skip_sleep_analysis_update: bool = False,
    delay: float = 0,
    *,
    advice_only: bool = False,
    bypass_cooldown: bool = False,
  ) -> None:
    """Schedule a background LLM update for uid unless one ran recently or is pending."""
    skip_sleep_scenarios_reco_update = (
      skip_sleep_scenarios_reco_update or not Config.ENABLE_SLEEP_RECO
    )
    skip_sleep_analysis_update = skip_sleep_analysis_update or not Config.ENABLE_LLM
    if skip_sleep_scenarios_reco_update and skip_sleep_analysis_update and not advice_only:
      return
    async with self._llm_tracker_lock:
      pending = self._llm_pending.get(uid)
      if pending is not None and not pending.done():
        # 防抖窗口内已有任务：它运行时才读最新画像，后续零散包自动并入
        return
      now = time.monotonic()
      last = self._llm_update_tracker.get(uid)
      if not bypass_cooldown and last is not None and now - last < Config.LLM_UPDATE_COOLDOWN_SECONDS:
        logging.info("skip background llm update for uid=%s (last %.1fs ago)", uid, now - last)
        return
      self._llm_update_tracker[uid] = now

      task = asyncio.create_task(
        self._run_llm_update(uid, skip_sleep_scenarios_reco_update, skip_sleep_analysis_update, delay)
      )
      self._llm_pending[uid] = task
      self._llm_tasks.add(task)
      task.add_done_callback(self._llm_tasks.discard)

  async def _run_llm_update(
    self,
    uid: str,
    skip_sleep_scenarios_reco_update: bool = False,
    skip_sleep_analysis_update: bool = False,
    delay: float = 0,
  ) -> None:
    """Run LLM work in a background task."""
    logging.info(
      "start background llm update for uid=%s (skip_reco=%s skip_analysis=%s delay=%.0fs)",
      uid, skip_sleep_scenarios_reco_update, skip_sleep_analysis_update, delay,
    )
    try:
      if delay > 0:
        await asyncio.sleep(delay)  # 防抖：等醒后的零散健康数据/修正包落地
      async with self._llm_semaphore:
        updated = await self._run_llm_work(
          self.user_serv.update_profile_llm,
          uid,
          skip_sleep_scenarios_reco_update,
          skip_sleep_analysis_update,
        )
      if not updated:
        logging.warning("background llm update did not persist uid=%s", uid)
        return
      profile = await self._run_query(self.user_serv.get_profile, uid)
      needed, newest_ts = self._analysis_needed(profile)
      if not needed:
        await self._run_update(self.user_serv.clear_analysis_pending, uid, newest_ts)
      logging.info("background llm update done for uid=%s", uid)
    except asyncio.CancelledError:
      logging.info("background llm update cancelled for uid=%s", uid)
      raise
    except Exception as e:
      logging.error("background llm update failed for uid=%s: %s", uid, e)

  async def handle_profile_request_http(self, request: web.Request) -> web.Response:
    try:
      data = await request.json()
      req = ProfileRequest.model_validate(data)
      # logging.info("request %s", self._request_for_log(req))

      if req.request_type == "query_profile":
        response_obj = await self._run_query(self.handle_query_profile, req)
        return await self._query_response(response_obj)

      elif req.request_type == "update_profile":
        response_obj = await self.handle_update_profile(req)
        return web.json_response(response_obj.model_dump(), status=get_http_status(response_obj))

      elif req.request_type == "query_revision":
        response_obj = await self._run_query(self.handle_query_revision, req)
        return await self._query_response(response_obj)

      elif req.request_type == "query_health_sync_state":
        response_obj = await self._run_query(self.handle_query_health_sync_state, req)
        return await self._query_response(response_obj)

      # client_request.md：/user_profile 只承载 query_profile / update_profile /
      # query_revision / query_health_sync_state，分析类请求统一走 /analysis，洞察报告由 analysis_explore 出口
      else:
        return web.json_response(InvalidReqFormatResp().model_dump(), status=400)

    except ValidationError as e:
        logging.error(f"Validation error: {e}")
        return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
        logging.exception("Unexpected error: %s", e)
        return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  # -------------------- /login --------------------
  def handle_login(self, request: AuthRequest) -> BaseResponse:
    if request.data is None or request.data.jwt_token is None:
      return InvalidReqFormatResp()

    payload = self._check_token(request.data.jwt_token)
    if payload is None:
      return InvalidOrExpiredTokenResp()

    uid = payload.get("uid")
    return BaseResponse(code=0, msg="user ativated successufully")

  async def handle_login_http(self, request: web.Request) -> web.Response:
    try:
      data = await request.json()
      request = AuthRequest.model_validate(data)
      response_obj = self.handle_login(request)
    except (json.JSONDecodeError, TypeError, KeyError, ValidationError) as e:
      logging.error(f"login error: {e}")
      response_obj = InvalidReqFormatResp()

    logging.info(f"login resp: {response_obj}")
    return web.json_response(status=get_http_status(response_obj), data=response_obj.model_dump())

  # -------------------- /analysis --------------------
  async def handle_analysis_http(self, request: web.Request) -> web.Response:
    client_request_id = request.headers.get("X-Client-Request-ID", "-")

    def _respond(response_obj: BaseResponse, status: int | None = None) -> web.Response:
      http_status = status if status is not None else get_http_status(response_obj)
      logging.debug(
        "analysis response: client_request_id=%s status=%s code=%s request_type=%s",
        client_request_id, http_status, response_obj.code,
        getattr(response_obj, "request_type", None),
      )
      return web.json_response(response_obj.model_dump(), status=http_status)

    logging.debug("analysis request received: client_request_id=%s", client_request_id)
    try:
      body = await request.json()
      req = AnalysisRequest.model_validate(body)
      requested_language = (req.data.language or "").strip() if "language" in req.data.model_fields_set else ""
      display_language = normalize_language(requested_language) if requested_language else None
      uid = self._parse_for_uid(req.data)
      if uid is None:
        return _respond(InvalidOrExpiredTokenResp(), status=401)
      if isinstance(uid, BaseResponse):
        return _respond(uid, status=uid.code)

      # 用户在看法分析页 = 活跃信号（收窄后只认 /analysis 和 plays）
      self._mark_activity(uid)

      # One snapshot supplies the analysis inputs. Unrelated avatar, operational
      # data and recommendation outputs are not read from split storage.
      profile = await self._run_query(
        self.user_serv.get_profile_and_note_request_meta,
        uid, req.data.timezone, display_language, request_type=req.request_type,
      )
      req.data.language = display_language or _profile_language(profile)

      # 零睡眠记录用户：读路径即时补齐兜底建议（模板，无 LLM 成本），
      # 首次请求就能见到内容；有真实数据后由后台 LLM 更新自然替换（兜底 llm_used=False）
      if profile is not None and not profile.sleep_data:
        profile = await self._run_update(
          self.user_serv.ensure_fallback_content_for_uid, uid,
        )

      response_data = await self._run_query(self._build_analysis_data, req, profile)

      # 读路径懒触发：有未分析的新夜晚 → 立即后台生成（本次先回骨架，
      # 文案下次刷新自然出现）。兜住活跃门漏判/预生成未覆盖的活跃用户。
      needed, newest_ts = self._analysis_needed(profile)
      if needed and newest_ts is not None:
        self._llm_last_attempt[uid] = newest_ts
        await self._run_update(
          self.user_serv.mark_analysis_pending, uid, newest_ts, int(time.time()),
        )
        await self._schedule_llm_update_if_needed(uid, delay=0)
      elif profile is not None and getattr(self, "llm", None) and (
        bedtime_advice_data_stale(profile, int(time.time()))
        or (self.llm.enabled and decide_weekly_sleep_copy(profile, int(time.time())) is not None)
      ):
        await self._schedule_llm_update_if_needed(uid, True, True, advice_only=True)

      # LLM 文案全部来自 update_profile 时异步生成、按日/周/月序列存储的报告，
      # 请求时纯查库，不再同步调用 LLM；未命中则只回数值骨架（文案为空/默认）
      report = UserProfileServ._find_analysis_report(
        profile, req.request_type, req.data.date, req.data.start_date, req.data.end_date,
      )
      if report is not None and (report.language or "en") != (req.data.language or "en"):
        # 一次展示请求可以换语言，库存报告仍按账号偏好生成。
        logging.info(
          "skip report merge: language mismatch report=%s req=%s rt=%s uid=%s",
          report.language, req.data.language, req.request_type, uid,
        )
        report = None
      if req.request_type not in {"analysis_explore", "analysis_sleep_week", "analysis_sleep_month"}:
        # Explore/周/月已在 builder 按实际窗口合并白名单文案，避免旧窗口文案或数值覆盖。
        # 只合并客户端请求的模块，保持 modules 分字段查询语义不被库存报告击穿
        modules = report.modules if report else {}
        if report is None and profile is not None and not profile.sleep_data:
          modules = fallback_modules_for(req.request_type, profile, req.data.language)
        updates = analysis_builders.report_text_updates(req.request_type, modules)
        if req.data.modules:
          updates = {k: v for k, v in updates.items() if k in req.data.modules}
        deep_merge(response_data, updates)

      # Stored prose can still say "昨晚" after an old night is selected.
      # Apply the same date wording after report merge as on the builder path.
      if req.request_type in {"analysis_overview", "analysis_sleep_day", "analysis_explore"}:
        analysis_builders.qualify_day_level_text(
          response_data, req.request_type, profile,
          analysis_builders._req_tzinfo(req.data, profile), req.data.language,
        )

      weekly_text = (response_data.get("sleep_trends") or {}).get("description") if req.request_type == "analysis_sleep_week" else None
      has_weekly_copy = bool(profile and weekly_text and any(
        item.summary == weekly_text for item in profile.weekly_sleep_copy
      ))
      if profile is not None and (report is None or not report.llm_used) and not has_weekly_copy:
        apply_analysis_copy(uid, profile, req.request_type, req.data.language, response_data, now=int(time.time()))

      resp = AnalysisResponse(code=0, msg="success", request_type=req.request_type, data=response_data)
      return _respond(resp)

    except ValidationError as e:
      logging.error("analysis validation error: client_request_id=%s error=%s", client_request_id, e)
      return _respond(InvalidReqFormatResp(), status=400)
    except Exception as e:
      logging.error("analysis error: client_request_id=%s error=%s", client_request_id, e)
      return _respond(BaseResponse(code=500, msg="Internal server error"), status=500)

  # ---- /analysis 骨架组装：委托给 analysis_builders（纯函数） ----
  def get_overall_score(self, profile: Optional[UserProfile]) -> Optional[float]:
    return analysis_builders.get_overall_score(profile)

  def _filter_modules(self, data: dict, modules: list) -> dict:
    return analysis_builders.filter_modules(data, modules)

  def _build_analysis_data(self, req: AnalysisRequest, profile: Optional[UserProfile]) -> dict:
    d = req.data
    rt = req.request_type
    if rt == "analysis_overview":
      return self._build_overview(d, profile)
    elif rt == "analysis_sleep_day":
      return self._build_sleep_day(d, profile)
    elif rt == "analysis_sleep_week":
      return self._build_sleep_week(d, profile)
    elif rt == "analysis_sleep_month":
      return self._build_sleep_month(d, profile)
    elif rt == "analysis_explore":
      return self._build_explore(d, profile)
    raise ValueError(f"Unknown request_type: {rt}")

  def _build_overview(self, d, profile: Optional[UserProfile]) -> dict:
    return analysis_builders.build_overview(d, profile)

  def _build_sleep_day(self, d, profile: Optional[UserProfile]) -> dict:
    return analysis_builders.build_sleep_day(d, profile)

  def _build_sleep_week(self, d, profile: Optional[UserProfile]) -> dict:
    return analysis_builders.build_sleep_week(d, profile)

  def _build_sleep_month(self, d, profile: Optional[UserProfile]) -> dict:
    return analysis_builders.build_sleep_month(d, profile)

  def _build_explore(self, d, profile: Optional[UserProfile]) -> dict:
    return analysis_builders.build_explore(d, profile)

  # -------------------- /popup（tanchuang_suvey.md） --------------------
  async def handle_popup_http(self, request: web.Request) -> web.Response:
    try:
      body = await request.json()
      req = PopupRequest.model_validate(body)
      uid = self._parse_for_uid(req.data)
      if uid is None:
        return web.json_response(InvalidOrExpiredTokenResp().model_dump(), status=401)

      if req.request_type == "query_popups":
        # scope=history（popup_survey.md 2.1 历史消息恢复）：不做定向/频控/优先级，
        # 不带 next_query_after（非轮询，客户端仅登录后调一次）
        if req.data.scope == "history":
          messages = await self._run_query(
            self.user_serv.query_message_history, uid, req.data.language, req.data.popup_ids,
          )
          resp = BaseResponse(code=0, msg="ok")
          return web.json_response({**resp.model_dump(), "data": {"popups": messages}})

        result = await self._run_update(
          self.user_serv.query_popups, uid, req.data.language, req.data.placement,
        )
        # next_query_after 未配置时不下发该字段，客户端用默认 300s
        data = {"popups": result["popups"]}
        if result.get("next_query_after") is not None:
          data["next_query_after"] = result["next_query_after"]
        resp = BaseResponse(code=0, msg="ok")
        return web.json_response({**resp.model_dump(), "data": data})

      # report_popup
      event_at = req.data.event_at or req.timestamp
      ok = await self._run_update(
        self.user_serv.report_popup_event, uid, req.data.popup_id, req.data.event, event_at,
      )
      if not ok:
        return web.json_response(BaseResponse(code=400, msg="unknown popup_id").model_dump(), status=400)
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": {}})

    except ValidationError as e:
      logging.error(f"popup validation error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("popup error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  # -------------------- /survey（tanchuang_suvey.md） --------------------
  async def handle_survey_http(self, request: web.Request) -> web.Response:
    try:
      body = await request.json()
      req = SurveyRequest.model_validate(body)
      uid, email = self._parse_uid_email(req.data)
      if uid is None:
        return web.json_response(InvalidOrExpiredTokenResp().model_dump(), status=401)

      if req.request_type == "query_survey":
        survey = await self._run_query(
          self.user_serv.get_survey, req.data.survey_id, req.data.language,
        )
        if survey is None:
          return web.json_response(BaseResponse(code=404, msg="survey not found").model_dump(), status=404)
        resp = BaseResponse(code=0, msg="ok")
        return web.json_response({**resp.model_dump(), "data": survey})

      # submit_survey（email 存入全量记录，供运营后台展示）
      data, code = await self._run_update(self.user_serv.submit_survey, uid, req.data, email)
      if data is None:
        msg = "survey not found" if code == 404 else "invalid survey answers"
        return web.json_response(BaseResponse(code=code, msg=msg).model_dump(), status=code)
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": data})

    except ValidationError as e:
      logging.error(f"survey validation error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("survey error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  # -------------------- /companion_footprint（peibanzuji.md） --------------------
  async def handle_footprint_http(self, request: web.Request) -> web.Response:
    try:
      body = await request.json()
      req = FootprintRequest.model_validate(body)
      uid = self._parse_for_uid(req.data)
      if uid is None:
        return web.json_response(InvalidOrExpiredTokenResp().model_dump(), status=401)

      if req.request_type == "upload_footprint":
        accepted = await self._run_update(self.user_serv.merge_footprint_days, uid, req.data.days)
        resp = BaseResponse(code=0, msg="ok")
        return web.json_response({**resp.model_dump(), "data": {"accepted_days": accepted}})

      # query_footprint
      data = await self._run_query(
        self.user_serv.query_footprint,
        uid, req.data.scope, req.data.year, req.data.month, req.data.timezone,
      )
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": data})

    except ValidationError as e:
      logging.error(f"footprint validation error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("footprint error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  # -------------------- /sleep_plan（睡眠计划同步接口.md） --------------------
  async def _get_effective_level(self, uid: str, jwt_token: Optional[str]) -> str:
    """睡眠计划使用的权限等级；关闭校验时直接放行 premium，不改变账号权益。"""
    if not Config.SLEEP_PLAN_CHECK_MEMBERSHIP:
      return "premium"

    now = time.time()
    cached = self._tier_cache.get(uid)
    if cached and now - cached[1] < Config.SLEEP_PLAN_TIER_CACHE_SECONDS:
      return cached[0]

    level = "free"
    if jwt_token:
      try:
        req = AuthRequest(
          request_type="query_user_rights",
          timestamp=int(now),
          version="1.0",
          data=AuthData(jwt_token=jwt_token),
        )
        async with ClientSession() as session:
          async with session.post(
            f"{Config.AUTH_SERVER_URL}/auth",
            json=req.model_dump(mode="json"),
            timeout=3,
          ) as resp:
            if resp.status != 200:
              raise MembershipLookupError(f"auth HTTP status={resp.status}")
            body = await resp.json()
        if not isinstance(body, dict) or body.get("code") != 0:
          raise MembershipLookupError("auth returned unsuccessful business response")
        data = body.get("data")
        level = data.get("effective_user_level") if isinstance(data, dict) else None
        if not isinstance(level, str) or level not in sleep_plan_service.PLAN_QUOTA_BY_LEVEL:
          raise MembershipLookupError("auth returned missing or invalid effective_user_level")
      except Exception as e:
        # 不记录响应体或请求 token；错误不能缓存成 free，否则会误拒绝会员计划。
        detail = str(e) if isinstance(e, MembershipLookupError) else type(e).__name__
        logging.error("query_user_rights failed for uid=%s: %s", uid, detail)
        raise MembershipLookupError("Membership verification unavailable") from e
    elif Config.IS_DEBUG and uid in self.debug_uid_set:
      level = "premium"  # 测试 uid 放行全额度

    self._tier_cache[uid] = (level, now)
    return level

  async def handle_sleep_plan_http(self, request: web.Request) -> web.Response:
    """睡眠计划同步：sync_plans（上报变更+拉全量）/ query_plans（仅拉全量）。

    服务端是唯一事实源：合并/额度/唯一开启/完成判定都在 sleep_plan_service；
    客户端乐观更新后以本响应整体覆盖本地。
    """
    client_request_id = request.headers.get("X-Client-Request-ID", "-")
    raw_request_type = "-"
    request_id = uuid4().hex[:12]
    started_at = time.monotonic()
    uid = None
    request_type = "unknown"
    status = 500
    logging.info("sleep_plan received: request_id=%s client_request_id=%s", request_id, client_request_id)
    try:
      body = await request.json()
      if isinstance(body, dict):
        raw_request_type = body.get("request_type", "-")
      raw_data = body.get("data") if isinstance(body, dict) else None
      raw_plans = raw_data.get("plans") if isinstance(raw_data, dict) else None
      logging.info(
        "sleep_plan request received: request_id=%s client_request_id=%s request_type=%s plans=%s",
        request_id, client_request_id,
        raw_request_type,
        len(raw_plans) if isinstance(raw_plans, list) else "-",
      )
      req = SleepPlanSyncRequest.model_validate(body)
      request_type = req.request_type
      d = req.data
      if request_type == "query_presets":
        # The catalog requires a user JWT even in debug mode. A supplied UID
        # alone must not grant access.
        uid = self._parse_for_uid(d) if d.jwt_token else None
        if not isinstance(uid, str) or not uid.strip():
          status = 401
          return web.json_response(InvalidOrExpiredTokenResp().model_dump(), status=status)
        data = await self._run_query(sleep_plan_service.query_presets, d.language)
        status = 200
        return web.json_response({"code": 0, "msg": "ok", "data": data})
      uid = self._parse_for_uid(d)
      # 白名单式摘要，不写 JWT、完整计划内容或自定义名称。
      summary = {
        "request_type": request_type, "uid": uid, "device_id": d.device_id,
        "timezone": d.timezone, "language": d.language, "last_sync_at": d.last_sync_at,
        "membership_check": Config.SLEEP_PLAN_CHECK_MEMBERSHIP,
        "plan_count": len(d.plans),
        "plans": [{"plan_id": p.plan_id, "kind": p.kind, "status": p.status,
                   "deleted": p.deleted, "updated_at": p.updated_at} for p in d.plans],
      }
      logging.info("sleep_plan request: request_id=%s client_request_id=%s %s",
                   request_id, client_request_id, json.dumps(summary, ensure_ascii=False))
      if uid is None:
        status = 401
        logging.warning(
          "sleep_plan response: request_id=%s client_request_id=%s request_type=%s status=401 reason=invalid_token",
          request_id, client_request_id, request_type,
        )
        return web.json_response(InvalidOrExpiredTokenResp().model_dump(), status=status)

      incoming = d.plans if req.request_type == "sync_plans" else []
      effective_level = await self._get_effective_level(uid, d.jwt_token)

      def _do_sync() -> sleep_plan_service.SyncResult:
        with self.user_serv.uid_lock(uid):
          profile = self.user_serv.get_profile(uid, {"plans:state", "analysis:context", "sleep:records"})
          stored = list(profile.sleep_plans) if profile else []
          result = sleep_plan_service.sync_plans(
            stored, incoming,
            effective_level=effective_level,
            tz_name=d.timezone,
          )
          # 环境信息随同步请求刷新（触发时刻按最近一次同步的时区换算，§6⑥；
          # 客户端该字段必填，非默认值，可以直接覆盖）
          meta_changed = False
          if profile is not None:
            meta_changed = self.user_serv._note_request_meta(profile, d.timezone, d.language, fill_only=False)
          if result.changed or meta_changed:
            if profile is None:
              profile = self.user_serv.get_or_create_parts(uid, {"plans:state", "analysis:context", "sleep:records"})
              self.user_serv._note_request_meta(profile, d.timezone, d.language, fill_only=False)
            profile.sleep_plans = result.plans
            profile.sleep_plans_synced_at = int(time.time())
            if result.changed:
              from sleep_score_cache import refresh_score_cache
              refresh_score_cache(profile)
            self.user_serv.save_profile(uid, profile)
          return result

      result = await self._run_update(_do_sync)

      visible = result.visible_plans
      data = {
        "server_time": int(time.time()),
        "membership_tier": sleep_plan_service.client_tier(effective_level),
        "quota": {"used": len(visible), "limit": sleep_plan_service.plan_quota(effective_level)},
        "plans": [p.model_dump(mode="json") for p in visible],
        "rejected": result.rejected,
      }
      logging.info("sleep_plan result: request_id=%s client_request_id=%s %s", request_id, client_request_id, json.dumps({
        "request_type": request_type, "uid": uid,
        "membership_check": Config.SLEEP_PLAN_CHECK_MEMBERSHIP,
        "membership_tier": data["membership_tier"], "quota": data["quota"],
        "plan_ids": [p.plan_id for p in visible], "changed": result.changed,
        "rejected": result.rejected,
      }, ensure_ascii=False))
      resp = BaseResponse(code=0, msg="ok")
      status = 200
      return web.json_response({**resp.model_dump(), "data": data})

    except MembershipLookupError:
      status = 503
      logging.warning("sleep_plan membership unavailable: request_id=%s uid=%s", request_id, uid)
      # 不返回 plans=[]/tier_not_allowed：客户端应保留本地计划和待同步队列。
      logging.warning(
        "sleep_plan response: request_id=%s client_request_id=%s request_type=%s status=503 reason=membership_unavailable",
        request_id, client_request_id, request_type,
      )
      return web.json_response(
        BaseResponse(code=503, msg="Membership verification unavailable; retry later").model_dump(),
        status=503,
      )
    except (ValidationError, json.JSONDecodeError) as e:
      status = 400
      errors = e.errors(include_input=False, include_context=False, include_url=False) if isinstance(e, ValidationError) else "invalid JSON"
      logging.warning(
        "sleep_plan invalid request: request_id=%s client_request_id=%s request_type=%s errors=%s",
        request_id, client_request_id, raw_request_type, errors,
      )
      return web.json_response(InvalidReqFormatResp().model_dump(), status=status)
    except Exception:
      logging.exception(
        "sleep_plan error: request_id=%s client_request_id=%s request_type=%s uid=%s",
        request_id, client_request_id, raw_request_type, uid,
      )
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)
    finally:
      logging.info(
        "sleep_plan finished: request_id=%s client_request_id=%s request_type=%s uid=%s status=%s elapsed_ms=%.1f",
        request_id, client_request_id, raw_request_type, uid, status, (time.monotonic() - started_at) * 1000,
      )

  # -------------------- 运营后台接口（/ops/*） --------------------
  # 调用方：ops_admin_server.py。鉴权两步：本地验 JWT → auth_server 查 ops_role，
  # 仅 admin/super 放行（0号管理员 super 由数据库直设，授权走 auth_server grant_ops_role）。

  async def _check_ops_admin(self, jwt_token: str) -> Optional[str]:
    """校验调用者是运营管理员（ops_role=admin/super），返回 uid；否则 None。"""
    if not jwt_token:
      return None
    payload = self._check_token(jwt_token)
    if payload is None:
      return None
    uid = payload.get("uid")
    if not uid:
      return None

    try:
      req = AuthRequest(
        request_type="query_ops_role",
        timestamp=int(time.time()),
        version="1.0",
        data=AuthData(jwt_token=jwt_token),
      )
      async with ClientSession() as session:
        async with session.post(
          f"{Config.AUTH_SERVER_URL}/auth",
          json=req.model_dump(mode="json"),
          timeout=3,
        ) as resp:
          body = await resp.json()
    except Exception as e:
      logging.error("ops role check failed (auth_server unreachable?): %s", e)
      return None

    role = ((body or {}).get("data") or {}).get("ops_role")
    if role in ("admin", "super"):
      return uid
    logging.warning("ops api rejected: uid=%s ops_role=%s", uid, role)
    return None

  async def _run_forced_llm_refresh(self, uid: str) -> bool:
    async with self._llm_semaphore:
      return await self._run_llm_work(self.user_serv.update_profile_llm, uid, False, False, True)

  async def handle_ops_refresh_user_llm_http(self, request: web.Request) -> web.Response:
    """Admin-only, one-shot refresh of recommendations and all stored LLM prose."""
    try:
      body = await request.json()
      admin_uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if admin_uid is None:
        return web.json_response({"code": 403, "msg": "not an ops admin"}, status=403)
      uid = body.get("uid")
      if not isinstance(uid, str) or not uid.strip() or len(uid) > 128 or uid != uid.strip():
        return web.json_response({"code": 400, "msg": "invalid uid"}, status=400)
      if not self.llm.enabled:
        return web.json_response({"code": 503, "msg": "LLM is disabled"}, status=503)
      profile = await self._run_query(self.user_serv.get_profile, uid)
      if profile is None:
        return web.json_response({"code": 404, "msg": "profile not found"}, status=404)

      async with self._llm_tracker_lock:
        pending = self._llm_pending.get(uid)
        if pending is not None and not pending.done():
          return web.json_response({"code": 409, "msg": "LLM update already running"}, status=409)
        task = asyncio.create_task(self._run_forced_llm_refresh(uid))
        self._llm_pending[uid] = task
        self._llm_tasks.add(task)
        def cleanup(done):
          self._llm_tasks.discard(done)
          if self._llm_pending.get(uid) is done:
            self._llm_pending.pop(uid, None)
          self._llm_update_tracker[uid] = time.monotonic()
        task.add_done_callback(cleanup)

      logging.info("ops LLM refresh requested by uid=%s for uid=%s", admin_uid, uid)
      updated = await asyncio.shield(task)
      if not updated:
        return web.json_response({"code": 500, "msg": "LLM refresh did not persist"}, status=500)
      profile = await self._run_query(self.user_serv.get_profile, uid)
      reports = profile.analysis_reports or {}
      return web.json_response({"code": 0, "msg": "refresh completed; inspect result timestamps for partial LLM failures", "data": {
        "uid": uid,
        "language": _profile_language(profile),
        "bedtime_advice": profile.bedtime_advice.model_dump(mode="json") if profile.bedtime_advice else None,
        "sleep_insight": {"language": profile.sleep_insight.language, "generated_at": profile.sleep_insight.generated_at, "llm_used": profile.sleep_insight.llm_used} if profile.sleep_insight else None,
        "analysis_reports": {key: [{"language": r.language, "generated_at": r.generated_at, "llm_used": r.llm_used} for r in items[-1:]] for key, items in reports.items()},
        "sleep_scenarios_reco_count": len(profile.sleep_scenarios_reco or []),
        "standard_sop_reco_count": len(profile.standard_sop_reco or []),
      }})
    except (json.JSONDecodeError, TypeError):
      return web.json_response({"code": 400, "msg": "invalid request"}, status=400)
    except Exception:
      logging.exception("ops LLM refresh failed")
      return web.json_response({"code": 500, "msg": "Internal server error"}, status=500)

  async def handle_ops_push_http(self, request: web.Request) -> web.Response:
    """接收运营后台发布的弹窗消息：校验管理员 → 校验消息 → 追加进运营配置（热加载生效，等 App 拉取）。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      popup = body.get("popup")
      ok, msg = append_popup(popup)
      if not ok:
        return web.json_response(BaseResponse(code=400, msg=msg).model_dump(), status=400)

      # 发布审计日志（append-only，ops 后台"发布记录"页可查）
      payload = self._check_token(body.get("jwt_token") or "") or {}
      self.user_serv.record_publish(popup, uid, payload.get("email") or "")

      logging.info("ops push published by uid=%s popup_id=%s", uid, popup.get("popup_id"))
      resp = BaseResponse(code=0, msg=msg)
      return web.json_response({**resp.model_dump(), "data": {"popup_id": popup.get("popup_id")}})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops push format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops push error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_survey_records_http(self, request: web.Request) -> web.Response:
    """全量问卷提交记录（_meta:survey:*），运营后台表格展示；可按 survey_id 过滤。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      records = await self._run_query(self.user_serv.list_survey_records, body.get("survey_id"))
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": {"records": records, "total": len(records)}})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops survey_records format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops survey_records error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_publish_logs_http(self, request: web.Request) -> web.Response:
    """消息发布审计日志（_meta:publish:*），运营后台"发布记录"页；按发布时间倒序。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      limit = body.get("limit") or 200
      records = await self._run_query(self.user_serv.list_publish_records, limit)
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": {"records": records, "total": len(records)}})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops publish_logs format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops publish_logs error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_popup_meta_http(self, request: web.Request) -> web.Response:
    """运营发布表单的辅助数据：现有 survey_ids（问卷选择器）+ popup_ids（ID 查重/建议）。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      from ops_config import _load_ops_config
      popups, surveys, _nqa = await self._run_query(_load_ops_config)
      data = {
        "survey_ids": sorted(surveys.keys()),
        "popup_ids": sorted(p.get("popup_id") for p in popups if p.get("popup_id")),
        # 完整问卷内容：发布页「预览」按钮按 survey_id 本地渲染题目流程
        "surveys": surveys,
      }
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": data})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops popup_meta format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops popup_meta error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_survey_list_http(self, request: web.Request) -> web.Response:
    """全部问卷定义（含 created_at / i18n 内容），运营后台问卷列表页；按创建时间倒序。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      from ops_config import _load_ops_config
      _popups, surveys, _nqa = await self._run_query(_load_ops_config)
      items = [
        {"survey_id": sid, "created_at": (s or {}).get("created_at"), "i18n": (s or {}).get("i18n") or {}}
        for sid, s in surveys.items()
      ]
      # 创建时间倒序；老配置缺 created_at 的排最后
      items.sort(key=lambda s: s["created_at"] or 0, reverse=True)
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": {"surveys": items, "total": len(items)}})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops survey_list format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops survey_list error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_save_survey_http(self, request: web.Request) -> web.Response:
    """运营保存新问卷（写入运营配置 surveys 字典）；仅 ops admin。

    结构与 query_survey 响应 data 同构的内容按语言收进 i18n（tanchuang_suvey.md 5.），
    校验（survey_id 查重、题目/选项/奖励字段）在 ops_config.save_survey 内完成。
    """
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      survey = body.get("survey")
      if not isinstance(survey, dict):
        return web.json_response(BaseResponse(code=400, msg="survey 必须是 JSON object").model_dump(), status=400)
      ok, msg = await self._run_update(save_survey, survey)
      if not ok:
        return web.json_response(BaseResponse(code=400, msg=msg).model_dump(), status=400)
      resp = BaseResponse(code=0, msg=msg)
      return web.json_response(resp.model_dump())
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops save_survey format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops save_survey error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_save_insight_rules_http(self, request: web.Request) -> web.Response:
    """运营上传洞察规则阈值配置（覆盖 data/insight_rules.json，热加载生效）；仅 ops admin。

    传入的 rules 按 key 深度合并在内置默认值之上后整体写回——运营只需提交要改的
    阈值子集；合并结果即生效值，文件自包含。阈值口径见
    Mindora_App睡眠数据展示与分析对照规范_v3.md §4 与 config.INSIGHT_RULES_DEFAULT。
    """
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)
      rules = body.get("rules")
      if not isinstance(rules, dict):
        return web.json_response(BaseResponse(code=400, msg="rules 必须是 JSON object").model_dump(), status=400)
      ok, msg = await self._run_update(save_insight_rules, rules)
      if not ok:
        return web.json_response(BaseResponse(code=400, msg=msg).model_dump(), status=400)
      logging.info("ops insight rules saved by uid=%s keys=%s", uid, sorted(rules.keys()))
      resp = BaseResponse(code=0, msg=msg)
      return web.json_response(resp.model_dump())
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops save_insight_rules format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops save_insight_rules error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_insight_rules_http(self, request: web.Request) -> web.Response:
    """洞察规则阈值当前生效配置快照；仅 ops admin（运营后台"洞察阈值"页加载用）。"""
    try:
      body = await request.json()
      uid = await self._check_ops_admin(body.get("jwt_token") or "")
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)
      status_data = await self._run_query(insight_rules_status)
      resp = BaseResponse(code=0, msg="succ")
      return web.json_response({**resp.model_dump(), "data": status_data})
    except (json.JSONDecodeError, TypeError) as e:
      logging.error(f"ops insight_rules format error: {e}")
      return web.json_response(InvalidReqFormatResp().model_dump(), status=400)
    except Exception as e:
      logging.exception("ops insight_rules error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_ops_upload_image_http(self, request: web.Request) -> web.Response:
    """运营上传弹窗主图（multipart，字段名 image），返回公开 URL；仅 ops admin。"""
    try:
      form = await request.post()
      # multipart 里 jwt_token 作为普通表单字段携带；也兼容 header 传法
      token = form.get("jwt_token") or request.headers.get("X-Ops-Token") or ""
      uid = await self._check_ops_admin(token)
      if uid is None:
        return web.json_response(BaseResponse(code=403, msg="not an ops admin").model_dump(), status=403)

      field = form.get("image")
      if field is None or not getattr(field, "filename", None):
        return web.json_response(BaseResponse(code=400, msg="缺少图片文件（字段 image）").model_dump(), status=400)
      data = field.file.read()
      url, err = await self._run_update(save_popup_image, data)
      if err:
        return web.json_response(BaseResponse(code=400, msg=err).model_dump(), status=400)
      resp = BaseResponse(code=0, msg="ok")
      return web.json_response({**resp.model_dump(), "data": {"url": url}})
    except Exception as e:
      logging.exception("ops upload_image error: %s", e)
      return web.json_response(BaseResponse(code=500, msg="Internal server error").model_dump(), status=500)

  async def handle_popup_image_http(self, request: web.Request) -> web.Response:
    """弹窗主图公开访问：/popup_images/<hash>.<ext>，内容寻址 → 长缓存。"""
    name = request.match_info.get("name") or ""
    if not _POPUP_IMAGE_NAME_RE.match(name):
      return web.Response(status=404, text="not found")
    path = os.path.join(_popup_image_dir(), name)
    if not os.path.isfile(path):
      return web.Response(status=404, text="not found")
    mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[name.rsplit(".", 1)[1]]
    return web.Response(
      body=await self._run_query(lambda: open(path, "rb").read()),
      content_type=mime,
      headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )

  # -------------------- 启动 --------------------
  def _startup_self_check(self) -> None:
    """启动自检：关键运行资源缺失时打 ERROR（不阻断启动），让部署遗漏在启动日志即可见。

    覆盖：
      - 运营配置 popup_survey_config.json（缺失 → /popup 恒空、/survey 恒 404，
        故障特征见 ops_config._load_ops_config 的缓存兜底）
      - 睡眠推荐资源（knowledge_base / topology / reco_candidates，缺失 → 推荐退化为兜底）
      - LLM 可用性（ARK_API_KEY 未配 → 分析文案用默认模板）
    """
    from ops_config import ops_config_status

    st = ops_config_status()
    if not st["exists"]:
      logging.error(
        "[self-check] ops config MISSING: %s — /popup 将恒返回空、/survey 将恒 404。"
        "部署 data/popup_survey_config.json 即可恢复（mtime 热加载，无需重启）",
        st["path"],
      )
    else:
      logging.info(
        "[self-check] ops config OK: %s (popups=%d surveys=%d next_query_after=%s)",
        st["path"], st["popups"], st["surveys"], st["next_query_after"],
      )
      if st["dangling_survey_refs"]:
        logging.error(
          "[self-check] ops config 弹窗引用了不存在的问卷（用户点击后 query_survey 必 404）: %s",
          st["dangling_survey_refs"],
        )

    from llm import reco as llm_reco
    for res in (llm_reco._KNOWLEDGE_BASE_PATH, llm_reco._TOPOLOGY_PATH, llm_reco._SOP_CANDIDATES_PATH):
      if not os.path.exists(res):
        logging.error("[self-check] reco resource MISSING: %s — 睡眠推荐将退化为兜底策略", res)

    if not self.llm.enabled:
      logging.warning("[self-check] LLM disabled (ARK_API_KEY / KIMI_API_KEY 均未配置) — 分析/洞察文案使用默认模板")

  async def _analysis_sweeper(self):
    """Consume persisted pending jobs; never scan every user profile."""
    while True:
      await asyncio.sleep(Config.LLM_ANALYSIS_QUEUE_POLL_SECONDS)
      try:
        if not Config.ENABLE_LLM or not self.llm or not self.llm.enabled:
          continue
        jobs = await self._run_query(
          self.user_serv.list_due_analysis_pending,
          int(time.time()), Config.LLM_ANALYSIS_PENDING_BATCH,
        )
        for job in jobs:
          uid = job.get("uid")
          job_ts = int(job.get("sleep_timestamp") or 0)
          if not uid:
            continue
          language = job.get("language")
          if not language and not Config.LLM_ANALYSIS_AUTO_TRIGGER:
            continue
          profile = await self._run_query(self.user_serv.get_profile, uid)
          if language:
            if profile is None or _profile_language(profile) != language or not self._language_refresh_needed(profile, language):
              await self._run_update(
                self.user_serv.clear_analysis_pending, uid, job_ts, language, job.get("profile_revision"),
              )
            else:
              await self._schedule_llm_update_if_needed(uid, True, False, delay=0)
            continue
          needed, newest_ts = self._analysis_needed(profile)
          if not needed:
            await self._run_update(self.user_serv.clear_analysis_pending, uid, job_ts)
            continue
          if newest_ts != job_ts:
            await self._run_update(
              self.user_serv.mark_analysis_pending, uid, newest_ts, int(time.time()),
            )
            continue
          if self._is_active(uid, profile):
            logging.info("analysis pending queue: catch up uid=%s", uid)
            self._llm_last_attempt[uid] = newest_ts
            await self._schedule_llm_update_if_needed(uid, False, False, delay=0)
      except asyncio.CancelledError:
        raise
      except Exception as e:
        logging.error("analysis sweeper error: %s", e)

  async def _activity_logger(self):
    """每 5 分钟打印内存活跃表总数；顺手清掉窗口外的过期条目防膨胀。"""
    while True:
      await asyncio.sleep(300)
      try:
        now = time.time()
        window = Config.LLM_ANALYSIS_ACTIVITY_WINDOW_SECONDS
        stale = [uid for uid, ts in self._activity.items() if now - ts >= window]
        for uid in stale:
          del self._activity[uid]
        logging.info(
          "activity table: total=%d (window=%ds, pruned=%d)",
          len(self._activity), window, len(stale),
        )
      except asyncio.CancelledError:
        raise
      except Exception as e:
        logging.error("activity logger error: %s", e)

  async def start_http(self):
    """启动HTTP服务器"""
    configure_llm_trace(f"{run_dir}/user_server_logs")
    access_log = logging.getLogger("aiohttp.access") if Config.USER_SERVER_ACCESS_LOG_ENABLED else None
    runner = web.AppRunner(self.app, access_log=access_log)
    await runner.setup()
    site = web.TCPSite(runner, self.host, self.port)
    await site.start()
    logging.info(
      "UserServer (LevelDB) started on http://%s:%s access_log=%s",
      self.host, self.port, "enabled" if access_log is not None else "disabled",
    )
    self._startup_self_check()
    self._sweeper_task = asyncio.create_task(self._analysis_sweeper())
    self._activity_log_task = asyncio.create_task(self._activity_logger())
    # 保持服务运行
    await asyncio.Event().wait()


if __name__ == "__main__":
  server = UserServer()
  try:
    asyncio.run(server.start_http())
  except KeyboardInterrupt:
    logging.warning("Shutting down UserServer.")
    server.close()  # 关闭LevelDB连接
