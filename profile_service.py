"""profile_service.py — 用户画像的存储、行为聚合与更新编排。

从 user_server.py 拆出（原 UserProfileServ 的职责A/B + 更新路径）：
  - 存储 CRUD（leveldb / txt_json 双模式，带锁）
  - behaviors 合并、mindora_record 聚合、场景统计
  - update_profile / update_profile_basic / update_profile_llm 三条更新路径

LLM 内容生成（analysis_content）与 engagement（弹窗/问卷/足迹）已拆为独立服务，
这里以门面委托保留原有 UserProfileServ 的方法签名，调用方零改动。
"""
import datetime
import json
import logging
import os
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Optional, List
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from llm import RecommendationEngine
try:
  import plyvel
except ImportError:
  plyvel = None

from analysis_content import AnalysisContentService, _profile_language, bedtime_advice_data_stale, decide_weekly_sleep_copy
from analysis_score import SCORE_VERSION, daily_score
from sleep_score_cache import refresh_score_cache, score_cache_ready, cached_daily_score
from common import util
from common.languages import normalize_language, stored_account_language
from common.sleep_copy import WEEKLY_HISTORY_LIMIT
from config import Config
from engagement_service import EngagementService
from profile_repository import ProfileRepository, PARTS, ANALYSIS_PARTS, ANALYSIS_PARTS_BY_TYPE
from llm import SleepAnalysisLLM
from user_profile import (
  UserProfile, SleepScenario, Profile, short_scene_id,
  ENGAGEMENT_RESPONSE_KEYS, keep_latest_engagement, active_sleep_plan,
  bedtime_advice_due,
)
from sop_tag_profile import rebuild_sop_tag_profile, sop_play_events
from playback_service import build_preference_snapshot, recommendation_refresh_due, records_fingerprint

run_dir = os.getenv("RUN_DIR") or os.path.dirname(os.path.abspath(__file__))


# all bloking sync api
class UserProfileServ:
  REVISION_KEY_PREFIX = "_meta:revision:"
  ANALYSIS_PENDING_KEY_PREFIX = "_meta:analysis_pending:"
  MAX_BEHAVIOR_LEN = 100
  # sleep_data 保留条数：与分析报告日级保留一致（日级 30）
  MAX_SLEEP_DATA_LEN = 30

  # 头像 base64 上限：画像每次 query/update 都会整体回吐，无上限的头像会让
  # 每轮轮询都背上几百 KB。超限不静默截断（截断后 base64 解不出图），
  # 保留原头像并告警，其余个人资料字段照常合并。
  MAX_AVATAR_BASE64_LEN = 256 * 1024

  # uid 向量维度上限：客户端直供、此前无任何校验（>16 就整体覆盖）。
  # 超限不截断——截半的向量做相似度是错的，宁可保留旧值并告警。
  MAX_UID_EMB_LEN = 128

  # 运营/陪伴四件套（弹窗状态/站内消息/问卷提交/陪伴足迹）单用户条数上限。
  # 四者此前只增不删：足迹一天一条，另外三个随运营发布/问卷次数线性增长。
  # 完整数据各有专用端点（/footprint、/popup、/survey），画像里只是副本。
  MAX_ENGAGEMENT_LEN = 500

  # 单条 SleepResult 内嵌序列上限（客户端直供、逐条无上限，30 条记录能把画像撑爆）。
  # 实测一晚 5~30 段，合成行最多受 HEALTH_V2_BEHAVIOR_CAP 约束；取宽松上限只挡异常。
  # 截断保留「开头」而不是结尾：入睡时长/卧床起点在序列头部，丢尾部只影响醒来段。
  MAX_SLEEP_RECORD_LIST_LEN = {
    "sleep_status": 2000,
    "night_events": 2000,
    "in_bed_intervals": 200,
    "self_rating_tags": 50,
    "scene_preference": 100,
  }

  MIN_SOP_USE_SECONDS = 5 * 60
  # Same conservative pre-sleep interval used by the analysis sleep-onset link.
  SOP_SLEEP_LEAD_SECONDS = 2 * 3600

  # ── 健康数据口径版本（健康数据同步接口_0814.md §8）─────────────────────
  # md §3 字段表全集（v2 现役口径）：一晚只有几~几十个点（已裁剪到睡眠跨度），
  # 上限对齐 md 客户端单切片上限 5000（约覆盖 100 晚），否则对账窗口稍长就被截断
  # 失真——deep/rem/light 一晚 5~30 段，100 上限连 30 天首同步窗口都装不下，
  # 截断后 §8.4 对账会谎报"这些天没数据"（天从 behaviors 现算）导致客户端无限重传，
  # 服务端合成 SleepResult 也会丢阶段。v1 废弃 key（heart_rate 等）与 plays/clicks
  # 等交互行为沿用 MAX_BEHAVIOR_LEN。
  # sleep_stage_light 是 v1/v2 共用但语义不同的字段；只在该字段首次迁移时
  # 清理 v1 样本，后续 v2 分片必须增量合并。
  HEALTH_V2_BEHAVIOR_KEYS = {
    "sleep_heart_rate_min", "sleep_heart_rate_max",
    "sleep_heart_rate_variability_sdnn", "sleep_respiratory_rate",
    "resting_heart_rate", "sleeping_wrist_temperature", "sleep_body_temperature",
    "sleep_stage_deep", "sleep_stage_rem", "sleep_stage_light",
    "sleep_stage_unspecified", "sleep_stage_awake", "sleep_in_bed",
  }
  HEALTH_V2_BEHAVIOR_CAP = 5000
  # v1→v2 被改名或改语义的 key：v2 批次覆盖某天时，清除这些 key 当天的旧样本，
  # 使该天"现存数据"收敛为单一版本（md §8.4 同天多版本取最低的语义才能闭环）。
  HEALTH_V1_DEPRECATED_KEYS = {
    "heart_rate", "heart_rate_variability_sdnn", "respiratory_rate",
    "body_temperature", "sleep_stage_light",
  }
  # 参与自然日登记/对账的健康指标 key（v1+v2；plays/clicks 等交互行为不算健康数据）。
  HEALTH_BEHAVIOR_KEYS = HEALTH_V2_BEHAVIOR_KEYS | HEALTH_V1_DEPRECATED_KEYS

  # -------------------- 门面：委托给拆分后的子服务 --------------------
  _INSIGHT_MODULE_KEYS = AnalysisContentService._INSIGHT_MODULE_KEYS
  _analysis_specs = staticmethod(AnalysisContentService._analysis_specs)
  _upsert_analysis_report = staticmethod(AnalysisContentService._upsert_analysis_report)
  _find_analysis_report = staticmethod(AnalysisContentService._find_analysis_report)
  _visible_insight_dict = staticmethod(AnalysisContentService._visible_insight_dict)

  @property
  def content(self) -> AnalysisContentService:
    """LLM 分析内容服务（惰性创建；llm 通过回调实时读取，兼容测试替换 self.llm）。"""
    if "_content" not in self.__dict__:
      self.__dict__["_content"] = AnalysisContentService(lambda: getattr(self, "llm", None))
    return self.__dict__["_content"]

  @property
  def engagement(self) -> EngagementService:
    """弹窗/问卷/足迹服务（惰性创建，兼容 __new__ 构造的测试实例）。"""
    if "_engagement" not in self.__dict__:
      self.__dict__["_engagement"] = EngagementService(self)
    return self.__dict__["_engagement"]

  def calc_sleep_insight(self, uid: str, profile: UserProfile):
    return self.content.calc_sleep_insight(uid, profile)

  def calc_analysis_reports(self, uid: str, profile: UserProfile, language: Optional[str] = None):
    return self.content.calc_analysis_reports(uid, profile, language)

  def query_popups(self, uid: str, language: str, placement: str = "home") -> dict:
    return self.engagement.query_popups(uid, language, placement)

  def query_message_history(self, uid: str, language: str, popup_ids) -> list:
    return self.engagement.query_message_history(uid, language, popup_ids)

  def report_popup_event(self, uid: str, popup_id: str, event: str, event_at: int) -> bool:
    return self.engagement.report_popup_event(uid, popup_id, event, event_at)

  def get_survey(self, survey_id: str, language: str):
    return self.engagement.get_survey(survey_id, language)

  def submit_survey(self, uid: str, data, email=None):
    return self.engagement.submit_survey(uid, data, email=email)

  def list_survey_records(self, survey_id=None) -> list:
    return self.engagement.list_survey_records(survey_id)

  def record_publish(self, popup: dict, operator_uid: str, operator_email: str = "") -> dict:
    return self.engagement.record_publish(popup, operator_uid, operator_email)

  def list_publish_records(self, limit: int = 200) -> list:
    return self.engagement.list_publish_records(limit)

  def merge_footprint_days(self, uid: str, days: list) -> int:
    return self.engagement.merge_footprint_days(uid, days)

  def query_footprint(self, uid: str, scope: str, year: int, month, timezone: str) -> dict:
    return self.engagement.query_footprint(uid, scope, year, month, timezone)

  # -------------------- 存储与初始化 --------------------
  def __init__(self, llm: Optional[SleepAnalysisLLM] = None):
    # self.lock only protects global KV / txt-json storage. Per-user mutations
    # use bounded striped locks so unrelated users do not serialize.
    self.lock = threading.RLock()
    stripes = max(16, Config.PROFILE_UID_LOCK_STRIPES)
    self._uid_locks = [threading.RLock() for _ in range(stripes)]
    self.storage_mode = (Config.USER_PROFILE_STORAGE_MODE or "leveldb").strip().lower()
    self.db = None
    self.json_path = Path(run_dir) / Config.USER_PROFILE_JSON_PATH
    self.text_profiles: dict[str, Any] = {}
    self.llm = llm or SleepAnalysisLLM()

    if self.storage_mode == "leveldb":
      if plyvel is None:
        raise ImportError("plyvel is required when USER_PROFILE_STORAGE_MODE=leveldb")
      # 初始化LevelDB（若路径不存在则自动创建）
      self.db = plyvel.DB(f"{run_dir}/{Config.DB_PATH}", create_if_missing=True)
    elif self.storage_mode not in {"txt_json", "json_txt", "json"}:
      raise ValueError(f"unsupported USER_PROFILE_STORAGE_MODE: {self.storage_mode}")
    else:
      self.text_profiles = self._load_profiles_from_text_unlocked()
      logging.info(f"preloaded {len(self.text_profiles)} user profiles from {self.json_path}")

    logging.info(f"user profile storage mode={self.storage_mode}")

  def _profile_to_json_data(self, profile: UserProfile) -> dict:
    data = profile.model_dump(mode="json")
    # Preserve forward/legacy JSON fields ignored by typed DTO validation.
    data.update(getattr(profile, "_storage_top_extra", {}))
    data.pop("playback_state", None)
    if isinstance(data.get("profile"), dict):
      data["profile"].update(getattr(profile, "_storage_profile_extra", {}))
    return data

  def _load_profiles_from_text_unlocked(self) -> dict[str, Any]:
    if not self.json_path.exists():
      return {}

    raw_text = self.json_path.read_text(encoding="utf-8").strip()
    if not raw_text:
      return {}

    profiles = json.loads(raw_text)
    if not isinstance(profiles, dict):
      raise ValueError(f"profile json file should be a dict keyed by uid: {self.json_path}")
    return profiles

  def _save_profiles_to_text_unlocked(self, profiles: dict[str, Any]):
    self.json_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = self.json_path.with_suffix(self.json_path.suffix + ".tmp")
    tmp_path.write_text(
      json.dumps(profiles, ensure_ascii=False, indent=2),
      encoding="utf-8",
    )
    tmp_path.replace(self.json_path)

  def _flush_text_profiles_unlocked(self):
    self._save_profiles_to_text_unlocked(self.text_profiles)

  @property
  def repository(self):
    if "_repository" not in self.__dict__:
      self._repository = ProfileRepository(self)
    return self._repository

  def get_profile(self, uid: str, parts=None) -> Optional[UserProfile]:
    """Legacy DTO assembled from a consistent set of storage parts."""
    if not uid or not isinstance(uid, str):
      return None
    data = self.repository.read(uid, parts)
    if data is None:
      return None
    profile = UserProfile.model_validate(data)
    # Explicit capability: save_profile may only write the parts actually read.
    object.__setattr__(profile, "_storage_parts", PARTS if parts is None else frozenset(parts))
    object.__setattr__(profile, "_storage_top_extra", {
      k: v for k, v in data.items() if k not in UserProfile.model_fields
    })
    object.__setattr__(profile, "_storage_profile_extra", {
      k: v for k, v in (data.get("profile") or {}).items() if k not in Profile.model_fields
    })
    return profile

  def get_or_create_parts(self, uid: str, parts):
    profile = self.get_profile(uid, parts)
    if profile is None:
      profile = UserProfile()
      object.__setattr__(profile, "_storage_parts", frozenset(parts))
    return profile

  def uid_lock(self, uid: str):
    """Return the stable striped lock used for one user's mutations."""
    locks = getattr(self, "_uid_locks", None)
    if not locks:  # compatibility with lightweight __new__ test doubles
      stripes = max(16, Config.PROFILE_UID_LOCK_STRIPES)
      locks = [threading.RLock() for _ in range(stripes)]
      self._uid_locks = locks
    index = zlib.crc32(uid.encode("utf-8")) % len(locks)
    return locks[index]

  @staticmethod
  def _accept_uid_emb(candidate) -> bool:
    """uid_emb 维度校验：超过 MAX_UID_EMB_LEN 一律拒绝（保留旧值），不截断。"""
    if candidate is not None and len(candidate) > UserProfileServ.MAX_UID_EMB_LEN:
      logging.warning(
        "uid_emb rejected: dim=%d exceeds limit %d", len(candidate), UserProfileServ.MAX_UID_EMB_LEN,
      )
      return False
    return True

  @staticmethod
  def _cap_engagement_containers(profile: UserProfile) -> None:
    """四件套落盘前封顶，各自按时间戳挤掉最旧的。

    注意副作用（上限 500 远高于现实量级，正常用户碰不到）：
      - survey_submissions 被挤掉后，同一 survey_id 可以再次提交（幂等键丢失）；
        运营侧全量记录另存全局 KV（SURVEY_RECORD_PREFIX），不受影响
      - popup_states 被挤掉后，该弹窗的频控计数从零开始
    """
    for key in ENGAGEMENT_RESPONSE_KEYS:
      container = getattr(profile, key, None)
      size = len(container) if isinstance(container, (dict, list)) else 0
      if size > UserProfileServ.MAX_ENGAGEMENT_LEN:
        logging.warning("%s truncated: %d -> %d", key, size, UserProfileServ.MAX_ENGAGEMENT_LEN)
        setattr(profile, key, keep_latest_engagement(
          key, container, UserProfileServ.MAX_ENGAGEMENT_LEN))

  @staticmethod
  def _cap_sleep_record_lists(profile: UserProfile) -> None:
    """落盘前给每条 SleepResult 的内嵌序列封顶（防御异常客户端，正常一晚远不到上限）。

    sleep_data 本身有 MAX_SLEEP_DATA_LEN 条数上限，但单条里的 sleep_status /
    night_events 等由客户端直供、此前无任何上限，30 条各塞满就能把画像撑到几十 MB。
    保留序列开头（入睡段），超限只告警不报错——这里是兜底，不是业务校验。
    """
    for record in profile.sleep_data or []:
      for fname, cap in UserProfileServ.MAX_SLEEP_RECORD_LIST_LEN.items():
        values = getattr(record, fname, None)
        if isinstance(values, list) and len(values) > cap:
          logging.warning(
            "sleep_data[ts=%s].%s truncated: %d -> %d",
            record.timestamp, fname, len(values), cap,
          )
          setattr(record, fname, values[:cap])

  def save_profile(self, uid: str, profile: UserProfile, *, pending_analysis: Optional[dict] = None):
    """将单个用户的画像写入持久化存储；落盘前 revision +1（query_revision 变更探测版本号）。"""
    with self.uid_lock(uid):
      # sleep_data 落盘不变式：按 timestamp 升序，[-1] 恒为最新一晚。
      # 读路径（query_profile 的 [-N:]）、_night_window、compute_recent_sleep_stats
      # 的 [-days:] 全都依赖这条，这里是所有写入路径的唯一收口，兜住工具脚本等旁路。
      if profile.sleep_data:
        profile.sleep_data.sort(key=lambda r: r.timestamp)
      self._cap_sleep_record_lists(profile)
      self._cap_engagement_containers(profile)
      data = self._profile_to_json_data(profile)
      parts = getattr(profile, "_storage_parts", None)
      if pending_analysis is None:
        profile.revision = self.repository.save(uid, data, parts)
      else:
        with self.lock:  # Serialize the atomic save with regular pending-job updates.
          profile.revision = self.repository.save(uid, data, parts, pending_analysis=pending_analysis)

  def get_revision(self, uid: str) -> int:
    """Read the compact revision key without constructing a UserProfile."""
    key = self.REVISION_KEY_PREFIX + uid
    if self.storage_mode == "leveldb":
      raw = self.db.get(key.encode("utf-8"))
      if raw is not None:
        try:
          return int(raw)
        except ValueError:
          logging.warning("invalid revision key uid=%s value=%r", uid, raw)
      # Compatibility for profiles written before compact revision keys.
      raw_profile = self.db.get(uid.encode("utf-8"))
      if raw_profile is None:
        return 0
      try:
        return int(json.loads(raw_profile.decode("utf-8")).get("revision") or 0)
      except (ValueError, TypeError, json.JSONDecodeError):
        return 0
    with self.lock:
      value = self.text_profiles.get(key)
      if value is not None:
        return int(value)
      profile = self.text_profiles.get(uid) or {}
      return int(profile.get("revision") or 0)

  # -------------------- 全局 KV（非 per-user 数据） --------------------
  # 用途：消息目录 _meta:msg:<popup_id>（popup_survey.md 2.1 历史消息恢复）等。
  # "_meta:" 前缀保证与 uid 不冲突；txt_json 模式下与用户数据同文件共存（按 key 隔离）。

  def get_global(self, key: str) -> Optional[Any]:
    """点查全局 KV。"""
    with self.lock:
      if self.storage_mode == "leveldb":
        data = self.db.get(key.encode("utf-8"))
        return json.loads(data.decode("utf-8")) if data else None
      return self.text_profiles.get(key)

  def put_global(self, key: str, value: Any) -> None:
    """写全局 KV（单条）。"""
    with self.lock:
      if self.storage_mode == "leveldb":
        self.db.put(key.encode("utf-8"), json.dumps(value, ensure_ascii=False).encode("utf-8"))
        return
      self.text_profiles[key] = value
      self._flush_text_profiles_unlocked()

  def iter_global_prefix(self, prefix: str) -> list:
    """按前缀迭代全局 KV，返回 [(key, value), ...]（LevelDB key 有序，顺序遍历）。"""
    with self.lock:
      if self.storage_mode == "leveldb":
        out = []
        for k, v in self.db.iterator(prefix=prefix.encode("utf-8")):
          out.append((k.decode("utf-8"), json.loads(v.decode("utf-8"))))
        return out
      return [(k, v) for k, v in self.text_profiles.items() if k.startswith(prefix)]

  def mark_analysis_pending(self, uid: str, sleep_timestamp: int, due_at: int) -> None:
    """Persist one deduplicated analysis job per UID."""
    key = self.ANALYSIS_PENDING_KEY_PREFIX + uid
    with self.lock:
      job = {"uid": uid, "sleep_timestamp": int(sleep_timestamp), "due_at": int(due_at), "attempt": 0}
      previous = self.get_global(key) or {}
      if previous.get("language"):
        job["language"] = previous["language"]
        job["profile_revision"] = previous.get("profile_revision")
        job["due_at"] = min(job["due_at"], previous["due_at"])
      self.put_global(key, job)

  def list_due_analysis_pending(self, now: int, limit: int = 1000) -> list[dict]:
    """Return due jobs only; scans the pending prefix, never all user profiles."""
    due = [
      value for _key, value in self.iter_global_prefix(self.ANALYSIS_PENDING_KEY_PREFIX)
      if isinstance(value, dict) and int(value.get("due_at") or 0) <= now
    ]
    due.sort(key=lambda item: int(item.get("due_at") or 0))
    return due[:max(1, limit)]

  def clear_analysis_pending(self, uid: str, sleep_timestamp: Optional[int] = None,
                             language: Optional[str] = None, profile_revision: Optional[int] = None) -> None:
    """Clear a job only if its sleep night and language change still match."""
    key = self.ANALYSIS_PENDING_KEY_PREFIX + uid
    with self.lock:
      current = self.get_global(key)
      if current is None or current.get("language") != language or current.get("profile_revision") != profile_revision:
        return
      if sleep_timestamp is not None and int(current.get("sleep_timestamp") or 0) != int(sleep_timestamp):
        return
      if self.storage_mode == "leveldb":
        self.db.delete(key.encode("utf-8"))
      else:
        self.text_profiles.pop(key, None)
        self._flush_text_profiles_unlocked()

  def _get_or_create_profile_unlocked(self, uid: str) -> UserProfile:
    """读取画像，不存在则返回一个新画像对象（调用方负责 save_profile）。"""
    profile = self.get_profile(uid)
    return profile if profile is not None else UserProfile()

  # -------------------- 行为聚合 --------------------
  def _merge_profile(self, old_profile, new_profile):
    return old_profile

  @staticmethod
  def _behavior_counts(behaviors: dict) -> dict:
    """Return a compact count summary for logging."""
    return {k: len(v) if isinstance(v, list) else v for k, v in behaviors.items()}

  def _merge_behavior(self, old_behaviors, new_behaviors):
    # merge sort, consider the old ones is sorted already
    logging.info(
      "merge behavior counts before=%s new=%s",
      self._behavior_counts(old_behaviors),
      self._behavior_counts(new_behaviors),
    )
    for behavior_type, values in new_behaviors.items():
      if not isinstance(values, list) or not values:
        # Skip empty updates to avoid wiping existing data (e.g. from remote sync
        # or compact query_profile responses). If a caller truly wants to clear a
        # behavior list, it should explicitly send a deletion marker instead.
        continue
      values.sort(key=lambda x:x[0])
      if behavior_type in old_behaviors:
        old_behaviors[behavior_type].sort(key=lambda x:x[0])
        old_behaviors[behavior_type]= util.merge_two_sorted_dedup(old_behaviors[behavior_type], values)
      else:
        old_behaviors[behavior_type] = values

      cap = (UserProfileServ.HEALTH_V2_BEHAVIOR_CAP
             if behavior_type in UserProfileServ.HEALTH_V2_BEHAVIOR_KEYS
             else UserProfileServ.MAX_BEHAVIOR_LEN)
      if len(old_behaviors[behavior_type]) > cap:
        old_behaviors[behavior_type] = old_behaviors[behavior_type][-cap:]

    logging.info("after update behavior counts=%s", self._behavior_counts(old_behaviors))
    return old_behaviors

  # -------------------- 最近请求环境（每日 LLM 触发门口径） --------------------
  @staticmethod
  def _note_request_meta(profile: UserProfile, timezone: Optional[str], language: Optional[str],
                         fill_only: bool = False) -> bool:
    """把请求携带的 timezone/language 记到画像上；返回是否有变化。

    fill_only=True（/analysis 读路径）只补缺，避免覆盖写请求记下的环境。
    """
    changed = False
    if timezone and (not fill_only or not profile.last_request_timezone) \
        and profile.last_request_timezone != timezone:
      profile.last_request_timezone = timezone
      changed = True
    if language and (not fill_only or not profile.last_request_language) \
        and profile.last_request_language != language:
      profile.last_request_language = language
      changed = True
    if changed:
      profile.last_request_at = int(time.time())
    return changed

  def note_request_meta(self, uid: str, timezone: Optional[str], language: Optional[str],
                        fill_only: bool = True) -> None:
    """读路径（/analysis）登记请求环境：只在画像缺省时补缺，有变化才落盘。"""
    with self.uid_lock(uid):
      profile = self.get_profile(uid, {"analysis:context"})
      if profile is None:
        return
      if self._note_request_meta(profile, timezone, language, fill_only=fill_only):
        self.save_profile(uid, profile)

  def get_profile_and_note_request_meta(
    self,
    uid: str,
    timezone: Optional[str],
    language: Optional[str],
    fill_only: bool = True,
    request_type: Optional[str] = None,
  ) -> Optional[UserProfile]:
    """Load analysis inputs from one snapshot; fill request metadata if missing.

    The whole read-modify-write is protected by the UID stripe, so a first-time
    metadata fill cannot overwrite a concurrent update for the same user.
    """
    with self.uid_lock(uid):
      parts = ANALYSIS_PARTS_BY_TYPE.get(request_type, ANALYSIS_PARTS) | {"profile:details"}
      profile = self.get_profile(uid, parts)
      if profile is None:
        return None
      changed = self._note_request_meta(profile, timezone, language, fill_only=fill_only)
      if not score_cache_ready(profile):
        changed = refresh_score_cache(profile) or changed
      if changed:
        self.save_profile(uid, profile)
      return profile

  def refresh_score_cache_for_uid(self, uid: str) -> bool:
    """Upgrade old sleep scores before a device/app query_profile projection."""
    with self.uid_lock(uid):
      profile = self.get_profile(uid, {"sleep:records", "analysis:context"})
      if profile is None or score_cache_ready(profile):
        return False
      changed = refresh_score_cache(profile)
      if changed:
        self.save_profile(uid, profile)
      return changed

  def ensure_fallback_content_for_uid(self, uid: str) -> Optional[UserProfile]:
    """Atomically add zero-data fallback content and return the current profile.

    This is an exceptional /analysis write path. Re-reading while holding the
    UID lock prevents an older profile snapshot from overwriting a concurrent
    update that arrived after the request's initial read.
    """
    with self.uid_lock(uid):
      profile = self.get_profile(uid, ANALYSIS_PARTS)
      if profile is None or profile.sleep_data:
        return profile
      if self.content.ensure_fallback_content(uid, profile):
        self.save_profile(uid, profile)
      return profile

  def list_uids(self) -> list:
    """Enumerate legacy users and the explicit v2 user directory, never parts."""
    return self.repository.list_uids()

  # -------------------- 健康数据口径版本（健康数据同步接口_0814.md §8）--------------------
  @staticmethod
  def _resolve_tz(tz_name: Optional[str], warn: bool = True) -> datetime.tzinfo:
    """请求携带的 timezone → tzinfo；缺失/非法时回退 UTC。warn=False 用于高频读路径（不刷日志）。"""
    if tz_name:
      try:
        return ZoneInfo(tz_name)
      except Exception:
        if warn:
          logging.warning("invalid timezone %r, fallback to UTC", tz_name)
    elif warn:
      logging.warning("health sync without timezone, fallback to UTC")
    return datetime.timezone.utc

  @staticmethod
  def _health_day(ts: Any, tz: datetime.tzinfo) -> Optional[str]:
    """Unix 秒时间戳 → 该时区下的自然日 yyyy-MM-dd；非法输入返回 None。"""
    try:
      return datetime.datetime.fromtimestamp(int(ts), tz).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
      return None

  def _health_sample_version(self, profile: UserProfile, key: str, timestamp, fallback_tz) -> int:
    """登记时区与当前查询时区可以不同；先按登记时区找到样本的实际版本。"""
    if key in self.HEALTH_V1_DEPRECATED_KEYS - {"sleep_stage_light"}:
      return 1
    registered_tz = self._resolve_tz(profile.health_sync_timezone or profile.last_request_timezone,
                                   warn=False) if (profile.health_sync_timezone or profile.last_request_timezone) else fallback_tz
    day = self._health_day(timestamp, registered_tz)
    version = profile.health_sync_field_versions.get(day, {}).get(key, profile.health_sync_days.get(day, 1))
    return max(1, version)

  def _apply_health_schema_update(
    self,
    profile: UserProfile,
    new_profile: UserProfile,
    health_schema_version: Optional[int],
    timezone: Optional[str],
    purge: bool = True,
  ) -> None:
    """按字段迁移，避免任意 v2 分片清空同日 core 或其他尚未替换的指标。

    日级版本取现存字段的最低版本；字段级进度防止分批迁移重复清理。
    light 仅在本字段首次 v1→v2 时替换；已为 v2 时合并增量，并忽略同日 v1
    light 回传（两版语义不兼容）。改名字段等对应 v2 数据齐备后才移除旧字段。
    """
    version = health_schema_version or 1
    if version > Config.HEALTH_SCHEMA_VERSION:
      logging.warning("unknown health_schema_version=%s; keep data without migration", version)
    known_v2 = version == 2
    tz = self._resolve_tz(timezone)

    def sample_day(item):
      if not isinstance(item, (list, tuple)) or len(item) < 2:
        return None
      return self._health_day(item[0], tz)

    def fields_by_day(behaviors):
      result = {}
      for key, values in (behaviors or {}).items():
        if key not in self.HEALTH_BEHAVIOR_KEYS or not isinstance(values, list):
          continue
        for item in values:
          day = sample_day(item)
          if day:
            result.setdefault(day, set()).add(key)
      return result

    # 新建画像没有旧数据；profile 与 new_profile 可能为同一对象，不能自清理。
    state = {}
    old_only = self.HEALTH_V1_DEPRECATED_KEYS - {"sleep_stage_light"}
    if purge:
      for key in self.HEALTH_BEHAVIOR_KEYS:
        for item in profile.behaviors.get(key, []):
          day = sample_day(item)
          if day:
            fields = state.setdefault(day, {})
            old_version = self._health_sample_version(profile, key, item[0], tz)
            fields[key] = min(fields.get(key, old_version), old_version)

    # 晚到的 v1 light 不得覆盖/混入已经完成迁移的 v2 core。
    if version == 1 and purge:
      values = new_profile.behaviors.get("sleep_stage_light", [])
      kept = [item for item in values if state.get(sample_day(item), {}).get("sleep_stage_light", 1) < 2]
      if len(kept) != len(values):
        logging.warning("ignore %d legacy light samples on migrated v2 days", len(values) - len(kept))
        new_profile.behaviors["sleep_stage_light"] = kept
    incoming = fields_by_day(new_profile.behaviors)
    if not incoming:
      return

    def remove_day(key, day):
      values = profile.behaviors.get(key, [])
      kept = [item for item in values if sample_day(item) != day or (
        key == "sleep_stage_light" and self._health_sample_version(profile, key, item[0], tz) >= 2
      )]
      removed = len(values) - len(kept)
      if removed:
        profile.behaviors[key] = kept
        logging.info("health migration: removed %d legacy %s samples on %s", removed, key, day)
      state.get(day, {}).pop(key, None)

    replacements = {
      "heart_rate": ({"sleep_heart_rate_min", "sleep_heart_rate_max"},),
      "heart_rate_variability_sdnn": ({"sleep_heart_rate_variability_sdnn"},),
      "respiratory_rate": ({"sleep_respiratory_rate"},),
      "body_temperature": ({"sleep_body_temperature"}, {"sleeping_wrist_temperature"}),
    }
    for day, keys in incoming.items():
      fields = state.setdefault(day, {})
      if known_v2 and purge and "sleep_stage_light" in keys and fields.get("sleep_stage_light", 2) < 2:
        remove_day("sleep_stage_light", day)
      elif known_v2 and purge and "sleep_stage_unspecified" in keys:
        # v1 light 混入过 unspecified：迁移时按明确重传的起点剔除对应旧样本，
        # 避免两条轨同时计为 core。未被替换的 v1 light 仍保留并报告版本 1。
        replaced = {item[0] for item in new_profile.behaviors["sleep_stage_unspecified"] if sample_day(item) == day}
        values = profile.behaviors.get("sleep_stage_light", [])
        kept = [item for item in values if item[0] not in replaced or
                self._health_sample_version(profile, "sleep_stage_light", item[0], tz) >= 2]
        if len(kept) != len(values):
          profile.behaviors["sleep_stage_light"] = kept
          logging.info("health migration: moved %d legacy light samples to unspecified on %s", len(values)-len(kept), day)
          if not any(sample_day(item) == day for item in kept):
            fields.pop("sleep_stage_light", None)
      if known_v2:
        # deep/rem 等未改语义的旧字段可直接兼容 v2，不需要破坏性清理。
        for key in fields.keys() - self.HEALTH_V1_DEPRECATED_KEYS:
          fields[key] = 2
      for key in keys:
        if key in old_only:
          fields[key] = 1  # 改名后的旧字段仍是 v1，不能因信封标 v2 就伪报已迁移。
        elif known_v2:
          fields[key] = 2
        elif version == 1:
          fields[key] = min(fields.get(key, 1), 1)
        else:
          fields[key] = 1  # 未知版本保留数据但不宣称已完成已知迁移。
      if known_v2 and purge:
        for old_key, alternatives in replacements.items():
          # 心率 min/max 可以分包抵达，齐备之前保留全天心率，日级版本维持 1。
          if old_key in keys:
            continue
          if any(group & keys and all(fields.get(key) == 2 for key in group) for group in alternatives):
            if old_key == "heart_rate":
              pairs = []
              for key in ("sleep_heart_rate_min", "sleep_heart_rate_max"):
                samples = list(profile.behaviors.get(key, [])) + list(new_profile.behaviors.get(key, []))
                pairs.append({item[0] for item in samples if sample_day(item) == day})
              if not pairs[0] & pairs[1]:
                continue  # 必须是同一会话起点的一对 min/max，不是当天任意两个点。
            remove_day(old_key, day)

    profile.health_sync_field_versions = state
    profile.health_sync_timezone = str(tz)
    profile.health_sync_days = {day: min(versions.values()) for day, versions in state.items() if versions}

  def backfill_sleep_data_inplace(self, profile: UserProfile) -> dict:
    """存量画像回填（tool/backfill_sleep_data.py 调用）：从 behaviors 合成
    sleep_data（device 上报行优先，见 _synthesize_sleep_data）并配对当夜心率区间。
    不动 behaviors、不动版本登记。幂等；返回统计供调用方决定是否落盘。
    """
    stats: dict = {"synthesized": self._synthesize_sleep_data(profile)}
    before = sum(len(rows) for rows in profile.mindora_record.values())
    self._update_mindora_record(profile)
    stats["mindora_records_added"] = sum(len(rows) for rows in profile.mindora_record.values()) - before
    if stats["mindora_records_added"]:
      self._update_scene_stats(profile)
    self._update_night_hr_range(profile)
    stats["scores_refreshed"] = refresh_score_cache(profile)
    if stats["mindora_records_added"]:
      self._update_best_scene_by_sleep_quality(profile)
    rebuild_sop_tag_profile(profile)
    return stats

  def query_health_sync_days(
    self,
    uid: str,
    start_date: str,
    end_date: str,
    timezone: Optional[str],
  ) -> Optional[list[dict]]:
    """对账（健康数据同步接口_0814.md §8.4）：窗口内已有健康数据的天 + 各天口径版本。

    "有哪些天"从 behaviors 实际时间戳按请求时区现算——老画像没有
    health_sync_days 也能回答（缺省版本 1），且被截断淘汰的天不会谎报。
    无画像返回 None。
    """
    profile = self.get_profile(uid, {"analysis:context", "internal:health_sync"})
    if profile is None:
      return None
    tz = self._resolve_tz(timezone)

    days: dict[str, int] = {}
    for key in self.HEALTH_BEHAVIOR_KEYS:
      for item in profile.behaviors.get(key) or []:
        if not isinstance(item, (list, tuple)) or not item:
          continue
        day = self._health_day(item[0], tz)
        if day and start_date <= day <= end_date:
          version = self._health_sample_version(profile, key, item[0], tz)
          days[day] = min(days.get(day, version), version)
    return [
      {"date": day, "health_schema_version": days[day]}
      for day in sorted(days)
    ]

  @staticmethod
  def _sleep_usage_windows(profile: UserProfile) -> list[tuple[int, int]]:
    """Stage-defined nights; SleepResult.timestamp can be an upload timestamp."""
    from sleep_metrics import score_stage_summary
    windows = []
    for night in profile.sleep_data or []:
      summary = score_stage_summary(night) if night.sleep_status else None
      if summary:
        windows.append((int(summary["start_ts"]), int(summary["end_ts"])))
    return windows

  def _update_mindora_record(self, profile: UserProfile):
    """Count confirmed sleep-associated SOP uses from retained play events.

    A play may arrive before its sleep data, so scan retained behaviors on every
    update. Existing historical mindora_record entries are left untouched.
    """
    import math
    windows = self._sleep_usage_windows(profile)
    if not windows:
      return
    plays = profile.behaviors.get("plays", [])
    for cmd, ts, event in sop_play_events(plays):
      try:
        duration = float(event.get("duration"))
      except (TypeError, ValueError, OverflowError):
        continue
      if (not math.isfinite(duration) or duration < self.MIN_SOP_USE_SECONDS
          or duration > 16 * 3600):
        continue
      if not any(start - self.SOP_SLEEP_LEAD_SECONDS <= ts < end for start, end in windows):
        continue
      duration = int(duration) if duration.is_integer() else duration
      record = profile.mindora_record.setdefault(cmd, [])
      # Retried start events must not inflate usage/tag evidence.
      existing = next((i for i, item in enumerate(record) if str(item[0]) == str(ts)), None)
      if existing is None:
        record.append((ts, duration))
      else:
        try:
          old_duration = float(record[existing][1])
        except (IndexError, TypeError, ValueError, OverflowError):
          old_duration = 0
        if duration > old_duration:
          record[existing] = (ts, duration, *record[existing][2:])
      if existing is not None and len(record[existing]) > 2:
        record[existing][2]["sleep_associated"] = True
      # keep the list sorted by timestamp and cap the length
      record.sort(key=lambda x: x[0])
      cutoff = time.time() - 30 * 86400
      historical = [row for row in record if row[0] < cutoff]
      recent = [row for row in record if row[0] >= cutoff]
      record[:] = historical[-UserProfileServ.MAX_BEHAVIOR_LEN:] + recent

  # -------------------- 场景统计 --------------------
  @staticmethod
  def _calc_scene_stats(mindora_record: dict, days: int | None = None, end_ts: int | None = None) -> dict:
    """Compute usage counts and total duration per scene from mindora_record.

    If ``days`` is given, only entries whose timestamp is within the last
    ``days`` days are counted. 窗口终点默认当前时刻；读路径传 ``end_ts``
    锚定最近有效夜（与 analysis_builders 的 anchor 口径一致）。
    """
    window_end = int(end_ts) if end_ts is not None else int(time.time())
    cutoff_ts = window_end - days * 86400 if days else 0
    stats: dict[str, dict] = {}
    for scene_id, records in (mindora_record or {}).items():
      if not isinstance(records, list) or not records:
        continue
      total_duration = 0
      count = 0
      for entry in records:
        if len(entry) > 2 and not entry[2].get("sleep_associated", False):
          continue
        if isinstance(entry, (list, tuple)) and len(entry) >= 1:
          try:
            ts = int(entry[0])
          except (TypeError, ValueError):
            continue
          if ts < cutoff_ts or ts > window_end:
            continue
          count += 1
          if len(entry) >= 2 and entry[1] is not None:
            try:
              total_duration += float(entry[1])
            except (TypeError, ValueError):
              pass
      if count > 0:
        stats[scene_id] = {"count": count, "total_duration": round(total_duration, 1)}
    return stats

  @staticmethod
  def _pick_most_used_scene(mindora_record: dict, days: int | None = None) -> Optional[tuple[str, dict]]:
    """Return (scene_id, stats) for the scene with the highest usage count."""
    stats = UserProfileServ._calc_scene_stats(mindora_record, days=days)
    if not stats:
      return None
    best_id = max(stats.items(), key=lambda x: x[1]["count"])[0]
    return best_id, stats[best_id]

  @staticmethod
  def _pick_recent_scene(mindora_record: dict) -> Optional[tuple[str, int]]:
    """最近一次使用的场景：全量记录中时间戳最新的一条，返回 (scene_id, ts)。

    与 compute_recent_sleep_stats 的 recent_scene_title 同口径（/analysis 的
    sleep_scenarios 骨架卡用它），这里落地到 profile 供设备轮询展示。
    """
    best_id, best_ts = None, 0
    for scene_id, records in (mindora_record or {}).items():
      if not isinstance(records, list) or not records:
        continue
      for entry in records:
        if len(entry) > 2 and not entry[2].get("sleep_associated", False):
          continue
        if isinstance(entry, (list, tuple)) and len(entry) >= 1:
          try:
            ts = int(entry[0])
          except (TypeError, ValueError):
            continue
          if ts > best_ts:
            best_id, best_ts = scene_id, ts
    return (best_id, best_ts) if best_id else None

  def _update_scene_stats(self, profile: UserProfile):
    """Pre-compute most-used scene (all-time and last 7 days) and persist them in sleep_analysis."""
    now = int(time.time())

    # All-time most used scene
    most_used = self._pick_most_used_scene(profile.mindora_record)
    if most_used is None:
      profile.sleep_analysis.pop("most_used_scene", None)
    else:
      scene_id, scene_stats = most_used
      short_id = short_scene_id(scene_id)
      profile.sleep_analysis["most_used_scene"] = {
        "scene_id": short_id,
        "scene_name": short_id.replace("_", " ").title(),
        "count": scene_stats["count"],
        "total_duration": scene_stats["total_duration"],
        "updated_at": now,
      }

    # Most used scene in the last 7 days
    most_used_7d = self._pick_most_used_scene(profile.mindora_record, days=7)
    if most_used_7d is None:
      profile.sleep_analysis.pop("most_used_scene_7d", None)
    else:
      scene_id, scene_stats = most_used_7d
      short_id = short_scene_id(scene_id)
      profile.sleep_analysis["most_used_scene_7d"] = {
        "scene_id": short_id,
        "scene_name": short_id.replace("_", " ").title(),
        "count": scene_stats["count"],
        "total_duration": scene_stats["total_duration"],
        "updated_at": now,
      }

    # Recently used scene：最近一次使用的场景（used_at 为使用时间）。
    # 设备端定期拉 query_profile 即可展示，无需单独请求 analysis 接口
    recent = self._pick_recent_scene(profile.mindora_record)
    if recent is None:
      profile.sleep_analysis.pop("recent_scene", None)
    else:
      scene_id, used_at = recent
      short_id = short_scene_id(scene_id)
      profile.sleep_analysis["recent_scene"] = {
        "scene_id": short_id,
        "scene_name": short_id.replace("_", " ").title(),
        "used_at": used_at,
        "updated_at": now,
      }

  @staticmethod
  def _pick_best_sleep_quality_scene(profile: UserProfile, days: int = 7) -> Optional[dict]:
    """Return the scene with the highest average displayable Mindora score.

    Match each usage to stage timestamps, not SleepResult.timestamp (upload time).
    A usage starts within two hours before the first asleep stage or during the
    night. The most recently started qualifying usage owns that night's score.

    The returned dict contains the scene with the highest average sleep_quality.
    """
    if not profile or not profile.sleep_data or not profile.mindora_record:
      return None

    now_ts = int(time.time())
    cutoff_ts = now_ts - days * 86400

    # Collect all scene usages with metadata.
    usages: list[dict] = []
    for scene_id, records in profile.mindora_record.items():
      if not isinstance(records, list) or not records:
        continue
      short_id = short_scene_id(scene_id)
      scene_name = short_id.replace("_", " ").title()
      for entry in records:
        if len(entry) > 2 and not entry[2].get("sleep_associated", False):
          continue
        if isinstance(entry, (list, tuple)) and len(entry) >= 1:
          try:
            ts = int(entry[0])
          except (TypeError, ValueError):
            continue
          if ts < cutoff_ts:
            continue
          usages.append({
            "scene_id": short_id,
            "scene_name": scene_name,
            "timestamp": ts,
          })

    if not usages:
      return None

    # Attribute only displayable product scores to the effective scene.
    # 不按记录条数切片（一晚可能多条记录，条数切片会缩短实际天数窗口），
    # 窗口完全由上面的 cutoff_ts（自然时间）控制
    from sleep_metrics import score_stage_summary
    scene_qualities: dict[str, list[float]] = {}
    for record in profile.sleep_data:
      summary = score_stage_summary(record) if record.sleep_status else None
      if not summary or summary["end_ts"] < cutoff_ts:
        continue
      scored = cached_daily_score(record, profile)
      if scored is None:
        continue

      start, end = summary["start_ts"], summary["end_ts"]
      best_usage = None
      for usage in usages:
        if start - UserProfileServ.SOP_SLEEP_LEAD_SECONDS <= usage["timestamp"] < end:
          if best_usage is None or usage["timestamp"] > best_usage["timestamp"]:
            best_usage = usage

      if best_usage is None:
        continue

      scene_qualities.setdefault(best_usage["scene_id"], []).append(scored["score"])

    # A single associated night is a usage observation, not a best-effect scene.
    scene_qualities = {scene_id: values for scene_id, values in scene_qualities.items()
                       if len(values) >= 2}
    if not scene_qualities:
      return None

    best_scene_id = max(
      scene_qualities.items(),
      key=lambda item: sum(item[1]) / len(item[1]),
    )[0]
    qualities = scene_qualities[best_scene_id]
    avg_quality = round(sum(qualities) / len(qualities), 1)

    # Find a human-readable name for the best scene.
    scene_name = best_scene_id.replace("_", " ").title()
    for usage in usages:
      if usage["scene_id"] == best_scene_id:
        scene_name = usage["scene_name"]
        break

    return {
      "scene_id": best_scene_id,
      "scene_name": scene_name,
      "avg_sleep_quality": avg_quality,
      "score_version": SCORE_VERSION,
      "nights": len(qualities),
      "updated_at": now_ts,
    }

  def _update_best_scene_by_sleep_quality(self, profile: UserProfile):
    """Persist the scene with the highest avg sleep_quality in the last 7 days."""
    best = self._pick_best_sleep_quality_scene(profile, days=7)
    if best is None:
      profile.sleep_analysis.pop("best_sleep_quality_scene_7d", None)
      return
    profile.sleep_analysis["best_sleep_quality_scene_7d"] = best

  @staticmethod
  def _profile_for_log(profile: UserProfile) -> dict:
    """Return a compact dict for logging (large fields are summarized)."""
    data = profile.model_dump(mode="json", exclude_none=True)
    data.pop("weekly_sleep_copy", None)
    if isinstance(data.get("behaviors"), dict):
      data["behaviors"] = {
        k: len(v) if isinstance(v, list) else v for k, v in data["behaviors"].items()
      }
    if isinstance(data.get("sleep_scenarios_reco"), list):
      data["sleep_scenarios_reco"] = [
        {"scenario_id": s.get("scenario_id"), "scenario_name": s.get("scenario_name")}
        for s in data["sleep_scenarios_reco"]
      ]
    if isinstance(data.get("standard_sop_reco"), list):
      data["standard_sop_reco"] = [
        {"scenario_id": s.get("scenario_id"), "scenario_name": s.get("scenario_name")}
        for s in data["standard_sop_reco"]
      ]
    if isinstance(data.get("mindora_record"), dict):
      data["mindora_record"] = {
        k: len(v) if isinstance(v, list) else v for k, v in data["mindora_record"].items()
      }
    if isinstance(data.get("sleep_data"), list):
      data["sleep_data"] = len(data["sleep_data"])
    return data

  # -------------------- 推荐（sleep_reco 引擎） --------------------
  def calc_sleep_reco(self, uid: str, new_profile: UserProfile, old_profile: UserProfile) -> List[SleepScenario]:
    # 1. 触发推荐引擎逻辑
    sleep_scenarios = old_profile.sleep_scenarios_reco
    # if RecommendationEngine.should_rerun_recommendation(old_profile, new_profile):
    logging.info(f"Rerunning sleep scenario recommendation for {uid}")
    sleep_scenarios = RecommendationEngine.generate(new_profile)

    return sleep_scenarios

  def calc_standard_sop_reco(self, uid: str, new_profile: UserProfile, old_profile: UserProfile) -> List[SleepScenario]:
    logging.info("Rerunning standard SOP recommendation for %s", uid)
    return RecommendationEngine.generate_sop_reco(new_profile, uid=uid)

  # -------------------- 更新路径 --------------------
  @staticmethod
  def _merge_personal_profile(old: Optional[Profile], new: Optional[Profile],
                              language: Optional[str] = None) -> Optional[Profile]:
    """个人资料容器合并（个人资料同步约定.md §1）：

      - 键不出现（不在 model_fields_set）→ 保持原值
      - 键出现但值为 None（显式 null） → 保持原值
      - "" → 置空（用户主动清空）；有内容 → 覆盖
      - address_list 整体替换（键出现时，含空数组=清空地址）
      - 头像无新值时客户端整个键不出现，自然保持原值

    old 为 None（新建画像）时以 Profile() 默认值为底，显式 null 落在默认值上。
    """
    if new is None and language is None:
      return old
    merged = old.model_copy(deep=True) if old is not None else Profile()
    if language is not None:
      merged.language = language
    if new is None:
      return merged
    for fname in type(new).model_fields:
      if fname == "language" or fname not in new.model_fields_set:
        continue
      value = getattr(new, fname)
      if value is None:
        continue
      if fname == "avatar_base64" and len(value) > UserProfileServ.MAX_AVATAR_BASE64_LEN:
        logging.warning(
          "avatar_base64 rejected: len=%d exceeds limit %d, keeping previous avatar",
          len(value), UserProfileServ.MAX_AVATAR_BASE64_LEN,
        )
        continue
      setattr(merged, fname, value)
    return merged

  @staticmethod
  def _merge_sleep_data(old: list, new: list) -> list:
    """按 timestamp 合并睡眠记录；同晚未传或传 null 的字段保留旧值。"""
    if not new:
      return old
    by_ts = {r.timestamp: r for r in old}
    for r in new:
      previous = by_ts.get(r.timestamp)
      by_ts[r.timestamp] = (type(r).model_validate({
        **previous.model_dump(), **r.model_dump(exclude_unset=True, exclude_none=True),
      }) if previous is not None else r)
    merged = sorted(by_ts.values(), key=lambda r: r.timestamp)
    return merged[-UserProfileServ.MAX_SLEEP_DATA_LEN:]

  @staticmethod
  def _night_window(record) -> Optional[tuple[int, int]]:
    """当夜睡眠窗口 [start_ts, end_ts]：取 sleep_status 序列的覆盖范围；无序列返回 None。"""
    if not record.sleep_status:
      return None
    start = min(e.start_time for e in record.sleep_status)
    end = max(int(e.start_time + e.duration * 60) for e in record.sleep_status)
    return start, end

  @staticmethod
  def _hr_pairs_from_points(samples) -> dict[int, float]:
    """behaviors 数值序列 → {ts: value}（非法条目跳过）。"""
    points: dict[int, float] = {}
    for item in samples or []:
      if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], (int, float)):
        try:
          points[int(item[0])] = float(item[1])
        except (TypeError, ValueError):
          continue
    return points

  def _update_night_hr_range(self, profile: UserProfile) -> None:
    """计算各条 SleepResult 的当夜心率区间 hr_min/hr_max，update_profile 时调用。

    口径（健康数据同步接口_0814.md §3/§8.2）：客户端直接上传 sleep_heart_rate_min/max
    （一晚一对，时间戳同为该晚睡眠会话起点），按会话起点落入当夜窗口配对写入；
    每次 update 幂等重算。v1 的 heart_rate 全天序列不再兜底。
    """
    from sleep_session_builder import SOURCE_HEALTHKIT
    v2_min = self._hr_pairs_from_points(profile.behaviors.get("sleep_heart_rate_min"))
    v2_max = self._hr_pairs_from_points(profile.behaviors.get("sleep_heart_rate_max"))
    v2_pairs = [(ts, v2_min[ts], v2_max[ts]) for ts in v2_min.keys() & v2_max.keys()]

    if not v2_pairs:
      return
    for record in profile.sleep_data:
      window = self._night_window(record)
      if window is None:
        continue
      matched = [(mn, mx) for ts, mn, mx in v2_pairs if window[0] <= ts <= window[1]]
      if matched:
        record.hr_min = min(mn for mn, _mx in matched)
        record.hr_max = max(mx for _mn, mx in matched)
        # v2 只传当晚心率 min/max（md §3），没有心率序列，真均值算不出来。
        # md §9 的周/月视图口径本就是「按晚等权的平均值」，这里用区间中点补上，
        # 否则 avg_heart_rate 对纯 HealthKit 用户恒为 null，日视图 Vitals 与
        # compute_recent_sleep_stats → LLM 全都拿不到心率。
        # ⚠️ 是区间中点，不是时间加权均值；只补服务端合成行，设备上报的真实均值不覆盖。
        if record.source == SOURCE_HEALTHKIT:
          record.avg_heart_rate = round((record.hr_min + record.hr_max) / 2, 1)

  def _synthesize_sleep_data(self, profile: UserProfile) -> int:
    """从 v2 健康 behaviors 合成每晚 SleepResult（sleep_session_builder，source="healthkit"）。
    返回本次新增（替换）的行数。

    iOS 健康同步只传 behaviors 阶段/体征序列、从不上报 sleep_data；分析链路全读
    sleep_data，不合成的话纯 HealthKit 用户分析页永远空。规则：
      - 合成行时间戳落在某当前会话窗口内 → 丢弃，由本次重算的新行替换
        （§4.2 同晚修正值时间戳不变、时长变长，重算自然覆盖）；
      - 会话窗口内已有设备上报行（source 非 healthkit）→ 跳过该晚，设备数据优先；
      - behaviors 截断导致老会话消失时，其合成行保留（sleep_data 保留 30 晚，
        比 behaviors 窗口长是特性不是泄漏）。
    必须在 _update_night_hr_range 之前调用（它给合成行配对当夜心率区间）。
    """
    from sleep_session_builder import derive_sleep_results, SOURCE_HEALTHKIT
    derived = derive_sleep_results(
      profile.behaviors or {},
      self._resolve_tz(getattr(profile, "last_request_timezone", None), warn=False),
    )
    if not derived:
      return 0
    kept = []
    for row in profile.sleep_data or []:
      if row.source == SOURCE_HEALTHKIT and any(s <= row.timestamp <= e for s, e, _r in derived):
        continue  # 同晚合成行：被本次重算替换
      kept.append(row)
    added = 0
    for s, e, row in derived:
      if any(r.source != SOURCE_HEALTHKIT and s <= r.timestamp <= e for r in kept):
        continue  # 该晚已有设备上报行，设备数据优先
      kept.append(row)
      added += 1
    if added:
      logging.info("synthesized %d healthkit sleep_data rows (total %d)", added, len(kept))
    profile.sleep_data = sorted(kept, key=lambda r: r.timestamp)[-UserProfileServ.MAX_SLEEP_DATA_LEN:]
    return added

  # 新建画像时允许客户端写入的字段（与合并路径实际采信的字段保持一致）：
  # 合并路径只动 uid_emb / profile / sleep_health / sleep_mode / behaviors / sleep_data，
  # long_term_profile 走 _merge_profile（恒返回旧值，即不采信），其余全是服务端独占。
  CLIENT_OWNED_PROFILE_FIELDS = (
    "uid_emb", "profile", "sleep_health", "sleep_mode", "behaviors", "sleep_data",
  )

  @staticmethod
  def _new_profile_from_client(new_profile: UserProfile) -> UserProfile:
    """客户端首包 → 新画像：只拷贝 CLIENT_OWNED_PROFILE_FIELDS，其余取服务端默认值。"""
    profile = UserProfile()
    dropped = []
    for fname in type(new_profile).model_fields:
      if fname in UserProfileServ.CLIENT_OWNED_PROFILE_FIELDS:
        value = getattr(new_profile, fname)
        if fname == "uid_emb" and not UserProfileServ._accept_uid_emb(value):
          continue  # 保留默认空向量
        if fname == "sleep_data":
          # 与后续每次更新同一套归一：按 timestamp 升序、同 ts 去重、保留最近 30 晚。
          # 首包直接照抄客户端数组的话，乱序上报会让「最新一晚」落在数组中间，
          # 读路径的 [-N:] 就会取错夜。
          value = UserProfileServ._merge_sleep_data([], value)
        setattr(profile, fname, value)
      elif fname in new_profile.model_fields_set:
        dropped.append(fname)
    if dropped:
      logging.warning("new profile: dropped server-owned fields from client payload: %s", dropped)
    return profile

  def _update_goal_achieved(self, profile: UserProfile) -> None:
    """按当前生效的睡眠计划回填每晚 goal_achieved（本晚睡眠目标完成度，0-100）。

    口径：TST（sequence_summaries.total_sleep_duration）/ 计划 target_minutes × 100，
    上限 100。只算落在计划生效窗口 [activated_at, now] 内的夜晚——计划昨天才启用，
    不该给上个月的夜晚打分；无 active 计划时不动任何记录（保持既有值）。

    设备上报行（source 非 healthkit）若已自带值则保留：设备侧按自己的计划算过。
    每次 update 幂等重算，计划改目标后旧夜晚会跟着刷新。
    """
    from sleep_session_builder import SOURCE_HEALTHKIT
    plan = active_sleep_plan(profile)
    if plan is None or plan.activated_at is None:
      return
    target = plan.target_minutes
    now = int(time.time())
    for record in profile.sleep_data or []:
      if not (plan.activated_at <= record.timestamp <= now):
        continue
      if record.source != SOURCE_HEALTHKIT and record.goal_achieved is not None:
        continue
      summ = record.sequence_summaries if record.sleep_status else None
      if not summ:
        continue
      tst = summ.get("total_sleep_duration") or 0
      record.goal_achieved = round(min(tst / target * 100, 100.0), 1)

  def _apply_basic_update(
    self,
    uid: str,
    new_profile: UserProfile,
    profile: Optional[UserProfile],
    health_schema_version: Optional[int] = None,
    timezone: Optional[str] = None,
    language: Optional[str] = None,
  ) -> UserProfile:
    """Apply non-LLM profile updates. Must be called while holding the UID stripe.

    Returns the profile object that should be saved.
    """
    previous_history = records_fingerprint(profile.mindora_record) if profile is not None else None
    # 版本登记时区独立保存，切换请求时区不能把已迁移数据重新误认为 v1。
    if profile is not None and not profile.health_sync_timezone:
      profile.health_sync_timezone = profile.last_request_timezone or timezone or "UTC"
    # 独立处理账号语言和最近请求环境。
    old_language = stored_account_language(profile)
    details = new_profile.profile
    explicit_language = (details.language or "").strip() if (
      details is not None and "language" in details.model_fields_set
    ) else ""
    health_sync = health_schema_version is not None or bool(new_profile.sleep_data) or any(
      samples and key in self.HEALTH_BEHAVIOR_KEYS for key, samples in (new_profile.behaviors or {}).items()
    )
    language_input = ""
    if old_language is None:
      language_input = explicit_language or (language or "").strip()
    elif not health_sync:
      language_input = explicit_language
    selected_language = normalize_language(language_input) if language_input else None
    merged_details = self._merge_personal_profile(profile.profile if profile else None, details, selected_language)
    language_changed = selected_language is not None and selected_language != old_language

    if profile is None:
      # 新建画像：只采信客户端自有字段（与合并路径同一张白名单），其余一律取默认值。
      # 此前这里直接落库整个 new_profile，等于把 analysis_reports / sop_tag_profile /
      # mindora_record / inbox_messages / sleep_plans 等服务端独占字段在「首次 update」
      # 这一刻开放给客户端写入，且不过任何条数上限（sleep_plans 还能绕过额度与校验）。
      # revision 一律作废，从 0 起（save 时 +1 变 1）。
      new_profile = self._new_profile_from_client(new_profile)
      new_profile.profile = merged_details
      new_profile._account_language_changed = language_changed
      self._note_request_meta(new_profile, timezone, language)
      self._apply_health_schema_update(new_profile, new_profile, health_schema_version, timezone, purge=False)
      self._synthesize_sleep_data(new_profile)
      from playback_service import merge_records
      new_profile.mindora_record = merge_records(new_profile.mindora_record, (new_profile.behaviors or {}).get("plays", []))
      self._update_mindora_record(new_profile)
      self._update_scene_stats(new_profile)
      self._update_night_hr_range(new_profile)
      self._update_goal_achieved(new_profile)
      refresh_score_cache(new_profile)
      self._update_best_scene_by_sleep_quality(new_profile)
      rebuild_sop_tag_profile(new_profile)
      if any(new_profile.mindora_record.values()):
        new_profile.playback_recommendations["dirty"] = True
      return new_profile

    # just replace, if need
    if (len(new_profile.uid_emb) > 16 or profile.uid_emb is None or len(profile.uid_emb) == 0) \
        and self._accept_uid_emb(new_profile.uid_emb):
      profile.uid_emb = new_profile.uid_emb

    profile.profile = merged_details
    profile._account_language_changed = language_changed
    self._note_request_meta(profile, timezone, language)
    # These are ranking inputs; sparse updates must preserve existing answers.
    for field in ("sleep_health", "sleep_mode"):
      if field in new_profile.model_fields_set:
        incoming = getattr(new_profile, field)
        if incoming is None:
          continue
        previous = getattr(profile, field)
        if incoming is not None and previous is not None:
          incoming = type(incoming).model_validate({
            **previous.model_dump(), **incoming.model_dump(exclude_unset=True, exclude_none=True),
          })
        setattr(profile, field, incoming)
    profile.long_term_profile = self._merge_profile(profile.long_term_profile, new_profile.long_term_profile)
    # 版本登记 + v1 purge 必须在 merge 前：purge 清的是存量里被覆盖天的旧口径样本
    self._apply_health_schema_update(profile, new_profile, health_schema_version, timezone)
    profile.behaviors = self._merge_behavior(profile.behaviors, new_profile.behaviors)
    profile.sleep_data = self._merge_sleep_data(profile.sleep_data, new_profile.sleep_data)
    self._synthesize_sleep_data(profile)

    # Associate retained plays after sleep_data is merged, including plays
    # received before the corresponding sleep stages.
    from playback_service import merge_records
    profile.mindora_record = merge_records(profile.mindora_record, (new_profile.behaviors or {}).get("plays", []))
    self._update_mindora_record(profile)
    self._update_scene_stats(profile)
    self._update_night_hr_range(profile)
    self._update_goal_achieved(profile)
    refresh_score_cache(profile)
    self._update_best_scene_by_sleep_quality(profile)
    rebuild_sop_tag_profile(profile)
    if records_fingerprint(profile.mindora_record) != previous_history:
      profile.playback_recommendations["dirty"] = True
    return profile

  def _apply_llm_update(
    self,
    uid: str,
    profile: UserProfile,
    old_profile: UserProfile,
    skip_sleep_scenarios_reco_update: bool = False,
    skip_sleep_analysis_update: bool = False,
  ) -> None:
    """Apply LLM-generated fields to profile in place. Must be called while holding the UID stripe.

    推荐（sleep_reco）与睡眠分析（insight/analysis cache）是两条独立逻辑，
    由各自的 skip 开关单独控制，互不影响。
    """
    now = int(time.time())
    if not skip_sleep_scenarios_reco_update and recommendation_refresh_due(profile, now):
      profile.sleep_scenarios_reco = self.calc_sleep_reco(uid, profile, old_profile)
      profile.standard_sop_reco = self.calc_standard_sop_reco(uid, profile, old_profile)
      profile.playback_recommendations = build_preference_snapshot(profile.mindora_record, now)

    if not skip_sleep_analysis_update:
      sleep_insight = self.calc_sleep_insight(uid, profile)
      if sleep_insight:
        profile.sleep_insight = sleep_insight
      analysis_reports = self.calc_analysis_reports(uid, profile)
      if analysis_reports is not None:
        profile.analysis_reports = analysis_reports
    bedtime_advice = self.content.calc_bedtime_advice(uid, profile)
    if bedtime_advice is not None:
      profile.bedtime_advice = bedtime_advice

  def update_profile(
    self,
    uid: str,
    new_profile: UserProfile,
    skip_sleep_scenarios_reco_update: bool = False,
    skip_sleep_analysis_update: bool = False,
    health_schema_version: Optional[int] = None,
    timezone: Optional[str] = None,
    language: Optional[str] = None,
  ) -> bool:
    """写入用户行为（仅更新单个用户数据）.

    Synchronous full-update path (basic + LLM in one call, LLM runs while
    holding the UID stripe). 生产路径请用 update_profile_basic + update_profile_llm
    两段式（LLM 不持锁）；本路径保留给直接调用方和测试。
    """
    if new_profile is None or uid is None or not isinstance(uid, str):
      logging.error(f"invalid new profile {new_profile} or uid {uid}")
      return False

    with self.uid_lock(uid):
      # 读取或创建用户画像（仅操作单个用户，避免全量加载）
      profile = self.get_profile(uid)
      old_profile = profile
      profile = self._apply_basic_update(
        uid, new_profile, profile, health_schema_version, timezone, language,
      )
      # For newly created profiles there is no old profile; use the new profile
      # object as the old-profile reference so calc_* helpers can read defaults.
      if old_profile is None:
        old_profile = profile

      self._apply_llm_update(
        uid, profile, old_profile,
        skip_sleep_scenarios_reco_update=skip_sleep_scenarios_reco_update,
        skip_sleep_analysis_update=skip_sleep_analysis_update,
      )

      # 仅保存当前用户的更新（而非全量数据）
      self.save_profile(uid, profile)
      logging.info(
        "Profile updated uid=%s summary=%s",
        uid,
        self._profile_for_log(profile),
      )
      return True

  def update_profile_basic(
    self,
    uid: str,
    new_profile: UserProfile,
    health_schema_version: Optional[int] = None,
    timezone: Optional[str] = None,
    language: Optional[str] = None,
  ) -> Optional[UserProfile]:
    """Persist basic changes and return the saved profile for scheduling/response."""
    if uid is None or not isinstance(uid, str) or (new_profile is None and not (language or "").strip()):
      logging.error(f"invalid new profile {new_profile} or uid {uid}")
      return None

    with self.uid_lock(uid):
      profile = self.get_profile(uid)
      profile = self._apply_basic_update(uid, new_profile or UserProfile(), profile, health_schema_version, timezone, language)
      if profile._account_language_changed:
        newest_sleep = max((int(night.timestamp or 0) for night in profile.sleep_data), default=0)
        self.save_profile(uid, profile, pending_analysis={
          "uid": uid, "sleep_timestamp": newest_sleep, "due_at": int(time.time()),
          "attempt": 0, "language": _profile_language(profile),
        })
      else:
        self.save_profile(uid, profile)
      logging.info("Profile basic updated uid=%s", uid)
      return profile

  def update_profile_llm(
    self,
    uid: str,
    skip_sleep_scenarios_reco_update: bool = False,
    skip_sleep_analysis_update: bool = False,
    force: bool = False,
  ) -> bool:
    """Run LLM work for an existing profile and persist results.

    Does not hold the UID stripe during LLM calls so concurrent basic updates are
    not blocked. Reloads the profile before saving to avoid overwriting
    concurrent writes.  推荐与睡眠分析由各自的 skip 开关独立控制。
    """
    if uid is None or not isinstance(uid, str):
      logging.error(f"invalid uid {uid}")
      return False

    with self.uid_lock(uid):
      profile = self.get_profile(uid)
      if profile is None:
        logging.warning(f"skip llm update: profile not found for uid={uid}")
        return False
      reco_now = int(time.time())
      refresh_recommendations = not skip_sleep_scenarios_reco_update and (
        force or recommendation_refresh_due(profile, reco_now)
      )
      old_profile = profile.model_copy(deep=True)
      llm_profile = profile.model_copy(deep=True)
      weekly = None
      if not force and getattr(self, "llm", None) and self.llm.enabled:
        weekly = decide_weekly_sleep_copy(profile, int(time.time()))
        if weekly is not None:
          # Reserve the UID's window before contacting a provider.
          profile.weekly_sleep_copy = [*profile.weekly_sleep_copy, weekly][-WEEKLY_HISTORY_LIMIT:]
          self.save_profile(uid, profile)

    if refresh_recommendations:
      sleep_scenarios = self.calc_sleep_reco(uid, llm_profile, old_profile)
      standard_sop = self.calc_standard_sop_reco(uid, llm_profile, old_profile)
      preference_snapshot = build_preference_snapshot(llm_profile.mindora_record, reco_now)

    if skip_sleep_analysis_update:
      sleep_insight = None
      analysis_reports = None
    else:
      if force:
        sleep_insight = self.content.calc_sleep_insight(uid, llm_profile, force=True)
        analysis_reports = self.content.calc_analysis_reports(uid, llm_profile, force=True)
      else:
        sleep_insight = self.content.calc_sleep_insight(uid, llm_profile, allow_online=False)
        analysis_reports = self.content.calc_analysis_reports(uid, llm_profile, allow_online=False)
    if force:
      bedtime_advice = self.content.calc_bedtime_advice(uid, llm_profile, force=True)
    else:
      bedtime_advice = self.content.calc_bedtime_advice(
        uid, llm_profile, allow_online=weekly is not None, weekly=weekly,
      )

    with self.uid_lock(uid):
      profile = self.get_profile(uid)
      if profile is None:
        logging.warning(f"skip llm update: profile disappeared for uid={uid}")
        return False
      if _profile_language(profile) != _profile_language(llm_profile):
        # A new preference was saved while the model was running.
        weekly = None
        sleep_insight = analysis_reports = bedtime_advice = None
      if refresh_recommendations and (force or recommendation_refresh_due(profile, reco_now)):
        # If playback arrived during generation, keep it pending for the next daily refresh.
        preference_snapshot["dirty"] = profile.mindora_record != llm_profile.mindora_record
        profile.sleep_scenarios_reco = sleep_scenarios
        profile.standard_sop_reco = standard_sop
        profile.sop_recommendation_details = llm_profile.sop_recommendation_details
        profile.playback_recommendations = preference_snapshot
      if sleep_insight:
        profile.sleep_insight = sleep_insight
      if analysis_reports is not None:
        profile.analysis_reports = analysis_reports
        memory = (llm_profile.sleep_analysis or {}).get("insight_memory")
        if memory is not None:
          profile.sleep_analysis["insight_memory"] = memory
      if weekly is not None and profile.weekly_sleep_copy and profile.weekly_sleep_copy[-1].attempted_at == weekly.attempted_at:
        profile.weekly_sleep_copy[-1] = weekly
      if bedtime_advice is not None and (
        force or weekly is not None or bedtime_advice_due(profile, language=_profile_language(profile))
        or bedtime_advice_data_stale(profile, int(time.time()))
      ):
        profile.bedtime_advice = bedtime_advice
      self.save_profile(uid, profile)
      logging.info("Profile llm updated uid=%s", uid)
      return True

  def close(self):
    if self.db is not None:
      self.db.close()
